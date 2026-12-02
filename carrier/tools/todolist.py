"""Todo-list tool: a small, durable task list the agent can maintain per project.

The list is stored in the project's key/value state (``ctx.store``), so it
survives across turns and sessions. It is pure internal bookkeeping — no
files, network, or exec — so it is gated as a plain READ (free inside the
project).
"""

from __future__ import annotations

import json
import time

from ..core.permissions import Risk
from .base import Tool, ToolContext, ToolResult

_KEY = "todolist"


def _load(ctx: ToolContext) -> list[dict]:
    if ctx.store is None:
        return []
    raw = ctx.store.get_kv(_KEY, "")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def _save(ctx: ToolContext, items: list[dict]) -> None:
    if ctx.store is not None:
        ctx.store.set_kv(_KEY, json.dumps(items))


def _render(items: list[dict]) -> str:
    if not items:
        return "(empty)"
    lines = []
    for it in items:
        mark = "x" if it.get("done") else " "
        lines.append(f"[{mark}] {it.get('text', '')}")
    return "\n".join(lines)


def todolist(args: dict, ctx: ToolContext) -> ToolResult:
    action = args.get("action", "list")
    items = _load(ctx)
    now = time.time()

    if action == "add":
        new = args.get("items")
        if isinstance(new, str):
            new = [new]
        if not new:
            return ToolResult.failure("action=add requires 'items' (a string or list of strings)")
        for text in new:
            text = str(text).strip()
            if not text:
                continue
            items.append({"text": text, "done": False, "created_at": now})
        _save(ctx, items)
        return ToolResult.success({
            "added": len(new), "count": len(items), "list": _render(items)})

    if action == "done":
        idx = args.get("index")
        if idx is None:
            return ToolResult.failure("action=done requires 'index' (0-based)")
        if not (0 <= int(idx) < len(items)):
            return ToolResult.failure(f"index {idx} out of range (0..{len(items) - 1})")
        items[int(idx)]["done"] = True
        _save(ctx, items)
        return ToolResult.success({"count": len(items), "list": _render(items)})

    if action == "remove":
        idx = args.get("index")
        if idx is None:
            return ToolResult.failure("action=remove requires 'index' (0-based)")
        if not (0 <= int(idx) < len(items)):
            return ToolResult.failure(f"index {idx} out of range (0..{len(items) - 1})")
        removed = items.pop(int(idx))
        _save(ctx, items)
        return ToolResult.success({"removed": removed.get("text"),
                                   "count": len(items), "list": _render(items)})

    if action == "clear":
        items = []
        _save(ctx, items)
        return ToolResult.success({"count": 0, "list": "(empty)"})

    if action == "list":
        done = sum(1 for it in items if it.get("done"))
        return ToolResult.success({
            "count": len(items), "done": done, "pending": len(items) - done,
            "list": _render(items)})

    return ToolResult.failure(f"unknown action {action!r} "
                              "(expected add|done|remove|list|clear)")


def tools() -> list[Tool]:
    return [
        Tool(
            "todolist",
            "Maintain a small durable todo list for this project: add items, "
            "mark one done, remove one, list, or clear. The list persists "
            "across turns (stored in project state).",
            {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["add", "done", "remove", "list", "clear"],
                        "description": "what to do (default: list)",
                    },
                    "items": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "for action=add: one or more task texts",
                    },
                    "index": {
                        "type": "integer",
                        "description": "for action=done|remove: 0-based item index",
                    },
                },
                "required": ["action"],
            },
            todolist,
            Risk.READ,
        ),
    ]
