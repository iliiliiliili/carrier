"""Background-command tests: launch, non-blocking, completion signal, output.

A background command is a long-running command the agent launches and keeps
working on OTHER things while it runs; on exit the agent receives a signal
(routed to the run's steer queue) and can read the output with bg_output.
"""

from __future__ import annotations

import asyncio
import time

from carrier.core.config import GlobalConfig
from carrier.core.permissions import Risk
from carrier.exec.runner import ExecutionRunner


import tempfile


def _project():
    from unittest.mock import MagicMock
    p = MagicMock()
    p.id = "p-bg"; p.name = "bg"
    p.workspace = tempfile.mkdtemp(prefix="carrier-bg-")
    p.declared_surface = {}
    p.sandbox_image = "python:3.12-slim"
    return p


def test_bg_run_nonblocking_and_signal():
    """start_bg returns immediately; the watcher fires on_bg_done on exit."""
    proj = _project()
    runner = ExecutionRunner(GlobalConfig())
    signaled = []
    runner.on_bg_done = lambda sid, bid, summary: signaled.append((sid, bid, summary))

    async def go():
        t0 = time.time()
        task = await runner.start_bg(
            project=proj, command="echo BG_WORKED && sleep 0.4",
            execution="local", session_id="sess-test")
        launch_ms = (time.time() - t0) * 1000
        # the command takes ~400ms; the LAUNCH must return in well under that
        assert task.state == "running", task.state
        # wait for the watcher to finalize
        for _ in range(100):
            if runner.bg_get(task.bid)["state"] != "running":
                break
            await asyncio.sleep(0.02)
        return task.bid, launch_ms

    bid, launch_ms = asyncio.run(go())
    assert launch_ms < 200, f"launch took {launch_ms}ms — must be non-blocking"
    d = runner.bg_get(bid, include_output=True)
    assert d["state"] == "done"
    assert d["exit_code"] == 0
    assert "BG_WORKED" in d["stdout"]
    # the completion signal fired exactly once, with the right summary
    assert len(signaled) == 1
    sid, bid2, summary = signaled[0]
    assert bid2 == bid and sid == "sess-test"
    assert summary["exit_code"] == 0 and "BG_WORKED" in summary["stdout_tail"]


def test_bg_output_partial_and_kill():
    """bg_output works while running (partial); bg_kill stops it."""
    proj = _project()
    runner = ExecutionRunner(GlobalConfig())

    async def go():
        task = await runner.start_bg(
            project=proj, command="sleep 30", execution="local",
            session_id="sess-test")
        bid = task.bid
        # while running: state=running, output empty so far
        d = runner.bg_get(bid, include_output=True)
        assert d["state"] == "running"
        assert runner.bg_kill(bid) is True
        # give the watcher a moment to observe the exit
        for _ in range(100):
            if runner.bg_get(bid)["state"] != "running":
                break
            await asyncio.sleep(0.02)
        assert runner.bg_get(bid)["state"] in ("done", "killed")
        return bid

    asyncio.run(go())


def test_bg_list_scoped_by_session():
    proj = _project()
    runner = ExecutionRunner(GlobalConfig())

    async def go():
        await runner.start_bg(project=proj, command="echo a",
                              execution="local", session_id="s1")
        await runner.start_bg(project=proj, command="echo b",
                              execution="local", session_id="s2")
        s1 = runner.bg_list("s1")
        s2 = runner.bg_list("s2")
        all_ = runner.bg_list(None)
        return len(s1), len(s2), len(all_)

    n1, n2, na = asyncio.run(go())
    assert n1 == 1 and n2 == 1 and na == 2


def test_bg_tools_registered():
    from carrier.tools.exec_tools import tools
    names = [t.name for t in tools()]
    for n in ("bg_run", "bg_status", "bg_output", "bg_kill"):
        assert n in names, f"missing {n}"
    # bg_run is gated like run (EXEC) so sandbox-profile grants apply
    br = next(t for t in tools() if t.name == "bg_run")
    assert br.risk == Risk.EXEC


def test_bg_infer_target_uses_profile_scope():
    from carrier.tools.base import _infer_target
    from unittest.mock import MagicMock
    ctx = MagicMock()
    ctx.project.workspace = "/tmp/bg-test"
    assert _infer_target("bg_run", {"command": "x", "profile": "web"}, ctx) == "sandbox:web"
    assert _infer_target("bg_run", {"command": "x", "execution": "local"}, ctx) == "local-exec"
    assert _infer_target("bg_run", {"command": "x", "execution": "local"}, ctx) == "local-exec"
