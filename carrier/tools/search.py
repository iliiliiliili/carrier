"""Search tools: grep (regex), glob, web (DuckDuckGo), papers (OpenAlex),
and evidence-backed semantic search.

``semantic_search`` is only active for projects that adopted the evidence MCP
(ledger: ``carrier.projects``); for others it returns a clear not-available
result. Web + paper search are network tools (Risk.NET) and are gated by the
project's API allowlist — the host must appear in ``allowed_apis``.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from pathlib import Path

from ..core.permissions import Risk
from ..core.remote import RemoteError, active_remote, remote_resolve
from .base import Tool, ToolContext, ToolResult

_MAX_RESULTS = 200


def _remote_grep(ctx: ToolContext, args: dict) -> ToolResult:
    """grep over a remote host: run ``grep -rn`` via ssh and parse the output."""
    from ..core.remote import RemoteTransport
    rc = ctx.project.remote_config
    t = RemoteTransport(rc)
    root = remote_resolve(rc, args.get("path", ""))
    pattern = args["pattern"]
    include = args.get("include")
    max_results = int(args.get("max_results", _MAX_RESULTS))
    # Build a remote grep command. Use -I (skip binaries), -n (line numbers).
    # include -> --include=<glob>
    inc = f" --include={include}" if include else ""
    # Quote the pattern for the remote shell (single-quote, escape embedded ').
    def _q(s: str) -> str:
        return "'" + str(s).replace("'", "'\"'\"'") + "'"
    cmd = (f"grep -rnI{inc} {_q(pattern)} {_q(root)} 2>/dev/null | head -n {max_results * 3}")
    try:
        cp = t._ssh(cmd)
    except RemoteError as e:
        # grep exits 1 when there are no matches — that's an empty result, not
        # an error. Only surface a real failure (exit 2 = bad usage / no dir).
        if "exit 1" in str(e):
            return ToolResult.success({"matches": [], "truncated": False})
        return ToolResult.failure(str(e))
    matches = []
    truncated = False
    for line in cp.stdout.decode(errors="replace").splitlines():
        # format: <path>:<lineno>:<text>
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        fpath, lineno, text = parts
        try:
            rel = os.path.relpath(fpath, root)
        except ValueError:
            rel = fpath
        matches.append({"path": rel, "line": int(lineno) if lineno.isdigit() else 0,
                        "text": text.strip()[:300]})
        if len(matches) >= max_results:
            truncated = True
            break
    return ToolResult.success({"matches": matches, "truncated": truncated})


def grep(args: dict, ctx: ToolContext) -> ToolResult:
    if active_remote(ctx.project) is not None:
        return _remote_grep(ctx, args)
    root = Path(args.get("path", ctx.project.workspace)).expanduser()
    if not root.exists():
        return ToolResult.failure(f"no such path: {root}")
    pattern = re.compile(args["pattern"], re.IGNORECASE if args.get("ignore_case", True) else 0)
    include = args.get("include")          # glob, e.g. "**/*.py"
    max_results = int(args.get("max_results", _MAX_RESULTS))
    matches = []
    for dirpath, dirnames, filenames in os.walk(root):
        # skip VCS + heavy dirs
        dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules", ".venv", "venv", "__pycache__")]
        for fn in filenames:
            if include and not _match_include(Path(dirpath) / fn, root, include):
                continue
            fp = Path(dirpath) / fn
            try:
                if fp.stat().st_size > 1_000_000:
                    continue
                for i, line in enumerate(fp.read_text(errors="ignore").splitlines(), 1):
                    if pattern.search(line):
                        matches.append({"path": str(fp.relative_to(root)), "line": i, "text": line.strip()[:300]})
                        if len(matches) >= max_results:
                            return ToolResult.success({"matches": matches, "truncated": True})
            except (OSError, UnicodeDecodeError):
                continue
    return ToolResult.success({"matches": matches, "truncated": False})


def _match_include(fp: Path, root: Path, include: str) -> bool:
    rel = str(fp.relative_to(root))
    base = include.lstrip("*").lstrip("/")
    return fnmatch.fnmatch(str(fp.name), include) or fnmatch.fnmatch(rel, include) or str(fp.name).endswith(base.lstrip("*"))


def glob(args: dict, ctx: ToolContext) -> ToolResult:
    if active_remote(ctx.project) is not None:
        from ..core.remote import RemoteTransport, remote_resolve
        rc = ctx.project.remote_config
        t = RemoteTransport(rc)
        root = remote_resolve(rc, args.get("path", ""))
        pattern = args["pattern"]
        def _q(s: str) -> str:
            return "'" + str(s).replace("'", "'\"'\"'") + "'"
        cmd = (f"find {_q(root)} -type f -name {_q(pattern)} 2>/dev/null | head -n 1000")
        try:
            cp = t._ssh(cmd)
        except RemoteError as e:
            return ToolResult.failure(str(e))
        files = [ln.strip() for ln in cp.stdout.decode(errors="replace").splitlines() if ln.strip()]
        return ToolResult.success({"files": sorted(files)[:1000]})
    root = Path(args.get("path", ctx.project.workspace)).expanduser()
    pattern = args["pattern"]
    files = [str(p.relative_to(root)) for p in root.glob(pattern) if p.is_file()]
    return ToolResult.success({"files": sorted(files)[:1000]})


# ── web search (DuckDuckGo) ─────────────────────────────────────────────────

_DDG_HOSTS = ("duckduckgo.com", "ddg.com")


def web_search(args: dict, ctx: ToolContext) -> ToolResult:
    """DuckDuckGo web search (no API key). Hosts gated by the allowlist."""
    query = (args.get("query") or "").strip()
    if not query:
        return ToolResult.failure("query is required")
    max_results = max(1, min(int(args.get("max_results", 8)), 25))
    try:
        from ddgs import DDGS
    except ImportError:
        return ToolResult.failure(
            "ddgs is not installed in this environment (pip install ddgs)")
    try:
        with DDGS(timeout=int(args.get("timeout", 20))) as ddgs:
            rows = list(ddgs.text(query, max_results=max_results))
    except Exception as e:  # noqa: BLE001 - network/library errors to the agent
        return ToolResult.failure(f"web search failed: {e}. "
                                  "Check connectivity or retry later.")
    results = [
        {"title": r.get("title"), "url": r.get("href") or r.get("url"),
         "snippet": (r.get("body") or r.get("snippet") or "")[:400]}
        for r in rows if (r.get("href") or r.get("url"))
    ]
    if not results:
        return ToolResult.success({"results": [],
                                   "note": "no results; try a broader query"})
    return ToolResult.success({"query": query, "results": results})


# ── paper search (OpenAlex, no API key) ─────────────────────────────────────

_OPENALEX = "https://api.openalex.org"
_MAILTO = os.environ.get("CARRIER_OPENALEX_MAILTO", "")
_SORTS = {"content": None, "most_cited": "cited_by_count:desc",
          "newest": "publication_date:desc"}


def _openalex_norm(w: dict) -> dict:
    authors = [a.get("author", {}).get("display_name")
               for a in w.get("authorships", [])]
    authors = [a for a in authors if a]
    year = w.get("publication_year")
    if year is None and w.get("from_publication_date"):
        year = int(str(w["from_publication_date"])[:4])
    oa = w.get("open_access") or {}
    inv = w.get("abstract_inverted_index") or {}
    abstract = ""
    if inv:
        pos = sorted((i, word) for word, idxs in inv.items() for i in idxs)
        abstract = " ".join(wd for _, wd in pos)[:600]
    return {"title": w.get("title") or w.get("display_name") or "",
            "year": year,
            "authors": authors[:8],
            "doi": w.get("doi"),
            "cited_by_count": w.get("cited_by_count", 0),
            "pdf_url": oa.get("pdf_url"),
            "abstract": abstract}


def paper_search(args: dict, ctx: ToolContext) -> ToolResult:
    """Search scholarly works on OpenAlex (no API key, polite pool).

    ``intent``: ``content`` (best match, default) | ``most_cited`` |
    ``newest``. Returns normalized records: title, year, authors, doi,
    cited_by_count, pdf_url, abstract (truncated).
    """
    import httpx
    query = (args.get("query") or "").strip()
    if not query:
        return ToolResult.failure("query is required")
    intent = args.get("intent", "content")
    sort = _SORTS.get(intent, None)
    limit = max(1, min(int(args.get("limit", 10)), 25))
    params: dict = {"search": query, "per-page": limit}
    if sort:
        params["sort"] = sort
    if _MAILTO:
        params["mailto"] = _MAILTO
    try:
        with httpx.Client(timeout=int(args.get("timeout", 30))) as client:
            r = client.get(_OPENALEX + "/works", params=params)
            r.raise_for_status()
            works = r.json().get("results", [])
    except (httpx.HTTPError, json.JSONDecodeError) as e:
        return ToolResult.failure(f"paper search failed: {e}. "
                                  "Check connectivity or retry later.")
    return ToolResult.success({"query": query, "intent": intent,
                               "results": [_openalex_norm(w) for w in works]})


async def semantic_search(args: dict, ctx: ToolContext) -> ToolResult:
    """Backward-compat alias for ev_search (in-process evidence toolset)."""
    from .evidence import ev_search
    return await ev_search(args, ctx)


def tools() -> list[Tool]:
    return [
        Tool("web_search",
             "Web search via DuckDuckGo (no API key). Returns titles, URLs, snippets. "
             "Network tool: gated by the project's API allowlist.",
             {"type": "object", "properties": {
                 "query": {"type": "string"},
                 "max_results": {"type": "integer", "description": "default 8, max 25"}},
              "required": ["query"]},
             web_search, Risk.NET),
        Tool("paper_search",
             "Scholarly paper search via OpenAlex (no API key). "
             "Returns title, year, authors, doi, cited_by_count, pdf_url, abstract. "
             "Network tool: gated by the project's API allowlist.",
             {"type": "object", "properties": {
                 "query": {"type": "string"},
                 "intent": {"type": "string",
                            "enum": ["content", "most_cited", "newest"],
                            "description": "content (default) | most_cited | newest"},
                 "limit": {"type": "integer", "description": "default 10, max 25"}},
              "required": ["query"]},
             paper_search, Risk.NET),
        Tool("grep", "Regex search across project files (ripgrep-like, ignores .git/node_modules).",
             {"type": "object", "properties": {
                 "pattern": {"type": "string"},
                 "path": {"type": "string", "description": "subdir to search (default project root)"},
                 "include": {"type": "string", "description": "glob filter, e.g. *.py"},
                 "max_results": {"type": "integer"}},
              "required": ["pattern"]},
             grep, Risk.READ),
        Tool("glob", "List files matching a glob pattern.",
             {"type": "object", "properties": {"pattern": {"type": "string"},
              "path": {"type": "string"}}, "required": ["pattern"]},
             glob, Risk.READ),
        Tool("semantic_search", "Evidence semantic search over the project corpus (alias for ev_search; requires evidence_mcp).",
             {"type": "object", "properties": {
                 "query": {"type": "string"},
                 "limit": {"type": "integer", "description": "max results (default 8)"}},
              "required": ["query"]},
             semantic_search, Risk.READ),
    ]
