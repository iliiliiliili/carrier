"""ChatStore tests: persistence, resolve, history shaping, tails, titles."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from carrier.core.chats import ChatStore


@pytest.fixture()
def store(tmp_path, monkeypatch):
    # redirect CARRIER_HOME to a temp dir so tests never touch real state.
    # chats.py binds `carrier_home` at import time, so patch it there.
    monkeypatch.setenv("CARRIER_HOME", str(tmp_path))
    import carrier.core.chats as chats_mod
    monkeypatch.setattr(chats_mod, "carrier_home", lambda: Path(str(tmp_path)))
    return ChatStore()


def test_new_and_get_roundtrip(store):
    cid = store.new("p1", title="hi")
    c = store.get("p1", cid)
    assert c["id"] == cid and c["turns"] == []
    assert c["title"] == "hi"


def test_append_add_pair_and_history(store):
    cid = store.new("p1")
    store.add_pair("p1", cid, "what is 2+2", "4")
    store.append("p1", cid, "user", "why?")
    h = store.to_history("p1", cid)
    assert h == [
        {"role": "user", "content": "what is 2+2"},
        {"role": "assistant", "content": "4"},
        {"role": "user", "content": "why?"},
    ]


def test_auto_title_from_first_user_turn(store):
    cid = store.new("p1")
    store.append("p1", cid, "user", "please fix the bug in main.py")
    assert store.get("p1", cid)["title"] == "please fix the bug in main.py"


def test_set_title(store):
    cid = store.new("p1")
    store.set_title("p1", cid, "renamed")
    assert store.get("p1", cid)["title"] == "renamed"


def test_list_sorted_by_updated(store):
    a = store.new("p1")
    b = store.new("p1")
    store.append("p1", a, "user", "x")   # bump a's updated_at
    lst = store.list("p1")
    assert lst[0]["id"] == a
    assert lst[0]["n_turns"] == 1


def test_resolve_latest_new_prefix(store):
    a = store.new("p1")
    b = store.new("p1")
    assert store.resolve("p1", "latest") in (a, b)
    c = store.resolve("p1", "new")
    assert c not in (a, b)
    assert store.resolve("p1", a[:6]) == a   # unique prefix
    # ambiguous prefix
    d1 = store.new("p1"); d2 = store.new("p1")
    with pytest.raises(ValueError):
        store.resolve("p1", "c-")


def test_resolve_unknown_raises(store):
    with pytest.raises(KeyError):
        store.resolve("p1", "c-doesnotexist")


def test_tail_and_truncation(store):
    cid = store.new("p1")
    for i in range(10):
        store.add_pair("p1", cid, f"q{i}", f"a{i} * " * 40)
    t = store.tail("p1", cid, n=4)
    assert "earlier message" in t
    assert "q9" in t and "a9" in t
    assert "…" in t  # long content truncated


def test_delete(store):
    cid = store.new("p1")
    store.delete("p1", cid)
    with pytest.raises(KeyError):
        store.get("p1", cid)


def test_multiple_projects_isolated(store):
    a = store.new("pA")
    b = store.new("pB")
    store.append("pA", a, "user", "in A")
    assert len(store.list("pA")) == 1
    assert len(store.list("pB")) == 1
    assert store.to_history("pB", a) == []   # a doesn't exist in pB -> fresh
    with pytest.raises(KeyError):
        store.get("pB", a)


def test_bad_role_rejected(store):
    cid = store.new("p1")
    with pytest.raises(ValueError):
        store.append("p1", cid, "system", "nope")
