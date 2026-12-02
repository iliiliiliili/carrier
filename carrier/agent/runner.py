"""The run runner (ledger: ``carrier.core``, ``carrier.signal``, ``carrier.ask_user``).

Consumes task/steer signals for a project, drives the LangGraph agent, and
handles the interrupt/question loop:

- ``ToolGate`` (CONFIRM) / ``AskUser`` -> native ``interrupt()`` in the
  graph -> the runner broadcasts the question to the run's originating
  channel via :meth:`Channel.ask`, applies the answer (grant / denial), and
  resumes with ``Command(resume=answer)`` — the run CONTINUES with the same
  tool call now passing the gate.
- ``request_allow`` answer "Yes"    -> registers a scoped grant in the
  permission registry (ask-once-then-allow) and re-dispatches the blocked tool.
- steer signals                     -> injected at super-step boundaries.
- every run                         -> audited to the project StateStore.

The runner also owns the notification fan-out used by the execution layer
(mandatory post-hoc notification for unsandboxed exec).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from ..channels.base import Channel, ChannelRegistry
from ..core import busmod
from ..core.config import GlobalConfig, carrier_home
from ..core.permissions import Mode, PermissionRegistry
from ..core.signals import Signal, SignalKind
from ..core.state import StateStore
from ..exec.runner import ExecutionRunner
from ..projects.manager import ProjectConfig, get as get_project
from ..tools.base import ToolContext
from .backend import LLMBackend
from .graph import build_graph
from ..tools.evidence import ProjectEvidence
from langgraph.checkpoint.memory import MemorySaver


@dataclass
class RunResult:
    session_id: str
    final: str
    tool_calls: int = 0
    interrupts: int = 0
    duration: float = 0.0
    tokens: int = 0          # cumulative LLM tokens this run (prompt+completion, all calls)
    context_tokens: int = 0  # model's CURRENT working context (last call's total_tokens)


class AgentRunner:
    def __init__(self, cfg: GlobalConfig, channels: ChannelRegistry,
                 registry: Any, stores: dict[str, StateStore] | None = None) -> None:
        self.cfg = cfg
        self.channels = channels
        self.registry = registry
        self.stores = stores or {}
        self.perm = PermissionRegistry()
        self.runner_exec = ExecutionRunner(cfg, notify=self.notify_local)
        # Completion signal for background commands (bg_run): route to the
        # run's steer queue so the model learns at its NEXT step that the
        # command finished (and can read bg_output for the results).
        self.runner_exec.on_bg_done = self._bg_done_signal
        self.workers = None  # WorkerSupervisor, set by the API app
        self._running: dict[str, asyncio.Task] = {}
        self._steers: dict[str, list[str]] = {}
        # Per-run LLM backend (keyed by session_id) so the web layer can read
        # the run's partial progress events + token usage even after a stop.
        self._backends: dict[str, Any] = {}
        # Per-session pause gate: an Event that is SET when the run may
        # proceed and CLEARED while paused. The run blocks on it between
        # agent steps and permission prompts so the user can pause/resume.
        self._paused: dict[str, asyncio.Event] = {}
        self._evidence: dict[str, ProjectEvidence] = {}  # project_id -> in-process evidence
        # Checkpointer for the agent graph: required so native interrupt()
        # can suspend the graph at a permission gate and resume with the
        # user's answer (without it, Command(resume=...) has nothing to
        # restore and the whole run aborts).
        self._saver = MemorySaver()

    # -- stores -----------------------------------------------------------------
    def store(self, project_id: str) -> StateStore:
        if project_id not in self.stores:
            path = carrier_home() / "state" / project_id / "carrier.sqlite"
            self.stores[project_id] = StateStore(path)
        return self.stores[project_id]

    # -- evidence (in-process toolset, one AppContext per project) ------------
    def evidence_for(self, project: ProjectConfig) -> ProjectEvidence:
        """Per-project in-process evidence surface (own corpus + ledger)."""
        if project.id not in self._evidence:
            self._evidence[project.id] = ProjectEvidence(project.workspace)
        return self._evidence[project.id]

    async def semantic_search(self, project_id: str, query: str,
                              limit: int = 8) -> dict[str, Any]:
        """Semantic search over the project's paper corpus (evidence toolset)."""
        proj = get_project(project_id)
        ev = self.evidence_for(proj)
        rows = await asyncio.get_running_loop().run_in_executor(
            None, lambda: ev.call("search_corpus", query=query, limit=limit))
        return {"results": rows or []}

    async def close_evidence(self) -> None:
        """Close all per-project evidence contexts (called on app shutdown)."""
        for r in self._evidence.values():
            r.close()
        self._evidence.clear()

    # -- notifications -------------------------------------------------------------
    def notify_local(self, project_id: str, msg: dict) -> None:
        """Mandatory notification for unsandboxed exec (ledger: carrier.exec)."""
        self._enqueue_notification(project_id, {**msg, "at": time.time()})
        st = self.stores.get(project_id)
        if st is not None:
            st.log_action(project_id, None, "notification", msg)

    def _enqueue_notification(self, project_id: str, msg: dict) -> None:
        # Fan out to configured channels (best-effort, async-safe).
        loop = _running_loop()
        if loop is None:
            return
        asyncio.ensure_future(self._send_notification(project_id, msg), loop=loop)

    async def _send_notification(self, project_id: str, msg: dict) -> None:
        text = self._format_notification(project_id, msg)
        for ch_name in self.cfg.notify_channels:
            ch = self.channels._channels.get(ch_name)
            if ch is not None:
                try:
                    await ch.send(text)
                except Exception:
                    pass

    def _format_notification(self, project_id: str, msg: dict) -> str:
        mtype = msg.get("type", "message")
        if mtype == "exec_local":
            return (f"⚠️ [{project_id}] unsandboxed exec: {msg.get('command')} "
                    f"exit={msg.get('exit_code')} ({msg.get('duration')}s)")
        if mtype == "chat_finished":
            return msg.get("text") or f"[{project_id}] chat finished"
        if mtype == "message":
            return f"[{project_id}] {msg.get('text')}"
        return f"[{project_id}] {json.dumps(msg)[:200]}"

    def notify_message(self, project_id: str, msg: dict) -> None:
        self._enqueue_notification(project_id, msg)

    def notify_chat_finished(self, project_id: str, *, ok: bool,
                            final: str = "", duration: float = 0.0,
                            tool_calls: int = 0, reason: str = "") -> None:
        """Notify the user that a chat run has finished (success / stop / error).

        Fan-out to the configured ``notify_channels`` (best-effort). The web
        surface already shows the result live via SSE; this is the out-of-band
        ping (e.g. console) so the user knows a run they kicked off is done.
        """
        icon = "✅" if ok else ("⏹" if reason == "stopped" else "⚠️")
        snippet = (final or "").strip().replace("\n", " ")
        if len(snippet) > 120:
            snippet = snippet[:117] + "…"
        parts = [f"{icon} [{project_id}] chat finished"]
        if duration:
            parts.append(f"{duration:.1f}s")
        if tool_calls:
            parts.append(f"{tool_calls} tool call(s)")
        if not ok and reason:
            parts.append(reason)
        if snippet:
            parts.append(f"— {snippet}")
        self._enqueue_notification(project_id, {
            "type": "chat_finished", "ok": ok, "reason": reason,
            "duration": round(duration, 3), "tool_calls": tool_calls,
            "text": " · ".join(parts)})

    # -- running ---------------------------------------------------------------------
    async def start_task(self, project: ProjectConfig, text: str,
                         mode: Mode = Mode.SEMI_AUTO, channel: str = "console",
                         session_id: str | None = None,
                         history: list[dict[str, str]] | None = None,
                         on_progress: Callable[[str, Any], None] | None = None,
                         images: list[str] | None = None) -> str:
        session_id = session_id or f"sess-{uuid.uuid4().hex[:10]}"
        task = asyncio.create_task(
            self._run(project, text, mode, channel, session_id,
                      history=history, on_progress=on_progress, images=images),
            name=f"run-{session_id}")
        self._running[session_id] = task
        # Remove the task from _running when it completes (done or cancelled)
        # so /api/agents and /state don't list finished runs forever.
        task.add_done_callback(lambda _t, sid=session_id: self._running.pop(sid, None))
        return session_id

    async def result(self, session_id: str) -> RunResult:
        """Await a running session's :class:`RunResult` (for one-shot CLI use)."""
        task = self._running.get(session_id)
        if task is None:
            raise KeyError(f"no running session {session_id}")
        return await task

    def run_snapshot(self, session_id: str) -> dict[str, Any]:
        """A partial snapshot of a run's progress events + token usage.

        Available while the run is in flight AND after it is stopped (the
        events were recorded as they happened, on the runner side). The web
        layer uses this to persist a *partial* transcript (the model's prose +
        tool steps) when a run is stopped — so a reload after a stop still
        shows the work that was done, not a blank thread.

        The events are also mirrored to disk as they happen, so a run whose
        in-memory state is gone (e.g. the service restarted mid-run) can still
        have its steps recovered for replay / orphan finalization.
        """
        from ..core import runlog
        snap = self._backends.get(session_id) or {}
        events = list(snap.get("events") or [])
        backend = snap.get("backend")
        # ``tokens`` = the model's CURRENT working context (last call's
        # total_tokens), not the cumulative ``total_usage`` (which can far
        # exceed the model's context window).
        tokens = int(getattr(backend, "last_usage", 0)
                     or getattr(backend, "total_usage", 0) or 0) if backend else 0
        if not events:
            events = runlog.read(session_id)
        return {"session_id": session_id, "events": events, "tokens": tokens}

    def steer(self, session_id: str, text: str) -> None:
        """Queue a steer for a running session (applied at next super-step boundary)."""
        self._steers.setdefault(session_id, []).append(text)

    def _durable_events(self, session_id: str) -> list:
        """A list of run events that mirrors every appended event to disk.

        Persisting each event as it happens means the run's steps survive a
        service restart and are available for replay / orphan recovery even
        though ``self._backends`` (in-memory) is wiped on process death.
        Best-effort: a disk failure never breaks the run.
        """
        from ..core import runlog

        class _Durable(list):
            def append(self, item):  # type: ignore[override]
                super().append(item)
                try:
                    runlog.append(session_id, item)
                except Exception:
                    pass
        return _Durable()

    def _pop_steer(self, session_id: str) -> str:
        q = self._steers.get(session_id)
        if q:
            return q.pop(0)
        return ""

    # -- background-command completion signal ---------------------------------
    def _bg_done_signal(self, session_id: str | None, bid: str,
                        summary: dict) -> None:
        """Fired by ExecutionRunner when a bg_run command exits.

        Delivered to the run as a steer message (its in-run signal channel):
        the model sees it at the next agent step and can read the output via
        bg_output or act on it. If the session is gone (run finished/ended),
        the signal is dropped — the result is still retrievable via bg_output
        while the task record lives.
        """
        if session_id is None or session_id not in self._running:
            return
        state = summary.get("state", "done")
        code = summary.get("exit_code")
        verb = "finished" if state == "done" else "stopped"
        line = (f"[background command {bid} {verb} "
                f"(exit {code}, {summary.get('duration', 0)}s) — "
                f"read its output with bg_output(terminal_id={bid}) or act "
                f"on the result now.]")
        self.steer(session_id, line)

    # -- pause / resume / stop -------------------------------------------------
    def _gate(self, session_id: str) -> asyncio.Event:
        """The per-session pause gate (created lazily; SET == may proceed)."""
        ev = self._paused.get(session_id)
        if ev is None:
            ev = asyncio.Event()
            ev.set()
            self._paused[session_id] = ev
        return ev

    async def pause_gate(self, session_id: str) -> None:
        """Block (at a step boundary) while the session is paused.

        Called by the graph before every agent step and before every tool
        batch. Resuming re-sets the event, which unblocks this immediately.
        """
        await self._gate(session_id).wait()

    def pause(self, session_id: str) -> bool:
        """Pause a running session at the next step boundary. True if it existed."""
        if session_id not in self._running:
            return False
        self._gate(session_id).clear()
        return True

    def resume(self, session_id: str) -> bool:
        """Resume a paused session (unblocks the pause gate)."""
        if session_id not in self._running:
            return False
        self._gate(session_id).set()
        return True

    def stop(self, session_id: str) -> bool:
        """Stop a running session immediately (cancels the run task)."""
        task = self._running.get(session_id)
        if task is None:
            return False
        task.cancel()
        # unblock any paused wait so the cancellation can propagate
        ev = self._paused.get(session_id)
        if ev is not None:
            ev.set()
        return True

    @property
    def is_paused(self) -> "dict[str, bool]":
        """{session_id: paused?} — for the UI to show the pause state."""
        return {sid: not ev.is_set()
                for sid, ev in self._paused.items()
                if sid in self._running}

    async def _run(self, project: ProjectConfig, text: str, mode: Mode,
                   channel: str, session_id: str,
                   history: list[dict[str, str]] | None = None,
                   on_progress: Callable[[str, Any], None] | None = None,
                   images: list[str] | None = None) -> RunResult:
        t0 = time.time()
        store = self.store(project.id)
        # Track the run's progress events for partial-transcript persistence on
        # stop (see webapp._watch). The graph appends each event here. The list
        # is durable (mirrors every event to disk) so the steps survive a
        # service restart and are available for replay / orphan recovery.
        run_events: list[dict] = self._durable_events(session_id)
        self._backends[session_id] = {"events": run_events, "backend": None}
        tool_ctx = ToolContext(
            project=project, mode=mode, session_id=session_id, channel=channel,
            registry=self.perm, store=store, runner=self.runner_exec,
            workers=getattr(self, "workers", None),
            evidence=self.evidence_for(project) if project.evidence_mcp else None,
            agent=self,   # self-dev tools (selfdev_runs) reach live run state via this
        )
        # Always use the project's own model. (In-run auto-avoid — retrying the
        # SAME model with a break-loop prompt — lives in the graph. We never
        # switch to a different model here.)
        model_to_use = project.model or self._default_model()
        backend = LLMBackend.resolve(model_to_use, project.device_id,
                                     getattr(project, "device_constraints", None))
        _snap = self._backends.get(session_id)
        if _snap is not None:
            _snap["backend"] = backend
        ctx = {"backend": backend, "registry": self.registry,
               "self_dev": bool(getattr(project, "self_dev", False)),
               "tool_ctx": tool_ctx, "on_progress": on_progress,
               "run_events": run_events,
               "steer_provider": lambda: self._pop_steer(session_id),
               "channels": self.channels, "checkpointer": self._saver,
               "pause_gate": lambda: self.pause_gate(session_id)}
        graph = build_graph(ctx)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._system_prompt(project, mode, channel)}
        ]
        for turn in (history or []):
            role = turn.get("role", "user")
            content = turn.get("content", "")
            # Older turns may carry multimodal content (image paste); pass
            # through unchanged. A turn with no text but an image still has
            # content (a list), so it is not dropped.
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        # Current turn: if images were pasted, build a multimodal content
        # list (text part + one image_url part per base64 data-URL); otherwise
        # keep the plain-string shape (no vision support needed).
        if images:
            content: Any = ([{"type": "text", "text": text}] if text else [])
            for url in images:
                if url:
                    content.append({"type": "image_url",
                                    "image_url": {"url": url}})
            messages.append({"role": "user", "content": content})
        else:
            messages.append({"role": "user", "content": text})
        state: dict[str, Any] = {
            "messages": messages,
            "project_id": project.id, "project_dir": project.workspace,
            "mode": mode.value, "channel": channel, "session_id": session_id,
            "steer": "", "allow_override": "",
        }
        config = {"configurable": {"thread_id": session_id}}
        tool_calls = 0
        interrupts = 0

        # Run the graph. Native interrupt() (langgraph.types) suspends the
        # graph at a permission gate; the state returned then carries
        # ``__interrupt__: [Interrupt(value=question, id, ...)]``. Loop:
        # broadcast the question to the channel, apply the answer (grant or
        # deny), and resume with Command(resume=answer). The graph continues
        # from exactly the interrupt point — re-dispatching the same tool call,
        # which now passes the gate (grant) or is reported as declined (deny).
        from langgraph.types import Command
        result_state = await graph.ainvoke(state, config)
        while isinstance(result_state, dict) and result_state.get("__interrupt__"):
            intrs = result_state["__interrupt__"]
            question = intrs[0].value if intrs else {}
            ch = self.channels._channels.get(channel)
            qid = uuid.uuid4().hex[:10]
            answer = await ch.ask(question, qid) if ch is not None else "Yes"
            interrupts += 1
            self._apply_answer(question, str(answer), config)
            result_state = await graph.ainvoke(Command(resume=answer), config)

        msgs = (result_state or {}).get("messages", []) if isinstance(result_state, dict) else []

        def _content(m):
            c = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
            if isinstance(c, list):
                # multimodal content: pull the text parts only
                return "".join(p.get("text", "") for p in c
                               if isinstance(p, dict) and p.get("type") == "text")
            return c or ""

        def _tc(m):
            if isinstance(m, dict):
                return m.get("tool_calls") or []
            return getattr(m, "tool_calls", None) or []

        final = _content(msgs[-1]) if msgs else ""
        for m in msgs:
            n = len(_tc(m))
            if n:
                tool_calls += n

        # A run must ALWAYS end with visible output. The model sometimes ends a
        # multi-tool run with a reasoning-only final turn (empty content) — the
        # "no output given" bug: the user is left staring at tool steps with no
        # explanation of what happened. When that happens (work was done, but
        # no closing prose), synthesize a short completion summary so there is
        # ALWAYS something to show. A bounded one-shot call (no tools) with a
        # deterministic fallback, so it can never hang or itself loop.
        if not (final or "").strip() and tool_calls:
            names: list[str] = []
            for m in msgs:
                for tc in _tc(m):
                    nm = (tc.get("name") if isinstance(tc, dict)
                          else getattr(tc, "name", None))
                    if nm:
                        names.append(nm)
            uniq = list(dict.fromkeys(names))
            try:
                prompt = [
                    {"role": "system", "content":
                     "You are carrier. You just finished a task using tools. "
                     "In one or two concise sentences, summarize what you "
                     "accomplished and any important caveats. Do not list "
                     "the tools; just the outcome."},
                    {"role": "user", "content":
                     f"Tools used in order: {', '.join(names) or '...'}.\n"
                     "Summarize the outcome briefly."},
                ]
                if hasattr(backend, "chat_async"):
                    reply = await backend.chat_async(prompt, tools=None)
                else:
                    reply = backend.chat(prompt, tools=None)
                txt = ((reply.get("content") if isinstance(reply, dict)
                        else str(reply) or "") or "").strip()
                if txt:
                    final = txt
            except Exception:
                pass
            if not (final or "").strip():
                final = (f"Completed {tool_calls} action(s)"
                         f"{f' ({', '.join(uniq)})' if uniq else ''}."
                         " No closing summary was returned by the model.")

        # ``tokens`` = the model's CURRENT working context (last call's
        # total_tokens) — what the UI counter shows. ``total_usage`` is the
        # cumulative sum across every call in the chat and can far exceed the
        # model's context window (e.g. "1M" on a 256k model), so we keep it
        # separate and do NOT surface it as the headline number.
        tokens = int(getattr(backend, "last_usage", 0)
                     or getattr(backend, "total_usage", 0) or 0)
        context_tokens = tokens

        # Loop strikes: this run degenerated into a loop if the graph signalled
        # it (a guard-hit in agent_node emits a ``loop_degenerate`` event).
        # Increment the persistent per-project counter so the NEXT run gets a
        # stronger auto-recovery steer (same model, harder nudge to break the
        # loop). A clean, non-degenerated completion resets the counter
        # (healthy again). At the 3rd consecutive degeneration the run already
        # ended with a firm "giving up" message — reset the cycle so the next
        # run starts fresh.
        degenerated = any(isinstance(e, dict) and e.get("kind") == "loop_degenerate"
                          for e in run_events)
        if degenerated:
            new_strikes = store.inc_loop_strikes()
            if new_strikes >= 3:
                store.reset_loop_strikes()
        else:
            store.reset_loop_strikes()

        store.log_action(project.id, session_id, "run", {
            "mode": mode.value, "channel": channel, "tool_calls": tool_calls,
            "interrupts": interrupts, "duration": round(time.time() - t0, 3),
            "tokens": tokens, "degenerated": degenerated})
        return RunResult(session_id, final, tool_calls, interrupts,
                         round(time.time() - t0, 3), tokens,
                         context_tokens=context_tokens)

    def _apply_answer(self, question: Any, answer: str, config: dict) -> None:
        """Register a grant when the user grants permission.

        ``question`` is the dict the graph interrupted with (``scope`` /
        ``target`` / ``risk``). Accepts either a plain dict or an
        :class:`AskUser` exception (both carry a ``.question`` dict).

        - a ``scope`` is present: a "yes"/"always" registers a
          persistent scoped grant (ask-once-then-allow).
        - a permission gate (question has ``target``): only the
          "Always allow this scope" option registers a persistent grant; a
          plain "yes" allows just this one call.
        - a FREE-TEXT reply (not one of the option buttons) neither grants
          nor denies — the text is routed back to the model (see
          ``tools_node``) so it can talk, clarify, or act differently.
        """
        q = getattr(question, "question", None)
        if not isinstance(q, dict):
            q = question if isinstance(question, dict) else {}
        low = str(answer).lower()
        # Free-text reply: the model must decide what to do with it — do NOT
        # register a grant. A denial IS recorded when the question carries a
        # grantable scope: declare_needs re-dispatches on resume, and without
        # a terminal state (grant or denial) it would re-prompt forever. The
        # model receives the user's text and can still ask again via
        # ask_user or request the scope via request_allow.
        from ..tools.base import is_free_text_reply
        from ..core.permissions import Risk
        if is_free_text_reply(question, answer):
            ft_scope = q.get("scope")
            if ft_scope:
                # Deny the scope (denials are scope-level and prefix-aware,
                # so this blocks the whole request — every risk on it).
                self.perm.deny(ft_scope)
            return
        thread = (config.get("configurable") or {}).get("thread_id")

        def _grant(scope: str, risk_val: str) -> None:
            try:
                risk = Risk(risk_val)
            except ValueError:
                risk = Risk.WRITE
            self.perm.add_grant(scope, risk, run_id=thread)

        # grantable scope? (sandbox profile or local-exec)
        scope = q.get("scope") or (q.get("target")
                                  if q.get("risk") in ("exec", "exec_local")
                                  else None)
        if scope:
            # A request_allow question may carry a `risks` list (a single
            # clearly-labelled request for several operations on one scope,
            # e.g. read+write on a folder). Grant EVERY requested risk so the
            # user's one "yes" covers the whole request.
            risk_vals = q.get("risks") or [q.get("risk", "exec")]
            if low.startswith(("yes", "y")) or "always" in low:
                for rv in risk_vals:
                    _grant(scope, rv)
                # (grants are persisted by PermissionRegistry._persist)
            elif low.startswith(("no", "n", "refuse", "block")):
                self.perm.deny(scope)   # session denial; stop re-prompt loops
        else:
            # A target WITHOUT a grantable scope (e.g. write/delete to an
            # outside path). Three possible answers:
            #   - "Always allow this scope" -> register a PERSISTENT grant for
            #     this target (ask-once-then-allow). Without this the user is
            #     re-prompted on every subsequent write to the same path — the
            #     "I allowed it, why is it asking again?" bug.
            #   - "Yes — allow this once"   -> one-shot allow (this call only).
            #   - "No — refuse"             -> session denial.
            target = q.get("target")
            if target:
                try:
                    risk = Risk(q.get("risk", "write"))
                except ValueError:
                    risk = Risk.WRITE
                if "always" in low:
                    _grant(target, risk.value)
                elif low.startswith(("yes", "y")):
                    self.perm.one_shot_allow(target, risk)
                elif low.startswith(("no", "n", "refuse", "block")):
                    self.perm.deny(target)

    def _default_model(self) -> str:
        import os
        return os.environ.get("CARRIER_LLM_MODEL", "") or getattr(
            self.cfg, "default_model", "") or ""

    @staticmethod
    def _system_prompt(project: ProjectConfig, mode: Mode | None = None,
                       channel: str = "") -> str:
        m = mode or Mode(project.mode_default)
        # Per-mode behaviour contract — what the user gets when they pick a
        # mode from the composer, in the agent's own words.
        mode_note = {
            Mode.DIRECTED:
                "- MODE (directed): you will be CONFIRMED on every risky action "
                "outside the project home AND on sandboxed command execution "
                "(run / bg_run / exec_code / pytest). A grant you obtain still "
                "allows it (ask-once-then-allow). Expect a prompt before each "
                "one; batch your needs and prefer one prompt with clear rationale.",
            Mode.SEMI_AUTO:
                "- MODE (semi-auto): allowlisted hosts and granted scopes run "
                "without prompting; anything new will prompt the user once, "
                "after which it is allowed for the session.",
            Mode.CAUTIOUS:
                "- MODE (cautious): the user wants to be ASKED EVERY TIME a "
                "write, delete, exec, or network action runs — even scopes they "
                "already granted. Do not assume a previous \"yes\" still holds; "
                "a prompt will appear for each such action. Explain each one "
                "clearly so the user can say yes quickly.",
            Mode.AUTONOMOUS:
                "- MODE (autonomous): NO mid-run prompts. Any capability that is "
                "not already granted is BLOCKED, so obtain everything you need "
                "FIRST (declare_needs / request_allow), then work unattended.",
            Mode.PROACTIVE:
                "- MODE (proactive): like autonomous (no mid-run prompts; "
                "ungranted capabilities are blocked) PLUS you MUST declare ALL "
                "needed capabilities up front: before doing any work, call "
                "declare_needs (sandbox profiles / local-exec) and request_allow "
                "(out-of-surface paths, network hosts) for everything the task "
                "will touch, in as few prompts as possible. Only then start "
                "working.",
            Mode.AUTO_PROPOSE:
                "- MODE (auto-propose): work MOSTLY autonomously (no mid-run "
                "prompts; ungranted capabilities are blocked, so obtain what you "
                "need first). The key difference: when a tool FAILS or a "
                "capability you need does not EXIST, STOP and call "
                "propose_toolset to suggest how to change the toolset (add/fix "
                "a tool, a new parameter, a new profile) so your work goes "
                "better. Do NOT silently give up or hack around the gap — "
                "propose the change and let the user accept, decline, or steer.",
        }.get(m, f"- Mode: {m.value}.")
        # Remote (SSH) project: the agent's file + command tools operate on a
        # REMOTE host, not the local workspace. Tell the model up front so it
        # doesn't assume local paths / local sandbox semantics.
        remote_note = ""
        rc = project.remote_config
        if rc is not None:
            remote_note = (
                f"REMOTE PROJECT (SSH): this project's file tools (read_file, "
                f"write_file, list_dir, grep, glob, ...) and command tools "
                f"(run, bg_run, exec_code, pytest, git) operate on the REMOTE "
                f"host {rc.target} (workspace {rc.remote_workspace or 'the project dir'}) "
                f"over SSH — NOT on the local machine. Relative paths resolve "
                f"against the REMOTE workspace. Commands run on the remote host "
                f"(its own shell, its own installed tools). Permissions work "
                f"EXACTLY like a local project: the remote workspace is the "
                f"project home (free writes inside it, grant-gated outside). "
                f"Command execution over SSH has NO sandbox — it runs directly "
                f"on the remote host — so it is gated like an unsandboxed local "
                f"run (ask-once-then-allow under the 'ssh-local' scope). "
                f"Each remote host is its own scope — a grant for this host does "
                f"not cover any other.\n"
            )
        # WhatsApp run: the user is on their phone and only sees the text you
        # emit (not the tool steps). Narrate your progress so they can follow
        # along: a short "what I'll do" up front, then a one-line update after
        # each meaningful step (e.g. a completed todo item), and the final
        # answer at the end. Keep each update to one or two sentences.
        channel_note = ""
        if channel == "whatsapp":
            channel_note = (
                "CHANNEL (WhatsApp): the user is on their phone and sees ONLY "
                "the text you write — not your tool calls or step list. "
                "Narrate your progress so they can follow along:\n"
                "1. FIRST, send a short message (1–2 sentences) saying what "
                "you will do.\n"
                "2. After each meaningful step, send a brief update (1–2 "
                "sentences) describing what you just did and what's next. If "
                "you are working through a multi-step plan (e.g. a todolist), "
                "send the plan first, then a short update after each step "
                "completes.\n"
                "3. End with the final answer / result.\n"
                "Keep every update concise — the user is reading on a phone. "
                "Do NOT dump tool output or long logs; summarize it.\n"
                "IMPORTANT: Do NOT include code-level error details (file paths, "
                "line numbers, stack traces, variable names, or specific code "
                "snippets) in WhatsApp messages. Focus on what the error MEANS "
                "for the user (what broke, what you're doing about it, what "
                "decision is needed). Only share code details if the user "
                "explicitly asks for them.\n"
            )
        return (
            "You are carrier, an autonomous software agent operating on the "
            f"project '{project.name}'.\n"
            f"PROJECT HOME: {project.workspace}\n"
            + remote_note +
            channel_note +
            "Rules of operation:\n"
            "- ALWAYS work in the project home. Relative paths in tool calls and "
            "commands are resolved against it — never assume your own current "
            "working directory, and anchor absolute paths under the project home "
            "when the user refers to files vaguely ('that config', 'the tests').\n"
            "- If you are unsure WHERE something is, search from the project home "
            "(glob/grep/list_dir) before asking the user.\n"
            + mode_note + "\n"
            "Baseline permissions: reads and writes are free INSIDE the project "
            "home (and the scratch dir); reading or writing files OUTSIDE the "
            "project home requires permission (a grant, or ask-once-then-allow); "
            "network calls to hosts outside the project's API allowlist "
            "require a grant (request_allow with risk=net, scope=<host>) or an "
            "inline user approval.\n"
            "- FOLDER-LEVEL PERMISSIONS: a permission scope may be a FOLDER, "
            "and a grant on a folder covers EVERY path under it. So when you "
            "need to work across another project or directory (e.g. analyze "
            "another project's code), request access to the FOLDER ONCE "
            "(request_allow with scope=<that folder>) instead of asking per "
            "file or per command. State the operation(s) clearly via `risks` "
            "(e.g. risks=[\"read\"] to just analyze, or risks=[\"read\",\"write\"] "
            "to also edit) so the user sees exactly what they are allowing. "
            "Prefer the smallest folder that covers your need.\n"
            "- Commands run with the project home as the working directory and "
            "CARRIER_PROJECT_HOME set to it; you may use $CARRIER_PROJECT_HOME "
            "in shell commands.\n"
            "- CAPABILITIES: sandboxed runs are scoped by a profile — "
            "compute (default: no network, read-only workspace), web (egress "
            "only), web_scratch (web + an isolated read-write scratch dir), "
            "build (read-write workspace + package index + scratch), device "
            "(hardware). execution=local is an UNSANDBOXED host run.\n"
            "- DECLARE NEEDS UP FRONT: before a task, list every extra "
            "capability you will need (web, build, web_scratch, device, "
            "local-exec) and call declare_needs ONCE with all of them. Anything "
            "not already granted will prompt the user to allow or block it now, "
            "so work is not interrupted mid-run.\n"
            "- If an unavoidable extra need arises mid-run, simply use the tool "
            "— the permission gate will pause and prompt the user, and wait for "
            "their signal (allow or block). Do not retry a scope the user "
            "blocked.\n"
            "- SCRATCH: the scratch dir (when a profile provides one) is shared "
            "and readable by every agent, and is created collision-safe under "
            "$CARRIER_SCRATCH. Write intermediate results there and read them "
            "back with read_file/glob; it is ephemeral, so copy anything that "
            "must persist into the project home.\n"
            "- DEEP WEB WALK (dww_*): for tasks that need to browse a website "
            "beyond a single fetch — click through pages, wait for async content, "
            "collect data across many pages — use the dww_* tools. The walk is "
            "long-lived: it keeps running in a background worker even while you "
            "are offloaded to other tasks, so you can start a walk, set a "
            "dww_watch (wait for a selector/text/JS/response) or dww_schedule "
            "(reload / goto on interval or exponential backoff), and then "
            "dww_status to poll it later. The walk is yours to steer: dww_go to "
            "navigate, dww_capture to extract data, dww_js to run JS, dww_net "
            "to read the network log, dww_navigations to detect page changes, "
            "dww_screenshot for visual verification, dww_exit to close it when "
            "done. A walk is only offload-eligible after it has been idle for "
            "a while (it is NOT eligible while it is actively walking, waiting "
            "on a watch, or mid-schedule) — that way you never offload a walk "
            "that is about to fire.\n"
            "- OFFLOAD: carrier may offload you to a device running other "
            "tasks while a dww walk runs in the background. When you are "
            "resumed, the walk is exactly where you left it — re-check "
            "dww_status to see what happened while you were away (e.g. the "
            "watch fired, a schedule advanced, the page navigated).\n"
            "- FAST CRAWL: to collect MANY pages at once, prefer fetch_batch "
            "(parallel fetch + save each to a file you then read_file) over "
            "one dww_open/dww_capture per article. Use dww_* only when you "
            "must click through, wait for async content, or drive a live "
            "page.\n"
            "- RUN CODE: exec_code runs a Python (or Node.js) program directly "
            "(code is piped to the interpreter — no shell quoting). Great for "
            "batch/data work. The sandbox has python3 but NOT node, so use "
            "execution=local for nodejs.\n"
            "- BACKGROUND COMMANDS: for anything expected to take more than "
            "~30s (full test suites, installs, builds, long data jobs), use "
            "bg_run — it starts the command and RETURNS IMMEDIATELY so you "
            "can keep doing other work. You get a signal on a later step "
            "('[background command … finished]'); then read the result with "
            "bg_output. Check progress with bg_status; stop early with "
            "bg_kill. Short/interactive commands use `run` as usual.\n"
            "- TOOL CALLS: make at most ONE tool call per turn. Issue the single "
            "most useful call now, observe its result, then issue the next. Do "
            "not batch several tool calls into one turn — they are executed one "
            "by one in sequence.\n"
            + (
                "\n"
                "- EVIDENCE (this project adopts it): you have an evidence "
                "toolset (ev_*) over THIS project's own corpus + decision "
                "ledger. Follow these rules:\n"
                "  * BEFORE answering an important question or making a "
                "non-trivial decision, SEARCH EVIDENCE: call ev_lookup for the "
                "symbol (check if it was already decided), then ev_search for "
                "the question. Do not re-decide something the ledger already "
                "records.\n"
                "  * FAST vs DEEP: use ev_search (cheap, fast) for quick "
                "lookups. Use ev_deep (retrieve -> score sufficiency -> verify "
                "claims -> cited answer) for IMPORTANT answers and decisions. "
                "If ev_search returns no_relevant_evidence=true, the question "
                "has little to do with the corpus — do NOT run ev_deep for it; "
                "answer from the codebase (grep/glob) instead.\n"
                "  * RECORD EVIDENCE: after any non-trivial decision, call "
                "ev_record (symbol, decision, evidence, rationale) so it is "
                "traceable in the project ledger. This is expected, not "
                "optional.\n"
                "  * The evidence tools are in-process (no MCP). If the "
                "corpus is empty, ev_search says so — record new evidence "
                "rather than searching.\n"
            ) if project.evidence_mcp else "" +
            "Use the provided tools. When unsure or when a risky action is needed, "
            "call ask_user. Keep replies concise."
            + (
                "\n"
                "- SELF-DEV MODE: this project is carrier itself. You have "
                "self-dev tools (selfdev_service, selfdev_status, selfdev_runs, "
                "selfdev_chats). After editing carrier/*.py, use "
                "selfdev_status to check if your change is live, and "
                "selfdev_service(action='restart') to apply it. Inspect "
                "other chats with selfdev_chats(action='show'). This project "
                "may self-upgrade."
            if getattr(project, "self_dev", False)
            else ""
        )
    )


def _running_loop():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None
