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
import re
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


class LoopGuard:
    """Detect a run that is degenerating into a repeat loop and stop it.

    Some local models (notably the 27B Qwen3 used here) occasionally fall into
    a failure mode where, instead of acting, they **re-emit the same planning
    paragraph over and over** — the "stuck thinking" the user watches forever.
    It is non-deterministic (the same prompt sometimes acts, sometimes loops),
    so it cannot be avoided by prompt tuning alone; it must be detected and cut
    off.

    The graph routes any tool-less assistant turn straight to END, so this is
    *not* a cross-step graph loop — the degeneration happens inside one
    completion, as a stream that never stops. The guard therefore:

    - ``detect_repeat`` — called on the accumulated reasoning during the
      streaming phase.  If the model is spewing the same phrase it sets
      ``backend.stop_stream`` so the stream is cut and the turn ends promptly
      with a triage message.
    - ``note_turn`` — a hard ``max_turns`` bound as a backstop.

    Tool calls are real progress and never trip the guard.
    """

    def __init__(self, max_turns: int = 40) -> None:
        self.max_turns = max_turns
        self._turns = 0
        self._recent: list[str] = []   # short no-tool turns (repeat backstop)

    # -- stream-level repeat detection --------------------------------------
    @staticmethod
    def detect_repeat(text: str, min_words: int = 6,
                      frac: float = 0.50, min_total: int = 20) -> bool:
        """True if the text is predominantly repeated phrases.

        Thin wrapper over :meth:`find_repeat` (kept for callers that only
        need a boolean).
        """
        return LoopGuard.find_repeat(text, min_words=min_words,
                                     frac=frac, min_total=min_total) is not None

    @staticmethod
    def find_repeat(text: str, min_words: int = 6,
                    frac: float = 0.50, min_total: int = 20) -> dict | None:
        """Return a detail dict if the text is predominantly repeated phrases.

        Two degenerate shapes are caught (thresholds deliberately STRICT —
        the old 0.30 fraction / 0.60 coverage tripped on legitimate planning
        prose, which is what made the guard overzealous):

        1. **Short verbatim repeat** — a 3–15 word phrase echoed ≥ 3 times
           non-overlapping AND covering ≥ 65% of the words (e.g. "Let me
           read the CSS." ×3). A structured list of similar-but-distinct
           points shares connectors but never reaches 65% coverage, so it
           passes. (The old 60% coverage threshold was what made the guard
           overzealous — it tripped on legitimate planning prose.)
        2. **Long paragraph repeat** — counts distinct ``min_words``-word
           n-grams; if ≥ *frac* (default 0.50) of them appear more than once
           the text is degenerate. Legitimate planning prose (even 1000+
           words) has a low repetition fraction; a paragraph copied ≥ 2
           times does not.

        The returned dict carries what the UI needs to show the user:
        ``phrase`` (the repeated unit), ``count`` (how many times it appears
        in the block), ``coverage`` (fraction of the block it spans), and
        ``kind`` (``"short_repeat"`` | ``"paragraph_repeat"``).
        """
        from collections import Counter
        words = [w for w in (text or "").lower().replace("-", " ").split()
                 if len(w) > 2]
        n = len(words)
        # 1. short verbatim repeat: a single 3–15 word phrase that is the
        #    dominant content (covers ≥ 65% of the words) appearing ≥ 3 times
        #    non-overlapping — an echo of one short line. Requiring high
        #    coverage is what keeps a structured list of similar-but-distinct
        #    points (a shared connector repeated across many bullets) from
        #    false-positiving. (The old flat 60% floor was what made the
        #    guard overzealous — it tripped on legitimate planning prose.)
        best = None  # (coverage, count, phrase)
        for plen in range(3, 16):
            if n < plen * 3:
                break
            cnt = Counter(tuple(words[i:i + plen])
                          for i in range(0, n - plen + 1, plen))
            top_phrase, top = max(cnt.items(), key=lambda kv: kv[1])
            if top >= 3:
                cov = (top * plen) / n
                if best is None or cov > best[0]:
                    best = (cov, top, " ".join(top_phrase))
        if best is not None and best[0] >= 0.65:
            return {"kind": "short_repeat", "phrase": best[2],
                    "count": best[1], "coverage": round(best[0], 3)}
        # 2. long paragraph repeat (the original n-gram fraction check)
        if n < min_total:
            return None
        cnt = Counter(tuple(words[i:i + min_words])
                      for i in range(0, n - min_words))
        distinct = len(cnt)
        repeated = sum(1 for v in cnt.values() if v >= 2)
        if (repeated / distinct) >= frac:
            top_phrase, top = max(cnt.items(), key=lambda kv: kv[1])
            return {"kind": "paragraph_repeat",
                    "phrase": " ".join(top_phrase[:12]) + "…",
                    "count": top,
                    "coverage": round(repeated / distinct, 3)}
        return None

    # -- per-turn backstop ---------------------------------------------------
    def _sim(self, a: str, b: str) -> bool:
        """Rough similarity: share a long enough word-prefix (same opening
        sentence), which is what a repeated plan does."""
        if not a or not b:
            return False
        aw = " ".join(a.split())[: 40]
        bw = " ".join(b.split())[: 40]
        return aw and bw and (aw in bw or bw in aw)

    def note_turn(self, has_tool_call: bool, text: str = "",
                  reason: str = "", repeat: dict | None = None) -> dict | None:
        """Record one assistant turn; return a triage dict if a loop is
        detected, else ``None`` (continue as normal).

        - ``reason`` set (stream cut) → report that.
        - a tool call → real progress; reset the windows.
        - a short no-tool turn that matches recent no-tool turns → the
          multi-turn "same plan, no action" loop; trip it.
        - too many turns overall → hard bound.
        """
        self._turns += 1
        if reason:
            if reason == "repeat":
                # ``repeat`` carries the detector's detail (phrase, count,
                # coverage) so the UI can show WHAT repeated and HOW OFTEN.
                if isinstance(repeat, dict) and repeat.get("phrase"):
                    detail = (
                        f"the model was repeating the same reasoning without "
                        f"making progress (stream cut) — "
                        f"“{repeat['phrase']}” ×{repeat.get('count', '?')} "
                        f"({round(100 * (repeat.get('coverage') or 0))}% of the "
                        f"block)"
                    )
                else:
                    detail = ("the model was repeating the same reasoning "
                              "without making progress (stream cut)")
            else:
                detail = reason
            return {"reason": reason, "detail": detail,
                    "repeat": repeat if isinstance(repeat, dict) else None}
        if self._turns > self.max_turns:
            return {"reason": "max_turns",
                    "detail": (f"still working after {self.max_turns} agent "
                               f"steps with no final answer")}
        if has_tool_call:
            self._recent.clear()      # real progress resets the loop window
            return None
        # no tool call this turn: accumulate short/no-action turns
        t = " ".join((text or "").split())
        if not t:
            self._recent.append("")
        elif len(t) <= 400:
            self._recent.append(t)
        if self._recent and all(self._sim(self._recent[0], x) for x in self._recent[1:]):
            if len(self._recent) >= 3:
                return {"reason": "repeat",
                        "detail": "the same short reply has repeated across "
                                  "3+ turns without any tool call"}
        return None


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

    # One loop-guard per graph build == one per run (the runner builds a fresh
    # graph in _run). Trips a degenerating run with a clear triage message
    # instead of letting it spin forever in "thinking".
    guard = LoopGuard()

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

    def _loop_strikes() -> int:
        """Consecutive degeneration count for this project (persistent).

        0 = healthy. >= 1 = the previous run(s) degenerated into a loop; the
        runner will steer this run to act first AND switch to the stronger
        model. >= 3 = three in a row — we give up on auto-recovery (the runner
        reports it firmly and resets the counter).
        """
        tool_ctx = _get("tool_ctx")
        store = getattr(tool_ctx, "store", None) if tool_ctx is not None else None
        if store is None:
            return 0
        try:
            return int(store.loop_strikes() or 0)
        except Exception:
            return 0

    def _degeneration_message(guard_hit: dict, behaviour: str,
                             attempts: list[dict] | None = None) -> str:
        """Compose the end-of-run message for a degenerated loop.

        The message adapts to how many times in a row this project has
        degenerated. ``_loop_strikes()`` holds the count of PRIOR degenerations
        (the runner increments AFTER the run), so this run is the
        ``strikes + 1``-th in a row:
          - total < 3: triage guidance. The in-run auto-avoid already retried
            the same model with a break-loop prompt and it still looped.
          - total >= 3 (the 3rd consecutive): a firm "giving up" — stop
            auto-recovery, hand it back to the user (the runner resets the
            cycle so the next run starts fresh).
        """
        total = _loop_strikes() + 1  # include THIS degeneration
        detail = guard_hit.get("detail", "")
        model = getattr(backend, "model", None) or "the model"
        # What exactly repeated (phrase + how many times in the block) — the
        # full cycled text is shown in the expandable loop block in the UI.
        _rep = guard_hit.get("repeat") or {}
        repeat_note = ""
        if _rep.get("phrase"):
            repeat_note = (
                f"\n\n**What repeated:** “{_rep['phrase']}” — "
                f"{_rep.get('count', '?')}× in the block "
                f"({round(100 * (_rep.get('coverage') or 0))}% of it)"
            )
        # A one-line summary of what the model cycled through (the full
        # text lives in the expandable loop block in the UI; this keeps the
        # chat message self-contained).
        attempts_note = ""
        if attempts:
            _ex = next((a["text"] for a in attempts if a.get("text")), "")
            _ex = " ".join(_ex.split())
            if len(_ex) > 140:
                _ex = _ex[:137] + "…"
            attempts_note = (
                f"**What {model} cycled through:**"
                + (f"\n> “{_ex}”" if _ex else "")
            )
        if total >= 3:
            return (
                "⏹ **Gave up — the model keeps degenerating into a loop.** "
                f"Auto-recovery already retried this run with a break-loop "
                f"prompt (to {model}) and it still {behaviour} instead of "
                "acting. carrier has **stopped** and reset the auto-recovery "
                f"cycle — this is a hard stop, not a retry.{attempts_note}"
                f"{repeat_note}\n\n"
                "Change the inputs, not the retries:\n"
                "1. **Start a fresh chat** for this task — the long history "
                "is what triggers the loop.\n"
                "2. **Send one specific, directive instruction** (what to "
                "change, which file, the shape of the API) — not 'Continue'.\n"
                "3. Or set this project to a different model and try again."
            )
        # triage (1st or 2nd degeneration): the in-run auto-avoid already
        # retried the same model with a break-loop prompt and it also looped
        # (otherwise we'd have recovered and continued).
        _notes = "\n\n".join(x for x in (attempts_note, repeat_note) if x)
        return (
            "⏹ **Stopped a degenerating loop** — the model kept "
            f"{behaviour} without making progress ({detail}). It never got as "
            f"far as editing any file.\n\n"
            + (_notes + "\n\n" if _notes else "")
            + f"This is a known failure mode of local models on long "
            f"conversations with terse follow-ups like 'Continue'. carrier "
            f"already retried this turn with a break-loop prompt to "
            f"{model} and it still {behaviour}. The run is paused here.\n\n"
            "Try one of these:\n"
            "1. **Send a specific, directive instruction** (what to change, "
            "which file, the shape of the API) rather than 'Continue' — a "
            "concrete prompt reliably gets the model back on track.\n"
            "2. **Start a fresh chat** for this task (the long history is "
            "what triggers the loop)."
        )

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

        # Auto-recovery steer: this project has degenerated into a loop on the
        # previous run(s). Steer the SAME model back to ACTING NOW (a concrete
        # tool call) instead of repeating itself — we never switch models, we
        # just re-prompt it harder to escape the loop.
        strikes = _loop_strikes()
        if strikes >= 1:
            _progress("loop_recover", strike=strikes)
            messages.append({
                "role": "user",
                "content": (
                    f"[SYSTEM — auto-recovery] This project has degenerated "
                    f"into a loop {strikes} time(s) in a row. DO NOT repeat "
                    f"your reasoning or restate the plan. Break out of the "
                    f"loop now: make ONE concrete tool call that advances the "
                    f"task right now (read the file you need to change, or "
                    f"apply the edit). Take action, not narration."
                ),
            })

        # self_dev projects get the extra carrier self-dev tools (service
        # restart, run/chat inspection, …); others never see them.
        self_dev = _get("self_dev")
        if self_dev is None:
            self_dev = bool(getattr(ctx, "self_dev", False))
        tool_schemas = registry.schemas(self_dev=bool(self_dev))
        _progress("thinking")
        t_llm = time.time()
        # Stream-loop detection: accumulate the reasoning as it streams and,
        # once it's long enough, check whether the model has degenerated into
        # a repeat loop. If so, ask the backend to stop the stream so the user
        # stops watching infinite "thinking".
        #
        # In-run auto-avoid: if the model degenerates, we retry the SAME turn
        # ONCE on the SAME model with a break-loop prompt BEFORE giving up. We
        # never switch models. If the retry acts (a tool call) or answers
        # cleanly, we recover and continue the run — the user never sees the
        # loop. Only if the model degenerates AGAIN (after the break-loop
        # retry) do we end the turn with the triage / give-up message.
        guard_hit = None
        reply: dict | None = None
        _last_err: Exception | None = None
        # Cycled text each time the SAME model degenerated into a repeat loop,
        # plus the break-loop prompt we sent to pull it out — so the loop event
        # can show WHAT the model cycled through and HOW carrier tried to
        # recover (the user can expand it to see the loop and the retry).
        loop_attempts: list[dict] = []
        # The in-run break-loop prompt (same model, stronger nudge). Emitted in
        # the loop event and rendered on expand, so the user sees exactly what
        # was prompted to escape the loop.
        _BREAK_LOOP_PROMPT = (
            "[SYSTEM — break the loop] You have just repeated yourself in a "
            "loop and produced no new information. STOP restating your plan or "
            "reasoning. Make ONE concrete tool call RIGHT NOW that advances the "
            "task (read the file you need to change, or apply the edit). Take "
            "action, not narration. Do not repeat any text you have already "
            "said."
        )
        # In-run auto-avoid: the SAME model is retried once with the break-loop
        # prompt BEFORE giving up. If the retry acts (a tool call) or answers
        # cleanly, we recover and continue. We never switch to a different
        # model.
        _MAX_RETRIES = 1

        async def _call_one(be, call_msgs: list[dict]) -> dict | None:
            """One model call with stream-loop detection. Sets ``guard_hit``
            (nonlocal) and returns the reply, or None if the call failed."""
            nonlocal guard_hit
            be.stop_stream = False
            be_stream = hasattr(be, "chat_stream")
            if not be_stream:
                if hasattr(be, "chat_async"):
                    return await be.chat_async(call_msgs, tools=tool_schemas or None)
                return be.chat(call_msgs, tools=tool_schemas or None)
            _acc: list[str] = []
            _acc_len = 0

            # How much trailing text detect_repeat needs to see. A degenerate
            # repeat loop is a LOCAL phenomenon — the echoed phrase / n-grams
            # recur within a short span — so the most recent ~2500 chars always
            # contain it. Capping the input bounds each call to O(2500) no
            # matter how long the stream is, which fixes the CPU spin: the old
            # code scanned the FULL accumulated text on EVERY delta (O(n²)) —
            # confirmed as the spin root cause via the spinwatch spindump.
            # Checking on the bounded window each delta is O(stream_length) total.
            _WINDOW = 2500

            async def _delta(delta: dict, usage: dict | None) -> None:
                nonlocal guard_hit, _acc_len
                d_reason = str(delta.get("reasoning") or "")
                d_content = str(delta.get("content") or "")
                if d_reason.strip():
                    _progress("thinking_delta", text=d_reason)
                if d_content.strip():
                    _progress("text_delta", text=d_content)
                # Loop check: accumulate, then (once long enough) test whether
                # the model has degenerated into repeating the same phrase —
                # cut the stream if so. Only the trailing _WINDOW chars are
                # scanned (bounded), so this stays cheap even on a long stream.
                if d_reason or d_content:
                    _acc.append(d_reason or d_content)
                    _acc_len += len(d_reason or d_content)
                    if (_acc_len > 50
                            and not getattr(be, "stop_stream", False)):
                        window = "".join(_acc)
                        if len(window) > _WINDOW:
                            window = window[-_WINDOW:]
                        _rep = LoopGuard.find_repeat(window)
                        if _rep is not None:
                            be.stop_stream = True
                            guard_hit = guard.note_turn(
                                False, reason="repeat", repeat=_rep)

            r = await be.chat_stream(
                call_msgs, tools=tool_schemas or None, on_delta=_delta)
            # If this model degenerated, remember the text it cycled through
            # (accumulated reasoning/prose) so the loop event can show it.
            if guard_hit is not None:
                _cyc = ("".join(_acc)).strip()
                if isinstance(r, dict) and (r.get("content") or "").strip():
                    _cyc = (_cyc + " " + (r.get("content") or "").strip()).strip()
                loop_attempts.append({"model": getattr(be, "model", None),
                                      "text": _cyc})
            return r

        _msgs = list(messages)
        for _attempt in range(_MAX_RETRIES + 1):
            guard_hit = None
            try:
                reply = await _call_one(backend, _msgs)
            except Exception as e:  # noqa: BLE001 - surface to the run
                _last_err = e
                continue
            # Degenerated on the SAME model: retry once with a stronger prompt
            # that nudges it out of the loop (in-run auto-avoid). We never
            # switch to a different model.
            if guard_hit is not None and _attempt < _MAX_RETRIES:
                _progress("loop_autoavoid",
                          attempts=list(loop_attempts),
                          model=getattr(backend, "model", None),
                          prompt=_BREAK_LOOP_PROMPT)
                # Re-prompt the SAME model to act instead of looping. (Only the
                # in-flight call sees this — the message state is not mutated,
                # so the prompt is not fed back into the model as history.)
                _msgs = _msgs + [
                    {"role": "assistant",
                     "content": (loop_attempts[-1]["text"]
                                 if loop_attempts else "")},
                    {"role": "user", "content": _BREAK_LOOP_PROMPT},
                ]
                continue
            break  # success, or the model degenerated after the retry
        # The model that served this turn is always the project's own model
        # (auto-avoid never switches models) — used for token accounting.
        served = backend

        if reply is None:
            _progress("done", ms=round((time.time() - t_llm) * 1000))
            _err = _last_err or RuntimeError("all models failed")
            return {"messages": [{"role": "assistant",
                                  "content": f"[error] LLM call failed: {_err}"}],
                    "steer": ""}
        _progress("done", ms=round((time.time() - t_llm) * 1000))
        # Token usage for this run. We surface the model's CURRENT working
        # context (``last_usage`` = the most recent API call's total_tokens,
        # i.e. prompt + completion) — NOT ``total_usage``, which is the
        # cumulative sum across every call in the chat and can far exceed the
        # model's context window (e.g. "1M" on a 256k model).
        _usage = getattr(served, "last_usage", 0) or getattr(served, "total_usage", 0)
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
        # Loop guard: if the streaming phase already cut this turn for a
        # detected repeat loop, end it here with a clear triage message instead
        # of returning the (useless) partial prose. A turn that DID make a tool
        # call is real progress — reset the hard turn-bound backstop so a
        # long legitimate task is never tripped.
        if guard_hit is None and bool(reply.get("tool_calls")):
            guard._turns = 0
        if guard_hit is not None:
            msg = _degeneration_message(guard_hit, "repeating itself",
                                       attempts=loop_attempts or None)
            _progress("loop_degenerate", detail=guard_hit.get("detail", ""),
                      attempts=list(loop_attempts), resolution=msg)
            _progress("assistant_text", text=msg)
            return {"messages": [{"role": "assistant", "content": msg}],
                    "steer": ""}
        # Hard backstop: pass the turn's text so the multi-turn repeat check
        # can accumulate across turns (a run that keeps saying the same short
        # thing without any tool call trips after 3 consecutive turns).
        guard_hit = guard.note_turn(
            bool(reply.get("tool_calls")), text=(reasoning or ""))
        if guard_hit is not None:
            msg = _degeneration_message(guard_hit, "making no progress",
                                       attempts=loop_attempts or None)
            _progress("loop_degenerate", detail=guard_hit.get("detail", ""),
                      attempts=list(loop_attempts), resolution=msg)
            _progress("assistant_text", text=msg)
            return {"messages": [{"role": "assistant", "content": msg}],
                    "steer": ""}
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
                note = ("the tool failed — inspect the error and try a different "
                        "approach rather than repeating the exact same call")
                # auto-propose mode: when a tool fails OR does not exist, the
                # agent should STOP and propose a toolset change instead of
                # silently hacking around the gap.
                from ..core.permissions import Mode
                missing = isinstance(e, KeyError) or "not found" in str(e).lower() \
                    or "no such tool" in str(e).lower()
                if getattr(tool_ctx, "mode", None) == Mode.AUTO_PROPOSE:
                    if missing:
                        note = ("the tool does not exist in the current toolset. "
                                "You are in auto-propose mode: STOP and call "
                                "propose_toolset to suggest how to add/fix this "
                                "capability so your work goes better — do not "
                                "silently give up or hack around it.")
                    else:
                        note = ("the tool failed. You are in auto-propose mode: "
                                "if the failure is a gap in the toolset (missing "
                                "capability, wrong parameters, no suitable tool), "
                                "STOP and call propose_toolset to suggest how to "
                                "change the toolset so your work goes better. "
                                "If it is a transient/fixable error, you may try "
                                "a different approach first.")
                results.append({"role": "tool", "tool_call_id": tc_id, "name": name,
                                "content": _json.dumps({"error": err, "note": note})})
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

    # Trailing-intent nudge: catch the failure mode where the model announces
    # its next step ("Now let me look at the config…") and stops, routing the
    # run to END without acting. A single bounded nudge feeds the turn back to
    # the agent with a "make the call now" steer. At most one nudge per run
    # (tracked in the closure counter) so a genuinely stuck model still ends
    # the run rather than looping.
    _TRAILING_INTENT_RE = re.compile(
        # Intent announcements of an UPCOMING step:
        #   "let me …", "I'll …", "I will …", "I'm going to …",
        #   "I am going to …", "let's …", "one moment …"
        # Deliberately EXCLUDES bare "I'm …" / "I am …" so legitimate
        # completion reports ("I'm done.", "I am finished.") are not nudged.
        r"^\s*(?:now\s+)?(?:let\s+me|"
        r"i(?:'ll| will|'m\s+going\s+to| am\s+going\s+to)|"
        r"let(?:'s| us)\s+|one\s+moment[,:]?\s*)|"
        r"\bnow\s+(?:let\s+me|i(?:'ll| will|'m\s+going\s+to))\b",
        re.IGNORECASE)
    _nudged = [0]  # mutable closure counter; 0 = not yet nudged this run

    def _has_prior_tool_call(state: dict) -> bool:
        """True if any message BEFORE the last one carried a tool call —
        i.e. the run was clearly mid-task when the last (intent-only) turn
        landed, not just planning at the very start."""
        msgs = state.get("messages", [])
        if len(msgs) < 2:
            return False
        for m in msgs[:-1]:
            if _msg_tool_calls(m):
                return True
        return False

    def _looks_like_trailing_intent(content: str) -> bool:
        """Heuristic: does this text open with a 'let me / I'll / going to'
        intent phrase, as if announcing the NEXT step rather than reporting
        a completed outcome? Keep the pattern tight to avoid false-positives
        on legitimate 'I created X' summaries."""
        if not content:
            return False
        text = content.strip()
        # Strip markdown emphasis / leading bullets / status markers so the
        # regex sees the sentence.
        text = re.sub(r"^[#\->*\s]+", "", text)
        text = re.sub(r"^⏹\s*", "", text)
        return bool(_TRAILING_INTENT_RE.search(text[:80]))

    def nudge_node(state: dict) -> dict:
        """Tell the model (via the run's ``steer``) to ACT NOW on the step it
        just announced. The next ``agent_node`` picks this up as a local steer
        (appended to the backend call, NOT persisted into conversation
        history), which is the same channel used for user steers and the
        loop-recovery nudge — so it stays invisible to the user and the UI
        just shows the ``trailing_intent_nudge`` progress event."""
        _nudged[0] += 1
        _progress("trailing_intent_nudge")
        return {"steer": (
            "You just announced your next step without performing it. If the "
            "task is genuinely complete, say so in one sentence and stop. "
            "Otherwise, make the tool call you just described — do not "
            "re-narrate it."
        )}

    def route_after_agent(state: dict) -> Literal["tools", "__end__", "nudge"]:
        if _msg_tool_calls(state["messages"][-1]):
            return "tools"
        # Trailing-intent recovery: only fire when (a) we haven't nudged yet
        # this run, (b) the run was mid-task (≥1 prior tool call), (c) the
        # last message reads like an intent announcement, (d) the model
        # produced some visible content (empty prose = different bug, let the
        # runner's completion-synthesis handle it).
        last = state["messages"][-1]
        last_content = (last.get("content") if isinstance(last, dict)
                        else getattr(last, "content", "")) or ""
        if (_nudged[0] == 0
                and _has_prior_tool_call(state)
                and (last_content or "").strip()
                and _looks_like_trailing_intent(last_content)):
            return "nudge"
        return "__end__"

    builder = StateGraph(CarrierState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_node("nudge", nudge_node)
    builder.add_edge(START, "agent")
    builder.add_conditional_edges("agent", route_after_agent,
                                  {"tools": "tools", "nudge": "nudge",
                                   "__end__": END})
    builder.add_edge("tools", "agent")
    builder.add_edge("nudge", "agent")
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
