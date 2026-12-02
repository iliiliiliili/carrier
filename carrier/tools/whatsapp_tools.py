"""WhatsApp tools — send a message to the user's phone (ledger: ``carrier.channels``).

Dispatches to the ``whatsapp`` worker (a Node/Baileys process) via the worker
supervisor. ``whatsapp_send`` lets the agent proactively message the user
(e.g. "I finished the build, here's the result") — distinct from the
out-of-band final-answer delivery the webapp does automatically.

Risk: ``net`` (it sends an outbound message to a phone number). The target
defaults to the configured number; an explicit ``to`` is allowed so the agent
can reach a different contact if the user asks.
"""

from __future__ import annotations

import inspect

from ..core.permissions import Risk
from .base import Tool, ToolContext, ToolResult


async def _wa(args: dict, ctx: ToolContext, method: str, params: dict) -> ToolResult:
    if ctx.workers is None:
        return ToolResult.failure(
            "no worker supervisor attached (whatsapp worker unavailable). "
            "Run via `carrier serve` / the web app with whatsapp enabled.")
    try:
        fn = getattr(ctx.workers, "call_async", None) or (
            lambda k, m, p=None, **kw: ctx.workers.call(k, m, p))
        out = fn("whatsapp", method, params)
        if inspect.isawaitable(out):
            out = await out
        return ToolResult.success(out)
    except Exception as e:  # noqa: BLE001 - worker RPC errors surfaced to the agent
        return ToolResult.failure(f"whatsapp worker error ({method}): {e}")


async def whatsapp_send(args: dict, ctx: ToolContext) -> ToolResult:
    """Send a WhatsApp message to the user (or an explicit number)."""
    text = (args.get("text") or "").strip()
    if not text:
        return ToolResult.failure("whatsapp_send requires a non-empty 'text'")
    to = args.get("to") or ""
    if not to:
        # fall back to the configured target number
        from ..core.config import GlobalConfig
        to = GlobalConfig.load().whatsapp_target or ""
    if not to:
        return ToolResult.failure(
            "no recipient: pass 'to' (a phone number) or configure "
            "whatsapp.target in ~/.carrier/config.yaml")
    return await _wa(args, ctx, "send", {"to": to, "text": text})


async def whatsapp_status(args: dict, ctx: ToolContext) -> ToolResult:
    """Report whether the WhatsApp worker is logged in."""
    return await _wa(args, ctx, "status", {})


def tools() -> list[Tool]:
    return [
        Tool(
            "whatsapp_send",
            "Send a WhatsApp message to the user's phone (or an explicit number "
            "via 'to'). Use to proactively notify the user of results or status.",
            {"type": "object", "properties": {
                "text": {"type": "string", "description": "the message to send"},
                "to": {"type": "string",
                       "description": "optional phone number; defaults to the "
                                      "configured whatsapp.target"},
            }, "required": ["text"]},
            whatsapp_send, Risk.NET),
        Tool(
            "whatsapp_status",
            "Check whether the WhatsApp worker is logged in (and which number).",
            {"type": "object", "properties": {}},
            whatsapp_status, Risk.READ),
    ]
