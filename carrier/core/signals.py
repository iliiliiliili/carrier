"""Signal model — every input to carrier is a Signal (see ledger: ``carrier.signal``).

Kinds:
- ``task``    start (or queue) an agent run
- ``steer``   mid-run interruption, applied at the next super-step boundary
- ``query``   non-disruptive status read
- ``event``   a project/OS happened-something; triaged before interrupting
- ``cancel``  stop a run

Routing rule: a steer is never applied while a tool call is in flight; it is
injected into graph state at the next super-step boundary (LangGraph
streaming step), which keeps in-flight tool calls (half-written files,
mid-command state) intact.
"""

from __future__ import annotations

import enum
import itertools
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

_COUNTER = itertools.count(1)


class SignalKind(str, enum.Enum):
    TASK = "task"
    STEER = "steer"
    QUERY = "query"
    EVENT = "event"
    CANCEL = "cancel"


class SignalStatus(str, enum.Enum):
    PENDING = "pending"
    ROUTED = "routed"
    CONSUMED = "consumed"
    DROPPED = "dropped"


@dataclass
class Signal:
    kind: SignalKind
    project_id: str | None = None
    source: str = "console"          # channel name: console|webui|whatsapp|reporter|os|scheduler|chain
    payload: dict[str, Any] = field(default_factory=dict)
    blocking: bool = True
    id: str = field(default_factory=lambda: f"s-{uuid.uuid4().hex[:10]}")
    seq: int = field(default_factory=lambda: next(_COUNTER))
    created_at: float = field(default_factory=time.time)
    status: SignalStatus = SignalStatus.PENDING
    session_id: str | None = None    # bound when routed to a run

    def mark(self, status: SignalStatus, session_id: str | None = None) -> None:
        self.status = status
        if session_id is not None:
            self.session_id = session_id
