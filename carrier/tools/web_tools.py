"""Web tools — puppeteer-backed, headless by default (ledger: ``carrier_web``).

These dispatch to the ``puppeteer`` worker (a Node process) via the worker
supervisor. Non-allowlisted hosts are gated by the permission node (net risk).
Vision-in-the-loop (feeding screenshots to a vision model) is a later
extension; v1 screenshots are for the user/verification.
"""

from __future__ import annotations

from ..core.permissions import Risk
from .base import Tool, ToolContext, ToolResult


async def _web(args: dict, ctx: ToolContext, method: str) -> ToolResult:
    import inspect
    if ctx.workers is None:
        return ToolResult.failure("no worker supervisor attached (puppeteer worker unavailable)")
    try:
        # Async RPC so a slow browser op yields to the event loop (see dww._call).
        fn = getattr(ctx.workers, "call_async", None) or (
            lambda k, m, p=None, **kw: ctx.workers.call(k, m, p))
        out = fn("puppeteer", method, args)
        if inspect.isawaitable(out):
            out = await out
        return ToolResult.success(out)
    except Exception as e:  # noqa: BLE001 - worker RPC errors surfaced to the agent
        return ToolResult.failure(f"web worker error: {e}")


async def web_open(args, ctx):   return await _web(args, ctx, "open")
async def web_click(args, ctx):  return await _web(args, ctx, "click")
async def web_fill(args, ctx):   return await _web(args, ctx, "fill")
async def web_screenshot(args, ctx): return await _web(args, ctx, "screenshot")
async def web_eval(args, ctx):   return await _web(args, ctx, "eval")
async def web_wait(args, ctx):   return await _web(args, ctx, "wait")
async def web_close(args, ctx):  return await _web(args, ctx, "close")


def tools() -> list[Tool]:
    return [
        Tool("web_open", "Open a URL in the headless browser (gated by API allowlist for external hosts).",
             {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
             web_open, Risk.NET),
        Tool("web_click", "Click an element by CSS selector.",
             {"type": "object", "properties": {"selector": {"type": "string"}}, "required": ["selector"]},
             web_click, Risk.READ),
        Tool("web_fill", "Fill an input by CSS selector.",
             {"type": "object", "properties": {"selector": {"type": "string"}, "value": {"type": "string"}},
              "required": ["selector", "value"]},
             web_fill, Risk.READ),
        Tool("web_screenshot", "Capture a screenshot (returns data URI / path).",
             {"type": "object", "properties": {"full_page": {"type": "boolean"}}},
             web_screenshot, Risk.READ),
        Tool("web_eval", "Evaluate JS in the page and return the result.",
             {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]},
             web_eval, Risk.READ),
        Tool("web_wait", "Wait for a selector, text, or timeout.",
             {"type": "object", "properties": {
                 "selector": {"type": "string"}, "text": {"type": "string"},
                 "timeout_ms": {"type": "number"}}},
             web_wait, Risk.READ),
        Tool("web_close", "Close the browser session.",
             {"type": "object", "properties": {}}, web_close, Risk.READ),
    ]
