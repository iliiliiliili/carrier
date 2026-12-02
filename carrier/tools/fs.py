"""Filesystem tools (ledger: ``carrier.tools``).

vscode-like surface: read_file (line range), write_file, insert_after_line,
replace_string (exact match), move_file, create_dir, delete.
Risk classes are write/delete; the permission gate enforces the project-dir /
declared-surface boundary.

Every mutating tool records the pre-change file state in the carrier change
tracker (``carrier.projects.changes``) so the user can keep/reject/undo the
model's edits — independent of git.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..core.permissions import Risk
from ..core.remote import (RemoteError, RemoteTransport, active_remote,
                           remote_file_info, remote_insert_after_line,
                           remote_list_dir, remote_move_file, remote_read_file,
                           remote_replace_string, remote_resolve, remote_write_file,
                           remote_create_dir, remote_delete)
from ..projects.changes import record_file_change
from .base import Tool, ToolContext, ToolResult


def _safe(ctx: ToolContext, path: str) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else (Path(ctx.project.workspace) / p)


def _remote(ctx: ToolContext) -> RemoteTransport | None:
    """The project's remote transport, or None for a local project."""
    rc = active_remote(ctx.project)
    if rc is None:
        return None
    return RemoteTransport(rc)


def _rpath(ctx: ToolContext, path: str) -> str:
    """Resolve a tool path against the remote workspace."""
    return remote_resolve(active_remote(ctx.project), path)


def _read_bytes(p: Path) -> bytes | None:
    try:
        if p.is_file():
            return p.read_bytes()
    except OSError:
        pass
    return None


def _record(ctx: ToolContext, path: str, op: str,
            original: bytes | None, original_exists: bool,
            source_path: str | None = None,
            source_original: bytes | None = None) -> None:
    try:
        record_file_change(
            ctx.project.id, str(path), op,
            original, original_exists,
            session_id=ctx.session_id,
            source_path=source_path,
            source_original=source_original,
        )
    except Exception:
        pass  # tracking must never break the tool


def read_file(args: dict, ctx: ToolContext) -> ToolResult:
    t = _remote(ctx)
    if t is not None:
        try:
            return ToolResult.success(remote_read_file(
                t, _rpath(ctx, args["path"]),
                int(args.get("start_line", 1)), args.get("end_line")))
        except RemoteError as e:
            return ToolResult.failure(str(e))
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
    t = _remote(ctx)
    if t is not None:
        rp = _rpath(ctx, args["path"])
        original = _remote_read_bytes(t, rp)
        try:
            out = remote_write_file(t, rp, args.get("content", ""))
        except RemoteError as e:
            return ToolResult.failure(str(e))
        _record(ctx, rp, "write", original, original is not None)
        return ToolResult.success(out)
    p = _safe(ctx, args["path"])
    original = _read_bytes(p)
    original_exists = p.exists()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(args.get("content", ""))
    _record(ctx, p, "write", original, original_exists)
    return ToolResult.success({"path": str(p), "bytes": p.stat().st_size})


def insert_after_line(args: dict, ctx: ToolContext) -> ToolResult:
    t = _remote(ctx)
    if t is not None:
        rp = _rpath(ctx, args["path"])
        original = _remote_read_bytes(t, rp)
        try:
            out = remote_insert_after_line(t, rp, int(args.get("line", 0)),
                                           args.get("content", ""))
        except RemoteError as e:
            return ToolResult.failure(str(e))
        _record(ctx, rp, "write", original, original is not None)
        return ToolResult.success(out)
    p = _safe(ctx, args["path"])
    if not p.exists():
        return ToolResult.failure(f"no such file: {p}")
    original = _read_bytes(p)
    lines = p.read_text(errors="replace").splitlines(keepends=True)
    idx = max(0, int(args.get("line", 0)) - 1)  # insert after 1-based `line`
    text = args.get("content", "")
    if text and not text.endswith("\n"):
        text += "\n"
    lines[idx:idx] = [text]
    p.write_text("".join(lines))
    _record(ctx, p, "write", original, True)
    return ToolResult.success({"path": str(p), "inserted_after": idx, "lines": len(lines)})


def replace_string(args: dict, ctx: ToolContext) -> ToolResult:
    t = _remote(ctx)
    if t is not None:
        rp = _rpath(ctx, args["path"])
        original = _remote_read_bytes(t, rp)
        try:
            out = remote_replace_string(t, rp, args["old_string"],
                                        args.get("new_string", ""))
        except RemoteError as e:
            return ToolResult.failure(str(e))
        _record(ctx, rp, "write", original, original is not None)
        return ToolResult.success(out)
    p = _safe(ctx, args["path"])
    if not p.exists():
        return ToolResult.failure(f"no such file: {p}")
    original = _read_bytes(p)
    text = p.read_text(errors="replace")
    old, new = args["old_string"], args.get("new_string", "")
    count = text.count(old)
    if count == 0:
        return ToolResult.failure("old_string not found (must match exactly once)")
    if count > 1:
        return ToolResult.failure(f"old_string matches {count} times; provide more context")
    p.write_text(text.replace(old, new, 1))
    _record(ctx, p, "write", original, True)
    return ToolResult.success({"path": str(p), "replaced": 1})


def move_file(args: dict, ctx: ToolContext) -> ToolResult:
    t = _remote(ctx)
    if t is not None:
        src = _rpath(ctx, args["source"])
        dst = _rpath(ctx, args["destination"])
        source_original = _remote_read_bytes(t, src)
        try:
            out = remote_move_file(t, src, dst)
        except RemoteError as e:
            return ToolResult.failure(str(e))
        _record(ctx, dst, "move", None, False,
                source_path=src, source_original=source_original)
        return ToolResult.success(out)
    src = _safe(ctx, args["source"])
    dst = _safe(ctx, args["destination"])
    if not src.exists():
        return ToolResult.failure(f"no such file: {src}")
    source_original = _read_bytes(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    _record(ctx, dst, "move", None, False,
            source_path=str(src), source_original=source_original)
    return ToolResult.success({"from": str(src), "to": str(dst)})


def create_dir(args: dict, ctx: ToolContext) -> ToolResult:
    t = _remote(ctx)
    if t is not None:
        rp = _rpath(ctx, args["path"])
        existed = t.exists(rp)
        try:
            out = remote_create_dir(t, rp)
        except RemoteError as e:
            return ToolResult.failure(str(e))
        if not existed:
            _record(ctx, rp, "create_dir", None, False)
        return ToolResult.success(out)
    p = _safe(ctx, args["path"])
    existed = p.exists()
    p.mkdir(parents=True, exist_ok=True)
    if not existed:
        _record(ctx, p, "create_dir", None, False)
    return ToolResult.success({"path": str(p)})


def delete(args: dict, ctx: ToolContext) -> ToolResult:
    t = _remote(ctx)
    if t is not None:
        rp = _rpath(ctx, args["path"])
        original = _remote_read_bytes(t, rp)
        try:
            out = remote_delete(t, rp)
        except RemoteError as e:
            return ToolResult.failure(str(e))
        _record(ctx, rp, "delete", original, original is not None)
        return ToolResult.success(out)
    p = _safe(ctx, args["path"])
    if not p.exists():
        return ToolResult.failure(f"no such path: {p}")
    original = _read_bytes(p)
    if p.is_dir():
        import shutil
        # For a directory, capture the tree so reject can restore it.
        original = _dir_bytes(p)
        shutil.rmtree(p)
    else:
        p.unlink()
    _record(ctx, p, "delete", original, True)
    return ToolResult.success({"path": str(p), "deleted": True})


def _remote_read_bytes(t: RemoteTransport, path: str) -> bytes | None:
    """Best-effort read of a remote file's bytes (None if it doesn't exist)."""
    try:
        if t.is_file(path):
            return t.read(path)
    except RemoteError:
        pass
    return None


def _dir_bytes(root: Path) -> bytes:
    """Serialise a directory tree to bytes (path -> content) for restore."""
    import json
    tree: dict[str, bytes | None] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        for d in dirnames:
            tree[str(rel_dir / d)] = None
        for f in filenames:
            fp = Path(dirpath) / f
            try:
                tree[str(fp.relative_to(root))] = fp.read_bytes()
            except OSError:
                tree[str(fp.relative_to(root))] = None
    payload = {
        "__carrier_dir__": True,
        "tree": {k: (v.hex() if v is not None else None) for k, v in tree.items()},
    }
    return json.dumps(payload).encode()


_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__",
              ".evidence", ".pytest_cache", "dist", "build"}


def _human_size(n: int) -> str:
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def list_dir(args: dict, ctx: ToolContext) -> ToolResult:
    """List a directory (like ``ls -la``). Optional depth, max_entries, include_hidden."""
    t = _remote(ctx)
    if t is not None:
        rp = _rpath(ctx, args.get("path", ""))
        try:
            return ToolResult.success(remote_list_dir(
                t, rp, int(args.get("depth", 1)),
                int(args.get("max_entries", 200)),
                bool(args.get("include_hidden", False))))
        except RemoteError as e:
            return ToolResult.failure(str(e))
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
    t = _remote(ctx)
    if t is not None:
        rp = _rpath(ctx, args["path"])
        try:
            return ToolResult.success(remote_file_info(t, rp))
        except RemoteError as e:
            return ToolResult.failure(str(e))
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
              "required": ["path", "line"]},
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
        Tool("delete", "Delete a file or directory (recoverable via reject/undo).",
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
