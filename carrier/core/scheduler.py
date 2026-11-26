"""Trigger scheduler — event, schedule, and chain triggers
(ledger: ``carrier.triggers``).

- ``event``:   a reporter/OS event passes triage -> task signal
- ``schedule``: cron-like definitions evaluated by the scheduler loop
- ``chain``:   a project run's completion emits a trigger for other projects

Triggers respect per-project mode defaults and the same permission gating as
human-initiated runs.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from ..core.signals import Signal, SignalKind
from ..core.state import StateStore

TaskFactory = Callable[[str, str, str], Awaitable[None]]  # (project_id, text, channel)


class Scheduler:
    def __init__(self, stores: dict[str, StateStore], task_factory: TaskFactory,
                 interval: float = 30.0) -> None:
        self.stores = stores
        self.task_factory = task_factory
        self.interval = interval
        self._task: asyncio.Task | None = None
        self._last_fired: dict[str, float] = {}

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="carrier-scheduler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        from croniter import croniter
        while True:
            now = time.time()
            for project_id, store in list(self.stores.items()):
                for trig in store.triggers(project_id):
                    if trig["type"] != "schedule":
                        continue
                    spec = trig["spec"]
                    cron = spec.get("cron")
                    text = spec.get("text", "")
                    if not cron or not text:
                        continue
                    try:
                        croniter(cron)
                    except Exception:
                        continue
                    last = self._last_fired.get(trig["id"], 0.0)
                    # fire if a cron slot has elapsed since the last fire
                    base = max(last, now - 3600)
                    next_t = croniter(cron, _ts(base)).get_next(float)
                    if next_t <= now and last < now - 60:
                        self._last_fired[trig["id"]] = now
                        await self.task_factory(project_id, text, "scheduler")
            await asyncio.sleep(self.interval)


def _ts(t: float):
    import datetime
    return datetime.datetime.fromtimestamp(t)


async def fire_chain(stores: dict[str, StateStore], task_factory: TaskFactory,
                     completed_project: str, summary: str) -> None:
    """Chain trigger: run completion of one project kicks off others."""
    for project_id, store in stores.items():
        for trig in store.triggers(project_id):
            if trig["type"] == "chain" and trig["spec"].get("on") == completed_project:
                text = trig["spec"].get("text", f"Upstream project {completed_project} finished: {summary}")
                await task_factory(project_id, text, "chain")


async def triage_event(store: StateStore, event: dict) -> bool:
    """Cheap triage: decide whether a project event should start a run.

    v1 heuristic: error-level events are actionable; info/warn are logged.
    (A learned triage model can replace this behind the same interface.)
    """
    return event.get("level") in ("error",)
