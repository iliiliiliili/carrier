"""Filesystem tools (ledger: ``carrier.tools``).

vscode-like surface: read_file (line range), write_file, insert_after_line,
replace_string (exact match), move_file, create_dir, delete.
Risk classes are write/delete; the permission gate enforces the project-dir /
declared-surface boundary.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..core.permissions import Risk
from .base import Tool, ToolContext, ToolResult


def _safe(ctx: ToolContext, path: str) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else (Path(ctx.project.workspace) / p)


def read_file(args: dict, ctx: ToolContext) -> ToolResult:
    p = _safe(ctx, args["path"])
    if not p.exists() or not p.is_file():
        return ToolResult.failure(f"not a file: {p}")
    lines = p.read_text(errors="replace").splitlines(keepends=True)
    start = max(0, int(args.get("start_line", 1)) - 1)
    end = int(args.get("end_line", len(lines)))
    chunk = "".join(lines[start:end])
    return ToolResult.success({"path": str(p), "start_line": start + 1,
                               "end_line": start + len(lines[start:end]),
                               "content": chunk, "total_lines": len(lines)})


def write_file(args: dict, ctx: ToolContext) -> ToolResult:
    p = _safe(ctx, args["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(args.get("content", ""))
    return ToolResult.success({"path": str(p), "bytes": p.stat().st_size})


def insert_after_line(args: dict, ctx: ToolContext) -> ToolResult:
    p = _safe(ctx, args["path"])
    if not p.exists():
        return ToolResult.failure(f"no such file: {p}")
    lines = p.read_text(errors="replace").splitlines(keepends=True)
    idx = max(0, int(args.get("line", 0)) - 1)  # insert after 1-based `line`
    text = args.get("content", "")
    if text and not text.endswith("\n"):
        text += "\n"
    lines[idx:idx] = [text]
    p.write_text("".join(lines))
    return ToolResult.success({"path": str(p), "inserted_after": idx, "lines": len(lines)})


def replace_string(args: dict, ctx: ToolContext) -> ToolResult:
    p = _safe(ctx, args["path"])
    if not p.exists():
        return ToolResult.failure(f"no such file: {p}")
    text = p.read_text(errors="replace")
    old, new = args["old_string"], args.get("new_string", "")
    count = text.count(old)
    if count == 0:
        return ToolResult.failure("old_string not found (must match exactly once)")
    if count > 1:
        return ToolResult.failure(f"old_string matches {count} times; provide more context")
    p.write_text(text.replace(old, new, 1))
    return ToolResult.success({"path": str(p), "replaced": 1})


def move_file(args: dict, ctx: ToolContext) -> ToolResult:
    src = _safe(ctx, args["source"])
    dst = _safe(ctx, args["destination"])
    if not src.exists():
        return ToolResult.failure(f"no such file: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    return ToolResult.success({"from": str(src), "to": str(dst)})


def create_dir(args: dict, ctx: ToolContext) -> ToolResult:
    p = _safe(ctx, args["path"])
    p.mkdir(parents=True, exist_ok=True)
    return ToolResult.success({"path": str(p)})


def delete(args: dict, ctx: ToolContext) -> ToolResult:
    p = _safe(ctx, args["path"])
    if not p.exists():
        return ToolResult.failure(f"no such path: {p}")
    # Deletions inside the project stay recoverable via the accept flow /
    # quarantine (ledger: carrier.accept). Outside, the permission gate has
    # already required a grant.
    if p.is_dir():
        import shutil
        shutil.rmtree(p)
    else:
        p.unlink()
    return ToolResult.success({"path": str(p), "deleted": True})


_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__",
              ".evidence", ".pytest_cache", "dist", "build"}


def _human_size(n: int) -> str:
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def list_dir(args: dict, ctx: ToolContext) -> ToolResult:
    """List a directory (like ``ls -la``). Optional depth, max_entries, include_hidden."""
    p = _safe(ctx, args.get("path", ctx.project.workspace))
    if not p.is_dir():
        return ToolResult.failure(f"not a directory: {p}")
    depth = max(0, int(args.get("depth", 1)))
    max_entries = int(args.get("max_entries", 200))
    include_hidden = bool(args.get("include_hidden", False))

    entries: list[dict] = []

    def _walk(d: Path, cur_depth: int, prefix: str) -> bool:
        """Returns False when the entry cap is hit (stop walking)."""
        try:
            items = sorted(d.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        except (PermissionError, OSError) as e:
            return True
        for it in items:
            if not include_hidden and it.name.startswith(".") and cur_depth == 0:
                continue
            if it.name in _SKIP_DIRS:
                continue
            is_dir = it.is_dir()
            size = 0 if is_dir else (it.stat().st_size if it.is_file() else -1)
            entries.append({
                "name": it.name,
                "path": prefix + it.name,
                "is_dir": is_dir,
                "size": size,
            })
            if len(entries) >= max_entries:
                return False
            if is_dir and cur_depth < depth:
                if not _walk(it, cur_depth + 1, prefix + it.name + "/"):
                    return False
        return True

    truncated = not _walk(p, 0, "")
    return ToolResult.success({
        "path": str(p),
        "entries": entries,
        "total": len(entries),
        "truncated": truncated,
    })


def file_info(args: dict, ctx: ToolContext) -> ToolResult:
    """Metadata for a file or directory (like ``stat``)."""
    p = _safe(ctx, args["path"])
    if not p.exists():
        return ToolResult.failure(f"no such path: {p}")
    st = p.stat()
    import datetime
    info = {
        "path": str(p),
        "is_file": p.is_file(),
        "is_dir": p.is_dir(),
        "size": st.st_size,
        "modified": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
    }
    if p.is_dir():
        n_files, n_dirs = 0, 0
        for _root, dirs, files in os.walk(p):
            n_dirs += len(dirs)
            n_files += len(files)
        info["file_count"] = n_files
        info["dir_count"] = n_dirs
    return ToolResult.success(info)


def tools() -> list[Tool]:
    return [
        Tool("read_file", "Read a file, optionally a line range (1-based, inclusive).",
             {"type": "object", "properties": {
                 "path": {"type": "string"},
                 "start_line": {"type": "integer"},
                 "end_line": {"type": "integer"}},
              "required": ["path"]},
             read_file, Risk.READ),
        Tool("write_file", "Create or overwrite a file with the given content.",
             {"type": "object", "properties": {
                 "path": {"type": "string"}, "content": {"type": "string"}},
              "required": ["path", "content"]},
             write_file, Risk.WRITE),
        Tool("insert_after_line", "Insert text after a given (1-based) line number.",
             {"type": "object", "properties": {
                 "path": {"type": "string"}, "line": {"type": "integer"},
                 "content": {"type": "string"}},
              "required": ["path", "line", "content"]},
             insert_after_line, Risk.WRITE),
        Tool("replace_string", "Replace an exact unique string with another (vscode-like).",
             {"type": "object", "properties": {
                 "path": {"type": "string"}, "old_string": {"type": "string"},
                 "new_string": {"type": "string"}},
              "required": ["path", "old_string"]},
             replace_string, Risk.WRITE),
        Tool("move_file", "Move/rename a file or directory.",
             {"type": "object", "properties": {
                 "source": {"type": "string"}, "destination": {"type": "string"}},
              "required": ["source", "destination"]},
             move_file, Risk.WRITE),
        Tool("create_dir", "Create a directory (recursively).",
             {"type": "object", "properties": {"path": {"type": "string"}},
              "required": ["path"]},
             create_dir, Risk.WRITE),
        Tool("delete", "Delete a file or directory (recoverable via accept/quarantine inside the project).",
             {"type": "object", "properties": {"path": {"type": "string"}},
              "required": ["path"]},
             delete, Risk.DELETE),
        Tool("list_dir",
             "List a directory like `ls -la` (name, type, size). Depth >1 walks subdirectories. "
             "Skip .git/node_modules/.venv by default. Use this instead of `run` for trivial "
             "directory inspection.",
             {"type": "object", "properties": {
                 "path": {"type": "string",
                          "description": "directory to list (default: project workspace)"},
                 "depth": {"type": "integer", "description": "0 = just this dir, 1 = one level, etc."},
                 "max_entries": {"type": "integer", "description": "stop after this many entries"},
                 "include_hidden": {"type": "boolean",
                                    "description": "include dotfiles/dotdirs (default false)"}},
              "required": []},
             list_dir, Risk.READ),
        Tool("file_info",
             "Stat a file or directory (size, mtime, file/dir counts for a dir). "
             "Use this instead of `run` for trivial metadata questions.",
             {"type": "object", "properties": {"path": {"type": "string"}},
              "required": ["path"]},
             file_info, Risk.READ),
    ]
