"""WhatsApp channel (ledger: ``carrier.channels``).

A :class:`~carrier.channels.base.Channel` backed by the Baileys worker
(``workers/whatsapp/worker.js``). It plugs into the same interrupt / ask /
steer machinery as the console and web channels:

- :meth:`send`    → worker ``send`` RPC to the configured target number
- :meth:`ask`     → render the question, send it, block until the user's
  reply arrives as an inbound message (resolved via :meth:`on_message`)
- inbound         → the worker POSTs a ``task`` signal (``source=whatsapp``);
  the app routes it to the configured project, and if a question is pending
  on this channel the reply is treated as the answer instead

Configuration (``~/.carrier/config.yaml`` → ``whatsapp:`` block):

    whatsapp:
      enabled: true
      target: "+15551234567"     # the user's (spare) number to send to
      project_id: "p-..."        # inbound messages become tasks for this project

The worker is registered by the app (``api`` / ``webapp``) and reached through
the :class:`~carrier.workers.supervisor.WorkerSupervisor`.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from .base import Channel
from .whatsapp_md import markdown_to_whatsapp


def _authorized_path() -> Path:
    """Where authorized WhatsApp senders are persisted (survives restarts)."""
    from ..core.config import carrier_home
    return carrier_home() / "whatsapp_authorized.yaml"


class WhatsAppChannel(Channel):
    name = "whatsapp"

    def __init__(self, workers: Any, target: str = "",
                 project_id: str | None = None, password: str = "") -> None:
        super().__init__()
        self._workers = workers
        self.target = target
        self.project_id = project_id
        # Access password: when set, an unknown sender must include it in their
        # first message to be authorized (the owner's own number is always in).
        self.password = password
        # Authorized senders are PERSISTED to disk so a phone that has been
        # authorized once stays authorized across service restarts (the user
        # should only ever have to present the password once per number).
        self.authorized_senders: set[str] = self._load_authorized()
        if target:
            self.authorized_senders.add(self._norm_sender(target))
        # The number currently driving a run (set by the webapp before a run
        # starts). Outbound sends (questions, notifications) route here first,
        # so an agent's ask_user / request_allow reaches the *sender* of the
        # inbound message rather than the owner's own number.
        self.current_sender: str = ""
        # The inbound message to mark as READ once the model starts producing
        # output for it (set by the webapp before a run starts, consumed by the
        # first on_progress event). (jid, msg_id) — both required.
        self.pending_read: tuple[str, str] | None = None

    # -- authorized-sender persistence ----------------------------------------
    @staticmethod
    def _load_authorized() -> set[str]:
        try:
            from ..core.config import load_yaml
            data = load_yaml(_authorized_path(), {"senders": []})
            return {str(s) for s in data.get("senders", []) if s}
        except Exception:
            return set()

    def _save_authorized(self) -> None:
        try:
            from ..core.config import save_yaml
            save_yaml(_authorized_path(),
                      {"senders": sorted(self.authorized_senders)})
        except Exception:
            pass

    @staticmethod
    def _norm_sender(s: str) -> str:
        """Normalize a JID / phone number to a comparable key (digits only)."""
        s = str(s or "").strip()
        if "@" in s:
            s = s.split("@")[0]
        return re.sub(r"\D", "", s)

    def check_auth(self, sender: str, text: str) -> tuple[bool, str]:
        """Gate an inbound message by sender identity + access password.

        Returns ``(authorized, cleaned_text)``. If the sender is not yet
        authorized and the message contains the password, they are authorized
        and the password token is stripped from the text. If no password is
        configured the channel is open (everyone authorized).
        """
        if not self.password:
            return True, text
        key = self._norm_sender(sender)
        if key in self.authorized_senders:
            return True, text
        if self.password in text:
            if key not in self.authorized_senders:
                self.authorized_senders.add(key)
                self._save_authorized()
            cleaned = text.replace(self.password, "", 1).strip()
            return True, cleaned
        return False, text

    # -- worker RPC (async, non-blocking) -------------------------------------
    async def _rpc(self, method: str, params: dict | None = None) -> Any:
        if self._workers is None:
            raise RuntimeError("no worker supervisor attached to the whatsapp channel")
        fn = getattr(self._workers, "call_async", None)
        if fn is not None:
            return await fn("whatsapp", method, params or {})
        # sync fallback (tests / fakes)
        return self._workers.call("whatsapp", method, params or {})

    # -- outbound -------------------------------------------------------------
    async def send(self, text: str, meta: dict | None = None) -> None:
        """Send a message. Routes to the active sender (if set) or the
        configured target (owner). This ensures questions/notifications
        reach the person who started the conversation."""
        to = self.current_sender or self.target
        if not to:
            raise RuntimeError("whatsapp channel has no target number configured")
        # The model emits markdown; WhatsApp renders its own markup subset.
        # Convert it here (single choke point for all outbound text) so the
        # user sees bold/italic/lists/links rendered, not raw ** / # / [x](y).
        await self._rpc("send", {"to": to, "text": markdown_to_whatsapp(text)})

    async def mark_read(self, jid: str, msg_id: str) -> None:
        """Mark an inbound message as read (double-check on the sender's phone).

        Best-effort: failures are swallowed (a read-receipt is cosmetic and
        must never break a run). Called the moment the model starts producing
        output for the message.
        """
        if not jid or not msg_id:
            return
        try:
            await self._rpc("read", {"jid": jid, "msg_id": msg_id})
        except Exception:
            pass

    async def ask(self, question: dict, qid: str) -> Any:
        """Render the question, send it, and block until the user replies.

        The reply arrives as an inbound message; :meth:`on_message` resolves
        the pending future. A timeout is NOT applied here (the base class
        blocks until answered) — the user simply replies when ready.
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._answer_waiters[qid] = fut
        self._pending_questions[qid] = question
        self.pending_question_id = qid
        body = self._render_question(question)
        await self.send(body)
        try:
            return await fut
        finally:
            self._answer_waiters.pop(qid, None)
            self._pending_questions.pop(qid, None)
            if self.pending_question_id == qid:
                self.pending_question_id = None

    # -- inbound --------------------------------------------------------------
    def route_inbound(self, text: str, meta: dict | None = None,
                      sender: str = "") -> tuple[bool, str, str]:
        """Route an inbound WhatsApp message.

        Returns ``(handled, reply, task_text)``. ``handled`` is ``True`` if the
        message answered a pending question or was rejected by the access gate
        (the caller should NOT start a new task); ``False`` if it is a fresh
        task (the caller should start a run on the configured project).
        ``reply`` is a short acknowledgement to send back to the sender (empty
        string = nothing to send). ``task_text`` is the message text with any
        access password stripped — use it for the task.
        """
        # Access gate: unknown senders must present the password first.
        if sender:
            ok, text = self.check_auth(sender, text)
            if not ok:
                return True, (
                    "This number is not authorized. Send the access password "
                    "to start a conversation."), text
        if self._answer_waiters:
            self._resolve_pending(text)
            return True, "", text
        return False, "", text

    async def on_message(self, text: str, meta: dict | None = None) -> None:
        """Called by a transport when the user sends us something.

        If a question is pending on this channel, the reply is the answer
        (resolved via the base-class helper). Otherwise it is a new task
        Signal routed to the configured project.
        """
        handled, _reply, task_text = self.route_inbound(text, meta, sender=meta.get("from", ""))
        if handled:
            return
        from ..core import busmod
        from ..core.signals import Signal
        signal = Signal(
            kind="task", source=self.name,
            project_id=self.project_id,
            payload={"text": task_text, **(meta or {})})
        await busmod.get_bus().post(signal)

    # -- introspection --------------------------------------------------------
    async def status(self) -> dict:
        """Worker status (logged_in, me, qr, last_error)."""
        try:
            return await self._rpc("status", {})
        except Exception as e:  # worker not up / not registered
            return {"logged_in": False, "error": str(e)}

    async def login(self) -> dict:
        """Trigger a QR login; returns the QR string (if any) for display."""
        return await self._rpc("login", {})

    async def logout(self) -> dict:
        return await self._rpc("logout", {})

    async def reconnect(self) -> dict:
        """Force a clean reconnect of the WhatsApp socket.

        The Baileys socket can become a "zombie": it reports connection
        ``open`` (so ``status`` shows ``logged_in: true``) while the underlying
        websocket is actually dead, so inbound messages are silently dropped.
        This tears the socket down and re-runs the handshake. The watchdog does
        this automatically when it detects the zombie state; this RPC is the
        manual escape hatch (and a way to recover immediately).
        """
        return await self._rpc("reconnect", {})

    async def start(self) -> None:
        """No-op — the worker is long-lived and auto-connects on boot."""
        return None
