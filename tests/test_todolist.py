"""Tests for the todolist tool (carrier/tools/todolist.py)."""

from __future__ import annotations

import pytest

from carrier.core.permissions import Mode
from carrier.tools.base import ToolContext, build_default_registry
from carrier.tools import todolist as T


class FakeStore:
    def __init__(self) -> None:
        self.d: dict[str, str] = {}

    def get_kv(self, key, default=""):
        return self.d.get(key, default)

    def set_kv(self, key, value):
        self.d[key] = value


class FakeProject:
    id = "p1"
    workspace = "/tmp"
    surface_paths = []
    allowed_apis = []
    self_dev = False
    allow_sandbox_exec = True


@pytest.fixture
def ctx():
    return ToolContext(project=FakeProject(), mode=Mode.SEMI_AUTO,
                       session_id="s", store=FakeStore())


def test_registered_in_default_registry():
    reg = build_default_registry()
    assert "todolist" in reg.names()
    assert any(t["function"]["name"] == "todolist" for t in reg.schemas())


def test_add_and_list(ctx):
    r = T.todolist({"action": "add", "items": ["a", "b"]}, ctx)
    assert r.ok and r.data["count"] == 2
    r = T.todolist({"action": "list"}, ctx)
    assert r.data["count"] == 2 and r.data["pending"] == 2


def test_add_single_string(ctx):
    r = T.todolist({"action": "add", "items": "one task"}, ctx)
    assert r.ok and r.data["count"] == 1


def test_done(ctx):
    T.todolist({"action": "add", "items": ["a", "b"]}, ctx)
    r = T.todolist({"action": "done", "index": 0}, ctx)
    assert r.ok and r.data["list"].startswith("[x]")


def test_remove(ctx):
    T.todolist({"action": "add", "items": ["a", "b"]}, ctx)
    r = T.todolist({"action": "remove", "index": 1}, ctx)
    assert r.ok and r.data["count"] == 1 and r.data["removed"] == "b"


def test_clear(ctx):
    T.todolist({"action": "add", "items": ["a"]}, ctx)
    r = T.todolist({"action": "clear"}, ctx)
    assert r.ok and r.data["count"] == 0


def test_persists_across_calls(ctx):
    T.todolist({"action": "add", "items": ["a"]}, ctx)
    # a fresh context sharing the same store sees the item
    ctx2 = ToolContext(project=FakeProject(), mode=Mode.SEMI_AUTO,
                       session_id="s", store=ctx.store)
    assert T.todolist({"action": "list"}, ctx2).data["count"] == 1


def test_bad_action(ctx):
    r = T.todolist({"action": "nope"}, ctx)
    assert not r.ok and "unknown action" in r.error


def test_index_out_of_range(ctx):
    r = T.todolist({"action": "done", "index": 5}, ctx)
    assert not r.ok and "out of range" in r.error
