"""Evidence tools: the Evidence pipeline integrated DIRECTLY (no MCP bridge).

Carrier talks to the `evidence` package in-process. Each project that adopts
evidence gets its OWN `AppContext` (its own corpus index + ledger), keyed by
project id — so different projects operate on separate corpuses.

The toolset (`evidence_toolset`) is the single source of truth for what the
agent can call. We build carrier `Tool`s straight from the toolset's
`build_default_registry`, so any update to evidence-mcp's toolset is reflected
here automatically (we read the registry's names/descriptions/schemas at
runtime rather than hard-coding them).

Design goals (per the integration brief):
  - **One evidence per project** — isolated `AppContext` + `Ledger` per project.
  - **Fast path** — `ev_search` (hybrid retrieval) is cheap and returns quickly;
    when the corpus is empty or the query is unrelated it returns fast with a
    clear "no relevant evidence" note so the agent does NOT burn a deep search.
  - **Deep path** — `ev_deep` runs the evidence-gated pipeline (retrieve ->
    score sufficiency -> verify claims -> cited answer) for important answers.
  - **Record evidence** — `ev_record` writes a decision record to the project
    ledger; the system prompt tells the agent to do this for non-trivial
    decisions and to search evidence before answering important questions.
  - **No MCP fallback** — everything is in-process; if the `evidence` package
    is missing we return a clear install hint, we do NOT fall back to a bridge.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any, Callable

from ..core.permissions import Risk
from .base import Tool, ToolContext, ToolResult


# ── Per-project evidence context (one AppContext + Ledger per project) ────────

class ProjectEvidence:
    """A project's in-process evidence surface.

    Wraps an `evidence.facade.AppContext` (corpus index + store + models) and
    the project's `Ledger`. Built lazily on first use and cached by the runner
    (one instance per project id). All heavy work is offloaded to a worker
    thread so the async event loop is never blocked.
    """

    def __init__(self, workspace: str) -> None:
        self.workspace = Path(workspace)
        self._app: Any = None
        self._ledger: Any = None
        self._lock = threading.Lock()
        self._import_err: str | None = None

    # -- lazy, thread-safe init -------------------------------------------------
    def _ensure(self) -> None:
        if self._app is not None or self._import_err is not None:
            return
        with self._lock:
            if self._app is not None or self._import_err is not None:
                return
            try:
                from evidence import facade
                from evidence.config import EvidenceConfig
                from evidence.ledger import open_ledger
            except Exception as e:  # noqa: BLE001 - missing package / deps
                self._import_err = (
                    f"the `evidence` package is not importable in this "
                    f"environment ({e}). Install it (pip install -e "
                    f"evidence-mcp and evidence-mcp/toolset) to use the "
                    f"evidence tools. Use grep/glob for code search in the "
                    f"meantime."
                )
                return
            # Point the corpus + ledger at THIS project's .evidence dir so each
            # project has its own isolated index and decision ledger.
            cfg = EvidenceConfig.load()
            ev_dir = self.workspace / ".evidence"
            ev_dir.mkdir(parents=True, exist_ok=True)
            cfg.data_dir = ev_dir
            cfg.index_dir = ev_dir / "index"
            cfg.corpus_dir = self.workspace / "corpus"
            try:
                cfg.ledger.path = ev_dir / "ledger.sqlite"
            except Exception:
                pass
            try:
                self._app = facade.AppContext(cfg)
                self._ledger = open_ledger(cfg)
            except Exception as e:  # noqa: BLE001
                self._import_err = (
                    f"evidence failed to initialise for this project: {e}. "
                    f"Check that the corpus is indexed (evidence ingest) and "
                    f"deps are installed."
                )

    @property
    def available(self) -> bool:
        self._ensure()
        return self._app is not None

    @property
    def error(self) -> str | None:
        self._ensure()
        return self._import_err

    # -- corpus stats (cheap, used for the fast-path early exit) ---------------
    def corpus_stats(self) -> dict:
        self._ensure()
        if self._app is None:
            return {"papers": 0, "chunks": 0}
        try:
            from evidence import facade
            return facade.corpus_stats(app=self._app)
        except Exception:
            return {"papers": 0, "chunks": 0}

    # -- raw tool dispatch (sync; caller offloads to a thread) -----------------
    def call(self, name: str, **kwargs: Any) -> Any:
        self._ensure()
        if self._app is None:
            raise RuntimeError(self._import_err or "evidence unavailable")
        from evidence_toolset import build_default_registry
        reg = build_default_registry(app=self._app, ledger=self._ledger)
        tool = reg.get(name)
        return tool.call(**kwargs)

    def close(self) -> None:
        if self._app is not None:
            try:
                self._app.close()
            except Exception:
                pass
            self._app = None
            self._ledger = None


# ── async helper: run a blocking evidence call off the event loop ─────────────

def _run_in_thread(fn: Callable[[], Any]) -> Any:
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(None, fn)


def _ev(ctx: ToolContext) -> ProjectEvidence | None:
    """Resolve the project's evidence surface (injected by the runner)."""
    return getattr(ctx, "evidence", None)


def _normalize_refs(evidence: Any) -> list[dict]:
    """Normalize an agent-supplied evidence list to EvidenceRef dicts.

    Accepts a chunk_id string, a DOI string, or a full ref dict
    ({"chunk_id": ...} / {"doi": ...} / {"ref_type","ref_key",...}).
    """
    out: list[dict] = []
    for item in evidence or []:
        if isinstance(item, dict):
            out.append(item)
        elif isinstance(item, str) and item.strip():
            s = item.strip()
            # A DOI looks like "10.xxxx/..."; otherwise treat as a chunk_id.
            if s.startswith("10."):
                out.append({"doi": s})
            else:
                out.append({"chunk_id": s})
    return out


def _not_adopted(ctx: ToolContext) -> ToolResult:
    return ToolResult.failure(
        "This project has not adopted evidence (evidence_mcp=false). "
        "Use grep/glob for code search, or enable evidence for the project "
        "to use the evidence tools."
    )


# ── Fast path: cheap hybrid retrieval with an early "unrelated" exit ──────────

async def ev_search(args: dict, ctx: ToolContext) -> ToolResult:
    """Fast hybrid search over the project corpus.

    Cheap (one retrieval + rerank). Returns citation-shaped chunks. If the
    corpus is empty, or the top result is clearly unrelated (low relevance),
    it returns a short result with a `no_relevant_evidence` flag so the agent
    does NOT escalate to a deep search for an unrelated question.
    """
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    query = (args.get("query") or "").strip()
    if not query:
        return ToolResult.failure("query is required")
    limit = max(1, min(int(args.get("limit", 8)), 25))
    # If the evidence package is unavailable, surface the clear hint now
    # (before the empty-corpus fast path can mask it).
    if not ev.available:
        return ToolResult.failure(ev.error or "evidence unavailable")
    try:
        stats = await _run_in_thread(ev.corpus_stats)
    except Exception:
        stats = {"papers": 0, "chunks": 0}
    if not stats.get("chunks"):
        return ToolResult.success({
            "results": [], "no_relevant_evidence": True,
            "note": "This project's evidence corpus is empty. There is no "
                    "recorded evidence to search — answer from the codebase "
                    "(grep/glob) or record new evidence with ev_record.",
        })
    try:
        rows = await _run_in_thread(lambda: ev.call("search_corpus", query=query, limit=limit))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"evidence search failed: {e}")
    rows = rows or []
    # Early "unrelated" exit: if the best rerank relevance is very low, the
    # question almost certainly has nothing to do with the corpus.
    best = max((r.get("relevance", 0.0) for r in rows), default=0.0)
    unrelated = bool(rows) and best < 0.25
    return ToolResult.success({
        "results": rows,
        "no_relevant_evidence": unrelated,
        "note": ("The best match is weakly related — this question likely has "
                 "little to do with the recorded evidence. Do NOT run a deep "
                 "search for it; answer from the codebase or record new "
                 "evidence." if unrelated else None),
    })


# ── Deep path: evidence-gated answer with critique ────────────────────────────

async def ev_deep(args: dict, ctx: ToolContext) -> ToolResult:
    """Deep, evidence-gated answer for IMPORTANT questions.

    Runs the full pipeline: retrieve -> score sufficiency (100-pt rubric) ->
    verify claims against chunks -> cited answer + QC report. Use this for
    decisions and non-trivial answers, not for quick lookups (use ev_search).
    """
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    question = (args.get("question") or args.get("query") or "").strip()
    if not question:
        return ToolResult.failure("question is required")
    try:
        out = await _run_in_thread(lambda: ev.call("answer_research", question=question))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"deep evidence search failed: {e}")
    return ToolResult.success(out if isinstance(out, dict) else {"result": out})


# ── Evidence gates: verify a claim / score an evidence set ────────────────────

async def ev_verify(args: dict, ctx: ToolContext) -> ToolResult:
    """Rule-based check: does a chunk support a claim? (supported/not/unclear)."""
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call(
            "verify_claim", claim=args["claim"], chunk_id=args["chunk_id"]))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"verify_claim failed: {e}")
    return ToolResult.success(out)


async def ev_score(args: dict, ctx: ToolContext) -> ToolResult:
    """Score an evidence set against the 100-pt sufficiency rubric."""
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call(
            "score_evidence", question=args["question"],
            chunk_ids=args.get("chunk_ids", []),
            intent=args.get("intent", "content")))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"score_evidence failed: {e}")
    return ToolResult.success(out)


# ── Corpus readers (cheap, read-only) ─────────────────────────────────────────

async def _reader(name: str, args: dict, ctx: ToolContext) -> ToolResult:
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call(name, **args))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"{name} failed: {e}")
    return ToolResult.success(out)


async def ev_get_paper(args: dict, ctx: ToolContext) -> ToolResult:
    return await _reader("get_paper", {"paper_id": args["paper_id"]}, ctx)


async def ev_get_chunk(args: dict, ctx: ToolContext) -> ToolResult:
    return await _reader("get_chunk", {"chunk_id": args["chunk_id"]}, ctx)


async def ev_get_sections(args: dict, ctx: ToolContext) -> ToolResult:
    return await _reader("get_sections", {"paper_id": args["paper_id"]}, ctx)


async def ev_get_section(args: dict, ctx: ToolContext) -> ToolResult:
    return await _reader("get_section",
                         {"paper_id": args["paper_id"], "section_id": args["section_id"]}, ctx)


async def ev_get_references(args: dict, ctx: ToolContext) -> ToolResult:
    return await _reader("get_references", {"paper_id": args["paper_id"]}, ctx)


async def ev_expand(args: dict, ctx: ToolContext) -> ToolResult:
    return await _reader("expand_via_graph", {
        "chunk_id": args["chunk_id"],
        "relation": args.get("relation", "SHARES_TOPIC"),
        "limit": int(args.get("limit", 5))}, ctx)


async def ev_stats(args: dict, ctx: ToolContext) -> ToolResult:
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(ev.corpus_stats)
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"corpus_stats failed: {e}")
    return ToolResult.success(out)


# ── Ledger: record / lookup / audit / impact / export ─────────────────────────

async def ev_record(args: dict, ctx: ToolContext) -> ToolResult:
    """Record a decision + its evidence in the project ledger. MUTATES state."""
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    symbol = (args.get("symbol") or "").strip()
    decision = (args.get("decision") or "").strip()
    if not symbol or not decision:
        return ToolResult.failure("symbol and decision are required")
    evidence = _normalize_refs(args.get("evidence", []))
    try:
        out = await _run_in_thread(lambda: ev.call(
            "record_evidence", symbol=symbol, decision=decision,
            evidence=evidence,
            rationale=args.get("rationale", ""),
            depends_on=args.get("depends_on", [])))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"record_evidence failed: {e}")
    return ToolResult.success(out)


async def ev_lookup(args: dict, ctx: ToolContext) -> ToolResult:
    """Look up a stored decision record for a symbol (check this FIRST)."""
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call("lookup_evidence", symbol=args["symbol"]))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"lookup_evidence failed: {e}")
    return ToolResult.success(out)


async def ev_audit(args: dict, ctx: ToolContext) -> ToolResult:
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call("audit_evidence", scope=args.get("scope", "repo")))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"audit_evidence failed: {e}")
    return ToolResult.success(out)


async def ev_impact(args: dict, ctx: ToolContext) -> ToolResult:
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call(
            "impact_analysis", symbol_or_chunk=args["symbol_or_chunk"]))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"impact_analysis failed: {e}")
    return ToolResult.success(out)


async def ev_export(args: dict, ctx: ToolContext) -> ToolResult:
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call(
            "export_evidence", format=args.get("format", "markdown")))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"export_evidence failed: {e}")
    return ToolResult.success(out)


# ── External literature (network) ─────────────────────────────────────────────

async def ev_literature(args: dict, ctx: ToolContext) -> ToolResult:
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call(
            "search_literature", query=args["query"],
            intent=args.get("intent", "content"),
            limit=int(args.get("limit", 10))))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"search_literature failed: {e}")
    return ToolResult.success(out)


async def ev_citations(args: dict, ctx: ToolContext) -> ToolResult:
    ev = _ev(ctx)
    if ev is None:
        return _not_adopted(ctx)
    try:
        out = await _run_in_thread(lambda: ev.call(
            "expand_citations", doi_or_id=args["doi_or_id"],
            direction=args.get("direction", "citing"),
            limit=int(args.get("limit", 10))))
    except Exception as e:  # noqa: BLE001
        return ToolResult.failure(f"expand_citations failed: {e}")
    return ToolResult.success(out)


# ── Tool registration ─────────────────────────────────────────────────────────

def tools() -> list[Tool]:
    return [
        Tool("ev_search",
             "FAST evidence search over THIS project's corpus (hybrid retrieval + "
             "rerank). Cheap and quick. Returns citation-shaped chunks. If the "
             "corpus is empty or the best match is weakly related it sets "
             "no_relevant_evidence=true — in that case do NOT run a deep search "
             "for an unrelated question.",
             {"type": "object", "properties": {
                 "query": {"type": "string"},
                 "limit": {"type": "integer", "description": "max results (default 8)"}},
              "required": ["query"]},
             ev_search, Risk.READ),
        Tool("ev_deep",
             "DEEP evidence-gated answer for IMPORTANT questions / decisions: "
             "retrieve -> score sufficiency (100-pt rubric) -> verify claims -> "
             "cited answer + QC report. Slower than ev_search; use it when the "
             "answer matters, not for quick lookups.",
             {"type": "object", "properties": {
                 "question": {"type": "string"}},
              "required": ["question"]},
             ev_deep, Risk.READ),
        Tool("ev_verify",
             "Check whether a specific chunk supports a claim (supported / "
             "not_supported / unclear) with reasoning.",
             {"type": "object", "properties": {
                 "claim": {"type": "string"}, "chunk_id": {"type": "string"}},
              "required": ["claim", "chunk_id"]},
             ev_verify, Risk.READ),
        Tool("ev_score",
             "Score an evidence set against the 100-pt sufficiency rubric "
             "(sufficient / insufficient + breakdown).",
             {"type": "object", "properties": {
                 "question": {"type": "string"},
                 "chunk_ids": {"type": "array", "items": {"type": "string"}},
                 "intent": {"type": "string",
                            "enum": ["content", "bibliometric", "trend", "current_world"]}},
              "required": ["question", "chunk_ids"]},
             ev_score, Risk.READ),
        Tool("ev_get_paper", "Full metadata for a corpus paper (title, year, DOI, "
             "authors, abstract, section outline, references).",
             {"type": "object", "properties": {"paper_id": {"type": "string"}},
              "required": ["paper_id"]},
             ev_get_paper, Risk.READ),
        Tool("ev_get_chunk", "The FULL untruncated text of one chunk + neighbours.",
             {"type": "object", "properties": {"chunk_id": {"type": "string"}},
              "required": ["chunk_id"]},
             ev_get_chunk, Risk.READ),
        Tool("ev_get_sections", "A paper's sections in document order (heading, page, "
             "chunk_ids, token count).",
             {"type": "object", "properties": {"paper_id": {"type": "string"}},
              "required": ["paper_id"]},
             ev_get_sections, Risk.READ),
        Tool("ev_get_section", "One section as a single untruncated unit.",
             {"type": "object", "properties": {
                 "paper_id": {"type": "string"}, "section_id": {"type": "string"}},
              "required": ["paper_id", "section_id"]},
             ev_get_section, Risk.READ),
        Tool("ev_get_references", "A paper's reference list as individual entries.",
             {"type": "object", "properties": {"paper_id": {"type": "string"}},
              "required": ["paper_id"]},
             ev_get_references, Risk.READ),
        Tool("ev_expand", "Related chunks from OTHER papers via the knowledge graph "
             "(or text-nearest fallback).",
             {"type": "object", "properties": {
                 "chunk_id": {"type": "string"},
                 "relation": {"type": "string",
                              "enum": ["SHARES_TOPIC", "SHARES_METHOD", "CITED_BY", "CITES"]},
                 "limit": {"type": "integer"}},
              "required": ["chunk_id"]},
             ev_expand, Risk.READ),
        Tool("ev_stats", "Corpus statistics: paper/chunk counts, index presence.",
             {"type": "object", "properties": {}},
             ev_stats, Risk.READ),
        Tool("ev_record",
             "RECORD a decision + its evidence in this project's ledger. MUTATES "
             "state. Use for every non-trivial decision so it is traceable.",
             {"type": "object", "properties": {
                 "symbol": {"type": "string", "description": "what the decision is about"},
                 "decision": {"type": "string"},
                 "evidence": {"type": "array", "items": {"type": "string"}},
                 "rationale": {"type": "string"},
                 "depends_on": {"type": "array", "items": {"type": "string"}}},
              "required": ["symbol", "decision"]},
             ev_record, Risk.WRITE),
        Tool("ev_lookup",
             "Look up a stored decision record for a symbol. CHECK THIS FIRST "
             "before re-deciding something already decided.",
             {"type": "object", "properties": {"symbol": {"type": "string"}},
              "required": ["symbol"]},
             ev_lookup, Risk.READ),
        Tool("ev_audit", "Scan code fingerprints; list stale/orphaned evidence.",
             {"type": "object", "properties": {"scope": {"type": "string"}}},
             ev_audit, Risk.READ),
        Tool("ev_impact", "All OTHER decisions citing the same evidence (change "
             "propagation).",
             {"type": "object", "properties": {"symbol_or_chunk": {"type": "string"}},
              "required": ["symbol_or_chunk"]},
             ev_impact, Risk.READ),
        Tool("ev_export", "Render the whole ledger as markdown or json (read-only).",
             {"type": "object", "properties": {
                 "format": {"type": "string", "enum": ["markdown", "json"]}}},
             ev_export, Risk.READ),
        Tool("ev_literature",
             "Search OUTSIDE the corpus via OpenAlex/S2/Crossref (DOI/arXiv "
             "fast-path). Network tool: gated by the project's API allowlist.",
             {"type": "object", "properties": {
                 "query": {"type": "string"},
                 "intent": {"type": "string",
                            "enum": ["content", "bibliometric", "trend", "current_world"]},
                 "limit": {"type": "integer"}},
              "required": ["query"]},
             ev_literature, Risk.NET),
        Tool("ev_citations",
             "Forward/backward citations of a paper (OpenAlex + S2). Network "
             "tool: gated by the project's API allowlist.",
             {"type": "object", "properties": {
                 "doi_or_id": {"type": "string"},
                 "direction": {"type": "string", "enum": ["citing", "cited"]},
                 "limit": {"type": "integer"}},
              "required": ["doi_or_id"]},
             ev_citations, Risk.NET),
    ]
