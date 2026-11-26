"""DWW tool + wiring tests (worker mocked).

Covers:
- registration of all 13 dww_* tools
- risk classes (NET for open/go, READ for the rest)
- permission gating: dww_open to an unallowlisted host is BLOCKED;
  to an allowlisted host ALLOWs and dispatches to the worker
- every dww_* handler maps args -> the right worker RPC method/params
- ctx.workers missing -> ToolResult.failure (no crash)
- the CLI /web status helper renders a walk dict
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from carrier.core.permissions import Mode, PermissionRegistry, Risk
from carrier.tools import dww
from carrier.tools.base import (
    ToolContext, ToolRegistry, build_default_registry,
)
from carrier.tools.base import _infer_target


class _FakeWorkers:
    """Records calls; returns a canned result or raises."""

    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    def call(self, kind, method, params=None, timeout=60.0):
        assert kind == "puppeteer"
        self.calls.append((method, params or {}))
        if self.exc:
            raise self.exc
        if self.result is not None:
            return self.result
        # per-method canned responses
        if method == "dww_status":
            return {"walk_id": "w1", "status": "idle",
                    "page": {"url": "https://x.dk/a", "title": "t"},
                    "waiting_for": None, "schedules": [], "counts": {}}
        if method == "dww_sessions":
            return {"walks": ["w1"]}
        return {"ok": True, "method": method, "params": params or {}}


def _ctx(workers=None, allowlist=("pypi",), workspace="/tmp/x", mode=Mode.DIRECTED):
    proj = MagicMock()
    proj.workspace = workspace
    proj.allowed_apis = list(allowlist)
    return ToolContext(
        project=proj, mode=mode, session_id="t",
        registry=PermissionRegistry(persistent=False),
        workers=workers,
    )


def test_all_dww_tools_registered():
    names = {t.name for t in dww.tools()}
    expected = {"dww_open", "dww_go", "dww_status", "dww_sessions",
                "dww_capture", "dww_net", "dww_navigations", "dww_js",
                "dww_screenshot", "dww_watch", "dww_schedule",
                "dww_unschedule", "dww_exit"}
    assert expected <= names


def test_risk_classes():
    by = {t.name: t.risk for t in dww.tools()}
    assert by["dww_open"] == Risk.NET
    assert by["dww_go"] == Risk.NET
    for n in ("dww_status", "dww_sessions", "dww_capture", "dww_net",
              "dww_navigations", "dww_js", "dww_screenshot", "dww_watch",
              "dww_schedule", "dww_unschedule", "dww_exit"):
        assert by[n] == Risk.READ, f"{n} should be READ, got {by[n]}"


def test_target_mapping():
    assert _infer_target("dww_open", {"url": "https://x.dk/a"}, None) == "x.dk"
    assert _infer_target("dww_go", {"url": "https://y.io/b"}, None) == "y.io"


def test_open_blocked_when_not_allowlisted():
    reg = build_default_registry()
    # AUTONOMOUS mode: no mid-run prompts, so a non-allowlisted host is BLOCKed
    ctx = _ctx(workers=_FakeWorkers(), allowlist=("pypi",), mode=Mode.AUTONOMOUS)
    with pytest.raises(Exception) as ei:
        asyncio.run(reg.dispatch("dww_open",
                                 {"url": "https://x.dk/a"}, ctx))
    assert "not in the project" in str(ei.value) or "block" in str(ei.value).lower()


def test_open_allowed_and_dispatched():
    reg = build_default_registry()
    fw = _FakeWorkers(result={"walk_id": "w1", "url": "u", "title": "t"})
    ctx = _ctx(workers=fw, allowlist=("x.dk",))
    res = asyncio.run(reg.dispatch("dww_open",
                                   {"url": "https://x.dk/a"}, ctx))
    assert res.ok and res.data["walk_id"] == "w1"
    method, params = fw.calls[0]
    assert method == "dww_open" and params["url"] == "https://x.dk/a"


def test_status_dispatch_reads_only():
    reg = build_default_registry()
    fw = _FakeWorkers()
    ctx = _ctx(workers=fw)   # READ risk is always ALLOW, no allowlist needed
    res = asyncio.run(reg.dispatch("dww_status", {"walk_id": "w1"}, ctx))
    assert res.ok and res.data["walk_id"] == "w1"
    assert fw.calls[0][0] == "dww_status"


def test_capture_arg_mapping():
    fw = _FakeWorkers()
    res = asyncio.run(dww.dww_capture(
        {"what": "selectors", "selector": "a.prod", "max_items": 7,
         "walk_id": "w1"},
        _ctx(workers=fw)))
    assert res.ok
    method, params = fw.calls[0]
    assert method == "dww_capture"
    assert params["what"] == "selectors"
    assert params["selector"] == "a.prod"
    assert params["max_items"] == 7
    assert params["walk_id"] == "w1"


def test_watch_arg_mapping():
    fw = _FakeWorkers()
    res = asyncio.run(dww.dww_watch(
        {"what": "response", "value": "api/prices", "timeout_ms": 9000,
         "desc": "wait for price API"},
        _ctx(workers=fw)))
    method, params = fw.calls[0]
    assert method == "dww_watch"
    assert params == {
        "walk_id": None, "what": "response", "value": "api/prices",
        "timeout_ms": 9000, "desc": "wait for price API"}


def test_schedule_arg_mapping():
    fw = _FakeWorkers()
    res = asyncio.run(dww.dww_schedule(
        {"kind": "exponential", "base_ms": 2000, "repeat": 4,
         "action": "reload"},
        _ctx(workers=fw)))
    method, params = fw.calls[0]
    assert method == "dww_schedule"
    assert params["kind"] == "exponential" and params["base_ms"] == 2000
    assert params["repeat"] == 4 and params["action"] == "reload"


def test_no_workers_returns_failure_not_crash():
    res = asyncio.run(dww.dww_open({"url": "https://x.dk"}, _ctx(workers=None)))
    assert not res.ok
    assert "worker supervisor" in res.error


def test_worker_error_propagates_as_failure():
    fw = _FakeWorkers(exc=RuntimeError("boom"))
    res = asyncio.run(dww.dww_status({}, _ctx(workers=fw)))
    assert not res.ok
    assert "dww_status" in res.error and "boom" in res.error


def test_cli_web_status_helper_renders():
    import carrier.cli as cli
    import typer
    from contextlib import redirect_stdout
    import io as _io
    state = MagicMock()
    state.workers = _FakeWorkers()
    buf = _io.StringIO()
    with redirect_stdout(buf):
        cli._web_status(state, "")
    out = buf.getvalue()
    assert "walk w1" in out
    assert "x.dk/a" in out
    assert "status=idle" in out
