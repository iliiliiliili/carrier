"""Web channel + SSE event hub (ledger: ``carrier_web``).

The :class:`WebHub` is a broadcast fan-out for live events (progress,
questions, results, notifications). It maintains one :class:`asyncio.Queue`
per subscriber (a connected browser). :class:`WebChannel` extends the base
:class:`~carrier.channels.base.Channel` so it plugs into the existing
interrupt / ask / steer machinery unchanged:

- :meth:`WebChannel.send`    → broadcast to all subscribers (notifications
  like ``exec_local`` still arrive; final answers are *not* double-sent, the
  SSE progress hook carries them — see :meth:`WebHub.attach_run`).
- :meth:`WebChannel.ask`     → broadcast a ``question`` event and block on
  the future (resolved by :meth:`WebChannel.answer`).

The :class:`WebHub.attach_run` hook wraps the runner's ``on_progress``
callback so every super-step event (thinking, tool_start, tool_done,
interrupt) lands in the broadcast stream. The run's final assistant message
is broadcast once via a ``result`` event.

Design notes:
- queues are unbounded (events are small; a stuck browser just accumulates
  until it disconnects — at which point the queue is dropped)
- heartbeats every 15s keep reverse-proxy idle timeouts from firing
- no backpressure in v1 (a 100KB event to a slow browser just slows it down)
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, AsyncIterator

from .base import Channel


class WebHub:
    """Per-subscriber fan-out of live carrier events."""

    def __init__(self) -> None:
        self._subs: dict[str, asyncio.Queue] = {}

    # -- subscription ---------------------------------------------------------
    def subscribe(self) -> str:
        sid = uuid.uuid4().hex[:12]
        self._subs[sid] = asyncio.Queue()
        return sid

    def unsubscribe(self, sid: str) -> None:
        self._subs.pop(sid, None)

    def count(self) -> int:
        return len(self._subs)

    # -- broadcast ------------------------------------------------------------
    def _put(self, event: str, data: dict) -> None:
        for q in list(self._subs.values()):
            q.put_nowait((event, data))

    def broadcast(self, event: str, data: dict) -> None:
        """Emit an event to every connected browser (fire-and-forget)."""
        self._put(event, data)

    # -- run attachment -------------------------------------------------------
    def attach_run(self, on_progress: Any | None, session_id: str,
                   project_id: str) -> Any:
        """Wrap the runner's ``on_progress`` so its events reach the SSE stream.

        The runner calls ``on_progress(kind, **kw)`` at each super-step
        boundary; we forward each event to subscribers, then still call the
        original callback (if any) so the CLI/REPL path keeps working.
        """
        def _hook(kind: str, **kw: Any) -> None:
            try:
                self._put("progress", {
                    "kind": kind,
                    "session_id": session_id,
                    "project_id": project_id,
                    **kw,
                })
            except Exception:
                pass
            if on_progress is not None:
                try:
                    on_progress(kind, **kw)
                except Exception:
                    pass
        return _hook

    def run_finished(self, session_id: str, project_id: str,
                     final: str, tool_calls: int, interrupts: int,
                     duration: float, tokens: int = 0,
                     chat_id: str | None = None) -> None:
        self._put("result", {
            "session_id": session_id,
            "project_id": project_id,
            "chat_id": chat_id,
            "final": final,
            "tool_calls": tool_calls,
            "interrupts": interrupts,
            "duration": duration,
            "tokens": tokens,
        })

    # -- SSE stream -----------------------------------------------------------
    async def stream(self, sid: str) -> AsyncIterator[str]:
        """Yield server-sent-event strings until the subscriber disconnects."""
        q = self._subs.get(sid)
        if q is None:
            return
        try:
            # initial ready-frame
            yield _sse("ready", {"sid": sid, "t": time.time()})
            while True:
                try:
                    event, data = await asyncio.wait_for(q.get(), timeout=15)
                    yield _sse(event, data)
                except asyncio.TimeoutError:
                    yield _sse("ping", {"t": time.time()})
        except asyncio.CancelledError:
            raise
        finally:
            self._subs.pop(sid, None)


def _sse(event: str, data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n"


class WebChannel(Channel):
    """Channel implementation that broadcasts to connected browsers.

    Subclasses :class:`~carrier.channels.base.Channel` so it plugs into the
    runner's interrupt / ask / steer machinery unchanged (``ask``, ``answer``,
    ``send``, ``on_message`` all work). The only "transport" difference is that
    outbound events go to the :class:`WebHub` SSE fan-out instead of a TTY, and
    questions are answered via the REST ``/api/questions/{qid}/answer`` endpoint
    (which calls :meth:`answer` to resolve the pending future).

    - :meth:`send`    → broadcast a ``message`` event (notifications, etc.)
    - :meth:`ask`     → broadcast a ``question`` event, await the future
    - final answers   → arrive as a ``result`` event (see :meth:`WebHub.run_finished`)
    """

    name = "web"

    def __init__(self, hub: WebHub) -> None:
        super().__init__()
        self._hub = hub
        # qid -> question dict, so a pending prompt can be re-served after a
        # page reload (the runner is still blocked on ch.ask for it).
        self._questions: dict[str, dict] = {}

    # -- outbound (called by the runner / notify fan-out) --------------------
    async def send(self, text: str, meta: dict | None = None) -> None:
        """Broadcast a plain message to connected browsers.

        Note: final assistant answers are *not* routed through ``send`` —
        they arrive as a ``result`` SSE event (see :meth:`WebHub.run_finished`).
        ``send`` is used for notifications (exec_local, etc.).
        """
        self._hub.broadcast("message", {"text": text, **(meta or {})})

    # -- questions ------------------------------------------------------------
    async def ask(self, question: dict, qid: str) -> Any:
        """Render a question, broadcast it, and block until the answer arrives."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._answer_waiters[qid] = fut
        self._questions[qid] = question
        self._pending_questions[qid] = question
        self.pending_question_id = qid
        self._hub.broadcast("question", {"qid": qid, "question": question})
        try:
            return await fut
        finally:
            self._answer_waiters.pop(qid, None)
            self._questions.pop(qid, None)
            self._pending_questions.pop(qid, None)
            if self.pending_question_id == qid:
                self.pending_question_id = None

    def active_question(self) -> dict | None:
        """The single pending question (qid + payload), or None.

        Used by a reloaded page to re-render a prompt it missed over SSE —
        the runner is still blocked on ``ask`` for it.
        """
        for qid, q in self._questions.items():
            return {"qid": qid, "question": q}
        return None

    def answer(self, qid: str, value: Any) -> bool:
        """Resolve a pending question (called by the REST /questions endpoint).

        The value is mapped to the option it refers to (a button click already
        sends the canonical option string, so this is a no-op there; a typed
        "1"/"yes"/"no" is normalized the same way as the other channels).
        """
        fut = self._answer_waiters.get(qid)
        if fut is not None and not fut.done():
            from .base import parse_answer
            fut.set_result(parse_answer(str(value), self._questions.get(qid)))
            return True
        return False

    # -- introspection --------------------------------------------------------
    def pending(self) -> dict[str, dict]:
        """Return active questions with their payload (for the /questions
        endpoint and for re-serving a prompt after a page reload)."""
        return {qid: {"pending": True, "question": self._questions.get(qid, {})}
                for qid in self._answer_waiters}

    async def start(self) -> None:
        """No-op — the hub is already alive."""
        return None

    async def stop(self) -> None:
        for fut in self._answer_waiters.values():
            if not fut.done():
                fut.cancel()
        self._answer_waiters.clear()
