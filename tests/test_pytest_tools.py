"""pytest_tools unit tests.

Covers: registration, command assembly (flags, quoting, target), summary
parsing, and the handler wiring (fake runner, no real pytest / docker).
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from carrier.tools import pytest_tools
from carrier.tools.base import build_default_registry
from carrier.core.permissions import Risk


def test_pytest_tool_registered():
    reg = build_default_registry()
    tool = reg.get("pytest")
    assert tool.risk == Risk.EXEC
    assert tool.name == "pytest"


def test_build_command_defaults_to_whole_project():
    cmd = pytest_tools._build_command({})
    assert cmd == "python -m pytest ."


def test_build_command_with_test_path():
    cmd = pytest_tools._build_command({"test_path": "tests/test_foo.py"})
    assert cmd == "python -m pytest tests/test_foo.py"


def test_build_command_flags():
    cmd = pytest_tools._build_command({
        "verbose": True, "fail_fast": True, "last_failed": True,
        "quiet": True, "test_path": "tests",
    })
    assert "-v" in cmd and "-x" in cmd and "--lf" in cmd and "-q" in cmd
    assert cmd.endswith("tests")


def test_build_command_quotes_injection_attempt():
    """A malicious test_path must be shell-quoted, not injected."""
    cmd = pytest_tools._build_command({"test_path": "a; rm -rf /"})
    # the whole value is wrapped in a single quote, so the `;` is inert
    assert cmd == "python -m pytest 'a; rm -rf /'"
    assert cmd.startswith("python -m pytest ")


def test_build_command_quotes_extra_args():
    cmd = pytest_tools._build_command({"args": ["-k", "test_foo", "-m", "slow"]})
    assert "-k" in cmd and "test_foo" in cmd and "-m" in cmd and "slow" in cmd


def test_parse_summary_counts():
    s = pytest_tools._parse_summary("3 passed, 1 failed, 2 skipped in 1.23s")
    assert s["passed"] == 3
    assert s["failed"] == 1
    assert s["skipped"] == 2
    assert s["error"] == 0
    assert s["ok"] is False


def test_parse_summary_all_passed():
    s = pytest_tools._parse_summary("12 passed in 0.5s")
    assert s["passed"] == 12
    assert s["failed"] == 0
    assert s["ok"] is True


def test_parse_summary_errors():
    s = pytest_tools._parse_summary("1 error, 2 passed in 0.1s")
    assert s["error"] == 1
    assert s["ok"] is False


def test_parse_summary_no_tests_ran():
    s = pytest_tools._parse_summary("no tests ran in 0.01s")
    assert s["passed"] == 0
    assert s["ok"] is True  # no failures/errors -> ok


def test_parse_summary_empty():
    s = pytest_tools._parse_summary("")
    assert s == {"passed": 0, "failed": 0, "error": 0, "skipped": 0, "ok": True}


def test_pytest_handler_wiring(monkeypatch):
    """The handler builds the command, calls the runner, and parses the summary."""
    calls = {}

    class _FakeRunner:
        async def run(self, **kw):
            calls.update(kw)
            res = MagicMock()
            res.exit_code = 0
            res.stdout = "5 passed in 0.3s"
            res.stderr = ""
            res.timed_out = False
            res.duration = 0.3
            res.profile = "build"
            res.scratch = None
            return res

    ctx = MagicMock()
    ctx.runner = _FakeRunner()
    ctx.project.id = "p"
    ctx.session_id = "s"
    ctx.store = None

    res = asyncio.run(pytest_tools.pytest({"test_path": "tests", "verbose": True}, ctx))
    assert res.ok
    # default profile is build (rw workspace for caches)
    assert calls["profile"] == "build"
    assert calls["command"] == "python -m pytest -v tests"
    assert res.data["summary"]["passed"] == 5
    assert res.data["summary"]["ok"] is True
    assert res.data["exit_code"] == 0


def test_pytest_handler_reports_failure(monkeypatch):
    class _FakeRunner:
        async def run(self, **kw):
            res = MagicMock()
            res.exit_code = 1
            res.stdout = "1 failed, 2 passed in 0.2s"
            res.stderr = "AssertionError"
            res.timed_out = False
            res.duration = 0.2
            res.profile = "build"
            res.scratch = None
            return res

    ctx = MagicMock()
    ctx.runner = _FakeRunner()
    ctx.project.id = "p"
    ctx.session_id = "s"
    ctx.store = None

    res = asyncio.run(pytest_tools.pytest({}, ctx))
    assert res.ok  # the tool itself succeeded; the TESTS failed
    assert res.data["exit_code"] == 1
    assert res.data["summary"]["failed"] == 1
    assert res.data["summary"]["ok"] is False


def test_pytest_requires_runner():
    ctx = MagicMock()
    ctx.runner = None
    with pytest.raises(RuntimeError, match="no execution runner"):
        asyncio.run(pytest_tools.pytest({}, ctx))
