"""Channel base + the in-process channel registry (ledger: ``carrier.channels``)."""

from __future__ import annotations

import abc
import asyncio
from typing import Any

from ..core.signals import Signal


class Channel(abc.ABC):
    """Bidirectional adapter between an input surface and the signal bus."""

    name: str = "base"

    def __init__(self) -> None:
        self._answer_waiters: dict[str, asyncio.Future] = {}
        self.pending_question_id: str | None = None

    # -- inbound ---------------------------------------------------------------
    @abc.abstractmethod
    async def start(self) -> None:
        """Begin receiving from this surface (no-op for push-in channels)."""

    async def on_message(self, text: str, meta: dict | None = None) -> None:
        """Called by a transport when the user sends us something.

        If a question is pending on this channel, the reply is treated as the
        answer; otherwise it is a new task Signal.
        """
        if self._answer_waiters:
            self._resolve_pending(text)
            return
        from ..core import busmod
        signal = Signal(kind="task", source=self.name,
                        payload={"text": text, **(meta or {})})
        await busmod.get_bus().post(signal)

    # -- outbound ----------------------------------------------------------------
    @abc.abstractmethod
    async def send(self, text: str, meta: dict | None = None) -> None:
        """Render a plain message to the user."""

    async def ask(self, question: dict, qid: str) -> Any:
        """Render a question and block until the user answers (or timeout)."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._answer_waiters[qid] = fut
        self.pending_question_id = qid
        body = self._render_question(question)
        await self.send(body)
        try:
            return await fut
        finally:
            self._answer_waiters.pop(qid, None)
            if self.pending_question_id == qid:
                self.pending_question_id = None

    def _resolve_pending(self, text: str) -> None:
        """Resolve the currently pending question on this channel from a reply."""
        qid = self.pending_question_id or next(iter(self._answer_waiters), None)
        fut = self._answer_waiters.get(qid) if qid else None
        if fut is not None and not fut.done():
            fut.set_result(text.strip())

    def answer(self, qid: str, value: Any) -> bool:
        """Programmatically answer a pending question (REST /questions endpoint)."""
        fut = self._answer_waiters.get(qid)
        if fut is not None and not fut.done():
            fut.set_result(value)
            return True
        return False

    def _render_question(self, question: dict) -> str:
        """Render a question dict as plain text (override for styled output)."""
        lines: list[str] = []
        if question.get("header"):
            lines.append(question["header"].upper())
        if question.get("action"):
            lines.append(question["action"])
        if question.get("description"):
            lines.append(f"  {question['description']}")
        if question.get("detail"):
            lines.append(f"  -> {question['detail']}")
        # risk context
        if question.get("risk"):
            lines.append(f"  (risk: {question['risk']})")
        opts = question.get("options") or []
        if opts:
            lines.append("")
            for i, o in enumerate(opts, 1):
                lines.append(f"  [{i}] {o}")
            lines.append("")
            lines.append("Type a number (or yes/no) and press Enter.")
        else:
            lines.append("")
            lines.append("(type your answer)")
        return "\n".join(lines)

    async def stop(self) -> None:
        for fut in self._answer_waiters.values():
            if not fut.done():
                fut.cancel()
        self._answer_waiters.clear()


class ChannelRegistry:
    def __init__(self) -> None:
        self._channels: dict[str, Channel] = {}

    def add(self, ch: Channel) -> None:
        self._channels[ch.name] = ch

    def get(self, name: str) -> Channel:
        return self._channels[name]

    def names(self) -> list[str]:
        return list(self._channels)

    async def broadcast(self, text: str, channels: list[str] | None = None) -> None:
        targets = [self._channels[c] for c in (channels or self._channels) if c in self._channels]
        for ch in targets:
            try:
                await ch.send(text)
            except Exception:
                pass


_bus_registry = ChannelRegistry()


def channel_registry() -> ChannelRegistry:
    return _bus_registry
