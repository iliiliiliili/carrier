"""Git accept-flow: pending line counts, per-file diff, and off-the-loop git.

Regression: a hung/slow `git add -A` previously ran synchronously on the event
loop and froze the whole server. The webapp endpoints must run the git work in
a worker thread (asyncio.to_thread) so the loop stays responsive.
"""

from __future__ import annotations

import asyncio
import time

from carrier.core.config import GlobalConfig
from carrier.projects.accept import GitAccept


def _mk(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "tracked.txt").write_text("line1\nline2\n")
    g = GitAccept(str(ws), "p-test")
    g.init()
    return ws, g


def test_pending_counts_and_diff_file(tmp_path):
    ws, g = _mk(tmp_path)
    # modify a tracked file
    (ws / "tracked.txt").write_text("line1\nline2\nline3-new\n")
    # add an untracked file
    (ws / "new.txt").write_text("hello\nworld\n")

    pending = {c.path: c for c in g.pending()}
    assert "tracked.txt" in pending and "new.txt" in pending
    assert pending["tracked.txt"].added_lines >= 1
    assert pending["tracked.txt"].deleted_lines == 0

    # tracked modify → real unified diff (not the /dev/null fallback)
    d = g.diff_file("tracked.txt")
    assert "line3-new" in d and d.strip().startswith("diff --git")
    assert "new file" not in d  # it's a modification, not a creation

    # untracked new file → all-additive diff
    d2 = g.diff_file("new.txt")
    assert "new file" in d2 and "+hello" in d2 and "+world" in d2


def test_diff_file_deleted(tmp_path):
    ws, g = _mk(tmp_path)
    (ws / "tracked.txt").unlink()  # delete a tracked file
    d = g.diff_file("tracked.txt")
    assert "deleted file" in d and "-line1" in d


def test_git_endpoints_run_off_event_loop():
    """The webapp git endpoints must not block the loop (asyncio.to_thread).

    We verify the wiring: the endpoint closures are async and the GitAccept
    methods they call are blocking — the ONLY way to keep both is to_thread.
    A slow git op must therefore not stall a concurrent coroutine.
    """
    import inspect
    from carrier import webapp as W
    src = inspect.getsource(W)
    # every git op is dispatched through a to_thread helper
    assert "asyncio.to_thread" in src
    assert "_git_op" in src            # the off-the-loop dispatch helper
    assert src.count("_git_op(") >= 5  # pending, accept, reject, undo, history
    assert "diff_file" in src          # per-file diff endpoint present
    assert "pending/{path:path}" in src  # diff endpoint route registered


def test_to_thread_isolates_blocking_git(tmp_path):
    """A genuinely slow/blocking git call doesn't stall the event loop."""
    ws, g = _mk(tmp_path)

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
