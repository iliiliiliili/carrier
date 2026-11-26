"""The agent graph (LangGraph) — see ledger: ``carrier.core``, ``carrier.signal``,
``carrier.ask_user``.

Graph shape:

    START -> agent -> [tools] -> agent -> ... -> END

- ``agent`` node: call the LLM with the message history + tool schemas; return
  its reply (which may contain tool_calls).
- ``tools`` node: execute the requested tool call(s) through the permission
  gate; on ``ToolGate`` (CONFIRM) or ``AskUser``, call the native
  ``interrupt()`` which suspends the graph (via the checkpointer) and routes
  the question to the originating channel; the runner resumes with
  ``Command(resume=answer)``.
- Steering: the runner injects pending steer signals into state at each
  super-step boundary (before the ``agent`` node runs), so a steer is applied
  between tool calls, never mid-tool-call.

State is a LangGraph ``MessagesState`` plus carrier-specific keys (project,
mode, channel, session).
"""

from __future__ import annotations

import asyncio
import time
import typing
import json as _json
from typing import Any, Callable, Literal

from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import MessagesState
from langgraph.types import interrupt


class CarrierState(MessagesState):
    project_id: str
    project_dir: str
    mode: str
    channel: str
    session_id: str
    steer: str            # injected steer text (consumed each agent step)


def build_graph(ctx: Any):
    """Build and compile the agent graph bound to a runtime context ``ctx``.

    ``ctx`` must provide: ``backend``, ``registry`` (ToolRegistry),
    ``tool_ctx`` (ToolContext), and ``ask`` (async callable for interrupts).

    ``ctx`` may be a dict (``{"backend", "registry", "tool_ctx"}``) or an object
    exposing those as attributes.
    """
    def _get(name):
        if isinstance(ctx, dict):
            return ctx.get(name)
        return getattr(ctx, name, None)

    registry = _get("registry")
    tool_ctx = _get("tool_ctx")
    backend = _get("backend")
    on_progress = _get("on_progress")
    # Per-run progress event log, supplied by the runner via ctx so a
    # CANCELLED (stopped) run still has its partial steps available for
    # persistence (it outlives the graph node closure).
    # NB: use `is None`, not `or []` — an empty list is falsy and `or []`
    # would silently create a NEW list, detaching the graph from the runner's
    # list (so run_snapshot would see no events).
    run_events = _get("run_events")
    if run_events is None:
        run_events = []

    def _progress(kind: str, **kw) -> None:
        # record for the run (used to persist a partial transcript on stop)
        try:
            run_events.append({"kind": kind, **kw})
        except Exception:
            pass
        if on_progress is None:
            return
        try:
            on_progress(kind, **kw)
        except Exception:
            pass

    async def _pause() -> None:
        """Block at a step boundary while the user has paused the run.

        The runner supplies a ``pause_gate`` coroutine; awaiting it resumes the
        moment the user hits "resume" (or the run is stopped/cancelled).
        """
        gate = _get("pause_gate")
        if gate is None:
            return
        try:
            res = gate()
            if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                await res
        except Exception:
            pass

    def _msg_tool_calls(m: Any) -> list:
        if isinstance(m, dict):
            return m.get("tool_calls") or []
        return list(getattr(m, "tool_calls", []) or [])

    _ROLE_MAP = {"human": "user", "user": "user", "ai": "assistant",
                 "assistant": "assistant", "system": "system", "tool": "tool"}

    def _to_backend_dict(m: Any) -> dict:
        """Convert a state message (dict or Pydantic) to an OpenAI-shaped dict.

        LangGraph's ``AIMessage.tool_calls`` is a list of
        ``{"name","args","id"}``; the OpenAI wire format wants
        ``{"id","type":"function","function":{"name","arguments":json}}``.

        Message ``role`` must be one of the OpenAI roles; in particular a
        LangChain ``HumanMessage`` has ``type == "human"`` which must be sent
        as ``"user"`` (Ollama rejects any other role with a 500).
        """
        if isinstance(m, dict):
            d = dict(m)
        else:
            raw_role = getattr(m, "type", "assistant") or "assistant"
            role = _ROLE_MAP.get(raw_role, raw_role)
            d = {"role": role, "content": getattr(m, "content", "") or ""}
            if role == "tool":
                d["tool_call_id"] = getattr(m, "tool_call_id", None)
            tcs = _msg_tool_calls(m)
            if tcs:
                def _tc_get(tc, key, default=None):
                    if isinstance(tc, dict):
                        return tc.get(key, default)
                    return getattr(tc, key, default)
                d["tool_calls"] = [
                    {"id": _tc_get(tc, "id") or f"call_{i}", "type": "function",
                     "function": {"name": _tc_get(tc, "name"),
                                  "arguments": _json.dumps(_tc_get(tc, "args") or {})}}
                    for i, tc in enumerate(tcs)
                ]
        # normalise a dict that used "type" instead of "role"
        if "role" not in d and "type" in d:
            d["role"] = _ROLE_MAP.get(d["type"], d["type"])
        if d.get("content") is None:
            d["content"] = ""
        return d

    async def agent_node(state: dict) -> dict:
        # Pause gate: honor a user pause at every agent-step boundary.
        await _pause()
        # Pull a pending steer at this super-step boundary (ledger: carrier.signal).
        steer = ""
        provider = _get("steer_provider")
        if provider is not None:
            try:
                steer = provider() or ""
            except Exception:
                steer = ""
        steer = steer or (state.get("steer") or "")

        messages = [_to_backend_dict(m) for m in state["messages"]]
        if steer:
            messages.append({"role": "user", "content": f"[steer from user] {steer}"})

        tool_schemas = registry.schemas()
        _progress("thinking")
        t_llm = time.time()
        try:
            if hasattr(backend, "chat_stream"):
                # STREAMING: forward each delta as a progress event so the UI
                # shows the model's thinking / text as it is generated (the
                # static "thinking…" line used to be the only feedback until
                # the whole response landed).
                async def _delta(delta: dict, usage: dict | None) -> None:
                    if (delta.get("reasoning") or "").strip():
                        _progress("thinking_delta", text=str(delta.get("reasoning") or ""))
                    if (delta.get("content") or "").strip():
                        _progress("text_delta", text=str(delta.get("content") or ""))
                reply = await backend.chat_stream(
                    messages, tools=tool_schemas or None, on_delta=_delta)
            elif hasattr(backend, "chat_async"):
                reply = await backend.chat_async(messages, tools=tool_schemas or None)
            else:
                reply = backend.chat(messages, tools=tool_schemas or None)
        except Exception as e:  # noqa: BLE001 - surface to the run
            _progress("done", ms=round((time.time() - t_llm) * 1000))
            return {"messages": [{"role": "assistant",
                                  "content": f"[error] LLM call failed: {e}"}],
                    "steer": ""}
        _progress("done", ms=round((time.time() - t_llm) * 1000))
        # Token usage for this run (backend accumulates ``total_usage``).
        # Surfaced so the composer footer shows real token counts.
        _usage = getattr(backend, "total_usage", 0)
        if _usage:
            _progress("tokens", total=int(_usage))
        # Normalise to an assistant-role dict (LangGraph's MessagesState
        # requires role + content).
        if not isinstance(reply, dict):
            reply = {"content": str(reply)}
        reply = dict(reply)
        reply.setdefault("role", "assistant")
        if reply.get("content") is None:
            reply["content"] = ""
        # Reasoning/thinking: some models (e.g. Qwen3 via Ollama) emit a
        # separate ``reasoning`` field. Surface it so the UI can render it as
        # an expandable "thinking" block. It is deliberately kept OUT of the
        # message state that feeds back to the model (only ``content`` is the
        # assistant turn), so the model never sees its own scratch pad.
        reasoning = reply.pop("reasoning", None) or reply.pop("reasoning_content", None)
        if reasoning:
            reply.pop("reasoning", None)  # never echo it back to the model
            _progress("thinking", text=str(reasoning))
        # Live text: when the model emits a prose answer (not just a tool call),
        # surface it so the UI can render it in the chat immediately rather than
        # only at the end of the run.
        if (reply.get("content") or "").strip():
            _progress("assistant_text", text=reply["content"])
        # One tool call per turn: tools execute strictly one-by-one. If the
        # model nevertheless emits several, keep the first and drop the rest —
        # it will observe the first result and re-request the others on the
        # following turn. (This also makes permission-gate resumption clean:
        # there is never a *batch* to re-run when the graph resumes a node.)
        tcs = reply.get("tool_calls")
        if isinstance(tcs, (list, tuple)) and len(tcs) > 1:
            reply["tool_calls"] = tcs[:1]
        return {"messages": [reply], "steer": ""}

    async def tools_node(state: dict) -> dict:
        from ..tools.base import (ToolBlocked, ToolGate, ToolResult,
                                  is_free_text_reply)
        from ..tools.meta_tools import AskUser
        last = state["messages"][-1]
        tool_calls = _msg_tool_calls(last)
        results = []
        for i, tc in enumerate(tool_calls):
            if isinstance(tc, dict):
                name = tc.get("name") or (tc.get("function") or {}).get("name")
                args_raw = tc.get("args") or (tc.get("function") or {}).get("arguments") or "{}"
                tc_id = tc.get("id") or f"call_{i}"
                args = args_raw if isinstance(args_raw, dict) else _json.loads(args_raw or "{}")
            else:
                name = getattr(tc, "name", None)
                args = dict(getattr(tc, "args", {}) or {})
                tc_id = getattr(tc, "id", None) or f"call_{i}"
            _progress("tool_start", tool=name, args=args)
            await _pause()  # honor a user pause before executing the tool
            t_tool = time.time()  # start the clock AFTER the pause, so a paused
            # run doesn't inflate the tool's reported duration.
            try:
                res = await registry.dispatch(name, args, tool_ctx)
            except ToolGate as gate:
                # Native interrupt: the graph suspends here (via the checkpointer)
                # and the runner resumes with the user's answer.
                #
                # Three possible answers:
                #   1. "Yes — allow this once" → runner records a one-shot
                #      allow; re-dispatch below passes the gate exactly once
                #      and executes (no persistent grant).
                #   2. "Always allow this scope" → runner registers a
                #      persistent grant; re-dispatch passes the gate and
                #      executes.
                #   3. FREE-TEXT reply (a question with options + a reply that
                #      is NOT one of the options) → runner deliberately did
                #      NOT grant or deny; the reply is routed to the model as
                #      tool-result guidance so it can talk, clarify, or change
                #      approach — NOT re-issued as a gate prompt.
                answer = interrupt(gate.question)
                _progress("interrupt", tool=name,
                          answer=str(answer)[:200])
                if is_free_text_reply(gate.question, answer):
                    # Free-text reply: DO NOT execute the gated tool. Hand
                    # the text to the model with explicit instructions so
                    # it can respond — explain, ask a follow-up, try a
                    # different approach, or request a grant via
                    # request_allow.
                    qtext = ((gate.question.get("question") or "")
                             if isinstance(gate.question, dict) else "")
                    res = ToolResult.failure(
                        "user replied (free-text): "
                        f"{answer!r}\n"
                        "Instructions to the model: the user did NOT accept "
                        "or refuse this action — they sent a text reply. Do "
                        "NOT re-issue the same tool call. Instead: (a) "
                        "explain to the user and stop, (b) ask a follow-up "
                        "clarifying question via ask_user, (c) try a "
                        "different approach, or (d) request the appropriate "
                        "grant via request_allow if the reply suggests they "
                        "want this capability but want more information "
                        f"first. [gate was: {qtext}]")
                    _progress("tool_done", tool=name,
                              ms=round((time.time() - t_tool) * 1000),
                              ok=False,
                              error="free-text reply routed to model")
                    results.append({"role": "tool", "tool_call_id": tc_id,
                                    "name": name,
                                    "content": _json.dumps(
                                        {"error": res.error,
                                         "note": "user gave a free-text reply; "
                                                 "the model must decide "
                                                 "whether to talk, ask "
                                                 "again, or try a different "
                                                 "approach"})})
                    continue
                # Option-button answer ("Yes — allow this once" / "Always
                # allow this scope" / "No — refuse"). Re-dispatch: the
                # one-shot allow or persistent grant makes the gate pass,
                # or the denial makes it re-raise ToolGate (declined).
                try:
                    res = await registry.dispatch(name, args, tool_ctx)
                except ToolGate:
                    res = ToolResult.failure(
                        f"user declined to allow {name!r}")
                except ToolBlocked as blocked:
                    res = ToolResult.failure(blocked.reason)
            except AskUser as au:
                # ask_user / request_allow / declare_needs: pause the graph and
                # hand the question to the user. The runner's _apply_answer
                # registers the grant / denial on resume.
                #  - ask_user: the user's answer IS the tool result.
                #  - request_allow: raises unconditionally (the grant is already
                #    registered), so re-dispatch would loop → return the answer.
                #  - declare_needs: now that the scope is granted/denied, the
                #    call converges → re-dispatch to return its final summary.
                _progress("interrupt", tool=name)
                answer = interrupt(au.question)
                if name == "declare_needs":
                    res = await registry.dispatch(name, args, tool_ctx)
                else:
                    res = ToolResult.success({"answer": str(answer)})
            except ToolBlocked as blocked:
                _progress("tool_done", tool=name,
                          ms=round((time.time() - t_tool) * 1000), ok=False,
                          error=blocked.reason)
                results.append({"role": "tool", "tool_call_id": tc_id, "name": name,
                                "content": f"BLOCKED: {blocked.reason}. "
                                           f"Call request_allow to obtain permission."})
                continue
            except Exception as e:  # noqa: BLE001 - feed tool errors back to the model
                # A tool can fail for many reasons (missing binary -> [Errno 2],
                # a crash, a network error, ...). Instead of letting the exception
                # escape and aborting the WHOLE run, report it as a failed tool
                # result so the model can SEE the error and adjust (try another
                # path, fix the command, ask the user).
                err = f"{type(e).__name__}: {e}".strip()
                _progress("tool_done", tool=name,
                          ms=round((time.time() - t_tool) * 1000), ok=False,
                          error=err)
                results.append({"role": "tool", "tool_call_id": tc_id, "name": name,
                                "content": _json.dumps({
                                    "error": err,
                                    "note": ("the tool failed — inspect the error "
                                             "and try a different approach rather "
                                             "than repeating the exact same call"),
                                })})
                continue
            _preview = _json.dumps(res.data if res.ok
                                   else {"error": res.error})[:2000]
            _progress("tool_done", tool=name,
                      ms=round((time.time() - t_tool) * 1000), ok=res.ok,
                      error="" if res.ok else (res.error or "failed"),
                      result=_preview)
            content = _json.dumps(res.data if res.ok else {"error": res.error})
            results.append({"role": "tool", "tool_call_id": tc_id,
                            "name": name, "content": content})
        return {"messages": results}

    def route_after_agent(state: dict) -> Literal["tools", "__end__"]:
        if _msg_tool_calls(state["messages"][-1]):
            return "tools"
        return "__end__"

    builder = StateGraph(CarrierState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_edge(START, "agent")
    builder.add_conditional_edges("agent", route_after_agent,
                                  {"tools": "tools", "__end__": END})
    builder.add_edge("tools", "agent")
    # A checkpointer is REQUIRED: native interrupt() suspends the graph at a
    # permission gate and the runner resumes with Command(resume=answer);
    # without a checkpointer that resume has nothing to restore and raises
    # "Cannot use Command(resume=...) without checkpointer".
    checkpointer = _get("checkpointer")
    if checkpointer is None:
        from langgraph.checkpoint.memory import MemorySaver
        checkpointer = MemorySaver()
    graph = builder.compile(checkpointer=checkpointer)
    return graph
