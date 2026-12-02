"""Tests for the in-process evidence toolset integration (carrier.tools.evidence).

These run WITHOUT the `evidence` package installed: they verify the tool
registration, the not-adopted / unavailable failure paths, and the fast-path
early-exit logic. The real retrieval path is covered by the evidence-mcp repo.
"""

from __future__ import annotations

import asyncio

import pytest

from carrier.core.permissions import Mode
from carrier.projects.manager import ProjectConfig
from carrier.tools.base import ToolContext, build_default_registry
from carrier.tools import evidence as E


def _ctx(tmp_path, adopted: bool = True) -> ToolContext:
    proj = ProjectConfig(
        id="p-test", name="test", workspace=str(tmp_path),
        evidence_mcp=adopted,
    )
    return ToolContext(project=proj, mode=Mode.SEMI_AUTO, session_id="s1")


def test_tools_registered():
    reg = build_default_registry()
    ev_names = [n for n in reg.names() if n.startswith("ev_")]
    assert "ev_search" in ev_names
    assert "ev_deep" in ev_names
    assert "ev_record" in ev_names
    assert "ev_lookup" in ev_names
    # backward-compat alias still present
    assert "semantic_search" in reg.names()


def test_not_adopted_returns_failure(tmp_path):
    ctx = _ctx(tmp_path, adopted=False)
    res = asyncio.run(E.ev_search({"query": "x"}, ctx))
    assert not res.ok
    assert "not adopted" in res.error


def test_unavailable_returns_clear_hint(tmp_path):
    # Simulate the `evidence` package being missing: ProjectEvidence records
    # the import error and ev_search surfaces it as a clear failure.
    ctx = _ctx(tmp_path, adopted=True)
    ev = E.ProjectEvidence(str(tmp_path))
    ev._import_err = "the `evidence` package is not importable (simulated)"
    ctx.evidence = ev
    res = asyncio.run(E.ev_search({"query": "x"}, ctx))
    assert not res.ok
    assert "evidence" in res.error.lower()


def test_empty_corpus_fast_exit(tmp_path, monkeypatch):
    # A ProjectEvidence whose corpus_stats reports 0 chunks -> fast exit.
    ctx = _ctx(tmp_path, adopted=True)
    ev = E.ProjectEvidence(str(tmp_path))
    ev._app = object()  # pretend initialised so available is True
    ev.corpus_stats = lambda: {"papers": 0, "chunks": 0}
    ctx.evidence = ev
    res = asyncio.run(E.ev_search({"query": "x"}, ctx))
    assert res.ok
    assert res.data["no_relevant_evidence"] is True
    assert res.data["results"] == []


def test_weak_relevance_flagged_unrelated(tmp_path):
    ctx = _ctx(tmp_path, adopted=True)
    ev = E.ProjectEvidence(str(tmp_path))
    ev._app = object()
    ev.corpus_stats = lambda: {"papers": 1, "chunks": 5}
    ev.call = lambda name, **kw: [
        {"chunk_id": "c1", "relevance": 0.1, "text": "unrelated"}
    ]
    ctx.evidence = ev
    res = asyncio.run(E.ev_search({"query": "x"}, ctx))
    assert res.ok
    assert res.data["no_relevant_evidence"] is True


def test_strong_relevance_not_flagged(tmp_path):
    ctx = _ctx(tmp_path, adopted=True)
    ev = E.ProjectEvidence(str(tmp_path))
    ev._app = object()
    ev.corpus_stats = lambda: {"papers": 1, "chunks": 5}
    ev.call = lambda name, **kw: [
        {"chunk_id": "c1", "relevance": 0.8, "text": "relevant"}
    ]
    ctx.evidence = ev
    res = asyncio.run(E.ev_search({"query": "x"}, ctx))
    assert res.ok
    assert res.data["no_relevant_evidence"] is False


def test_record_requires_fields(tmp_path):
    ctx = _ctx(tmp_path, adopted=True)
    ev = E.ProjectEvidence(str(tmp_path))
    ev._app = object()
    ctx.evidence = ev
    res = asyncio.run(E.ev_record({"symbol": "", "decision": ""}, ctx))
    assert not res.ok
    assert "required" in res.error
