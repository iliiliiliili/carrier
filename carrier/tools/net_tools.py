"""Network fetch tools (ledger: ``carrier_web``).

``fetch_batch`` fetches many URLs in PARALLEL with ``httpx.AsyncClient`` and
saves each response to a file in a per-run scratch dir (readable by all
agents). This is the fast path for crawling a site (e.g. a whole help/faq
section) instead of one ``dww_open``/``dww_capture`` round-trip per article.

Risk model: ``Risk.NET``. The permission gate infers the first URL's host as
the target (so the inline allow-once flow works); the handler then enforces
per-host — hosts that are allowlisted or explicitly granted are fetched, any
other host is SKIPPED (reported in the result) rather than failing the whole
batch.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from ..core.permissions import Risk
from .base import Tool, ToolContext, ToolResult

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower()
    except Exception:
        return url.lower()


def _strip_html(html: str) -> str:
    txt = _SCRIPT_RE.sub("", html)
    txt = _TAG_RE.sub(" ", txt)
    return re.sub(r"[ \t]+", " ", txt).strip()


def _net_ok(host: str, ctx: ToolContext) -> bool:
    """True if ``host`` is in the project allowlist OR has a NET grant."""
    allowlist = list(getattr(ctx.project, "allowed_apis", []) or [])
    # mirror permissions._in_allowlist semantics (incl. web:<domain>)
    from ..core.apicatalog import host_allowed, load_catalog
    if host_allowed(host, allowlist, load_catalog()):
        return True
    reg = ctx.registry
    if reg is not None and any(
        host == g.scope or host.endswith("." + g.scope)
        for g in reg.grants(Risk.NET)
    ):
        return True
    return False


async def fetch_batch(args: dict, ctx: ToolContext) -> ToolResult:
    import httpx

    urls = [u.strip() for u in (args.get("urls") or []) if isinstance(u, str) and u.strip()]
    if not urls:
        return ToolResult.failure("urls (list of URLs) is required")
    urls = urls[:200]
    what = args.get("what", "html")          # html | text
    timeout = float(args.get("timeout", 30))
    max_bytes = int(args.get("max_bytes", 1_500_000))
    headers = dict(args.get("headers") or {})
    headers.setdefault("User-Agent",
                       "Mozilla/5.0 (compatible; carrier-agent/1.0)")
    concurrency = max(1, min(int(args.get("concurrency", 12)), 32))
    follow = bool(args.get("follow_redirects", True))

    # Save into a per-run scratch dir (mounted read/write in the sandbox,
    # readable by all agents). Fall back to the workspace if no runner.
    out_dir: Path
    if ctx.runner is not None and hasattr(ctx.runner, "make_scratch"):
        out_dir = Path(ctx.runner.make_scratch(ctx.project, ctx.session_id))
    else:
        out_dir = Path(ctx.project.workspace) / "fetch" / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    sem = asyncio.Semaphore(concurrency)

    async def _one(client: httpx.AsyncClient, url: str, i: int) -> dict:
        host = _host(url)
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", host)[:60] or "host"
        ext = "txt" if what == "text" else "html"
        path = out_dir / f"{i:03d}_{safe}.{ext}"
        if not _net_ok(host, ctx):
            return {"url": url, "host": host, "skipped": True,
                    "reason": f"{host} not allowlisted/granted — skipped",
                    "status": None, "bytes": 0}
        async with sem:
            try:
                r = await client.get(url, headers=headers, follow_redirects=follow)
                raw = r.content[:max_bytes]
            except Exception as e:  # noqa: BLE001 - per-URL network errors
                return {"url": url, "host": host, "skipped": False,
                        "error": f"{type(e).__name__}: {e}", "status": None,
                        "bytes": 0}
        body = raw.decode("utf-8", errors="replace")
        if what == "text":
            body = _strip_html(body)
        try:
            path.write_text(body)
        except OSError as e:
            return {"url": url, "host": host, "skipped": False,
                    "status": r.status_code, "bytes": len(raw),
                    "error": f"write failed: {e}", "path": str(path)}
        return {"url": url, "host": host, "skipped": False,
                "status": r.status_code, "bytes": len(raw),
                "path": str(path), "preview": body[:300]}

    async with httpx.AsyncClient(timeout=timeout) as client:
        results = await asyncio.gather(*(_one(client, u, i) for i, u in enumerate(urls)))

    ok = [x for x in results if not x.get("skipped") and "error" not in x]
    skipped = [x for x in results if x.get("skipped")]
    failed = [x for x in results if not x.get("skipped") and "error" in x]
    return ToolResult.success({
        "out_dir": str(out_dir),
        "what": what,
        "total": len(results), "ok": len(ok),
        "skipped": len(skipped), "failed": len(failed),
        "results": results,
        "note": (f"{len(ok)} saved to {out_dir} (read via read_file). "
                 + (f"{len(skipped)} host(s) not allowlisted/granted (skipped). "
                    if skipped else "")
                 + (f"{len(failed)} failed." if failed else "")),
    })


def tools() -> list[Tool]:
    return [
        Tool("fetch_batch",
             "Fetch MANY URLs in parallel and save each to a file (fast crawling). "
             "Much faster than one dww_open/dww_capture per page. Returns per-URL "
             "status, byte size, and the saved path under a shared dir you can "
             "read_file. Hosts outside the allowlist/grants are skipped (reported), "
             "not fatal.",
             {"type": "object", "properties": {
                 "urls": {"type": "array", "items": {"type": "string"},
                          "description": "URLs to fetch (max 200)"},
                 "what": {"type": "string", "enum": ["html", "text"],
                          "description": "save raw HTML (default) or tag-stripped text"},
                 "headers": {"type": "object", "description": "extra request headers"},
                 "timeout": {"type": "number", "description": "per-request seconds (default 30)"},
                 "max_bytes": {"type": "number", "description": "per-response byte cap (default 1.5MB)"},
                 "concurrency": {"type": "integer", "description": "parallelism (default 12, max 32)"},
                 "follow_redirects": {"type": "boolean"}},
              "required": ["urls"]},
             fetch_batch, Risk.NET),
    ]
