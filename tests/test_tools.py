"""Tests for the tool registry dispatch + permission gate integration
(ledger: carrier.tools)."""

from __future__ import annotations

import pathlib

import pytest

from carrier.core.permissions import Mode, PermissionRegistry, Risk
from carrier.projects.create import CreateProjectSpec, create_project
from carrier.tools.base import ToolBlocked, ToolContext, ToolRegistry, build_default_registry
from carrier.tools.fs import tools as fs_tools


@pytest.fixture()
def project(tmp_path, home):
    cfg = create_project(CreateProjectSpec(
        name="t", workspace=str(tmp_path / "proj"),
        allowed_apis=["pypi"]))
    (tmp_path / "proj" / "hello.py").write_text("print('hi')\n")
    return cfg


def make_ctx(project, mode=Mode.SEMI_AUTO):
    return ToolContext(project=project, mode=mode, session_id="s1",
                       registry=PermissionRegistry())


def test_read_file_dispatch(project):
    reg = ToolRegistry(); reg.add_many(fs_tools())
    ctx = make_ctx(project)
    r = reg.dispatch_sync("read_file", {"path": "hello.py"}, ctx)
    assert r.ok and "hi" in r.data["content"]


def test_write_outside_project_blocks(project):
    reg = ToolRegistry(); reg.add_many(fs_tools())
    ctx = make_ctx(project)
    with pytest.raises(ToolBlocked):
        reg.dispatch_sync("write_file", {"path": "/etc/passwd", "content": "x"},
                          make_ctx(project, mode=Mode.AUTONOMOUS))


def test_default_registry_has_core_tools(home):
    reg = build_default_registry()
    names = set(reg.names())
    for expected in ("read_file", "write_file", "grep", "run", "git_commit",
                     "ask_user", "request_allow", "web_open", "list_envs"):
        assert expected in names, f"missing tool {expected}"


def test_tool_schemas_wellformed(home):
    reg = build_default_registry()
    for s in reg.schemas():
        assert s["type"] == "function"
        assert s["function"]["name"]
        assert s["function"]["parameters"]["type"] == "object"
