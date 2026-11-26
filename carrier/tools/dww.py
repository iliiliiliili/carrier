"""Deep Web Walk (DWW) tools — long-lived browser sessions (ledger: ``carrier_web``).

A DWW walk is a **long-lived** browser session owned by the puppeteer worker.
It survives agent turns, offloads, and even process restarts (as long as the
worker is alive). The agent drives it with:

- ``dww_open``       — start a walk at a URL
- ``dww_go``         — navigate within the walk
- ``dww_status``     — live status (page, waiting, schedules, counts, next reload)
- ``dww_capture``    — extract html / selectors / regex / text / links / json
- ``dww_net``        — read the network / console log
- ``dww_navigations``— read the navigation log
- ``dww_js``         — evaluate JS in the page (optional wait-until-truthy)
- ``dww_screenshot`` — capture a screenshot (returns path)
- ``dww_watch``      — set a waiting condition (selector / text / js / url / response)
                       — the worker keeps polling in the background
- ``dww_schedule``   — set a reload / goto schedule (interval or exponential backoff)
- ``dww_unschedule`` — clear all schedules
- ``dww_exit``       — close the walk (terminate mode)
- ``dww_sessions``   — list active walks

The walk_id is optional in every call: if exactly one walk is active the
worker resolves it automatically. When multiple walks are active the agent
must pass ``walk_id`` explicitly (it is returned by ``dww_open``).

Risk model: ``dww_open`` and ``dww_go`` are ``Risk.NET`` with the URL's host
as target (gated by the project's ``allowed_apis``). All other ``dww_*``
calls are ``Risk.READ`` (they only read state from an already-opened walk —
the network access was authorised at open / go time).
"""

from __future__ import annotations

import inspect
from urllib.parse import urlparse

from ..core.permissions import Risk
from .base import Tool, ToolContext, ToolResult


async def _call(ctx: ToolContext, method: str, params: dict) -> ToolResult:
    if ctx.workers is None:
        return ToolResult.failure(
            "no worker supervisor attached (puppeteer worker unavailable). "
            "Run via `carrier serve` or ensure workers are wired.")
    try:
        # Prefer the async RPC (httpx.AsyncClient) so a slow puppeteer
        # operation yields to the event loop — the UI + other runs keep
        # streaming instead of the whole process freezing. Fall back to the
        # sync call() for fakes/tests that only implement it.
        fn = getattr(ctx.workers, "call_async", None) or (
            lambda k, m, p=None, **kw: ctx.workers.call(k, m, p))
        out = fn("puppeteer", method, params)
        if inspect.isawaitable(out):
            out = await out
        return ToolResult.success(out)
    except Exception as e:
        return ToolResult.failure(f"DWW worker error ({method}): {e}")


def _host(url: str) -> str:
    try:
        return urlparse(url).netloc
    except Exception:
        return url


# ── handlers ─────────────────────────────────────────────────────────────────

async def dww_open(args: dict, ctx: ToolContext) -> ToolResult:
    return await _call(ctx, "dww_open", {
        "url": args["url"],
        "walk_id": args.get("walk_id"),
    })


async def dww_go(args: dict, ctx: ToolContext) -> ToolResult:
    return await _call(ctx, "dww_go", {
        "url": args["url"],
        "walk_id": args.get("walk_id"),
    })


async def dww_status(args: dict, ctx: ToolContext) -> ToolResult:
    return await _call(ctx, "dww_status", {"walk_id": args.get("walk_id")})


async def dww_sessions(args: dict, ctx: ToolContext) -> ToolResult:
    return await _call(ctx, "dww_sessions", {})


async def dww_capture(args: dict, ctx: ToolContext) -> ToolResult:
    p = {"walk_id": args.get("walk_id"), "what": args.get("what", "html")}
    for k in ("selector", "selectors", "pattern", "flags", "text",
              "keys", "expression", "limit", "max_items"):
        if args.get(k) is not None:
            p[k] = args[k]
    return await _call(ctx, "dww_capture", p)


async def dww_net(args: dict, ctx: ToolContext) -> ToolResult:
    p = {"walk_id": args.get("walk_id"), "kind": args.get("kind", "requests")}
    for k in ("filter", "since", "limit"):
        if args.get(k) is not None:
            p[k] = args[k]
    return await _call(ctx, "dww_net", p)


async def dww_navigations(args: dict, ctx: ToolContext) -> ToolResult:
    p = {"walk_id": args.get("walk_id")}
    for k in ("since", "pattern", "limit"):
        if args.get(k) is not None:
            p[k] = args[k]
    return await _call(ctx, "dww_navigations", p)


async def dww_js(args: dict, ctx: ToolContext) -> ToolResult:
    p = {"walk_id": args.get("walk_id"), "code": args["code"]}
    if args.get("wait"):
        p["wait"] = True
    if args.get("wait_ms"):
        p["wait_ms"] = args["wait_ms"]
    return await _call(ctx, "dww_js", p)


async def dww_screenshot(args: dict, ctx: ToolContext) -> ToolResult:
    return await _call(ctx, "dww_screenshot", {
        "walk_id": args.get("walk_id"),
        "full_page": args.get("full_page", False),
    })


async def dww_watch(args: dict, ctx: ToolContext) -> ToolResult:
    p = {"walk_id": args.get("walk_id"), "what": args.get("what", "selector")}
    for k in ("value", "selector", "text", "expression", "timeout_ms", "poll_ms", "desc"):
        if args.get(k) is not None:
            p[k] = args[k]
    return await _call(ctx, "dww_watch", p)


async def dww_schedule(args: dict, ctx: ToolContext) -> ToolResult:
    p = {"walk_id": args.get("walk_id"), "kind": args.get("kind", "interval"),
         "base_ms": args.get("base_ms", 5000), "action": args.get("action", "reload")}
    for k in ("url", "repeat", "max_ms"):
        if args.get(k) is not None:
            p[k] = args[k]
    return await _call(ctx, "dww_schedule", p)


async def dww_unschedule(args: dict, ctx: ToolContext) -> ToolResult:
    return await _call(ctx, "dww_unschedule", {"walk_id": args.get("walk_id")})


async def dww_exit(args: dict, ctx: ToolContext) -> ToolResult:
    return await _call(ctx, "dww_exit", {"walk_id": args.get("walk_id")})


# ── tool registry ────────────────────────────────────────────────────────────

_WALK_ID = {"type": "string", "description": "walk_id (optional; required when multiple walks are active)"}


def tools() -> list[Tool]:
    return [
        Tool("dww_open",
             "Open a Deep Web Walk (DWW): a long-lived browser session that "
             "survives agent turns and offloads. Start here before any other "
             "dww_* call. Returns walk_id, page title, and HTTP status.",
             {"type": "object", "properties": {
                 "url": {"type": "string"},
                 "walk_id": _WALK_ID},
              "required": ["url"]},
             dww_open, Risk.NET),

        Tool("dww_go",
             "Navigate the active DWW walk to a new URL (same browser context, "
             "cookies and JS state preserved).",
             {"type": "object", "properties": {
                 "url": {"type": "string"},
                 "walk_id": _WALK_ID},
              "required": ["url"]},
             dww_go, Risk.NET),

        Tool("dww_status",
             "Get the live status of a DWW walk: current page (URL, title), "
             "what it is waiting for, active schedules with next-reload time, "
             "log counts, and idle-for time. Poll this between actions to see "
             "if a watch fired or a schedule advanced.",
             {"type": "object", "properties": {"walk_id": _WALK_ID}},
             dww_status, Risk.READ),

        Tool("dww_sessions",
             "List all active DWW walk ids. Use to re-attach after offload or "
             "to find a forgotten walk_id.",
             {"type": "object", "properties": {}},
             dww_sessions, Risk.READ),

        Tool("dww_capture",
             "Extract data from the current page of a DWW walk. "
             "what=html: raw HTML (truncated); "
             "what=selectors: elements matching a CSS selector (text, href, tag); "
             "what=regex: regex matches on visible text; "
             "what=text: innerText; "
             "what=links: all external <a href> links; "
             "what=json: object by keys (data-field/data-*/id/.class) or custom JS expression.",
             {"type": "object", "properties": {
                 "walk_id": _WALK_ID,
                 "what": {"type": "string",
                          "enum": ["html", "selectors", "regex", "text", "links", "json"]},
                 "selector": {"type": "string",
                              "description": "CSS selector (what=selectors)"},
                 "pattern": {"type": "string",
                             "description": "regex pattern (what=regex)"},
                 "flags": {"type": "string", "description": "regex flags (what=regex)"},
                 "keys": {"type": "array", "items": {"type": "string"},
                          "description": "field names (what=json)"},
                 "expression": {"type": "string",
                                "description": "JS expression returning an object (what=json)"},
                 "limit": {"type": "number", "description": "max chars/bytes (what=html|text)"},
                 "max_items": {"type": "number", "description": "max items (selectors/regex/links)"},
              }, "required": ["what"]},
             dww_capture, Risk.READ),

        Tool("dww_net",
             "Read the network or console log of a DWW walk. "
             "kind=requests: HTTP requests (method, url); "
             "kind=responses: HTTP responses (status, url, type, content-type); "
             "kind=console: page console.log / pageerror messages.",
             {"type": "object", "properties": {
                 "walk_id": _WALK_ID,
                 "kind": {"type": "string", "enum": ["requests", "responses", "console"]},
                 "filter": {"type": "string",
                            "description": "substring filter on url/text"},
                 "since": {"type": "number",
                           "description": "only entries since this epoch-ms"},
                 "limit": {"type": "number"},
              }, "required": ["kind"]},
             dww_net, Risk.READ),

        Tool("dww_navigations",
             "Read the navigation log of a DWW walk (every page change, with "
             "from/to URLs and trigger). Callback equivalent: poll this to "
             "detect when the page has navigated.",
             {"type": "object", "properties": {
                 "walk_id": _WALK_ID,
                 "since": {"type": "number"},
                 "pattern": {"type": "string",
                             "description": "filter target URL by substring"},
                 "limit": {"type": "number"}},
              },
             dww_navigations, Risk.READ),

        Tool("dww_js",
             "Evaluate JavaScript in the DWW walk's page and return the result "
             "(must be JSON-serializable). Set wait=true to poll until the "
             "expression is truthy (up to wait_ms).",
             {"type": "object", "properties": {
                 "walk_id": _WALK_ID,
                 "code": {"type": "string"},
                 "wait": {"type": "boolean",
                          "description": "poll until truthy"},
                 "wait_ms": {"type": "number"}},
              "required": ["code"]},
             dww_js, Risk.READ),

        Tool("dww_screenshot",
             "Capture a screenshot of the DWW walk's page. Returns a file path "
             "on the carrier host.",
             {"type": "object", "properties": {
                 "walk_id": _WALK_ID,
                 "full_page": {"type": "boolean"}},
             },
             dww_screenshot, Risk.READ),

        Tool("dww_watch",
             "Set up a background wait condition in the DWW walk. The worker "
             "keeps polling in the background while you (or the agent) do "
             "other things or are offloaded. Poll dww_status to check if it "
             "fired. what=selector: wait for a CSS selector to appear; "
             "what=text: wait for text to appear in the body; "
             "what=js: wait for a JS expression to be truthy; "
             "what=url: wait for the URL to contain a substring; "
             "what=response: wait for a network response whose URL contains a "
             "substring (e.g. an API endpoint).",
             {"type": "object", "properties": {
                 "walk_id": _WALK_ID,
                 "what": {"type": "string",
                          "enum": ["selector", "text", "js", "url", "response"]},
                 "value": {"type": "string",
                           "description": "the value to wait for (selector / text / substring / JS expression)"},
                 "timeout_ms": {"type": "number"},
                 "poll_ms": {"type": "number"},
                 "desc": {"type": "string",
                          "description": "human-readable description (shown in dww_status)"}},
              "required": ["what", "value"]},
             dww_watch, Risk.READ),

        Tool("dww_schedule",
             "Set up a background reload / goto / js schedule in the DWW walk. "
             "kind=interval: fire every base_ms. "
             "kind=exponential: fire at base_ms, 2×base_ms, 4×base_ms, … "
             "(optionally capped at max_ms, optionally limited to repeat times). "
             "action=reload (default) | goto (requires url) | js (url is the "
             "JS code). The schedule runs in the worker regardless of agent "
             "state — poll dww_status to see progress.",
             {"type": "object", "properties": {
                 "walk_id": _WALK_ID,
                 "kind": {"type": "string", "enum": ["interval", "exponential"]},
                 "base_ms": {"type": "number"},
                 "action": {"type": "string", "enum": ["reload", "goto", "js"]},
                 "url": {"type": "string",
                         "description": "target URL (goto) or JS code (js)"},
                 "repeat": {"type": "number",
                            "description": "max fires (default: unlimited)"},
                 "max_ms": {"type": "number",
                            "description": "cap for exponential backoff"}},
              "required": ["base_ms"]},
             dww_schedule, Risk.READ),

        Tool("dww_unschedule",
             "Clear all schedules in the DWW walk.",
             {"type": "object", "properties": {"walk_id": _WALK_ID}},
             dww_unschedule, Risk.READ),

        Tool("dww_exit",
             "Close and release a DWW walk (terminate mode: the browser page "
             "is closed and the walk state is discarded). Use when the walk "
             "is done and you do not need to resume it.",
             {"type": "object", "properties": {"walk_id": _WALK_ID}},
             dww_exit, Risk.READ),
    ]

