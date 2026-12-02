"""Self-dev tools: gating + basic behaviour (no live service needed).

Locks in:
- self-dev tools are REGISTERED but HIDDEN from the LLM on non-self_dev projects
- dispatch BLOCKS self-dev tools on non-self_dev projects (hallucination guard)
- selfdev_status returns a clean stale-check shape (READ, always allowed on
  self_dev projects)
- selfdev_chats list/show works against a tmp ChatStore
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from carrier.core.permissions import Mode, PermissionRegistry
from carrier.tools.base import (ToolBlocked, ToolContext,
                                build_default_registry)


def _ctx(self_dev: bool, workspace: str = "/tmp/nowhere"):
    proj = MagicMock()
    proj.id = "p-test"
    proj.name = "test"
    proj.workspace = workspace
    proj.self_dev = self_dev
    proj.allowed_apis = []
    proj.surface_paths = []
    return ToolContext(project=proj, mode=Mode.SEMI_AUTO, session_id="s1",
                       registry=PermissionRegistry(persistent=False), agent=None)


def test_selfdev_tools_registered(home):
    r = build_default_registry()
    selfdev = [n for n in r.names() if n.startswith("selfdev")]
    assert {"selfdev_service", "selfdev_status", "selfdev_runs",
            "selfdev_chats"} <= set(selfdev)


def test_selfdev_hidden_from_non_selfdev(home):
    r = build_default_registry()
    names = [s["function"]["name"] for s in r.schemas(self_dev=False)]
    assert "selfdev_status" not in names
    assert "selfdev_service" not in names


def test_selfdev_visible_on_selfdev(home):
    r = build_default_registry()
    names = [s["function"]["name"] for s in r.schemas(self_dev=True)]
    assert "selfdev_status" in names
    assert "selfdev_service" in names


def test_dispatch_blocked_on_non_selfdev(home):
    r = build_default_registry()
    ctx = _ctx(self_dev=False)
    with pytest.raises(ToolBlocked):
        asyncio.run(r.dispatch("selfdev_status", {}, ctx))


def test_selfdev_status_ok_on_selfdev(home):
    r = build_default_registry()
    ctx = _ctx(self_dev=True)
    res = asyncio.run(r.dispatch("selfdev_status", {}, ctx))
    assert res.ok
    d = res.data
    assert "stale" in d
    assert "repo_root" in d
    assert "hint" in d
    assert "newest_py_mtime" in d


def test_selfdev_service_is_read_not_gated(home):
    """Regression: selfdev_service (status + restart) must NOT hit the
    EXEC_LOCAL per-scope grant gate.

    The original bug: selfdev_service was Risk.EXEC_LOCAL, which in
    decide() requires a grantable scope — but _infer_target returns None
    for it (no path/file/dir arg), so the gate question carried
    scope=None. "Yes — allow this once" then registered NO grant
    (_apply_answer: scope=None → no-op), the re-dispatch hit the gate
    again → "user declined to allow 'selfdev_service'". Every call (even
    the read-only 'status') failed this way, and the model could never
    apply its own code changes via a restart.

    The self_dev project flag is the authorization gate (schema + dispatch
    guards), so the tool is Risk.READ and dispatches immediately.

    'status' is safe to assert against the real systemd unit (it's
    read-only); the gate behaviour is what we're locking in here — that
    dispatch does NOT raise ToolGate / return 'declined'.
    """
    from carrier.core.permissions import Risk
    r = build_default_registry()
    tool = r.get("selfdev_service")
    assert tool.risk == Risk.READ, (
        "selfdev_service must be Risk.READ — EXEC_LOCAL triggers the "
        "per-scope grant gate which has no scope to grant against, so "
        "'Yes' registers nothing and the re-dispatch gates again (declined)")

    # and it must actually dispatch on a self_dev project without a gate
    ctx = _ctx(self_dev=True)
    res = asyncio.run(r.dispatch("selfdev_service", {"action": "status"}, ctx))
    assert res.ok, f"selfdev_service(status) failed: {res.error}"
    assert "declined" not in (res.error or "")
    assert "active" in res.data  # the real service state came back


def test_selfdev_service_restart_deferred_inside_active_run(home):
    """Regression: a destructive selfdev_service action called from INSIDE an
    active run must be DEFERRED, not executed synchronously.

    The bug: ``selfdev_service(restart)`` ran ``systemctl --user restart``
    from within a live run — killing the very process serving that run before
    its output (thinking / tool steps / live text, which are only in SSE +
    memory) was persisted by the watcher. On reload the in-progress output
    was gone ("all output disappeared after the agent tried to restart").

    The fix: when an agent with an active run is reachable (``ctx.agent.
    _running`` non-empty), destructive actions (restart / stop / uninstall)
    are queued in ``_PENDING_SERVICE_ACTIONS`` and returned as
    ``deferred=True`` WITHOUT touching systemctl; ``webapp._watch`` applies
    the queued action in its ``finally`` (after persisting the run's output).
    """
    from unittest.mock import MagicMock, patch
    from carrier.tools import selfdev

    # reset any pending actions from other tests
    selfdev._PENDING_SERVICE_ACTIONS.clear()

    agent = MagicMock()
    agent._running = {"sess-live": MagicMock()}  # one active run
    proj = MagicMock()
    proj.id, proj.name, proj.workspace = "p-test", "t", "/tmp"
    proj.self_dev = True
    proj.allowed_apis = []
    proj.surface_paths = []
    ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO, session_id="sess-live",
                      registry=PermissionRegistry(persistent=False), agent=agent)

    with patch.object(selfdev, "_systemctl") as mock_sc:
        res = selfdev._service({"action": "restart"}, ctx)
        assert res.ok
        assert res.data.get("deferred") is True, \
            f"restart inside an active run must be deferred, got: {res.data}"
        assert not mock_sc.called, \
            "deferring must NOT run systemctl (that would kill the live run)"

    # the action is queued for the watcher to apply after the run finishes
    assert "restart" in selfdev.pending_service_actions()

    # applying the pending action runs systemctl (mocked) and clears the queue
    with patch.object(selfdev, "_systemctl") as mock_sc2, \
         patch("carrier.setup.status", return_value=(True, "active")):
        out = selfdev.apply_pending_service_action()
        assert out["applied"] == "restart"
        assert mock_sc2.called
    assert "restart" not in selfdev.pending_service_actions()

    # with NO active run, restart is NOT deferred (executes immediately)
    agent_idle = MagicMock()
    agent_idle._running = {}
    ctx_idle = ToolContext(project=proj, mode=Mode.SEMI_AUTO, session_id="s",
                           registry=PermissionRegistry(persistent=False),
                           agent=agent_idle)
    with patch.object(selfdev, "_systemctl") as mock_sc3, \
         patch("carrier.setup.status", return_value=(True, "active")):
        res_idle = selfdev._service({"action": "restart"}, ctx_idle)
        assert res_idle.data.get("deferred") is not True
        assert mock_sc3.called


def test_selfdev_chats_list(home):
    """The list action works against the (isolated) ChatStore."""
    from carrier.core.chats import ChatStore
    cs = ChatStore()
    cid = cs.new("p-test", title="t")
    cs.append("p-test", cid, "user", "hello")
    r = build_default_registry()
    ctx = _ctx(self_dev=True)
    res = asyncio.run(r.dispatch("selfdev_chats",
                                 {"action": "list", "project_id": "p-test"},
                                 ctx))
    assert res.ok
    assert isinstance(res.data["chats"], list)
    assert res.data["chats"]
    assert "id" not in res.data["chats"][0]
    assert res.data["chats"][0]["num"] == 1


def test_selfdev_chats_resolve_by_number(home):
    """Numeric references: 1 = most recently updated chat, 2 = next."""
    from carrier.core.chats import ChatStore
    cs = ChatStore()
    a = cs.new("p-test", title="a")
    b = cs.new("p-test", title="b")
    cs.append("p-test", a, "user", "old")
    cs.append("p-test", b, "user", "new")   # b is now most recent
    assert cs.resolve("p-test", "1") == b
    assert cs.resolve("p-test", "2") == a
    try:
        cs.resolve("p-test", "3")
        assert False, "expected out-of-range"
    except KeyError:
        pass


def test_selfdev_chats_show_latest(home):
    """show/latest returns a list of turns with role/content."""
    from carrier.core.chats import ChatStore
    cs = ChatStore()
    cid = cs.new("p-test", title="t")
    cs.append("p-test", cid, "user", "hi")
    cs.append("p-test", cid, "assistant", "hello")
    r = build_default_registry()
    ctx = _ctx(self_dev=True)
    res = asyncio.run(r.dispatch(
        "selfdev_chats",
        {"action": "show", "chat_id": "latest", "project_id": "p-test"},
        ctx))
    assert res.ok
    assert len(res.data["turns"]) == 2
    assert res.data["turns"][0]["role"] == "user"
    assert "hi" in res.data["turns"][0]["content"]


# ── continuation after self-restart ─────────────────────────────────────────
# When a restart is deferred (applied by the watcher after the run's output is
# persisted) it KILLS the process serving that run — so the chat that
# initiated the restart cannot receive an in-process signal afterwards.
# Instead a continuation request is written to disk (survives the restart) and
# the NEW process, on startup, reads it and starts a "verify & continue" run in
# that chat. These tests lock in the disk round-trip AND the restart-only rule
# (stop/uninstall must NOT write a continuation — there is no process to
# resume in).

def test_continuation_roundtrip(home):
    """request → file on disk → load_and_clear returns it → file removed."""
    from carrier.tools import selfdev as sd
    sd.request_continuation("p-Carrier", "chat-1")
    # the request is on disk now
    path = sd._continuation_path()
    assert path.exists()
    # loading it clears it and returns the payload
    req = sd.load_and_clear_continuation()
    assert req is not None
    assert req["project_id"] == "p-Carrier"
    assert req["chat_id"] == "chat-1"
    # a second load returns None (file was removed)
    assert sd.load_and_clear_continuation() is None


def test_continuation_load_none_when_absent(home):
    """No pending request → None (the common startup case)."""
    from carrier.tools import selfdev as sd
    assert sd.load_and_clear_continuation() is None


def test_continuation_signal_text_is_actionable():
    """The signal must tell the model WHY it is being called (the restart)
    and WHAT to do (verify live + continue)."""
    from carrier.tools import selfdev as sd
    msg = sd.continuation_signal_text()
    assert "restarted" in msg.lower()
    assert "continue" in msg.lower()


def test_continuation_signal_identifies_as_system_not_user():
    """Regression: the continuation notice is delivered in the user-message
    slot, so the model must NOT read it as the user saying "carrier-web
    restarted". The text must explicitly identify itself as an automated
    system notice that is not typed by the user."""
    from carrier.tools import selfdev as sd
    msg = sd.continuation_signal_text().lower()
    assert "system" in msg, "signal must identify as a system notice"
    # it must disambiguate from the user — the original bug was the model
    # assuming the user said the service restarted
    assert ("not" in msg and "user" in msg) or "not typed" in msg


def test_apply_deferred_restart_writes_continuation(home):
    """A pending RESTART → continuation request written + action applied.

    This is the ``_watch`` finally-block path (extracted to a module-level
    helper for testability): the continuation file must be written so the
    fresh process can resume THIS chat after it boots.
    """
    from unittest.mock import patch
    from carrier.tools import selfdev as sd

    sd._PENDING_SERVICE_ACTIONS.clear()
    sd._PENDING_SERVICE_ACTIONS.append("restart")

    with patch.object(sd, "_systemctl") as mock_sc, \
         patch("carrier.setup.status", return_value=(True, "active")):
        sd.apply_deferred_service_actions("p-Carrier", "chat-9")
        assert mock_sc.called  # the restart actually ran

    # the restart is consumed and a continuation request now exists on disk
    assert sd.pending_service_actions() == []
    req = sd.load_and_clear_continuation()
    assert req is not None
    assert req["project_id"] == "p-Carrier"
    assert req["chat_id"] == "chat-9"


def test_apply_deferred_stop_does_not_write_continuation(home):
    """A pending STOP (service left down) must NOT write a continuation —
    there is no fresh process to resume in."""
    from unittest.mock import patch
    from carrier.tools import selfdev as sd

    sd._PENDING_SERVICE_ACTIONS.clear()
    sd._PENDING_SERVICE_ACTIONS.append("stop")

    with patch.object(sd, "_systemctl") as mock_sc, \
         patch("carrier.setup.status", return_value=(False, "inactive")):
        sd.apply_deferred_service_actions("p-Carrier", "chat-9")
        assert mock_sc.called

    assert sd.pending_service_actions() == []
    # no continuation was written (the service is down, nothing to resume in)
    assert sd.load_and_clear_continuation() is None
