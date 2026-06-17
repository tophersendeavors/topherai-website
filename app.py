"""TopherAI Emotional Reasoning Engine — Custom LLM proxy for Vapi.

Point Vapi's assistant at this server as a Custom LLM (OpenAI-compatible
/chat/completions). Every turn flows:

  Vapi -> [crisis scan] -> [instant perception] -> [strategy directive]
       -> [generation w/ directive injected + TOOLS] -> [guarded stream verifier]
       -> Vapi TTS / Vapi tool execution
  (async: LLM perception refinement for next turn, events to n8n, audit log)

Run:  uvicorn app:app --host 0.0.0.0 --port 8000
"""
import asyncio
import json
import os
import time
import uuid

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ere import crisis, perception, strategy, verifier
from ere.config import get_tenant
from ere.events import emit
from ere.brain_api import router as brain_router
from ere import care, cases, memory, storage

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
# Hybrid routing: a fast model for routine turns, a smarter model for emotionally hard
# ones. GENERATION_MODEL is the fast default (Haiku); GENERATION_MODEL_SMART is the
# escalation model (Sonnet). A turn routes to smart when its emotional intensity is at
# or above SMART_MIN_INTENSITY, or when the directive flags a handoff or grief.
# All three are env-tunable — no code change needed to adjust the line.
GENERATION_MODEL = os.environ.get("GENERATION_MODEL", "claude-haiku-4-5-20251001")
GENERATION_MODEL_SMART = os.environ.get("GENERATION_MODEL_SMART", "claude-sonnet-4-6")
SMART_MIN_INTENSITY = int(os.environ.get("SMART_MIN_INTENSITY", "50"))


def pick_model(directive: dict) -> str:
    """Keep the fast model's speed on routine turns; spend the smart model only where
    intelligence earns its latency — high emotional intensity, a human-handoff moment,
    or a grieving caller."""
    if (int(directive.get("intensity_score", 0) or 0) >= SMART_MIN_INTENSITY
            or directive.get("offer_human_handoff")
            or directive.get("grief_flag")):
        return GENERATION_MODEL_SMART
    return GENERATION_MODEL

app = FastAPI(title="Topher ERE")
app.include_router(brain_router)
app.include_router(cases.router)
app.include_router(care.router)
storage.init()
care.init()

@app.on_event("startup")
async def _start_brief_loop():
    from ere.config import TENANTS
    hour = int(os.environ.get("CARE_BRIEF_HOUR_UTC", "14"))  # 14 UTC ~ 7am PT
    asyncio.get_running_loop().create_task(care.daily_brief_loop(TENANTS, hour))

# per-call emotional state, keyed by Vapi call id (move to Redis for multi-instance)
STATE: dict[str, strategy.ConversationState] = {}


# ---------------------------------------------------------------- helpers

def last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return " ".join(p.get("text", "") for p in c if p.get("type") == "text")
    return ""


def to_anthropic_tools(tools: list[dict] | None) -> list[dict]:
    """Convert Vapi/OpenAI tool definitions to Anthropic's tool format.

    Vapi sends:  {"type":"function","function":{"name","description","parameters"}}
    Anthropic wants:  {"name","description","input_schema"}
    """
    out = []
    for t in tools or []:
        fn = t.get("function") if t.get("type") == "function" else t
        if not fn or not fn.get("name"):
            continue
        out.append({
            "name": fn["name"],
            "description": fn.get("description", "") or "",
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def to_anthropic_messages(messages: list[dict]) -> list[dict]:
    """Convert the incoming OpenAI-style message list to Anthropic format,
    preserving tool calls and tool results so multi-step tools (e.g. booking)
    work, not just one-shot transfers."""
    out: list[dict] = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        # tool result coming back from Vapi after it executed a tool
        if role in ("tool", "function"):
            content = m.get("content")
            if isinstance(content, list):
                content = " ".join(p.get("text", "") for p in content if p.get("type") == "text")
            out.append({"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": m.get("tool_call_id") or m.get("id") or "",
                "content": content if isinstance(content, str) else json.dumps(content or ""),
            }]})
            continue
        # assistant turn that itself called a tool
        if role == "assistant" and m.get("tool_calls"):
            blocks = []
            c = m.get("content")
            if isinstance(c, str) and c.strip():
                blocks.append({"type": "text", "text": c})
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                try:
                    inp = json.loads(fn.get("arguments") or "{}")
                except (json.JSONDecodeError, TypeError):
                    inp = {}
                blocks.append({"type": "tool_use", "id": tc.get("id") or "",
                               "name": fn.get("name") or "", "input": inp})
            if blocks:
                out.append({"role": "assistant", "content": blocks})
            continue
        # plain user / assistant text
        if role in ("user", "assistant"):
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if p.get("type") == "text")
            if isinstance(c, str) and c.strip():
                out.append({"role": role, "content": c})
    # Anthropic requires the first message to be from the user.
    while out and out[0]["role"] == "assistant":
        out.pop(0)
    return out


def sse_chunk(call_id: str, text: str | None, finish: bool = False,
              finish_reason: str = "stop") -> str:
    """OpenAI-format SSE text chunk that Vapi understands."""
    chunk = {
        "id": call_id, "object": "chat.completion.chunk",
        "created": int(time.time()), "model": "topher-ere",
        "choices": [{
            "index": 0,
            "delta": {} if finish else {"content": text},
            "finish_reason": finish_reason if finish else None,
        }],
    }
    return f"data: {json.dumps(chunk)}\n\n"


def sse_tool_start(call_id: str, index: int, tool_id: str, name: str) -> str:
    """First SSE chunk for a tool call: announces id + name, empty args."""
    chunk = {
        "id": call_id, "object": "chat.completion.chunk",
        "created": int(time.time()), "model": "topher-ere",
        "choices": [{
            "index": 0,
            "delta": {"tool_calls": [{
                "index": index, "id": tool_id, "type": "function",
                "function": {"name": name, "arguments": ""},
            }]},
            "finish_reason": None,
        }],
    }
    return f"data: {json.dumps(chunk)}\n\n"


def sse_tool_args(call_id: str, index: int, partial: str) -> str:
    """Subsequent SSE chunk streaming a fragment of the tool's JSON arguments."""
    chunk = {
        "id": call_id, "object": "chat.completion.chunk",
        "created": int(time.time()), "model": "topher-ere",
        "choices": [{
            "index": 0,
            "delta": {"tool_calls": [{
                "index": index,
                "function": {"arguments": partial},
            }]},
            "finish_reason": None,
        }],
    }
    return f"data: {json.dumps(chunk)}\n\n"


async def anthropic_stream(system: str, messages: list[dict], tools: list[dict] | None = None,
                           model: str | None = None):
    """Stream events from the Anthropic API.

    Yields dict events so the caller can tell text apart from tool calls:
      {"t": "text",       "v": "<text delta>"}
      {"t": "tool_start", "block": <int>, "id": "...", "name": "..."}
      {"t": "tool_args",  "block": <int>, "partial": "<json fragment>"}
    """
    if not ANTHROPIC_KEY:
        print(json.dumps({"ere_error": "ANTHROPIC_API_KEY is empty or missing in environment"}), flush=True)
        yield {"t": "text", "v": "I'm having trouble connecting right now. Let me get a person to help you."}
        return

    msgs = to_anthropic_messages(messages)
    # Anthropic rejects an empty messages array (happens on the very first
    # turn when Vapi asks for a greeting). Seed a neutral opener.
    if not msgs:
        msgs = [{"role": "user", "content": "(The caller has just connected. Greet them warmly and ask how you can help.)"}]

    payload = {"model": model or GENERATION_MODEL, "max_tokens": 350,
               "system": system, "messages": msgs, "stream": True}
    if tools:
        payload["tools"] = tools  # already converted to Anthropic format

    got_anything = False
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            async with client.stream(
                "POST", "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": ANTHROPIC_KEY,
                         "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json=payload,
            ) as r:
                if r.status_code != 200:
                    body = (await r.aread()).decode("utf-8", "replace")[:500]
                    print(json.dumps({"ere_error": f"Anthropic API {r.status_code}",
                                      "detail": body, "model": model or GENERATION_MODEL}), flush=True)
                    yield {"t": "text", "v": "Thanks for calling — let me connect you with someone who can help."}
                    return
                async for line in r.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    try:
                        ev = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
                    etype = ev.get("type")
                    if etype == "content_block_start":
                        cb = ev.get("content_block", {}) or {}
                        if cb.get("type") == "tool_use":
                            got_anything = True
                            yield {"t": "tool_start", "block": ev.get("index", 0),
                                   "id": cb.get("id", ""), "name": cb.get("name", "")}
                    elif etype == "content_block_delta":
                        d = ev.get("delta", {}) or {}
                        if d.get("type") == "text_delta" or "text" in d:
                            t = d.get("text", "")
                            if t:
                                got_anything = True
                                yield {"t": "text", "v": t}
                        elif d.get("type") == "input_json_delta":
                            got_anything = True
                            yield {"t": "tool_args", "block": ev.get("index", 0),
                                   "partial": d.get("partial_json", "")}
    except Exception as e:
        print(json.dumps({"ere_error": "anthropic_stream exception", "detail": str(e)}), flush=True)
        yield {"t": "text", "v": "Thanks for calling. Let me get someone to help you."}
        return
    if not got_anything:
        print(json.dumps({"ere_error": "Anthropic returned nothing", "model": model or GENERATION_MODEL}), flush=True)
        yield {"t": "text", "v": "Thanks for calling — how can I help you today?"}


# ---------------------------------------------------------------- pipeline

async def pipeline_stream(body: dict):
    messages = body.get("messages", [])
    meta = body.get("metadata") or {}
    call_id = (body.get("call", {}) or {}).get("id") or meta.get("call_id") or str(uuid.uuid4())
    tenant_id = meta.get("tenant_id") or "default"
    tenant = get_tenant(tenant_id)
    state = STATE.setdefault(call_id, strategy.ConversationState())
    utterance = last_user_text(messages)

    # tools Vapi attached to the assistant (demo handoffs, booking, etc.)
    incoming_tools = body.get("tools")
    anthropic_tools = to_anthropic_tools(incoming_tools)

    # ---- caller relationship memory (keyed by phone number from Vapi) ----
    call_obj = body.get("call", {}) or {}
    phone = ((call_obj.get("customer") or {}).get("number")
             or meta.get("caller_phone"))
    if not state.band_history:                       # first turn of this call
        memory.touch(tenant_id, phone)
    profile = memory.lookup(tenant_id, phone)
    if profile and profile.get("grief_flag"):
        state.grief_flag = True                       # grief persists across calls

    # ---- tool-result continuation -------------------------------------------------
    # Vapi just executed a tool (e.g. checkAvailability) and handed the result back
    # so the model can keep going — read the slots aloud, then book. There is NO new
    # caller utterance to emotionally analyze on this turn, and pushing it through the
    # full pipeline + first-sentence verifier garbles the mechanical follow-up (this
    # is the "I didn't explain that well" break). Pass it straight through, tools live.
    if messages and messages[-1].get("role") in ("tool", "function"):
        base_system = body.get("system") or next(
            (m["content"] for m in messages if m.get("role") == "system"
             and isinstance(m.get("content"), str)),
            f"You are the phone assistant for {tenant['business_name']}, "
            f"a {tenant['business_type']}.")
        system = base_system + memory.context_block(profile)
        tool_called = False
        tool_index_map: dict[int, int] = {}
        try:
            # Continuation turns (reading back slots, finishing a booking) are
            # mechanical — always use the fast model.
            async for ev in anthropic_stream(system, messages, anthropic_tools, GENERATION_MODEL):
                if ev["t"] == "tool_start":
                    tool_called = True
                    idx = len(tool_index_map)
                    tool_index_map[ev["block"]] = idx
                    yield sse_tool_start(call_id, idx, ev["id"], ev["name"])
                    emit("tool.called", call_id, tenant_id, {"name": ev["name"]})
                elif ev["t"] == "tool_args":
                    yield sse_tool_args(call_id, tool_index_map.get(ev["block"], 0), ev["partial"])
                else:
                    yield sse_chunk(call_id, ev["v"])
        except Exception as e:
            emit("generation.error", call_id, tenant_id,
                 {"error": str(e), "scope": "tool-continuation"})
            yield sse_chunk(call_id, "Let me get that confirmed for you.")
        yield sse_chunk(call_id, None, finish=True,
                        finish_reason="tool_calls" if tool_called else "stop")
        yield "data: [DONE]\n\n"
        return

    # ---- 1. deterministic crisis layer (always first, never skipped) ----
    crisis_type = crisis.scan(utterance)
    if crisis_type:
        emit("crisis.flagged", call_id, tenant_id,
             {"type": crisis_type, "utterance": utterance})
        state.band_history.append("crisis")
        text = crisis.protocol_response(crisis_type, tenant["business_name"])
        yield sse_chunk(call_id, text)
        yield sse_chunk(call_id, None, finish=True)
        yield "data: [DONE]\n\n"
        return

    # ---- 2. perception: instant heuristic now; LLM refinement async for next turn
    analysis = perception.instant_estimate(utterance)
    prior = state.last_analysis
    if prior and prior.get("source") == "llm":
        # blend: trust last turn's LLM read of the conversation, updated by this turn's cues
        if analysis["dominant"] == "neutral" and prior.get("dominant") not in (None, "neutral"):
            analysis["dominant"] = prior["dominant"]
            analysis["intensity"] = max(analysis["intensity"], int(prior.get("intensity", 0)) - 15)
        analysis["needs"] = prior.get("needs", [])
        if prior.get("crisis_suspected") and analysis["dominant"] == "hopelessness":
            analysis["intensity"] = max(analysis["intensity"], 75)

    async def refine_later():
        result = await perception.refine(messages, utterance, tenant["business_type"])
        if result:
            state.last_analysis = result
            if result.get("crisis_suspected"):
                emit("crisis.suspected", call_id, tenant_id, {"note": result.get("note", "")})
    asyncio.get_running_loop().create_task(refine_later())

    # ---- 3-4. strategy directive (symbolic, ~0ms) ----
    prev_band = state.band_history[-1] if state.band_history else "neutral"
    directive = strategy.build_directive(analysis, state, tenant)
    state.last_emotion = directive["dominant_emotion"]
    state.caller_phone = phone
    if profile and profile.get("name"):
        state.caller_name = profile["name"]
    if directive["band"] != prev_band:
        emit("band.transition", call_id, tenant_id,
             {"from": prev_band, "to": directive["band"],
              "emotion": directive["dominant_emotion"],
              "trajectory": directive["trajectory"]})
    if directive["offer_human_handoff"]:
        emit("escalation.offered", call_id, tenant_id,
             {"band": directive["band"], "emotion": directive["dominant_emotion"]})

    # ---- 5. generation with directive injected ----
    base_system = body.get("system") or next(
        (m["content"] for m in messages if m.get("role") == "system"
         and isinstance(m.get("content"), str)),
        f"You are the phone assistant for {tenant['business_name']}, "
        f"a {tenant['business_type']}.")
    system = base_system + "\n" + strategy.directive_to_prompt(directive, tenant)
    # Industry-specific depth: med spa pack (Rung 1 intelligence)
    if "med spa" in tenant.get("business_type", "").lower() or tenant.get("industry_pack") == "medspa":
        from ere import medspa
        medspa.enrich_directive(directive, utterance)
        system += medspa.prompt_block(directive)
    system += memory.context_block(profile)
    found = cases.retrieve(tenant.get("business_type", ""),
                           directive["dominant_emotion"], directive["band"], utterance)
    system += cases.exemplars_block(found)

    # ---- 6. guarded streaming: hold first sentence, verify, then flow ----
    #         tool calls bypass the text verifier and stream straight to Vapi.
    buffer, first_done, full_text = "", False, ""
    tool_called = False
    tool_index_map: dict[int, int] = {}   # anthropic block index -> sequential tool index

    def _flush_buffer_as_text():
        """Release any held first-sentence buffer (used before a tool call)."""
        nonlocal buffer, first_done
        out = ""
        if buffer and not first_done:
            violations = verifier.check_sentence(buffer, directive, is_first=True)
            if violations:
                emit("verifier.violation", call_id, tenant_id,
                     {"violations": violations, "scope": "pre-tool", "replaced": buffer})
                buffer = verifier.safe_opener(directive)
            out = sse_chunk(call_id, buffer)
        buffer, first_done = "", True
        return out

    gen_model = pick_model(directive)
    try:
        async for ev in anthropic_stream(system, messages, anthropic_tools, gen_model):
            # ---- tool call events ----
            if ev["t"] == "tool_start":
                # release any pending spoken bridge line before the tool fires
                pending = _flush_buffer_as_text()
                if pending:
                    yield pending
                tool_called = True
                idx = len(tool_index_map)
                tool_index_map[ev["block"]] = idx
                yield sse_tool_start(call_id, idx, ev["id"], ev["name"])
                emit("tool.called", call_id, tenant_id, {"name": ev["name"]})
                continue
            if ev["t"] == "tool_args":
                idx = tool_index_map.get(ev["block"], 0)
                yield sse_tool_args(call_id, idx, ev["partial"])
                continue

            # ---- text events (existing guarded-streaming behavior) ----
            delta = ev["v"]
            full_text += delta
            if first_done:
                yield sse_chunk(call_id, delta)
            else:
                buffer += delta
                split = verifier.split_first_sentence(buffer)
                if split:
                    first, rest = split
                    violations = verifier.check_sentence(first, directive, is_first=True)
                    if violations:
                        emit("verifier.violation", call_id, tenant_id,
                             {"violations": violations, "scope": "first-sentence",
                              "replaced": first})
                        first = verifier.safe_opener(directive)
                        yield sse_chunk(call_id, first + " ")
                        if rest:
                            yield sse_chunk(call_id, rest)
                    else:
                        yield sse_chunk(call_id, buffer)
                    buffer, first_done = "", True
        # flush a short reply that never reached a sentence break
        if not first_done and buffer:
            violations = verifier.check_sentence(buffer, directive, is_first=True)
            if violations:
                emit("verifier.violation", call_id, tenant_id,
                     {"violations": violations, "scope": "single-sentence",
                      "replaced": buffer})
                buffer = verifier.safe_opener(directive)
            yield sse_chunk(call_id, buffer)
    except Exception as e:
        emit("generation.error", call_id, tenant_id, {"error": str(e)})
        yield sse_chunk(call_id,
                        "I want to make sure you're taken care of — let me connect "
                        f"you with someone at {tenant['business_name']} right away.")

    # ---- 7. audit trail ----
    # If the med spa pack detected emotional subtext, let that inform what we
    # capture — the fast heuristic alone sometimes scores a vulnerable disclosure
    # ("I hated how lumpy it looked") as neutral, which would wrongly skip it.
    cap_emotion = directive["dominant_emotion"]
    cap_band = directive["band"]
    ms = directive.get("medspa") or {}
    if ms.get("emotional_read") and cap_emotion in ("neutral", None):
        SUBTEXT_TO_EMOTION = {
            "appearance_insecurity": ("shame", "moderate"),
            "procedure_fear": ("fear", "moderate"),
            "fear_of_judgment": ("shame", "moderate"),
            "result_disappointment": ("distrust", "moderate"),
            "event_urgency": ("urgency", "moderate"),
            "price_sensitivity": ("anxiety", "mild"),
            "excitement": ("joy", "mild"),
        }
        mapped = SUBTEXT_TO_EMOTION.get(ms["emotional_read"])
        if mapped:
            cap_emotion, cap_band = mapped
    cases.capture(tenant_id, tenant.get("business_type", ""),
                  cap_emotion, cap_band,
                  utterance, full_text, directive)
    emit("turn.completed", call_id, tenant_id, {
        "utterance": utterance,
        "analysis": analysis,
        "directive": {k: directive[k] for k in
                      ("dominant_emotion", "band", "intensity_score", "trajectory",
                       "objective", "offer_human_handoff", "grief_flag")},
        "response": full_text,
        "tool_called": tool_called,
        "model": gen_model,
    })
    # If the model emitted a tool call, tell Vapi so it executes it.
    yield sse_chunk(call_id, None, finish=True,
                    finish_reason="tool_calls" if tool_called else "stop")
    yield "data: [DONE]\n\n"


# ---------------------------------------------------------------- routes

@app.post("/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    if body.get("stream", True):
        return StreamingResponse(pipeline_stream(body), media_type="text/event-stream")
    # non-streaming fallback (testing with curl) — assembles text AND tool calls
    text_parts: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = "stop"
    async for c in pipeline_stream(body):
        if not c.startswith("data: ") or "[DONE]" in c:
            continue
        ev = json.loads(c[6:])
        choice = ev["choices"][0]
        delta = choice.get("delta", {})
        if delta.get("content"):
            text_parts.append(delta["content"])
        for tc in delta.get("tool_calls", []) or []:
            i = tc.get("index", 0)
            slot = tool_calls.setdefault(i, {"id": "", "type": "function",
                                             "function": {"name": "", "arguments": ""}})
            if tc.get("id"):
                slot["id"] = tc["id"]
            fn = tc.get("function", {})
            if fn.get("name"):
                slot["function"]["name"] = fn["name"]
            if fn.get("arguments"):
                slot["function"]["arguments"] += fn["arguments"]
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]
    message: dict = {"role": "assistant", "content": "".join(text_parts) or None}
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    return JSONResponse({
        "id": str(uuid.uuid4()), "object": "chat.completion",
        "created": int(time.time()), "model": "topher-ere",
        "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
    })


@app.post("/vapi/events")
async def vapi_events(request: Request):
    """Optional: point Vapi's Server URL here to clean up state on call end."""
    body = await request.json()
    msg = body.get("message", {})
    if msg.get("type") == "end-of-call-report":
        call = msg.get("call") or {}
        call_id = call.get("id")
        tenant_id = ((call.get("metadata") or {}).get("tenant_id")
                     or (msg.get("assistant", {}) or {}).get("metadata", {}).get("tenant_id")
                     or "default")
        phone = (call.get("customer") or {}).get("number")
        transcript = (msg.get("artifact", {}) or {}).get("transcript") or msg.get("transcript") or ""
        st = STATE.pop(call_id, None)
        s = {}
        if phone and transcript:
            s = await memory.summarize_call(transcript)
            if s.get("summary"):
                memory.save_summary(tenant_id, phone, s["summary"],
                                    s.get("caller_name"),
                                    grief=bool(st and st.grief_flag))
        if st:
            from ere.config import get_tenant as _gt
            care.process_call_end(
                tenant_id, phone,
                s.get("caller_name") or getattr(st, "caller_name", None),
                st.band_history, getattr(st, "last_emotion", None),
                st.grief_flag, s.get("summary", ""),
                _gt(tenant_id)["business_name"])
        if st:
            emit("call.summary", call_id, "n/a", {
                "band_history": st.band_history,
                "peak_band": max(st.band_history, key=strategy.BAND_ORDER.index)
                if st.band_history else "neutral",
                "grief_flag": st.grief_flag,
            })
    return {"ok": True}


@app.get("/health")
async def health():
    return {"ok": True, "active_calls": len(STATE)}
