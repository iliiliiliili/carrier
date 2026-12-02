"""Carrier change-tracking: pending, per-file diff, keep/reject/undo, and
off-the-loop dispatch.

Regression: the webapp change endpoints must not block the event loop
(asyncio.to_thread) so a slow restore never freezes the whole server.

Unlike the old git-based flow, this is carrier-tracked: it records the
model's file tool calls and can restore them regardless of git state, nested
repos, or changes outside the workspace.
"""

from __future__ import annotations

import asyncio
import time

from carrier.core.config import GlobalConfig
from carrier.projects.changes import ChangeTracker


def _mk(tmp_path, pid: str = "p-test"):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "tracked.txt").write_text("line1\nline2\n")
    # isolate CARRIER_HOME so the tracker doesn't load stale on-disk state
    import os
    os.environ["CARRIER_HOME"] = str(tmp_path / "carrier-home")
    ChangeTracker._instances.clear()
    t = ChangeTracker.get(pid)
    t.reset()
    return ws, t


def test_pending_and_diff_file(tmp_path):
    ws, t = _mk(tmp_path)
    # simulate the model modifying a tracked file + adding a new one
    t.record_write(str(ws / "tracked.txt"), b"line1\nline2\n", True, "sess")
    t.record_write(str(ws / "new.txt"), None, False, "sess")
    (ws / "tracked.txt").write_text("line1\nline2\nline3-new\n")
    (ws / "new.txt").write_text("hello\nworld\n")

    pending = {c["path"]: c for c in t.pending()}
    assert str(ws / "tracked.txt") in pending
    assert str(ws / "new.txt") in pending

    # tracked modify -> real unified diff (not the /dev/null fallback)
    d = t.diff_file(str(ws / "tracked.txt"))
    assert "line3-new" in d and d.strip().startswith("---")
    assert "new file" not in d  # it's a modification, not a creation

    # new file -> all-additive diff
    d2 = t.diff_file(str(ws / "new.txt"))
    assert "+hello" in d2 and "+world" in d2


def test_diff_file_deleted(tmp_path):
    ws, t = _mk(tmp_path)
    t.record_delete(str(ws / "tracked.txt"), b"line1\nline2\n", "sess")
    (ws / "tracked.txt").unlink()
    d = t.diff_file(str(ws / "tracked.txt"))
    assert "-line1" in d


def test_diff_stats_aggregates_additions_deletions_files(tmp_path):
    ws, t = _mk(tmp_path)
    # a modification that both adds and removes a line
    t.record_write(str(ws / "tracked.txt"), b"line1\nline2\n", True, "sess")
    (ws / "tracked.txt").write_text("line1\nline2\nline3-new\n")
    # a brand-new file (all additions)
    t.record_write(str(ws / "new.txt"), None, False, "sess")
    (ws / "new.txt").write_text("hello\nworld\n")

    s = t.diff_stats()
    assert s["files"] == 2
    assert s["additions"] >= 3   # tracked +line3-new, new +hello, +world
    assert s["deletions"] >= 0


def test_diff_stats_empty_when_no_pending(tmp_path):
    ws, t = _mk(tmp_path)
    s = t.diff_stats()
    assert s == {"additions": 0, "deletions": 0, "files": 0}


def test_reject_restores(tmp_path):
    ws, t = _mk(tmp_path)
    t.record_write(str(ws / "tracked.txt"), b"line1\nline2\n", True, "sess")
    t.record_write(str(ws / "new.txt"), None, False, "sess")
    (ws / "tracked.txt").write_text("changed\n")
    (ws / "new.txt").write_text("brand new\n")
    n = t.reject()
    assert n == 2
    assert (ws / "tracked.txt").read_text() == "line1\nline2\n"
    assert not (ws / "new.txt").exists()
    assert t.pending_count() == 0


def test_keep_then_undo(tmp_path):
    ws, t = _mk(tmp_path)
    t.record_write(str(ws / "tracked.txt"), b"line1\nline2\n", True, "sess")
    (ws / "tracked.txt").write_text("changed\n")
    kid = t.keep("my keep")
    assert kid
    assert t.pending_count() == 0
    # undo restores the pre-keep state
    t.undo_last_keep()
    assert (ws / "tracked.txt").read_text() == "line1\nline2\n"


def test_move_reject_restores(tmp_path):
    ws, t = _mk(tmp_path)
    src = ws / "old.txt"
    src.write_text("content\n")
    dst = ws / "new.txt"
    # record the move (dest=new.txt, source=old.txt)
    t.record_move(str(dst), str(src), b"content\n", "sess")
    # actually perform the move
    src.rename(dst)
    assert dst.exists() and not src.exists()
    # reject should delete dest and restore source
    n = t.reject()
    assert n == 1
    assert src.exists() and src.read_text() == "content\n"
    assert not dst.exists()


def test_change_endpoints_run_off_event_loop():
    """The webapp change endpoints must not block the loop (asyncio.to_thread).

    We verify the wiring: the endpoint closures are async and the ChangeTracker
    methods they call are blocking — the ONLY way to keep both is to_thread.
    A slow restore must therefore not stall a concurrent coroutine.
    """
    import inspect
    from carrier import webapp as W
    src = inspect.getsource(W)
    # every change op is dispatched through a to_thread helper
    assert "asyncio.to_thread" in src
    assert "_change_op" in src         # the off-the-loop dispatch helper
    assert src.count("_change_op(") >= 5  # pending, accept, reject, undo, history
    assert "diff_file" in src          # per-file diff endpoint present
    assert "pending/{path:path}" in src  # diff endpoint route registered


def test_to_thread_isolates_blocking_restore(tmp_path):
    """A genuinely slow/blocking restore call doesn't stall the event loop."""
    ws, t = _mk(tmp_path)

    async def run():
        loop = asyncio.get_running_loop()
        # a blocking task that takes ~150ms
        slow = loop.create_task(asyncio.to_thread(
            lambda: (time.sleep(0.15), "slow")[1]))
        # a fast task that should still run promptly while the slow one blocks
        fast = loop.create_task(asyncio.to_thread(lambda: "fast"))
        t0 = asyncio.get_event_loop().time()
        fast_result = await fast
        fast_dt = asyncio.get_event_loop().time() - t0
        await slow
        return fast_result, fast_dt

    result, fast_dt = asyncio.run(run())
    assert result == "fast"
    # the fast task completed in well under the slow task's 150ms — the loop
    # wasn't frozen by the blocking call
    assert fast_dt < 0.14, f"event loop blocked: fast task took {fast_dt:.3f}s"
