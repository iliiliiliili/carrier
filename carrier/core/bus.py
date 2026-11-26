"""In-process signal bus.

A single carrier server owns all sessions (ledger: ``carrier.core``), so the
bus is an in-process asyncio queue with per-project routing. External parties
enter signals through the REST API (``carrier.api``), which constructs
:class:`~carrier.core.signals.Signal` objects and posts them here.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Awaitable, Callable

from .signals import Signal, SignalStatus


class SignalBus:
    """Routes signals to run handlers and keeps an auditable log."""

    def __init__(self, log_size: int = 2000) -> None:
        self._queues: dict[str, asyncio.Queue[Signal]] = {}
        self._broadcast: list[asyncio.Queue[Signal]] = []
        self._log: deque[Signal] = deque(maxlen=log_size)
        self._handlers: dict[str, Callable[[Signal], Awaitable[None]]] = {}

    # -- posting ------------------------------------------------------------
    async def post(self, signal: Signal) -> None:
        self._log.append(signal)
        targets = [q for name, q in self._queues.items() if self._matches(name, signal)]
        targets += list(self._broadcast)
        for q in targets:
            await q.put(signal)
        handler = self._handlers.get(signal.source)
        if handler is not None:
            await handler(signal)

    @staticmethod
    def _matches(queue_name: str, signal: Signal) -> bool:
        if queue_name == "*":
            return True
        if queue_name.startswith("project:"):
            return signal.project_id == queue_name[len("project:"):]
        return False

    # -- consumption ----------------------------------------------------------
    def project_queue(self, project_id: str) -> asyncio.Queue[Signal]:
        name = f"project:{project_id}"
        if name not in self._queues:
            self._queues[name] = asyncio.Queue()
        return self._queues[name]

    def broadcast_queue(self) -> asyncio.Queue[Signal]:
        q: asyncio.Queue[Signal] = asyncio.Queue()
        self._broadcast.append(q)
        return q

    def register_source(self, source: str, handler: Callable[[Signal], Awaitable[None]]) -> None:
        self._handlers[source] = handler

    # -- audit ----------------------------------------------------------------
    def history(self, project_id: str | None = None, limit: int = 100) -> list[Signal]:
        items = [s for s in self._log if project_id is None or s.project_id == project_id]
        return list(reversed(items))[-limit:]

    def pending_steers(self, session_id: str) -> list[Signal]:
        return [
            s
            for s in self._log
            if s.session_id == session_id and s.status == SignalStatus.PENDING
        ]
