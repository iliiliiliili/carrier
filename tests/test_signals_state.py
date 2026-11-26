"""Tests for signals, bus, and durable state (ledger: carrier.signal, carrier.state)."""

from __future__ import annotations

import asyncio

import pytest

from carrier.core import busmod
from carrier.core.signals import Signal, SignalKind
from carrier.core.state import StateStore


def test_signal_defaults():
    s = Signal(kind=SignalKind.TASK, project_id="p1")
    assert s.id.startswith("s-")
    assert s.status.value == "pending"


@pytest.mark.asyncio
async def test_bus_routes_to_project_queue():
    bus = busmod.get_bus()
    q = bus.project_queue("p1")
    await bus.post(Signal(kind=SignalKind.TASK, project_id="p1", payload={"text": "hi"}))
    got = q.get_nowait()
    assert got.project_id == "p1"


@pytest.mark.asyncio
async def test_bus_broadcast():
    bus = busmod.get_bus()
    bq = bus.broadcast_queue()
    await bus.post(Signal(kind=SignalKind.TASK, project_id="pX"))
    assert bq.get_nowait().project_id == "pX"


def test_state_log_and_actions(tmp_path):
    st = StateStore(tmp_path / "s.sqlite")
    st.log_signal({"id": "s1", "kind": "task", "source": "console",
                   "payload": {"text": "hi"}, "status": "pending", "seq": 1})
    assert len(st.signals()) == 1
    st.log_action("p1", "sess1", "exec_local", {"command": "ls"})
    actions = st.actions(category="exec_local")
    assert actions[0]["detail"]["command"] == "ls"


def test_state_questions_durable(tmp_path):
    st = StateStore(tmp_path / "s.sqlite")
    st.save_question("q1", "sess1", "console", {"question": "ok?"})
    assert len(st.pending_questions()) == 1
    st.resolve_question("q1", "yes")
    assert st.pending_questions() == []


def test_state_triggers(tmp_path):
    st = StateStore(tmp_path / "s.sqlite")
    st.upsert_trigger("t1", "p1", "schedule", {"cron": "0 9 * * *", "text": "morning"})
    trig = st.triggers("p1")
    assert trig[0]["spec"]["cron"] == "0 9 * * *"
    st.disable_trigger("t1")
    assert st.triggers("p1") == []
