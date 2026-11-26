"""fetch_batch (net_tools) + exec_code (exec_tools) unit tests.

Network is mocked; exec_code's node-in-sandbox guard and language validation
are checked without running a real interpreter.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from carrier.tools import net_tools, exec_tools
from carrier.tools.base import build_default_registry, ToolContext
from carrier.core.permissions import Mode, PermissionRegistry, Risk


def test_new_tools_registered():
    reg = build_default_registry()
    assert reg.get("fetch_batch").risk == Risk.NET
    assert reg.get("exec_code").risk == Risk.EXEC


def test_fetch_batch_requires_urls():
    res = asyncio.run(net_tools.fetch_batch({"urls": []}, None))
    assert not res.ok and "urls" in res.error


def test_strip_html_removes_tags_and_scripts():
    html = "<html><head><style>a{}</style></head><body>" \
           "<script>var x=1;</script><h1>Title</h1><p>Hello   world</p></body></html>"
    txt = net_tools._strip_html(html)
    assert "Title" in txt and "Hello world" in txt
    assert "var x" not in txt and "a{}" not in txt and "<" not in txt


def test_net_ok_allowlist():
    ctx = MagicMock()
    ctx.project.allowed_apis = ["web:example.com"]   # catalog web:<domain> entry
    ctx.registry = None
    assert net_tools._net_ok("example.com", ctx)


def test_net_ok_net_grant():
    ctx = MagicMock()
    ctx.project.allowed_apis = []
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("travian.com", Risk.NET)
    ctx.registry = reg
    assert net_tools._net_ok("support.travian.com", ctx)
    assert not net_tools._net_ok("evil.example", ctx)


def test_exec_code_node_in_sandbox_rejected():
    ctx = MagicMock()
    res = asyncio.run(exec_tools.exec_code(
        {"code": "console.log(1)", "language": "nodejs", "execution": "sandbox"}, ctx))
    assert not res.ok and "local" in res.error


def test_exec_code_bad_language():
    ctx = MagicMock()
    res = asyncio.run(exec_tools.exec_code({"code": "x", "language": "ruby"}, ctx))
    assert not res.ok and "unsupported language" in res.error


def test_exec_code_python_uses_stdin(monkeypatch):
    """exec_code pipes code to the interpreter's stdin (no file writes)."""
    calls = {}

    class _FakeRunner:
        async def run(self, **kw):
            calls.update(kw)
            res = MagicMock()
            res.exit_code = 0
            res.stdout = "hi"
            res.stderr = ""
            res.timed_out = False
            res.duration = 0.01
            res.profile = "compute"
            res.scratch = None
            return res

    ctx = MagicMock()
    ctx.runner = _FakeRunner()
    ctx.project.id = "p"; ctx.session_id = "s"; ctx.store = None
    res = asyncio.run(exec_tools.exec_code(
        {"code": "print('hi')", "language": "python"}, ctx))
    assert res.ok
    assert calls["command"] == ["python3", "-"]
    assert calls["stdin"] == "print('hi')"
    assert res.data["exit_code"] == 0
