"""Tests for the durable per-run step log (carrier/core/runlog.py) and the
runner's disk fallback for a finished run's snapshot."""
from __future__ import annotations

import pytest

from carrier.core import runlog


@pytest.fixture(autouse=True)
def isolated_runs(tmp_path, monkeypatch):
    """Point the run log at a temp dir so tests never touch real state."""
    d = tmp_path / "runs"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runlog, "_runs_dir", lambda: d)


def test_append_read_roundtrip():
    runlog.append("s1", {"type": "tool_call", "tool": "read", "args": {}})
    runlog.append("s1", {"type": "assistant_text", "content": "hi"})
    evs = runlog.read("s1")
    assert [e["type"] for e in evs] == ["tool_call", "assistant_text"]
    assert evs[0]["args"] == {}


def test_read_missing_is_empty():
    assert runlog.read("nope") == []


def test_read_skips_malformed_lines():
    p = runlog.path_for("s1")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"type": "ok"}\nnot-json\n{"type": "ok2"}\n')
    assert [e["type"] for e in runlog.read("s1")] == ["ok", "ok2"]


def test_finalize_removes_log_and_meta():
    runlog.append("s1", {"type": "assistant_text", "content": "x"})
    runlog.write_meta("s1", "p1", "c1")
    assert (runlog._runs_dir() / "s1.jsonl").exists()
    assert (runlog._runs_dir() / "s1.meta.json").exists()
    runlog.finalize("s1")
    assert runlog.read("s1") == []
    assert runlog.read_meta("s1") is None
    assert not list(runlog._runs_dir().glob("s1.*"))


def test_meta_roundtrip():
    runlog.write_meta("s9", "proj-x", "chat-y")
    assert runlog.read_meta("s9") == {"project_id": "proj-x", "chat_id": "chat-y"}


def test_list_pending_only_nonempty():
    runlog.append("a", {"type": "t"})
    runlog.write_meta("a", "p", "c")
    (runlog._runs_dir() / "b.jsonl").write_text("")          # empty -> not pending
    (runlog._runs_dir() / "c.jsonl").write_text('{"type":"t"}\n')
    pending = runlog.list_pending()
    assert "a" in pending and "c" in pending and "b" not in pending


def test_runner_snapshot_falls_back_to_disk(home):
    """A finished run whose in-memory snapshot was dropped still returns its
    steps from the durable log."""
    from carrier.agent.runner import AgentRunner

    runner = AgentRunner.__new__(AgentRunner)   # minimal instance (no __init__)
    runner._backends = {}
    sid = "sid-disk"
    runlog.append(sid, {"type": "tool_call", "tool": "read", "args": {}})
    runlog.append(sid, {"type": "assistant_text", "content": "done"})

    snap = runner.run_snapshot(sid)
    assert snap["session_id"] == sid
    assert any(e["type"] == "tool_call" for e in snap["events"])
    assert any(e.get("content") == "done" for e in snap["events"])
