"""Carrier-tracked file change tracking (ledger: ``carrier.changes``).

Replaces the git-based accept/reject/undo flow with a self-contained
tracker that records every file modification made by the model's tools
(write_file, insert_after_line, replace_string, move_file, create_dir,
delete) and supports:

- ``pending()``            — list of un-kept changes
- ``keep(message)``        — accept all pending changes (clears the list)
- ``reject()``             — restore all pending files to their original state
- ``undo_last_keep()``     — restore the state to before the last keep
- ``history()``            — list of past keeps

Works regardless of git state, nested git repos, or changes outside the
project workspace. Storage is under ``~/.carrier/changes/<project_id>/``.
"""

from __future__ import annotations

import base64
import json
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

from ..core.config import carrier_home


# ── data model ────────────────────────────────────────────────────────────────

@dataclass
class FileChange:
    """One file modification made by the model."""
    path: str                          # absolute path
    op: str                            # "write" | "delete" | "move" | "create_dir"
    original_content: bytes | None     # content before the change (None = new file)
    original_exists: bool              # whether the file existed before
    session_id: str = ""
    timestamp: float = field(default_factory=time.time)
    # for "move" ops: the source path and its original content
    source_path: str | None = None
    source_original: bytes | None = None


@dataclass
class KeepRecord:
    """A snapshot saved at keep-time, enabling undo."""
    id: str
    message: str
    timestamp: float
    # path -> original content (bytes) or None (file was new, should be deleted on undo)
    snapshots: dict[str, bytes | None] = field(default_factory=dict)
    # paths that were created (should be deleted on undo)
    created_paths: list[str] = field(default_factory=list)
    # paths that were moved (source -> dest); on undo, restore source
    moves: list[dict[str, str]] = field(default_factory=list)


# ── storage helpers ───────────────────────────────────────────────────────────

def _b64e(data: bytes | None) -> str | None:
    return base64.b64encode(data).decode("ascii") if data is not None else None


def _b64d(s: str | None) -> bytes | None:
    return base64.b64decode(s.encode("ascii")) if s is not None else None


def _encode_change(c: FileChange) -> dict:
    d = asdict(c)
    d["original_content"] = _b64e(c.original_content)
    d["source_original"] = _b64e(c.source_original)
    return d


def _decode_change(d: dict) -> FileChange:
    d = dict(d)
    d["original_content"] = _b64d(d.get("original_content"))
    d["source_original"] = _b64d(d.get("source_original"))
    # tolerate unknown keys from older/newer versions
    known = {f.name for f in FileChange.__dataclass_fields__.values()}
    return FileChange(**{k: v for k, v in d.items() if k in known})


def _encode_keep(h: KeepRecord) -> dict:
    d = asdict(h)
    d["snapshots"] = {k: _b64e(v) for k, v in h.snapshots.items()}
    return d


def _decode_keep(d: dict) -> KeepRecord:
    d = dict(d)
    d["snapshots"] = {k: _b64d(v) for k, v in (d.get("snapshots") or {}).items()}
    known = {f.name for f in KeepRecord.__dataclass_fields__.values()}
    return KeepRecord(**{k: v for k, v in d.items() if k in known})


def _changes_dir(project_id: str) -> Path:
    d = carrier_home() / "changes" / project_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path(project_id: str) -> Path:
    return _changes_dir(project_id) / "state.json"


def _restore_content(dest: Path, data: bytes) -> None:
    """Restore a path from captured bytes.

    If ``data`` is a serialised directory tree (JSON with the ``__carrier_dir__``
    marker), recreate the tree; otherwise write it as a single file.
    """
    import json
    try:
        obj = json.loads(data.decode("utf-8"))
        if isinstance(obj, dict) and obj.get("__carrier_dir__") is True:
            tree = obj.get("tree", {})
            for rel, hexval in tree.items():
                fp = dest / rel
                if hexval is None:
                    fp.mkdir(parents=True, exist_ok=True)
                else:
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_bytes(bytes.fromhex(hexval))
            return
    except (ValueError, UnicodeDecodeError):
        pass
    # plain file content
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


# ── the tracker ───────────────────────────────────────────────────────────────

class ChangeTracker:
    """Per-project carrier change tracker.

    Thread-safe (uses a lock for state mutations). State is persisted to
    ``~/.carrier/changes/<project_id>/state.json`` so it survives restarts.
    """

    _instances: dict[tuple, "ChangeTracker"] = {}
    _lock = threading.Lock()

    @classmethod
    def get(cls, project_id: str) -> "ChangeTracker":
        # Key on (carrier_home, project_id) so a change of CARRIER_HOME (e.g.
        # between tests, or a different carrier install) yields a fresh tracker
        # instead of leaking state across homes.
        key = (str(carrier_home()), project_id)
        with cls._lock:
            if key not in cls._instances:
                cls._instances[key] = cls(project_id)
            return cls._instances[key]

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        self._mu = threading.Lock()
        self._pending: list[FileChange] = []
        self._history: list[KeepRecord] = []
        self._load()

    def reset(self) -> None:
        """Clear all tracked state (in-memory + on disk). For tests / fresh start."""
        with self._mu:
            self._pending.clear()
            self._history.clear()
            self._save()

    # -- persistence -----------------------------------------------------------
    def _load(self) -> None:
        p = _state_path(self.project_id)
        if not p.exists():
            return
        try:
            data = json.loads(p.read_text())
            self._pending = [
                _decode_change(c) for c in data.get("pending", [])
            ]
            self._history = [
                _decode_keep(h) for h in data.get("history", [])
            ]
        except Exception:
            pass

    def _save(self) -> None:
        p = _state_path(self.project_id)
        data = {
            "pending": [_encode_change(c) for c in self._pending],
            "history": [_encode_keep(h) for h in self._history],
        }
        p.write_text(json.dumps(data, indent=2))

    # -- recording changes -----------------------------------------------------
    def record_write(self, path: str, original_content: bytes | None,
                     original_exists: bool, session_id: str = "") -> None:
        """Record a file write (new or modified)."""
        with self._mu:
            # If this path is already pending, update the original (keep the
            # earliest original so reject restores the true pre-change state).
            for c in self._pending:
                if c.path == path:
                    return  # already recorded; keep the first original
            fc = FileChange(
                path=path,
                op="write",
                original_content=original_content,
                original_exists=original_exists,
                session_id=session_id,
            )
            self._pending.append(fc)
            self._save()

    def record_delete(self, path: str, original_content: bytes | None,
                      session_id: str = "") -> None:
        """Record a file deletion."""
        with self._mu:
            for c in self._pending:
                if c.path == path:
                    return
            fc = FileChange(
                path=path,
                op="delete",
                original_content=original_content,
                original_exists=True,
                session_id=session_id,
            )
            self._pending.append(fc)
            self._save()

    def record_move(self, dest: str, source: str,
                    source_original: bytes | None,
                    session_id: str = "") -> None:
        """Record a file move/rename (dest = new path, source = old path)."""
        with self._mu:
            for c in self._pending:
                if c.path == dest or c.source_path == source:
                    return
            fc = FileChange(
                path=dest,
                op="move",
                original_content=None,
                original_exists=False,
                session_id=session_id,
                source_path=source,
                source_original=source_original,
            )
            self._pending.append(fc)
            self._save()

    def record_create_dir(self, path: str, session_id: str = "") -> None:
        """Record a directory creation."""
        with self._mu:
            for c in self._pending:
                if c.path == path:
                    return
            fc = FileChange(
                path=path,
                op="create_dir",
                original_content=None,
                original_exists=False,
                session_id=session_id,
            )
            self._pending.append(fc)
            self._save()

    # -- pending ---------------------------------------------------------------
    def pending(self) -> list[dict[str, Any]]:
        """Return the list of pending changes (serialisable)."""
        with self._mu:
            out = []
            for c in self._pending:
                d = {
                    "path": c.path,
                    "op": c.op,
                    "original_exists": c.original_exists,
                    "session_id": c.session_id,
                    "timestamp": c.timestamp,
                }
                if c.source_path:
                    d["source_path"] = c.source_path
                out.append(d)
            return out

    def pending_count(self) -> int:
        with self._mu:
            return len(self._pending)

    # -- keep ------------------------------------------------------------------
    def keep(self, message: str = "carrier: accept changes") -> str:
        """Accept all pending changes. Returns the keep record id."""
        with self._mu:
            if not self._pending:
                return ""
            kid = f"keep-{uuid.uuid4().hex[:10]}"
            # Build a snapshot for undo: for each pending change, record what
            # the file looked like BEFORE the change (so undo can restore it).
            snapshots: dict[str, bytes | None] = {}
            created: list[str] = []
            moves: list[dict[str, str]] = []
            for c in self._pending:
                if c.op == "write":
                    if c.original_exists:
                        snapshots[c.path] = c.original_content
                    else:
                        created.append(c.path)
                elif c.op == "delete":
                    snapshots[c.path] = c.original_content
                elif c.op == "move":
                    if c.source_path:
                        moves.append({"source": c.source_path, "dest": c.path})
                    snapshots[c.path] = None  # dest was new
                    if c.source_original is not None:
                        snapshots[c.source_path] = c.source_original
                elif c.op == "create_dir":
                    created.append(c.path)
            rec = KeepRecord(
                id=kid,
                message=message,
                timestamp=time.time(),
                snapshots=snapshots,
                created_paths=created,
                moves=moves,
            )
            self._history.append(rec)
            self._pending.clear()
            self._save()
            return kid

    # -- reject ----------------------------------------------------------------
    def reject(self) -> int:
        """Restore all pending files to their original state. Returns count restored."""
        with self._mu:
            restored = 0
            for c in self._pending:
                try:
                    if c.op == "write":
                        p = Path(c.path)
                        if c.original_exists and c.original_content is not None:
                            p.parent.mkdir(parents=True, exist_ok=True)
                            p.write_bytes(c.original_content)
                        else:
                            # file was new; delete it
                            if p.exists():
                                if p.is_dir():
                                    shutil.rmtree(p)
                                else:
                                    p.unlink()
                        restored += 1
                    elif c.op == "delete":
                        p = Path(c.path)
                        if c.original_content is not None:
                            # Could be a file or a serialized directory tree.
                            _restore_content(p, c.original_content)
                        restored += 1
                    elif c.op == "move":
                        # restore: delete dest, restore source
                        dest = Path(c.path)
                        if dest.exists():
                            if dest.is_dir():
                                shutil.rmtree(dest)
                            else:
                                dest.unlink()
                        if c.source_path and c.source_original is not None:
                            src = Path(c.source_path)
                            _restore_content(src, c.source_original)
                        restored += 1
                    elif c.op == "create_dir":
                        p = Path(c.path)
                        if p.is_dir():
                            shutil.rmtree(p)
                        restored += 1
                except Exception:
                    pass
            self._pending.clear()
            self._save()
            return restored

    # -- undo ------------------------------------------------------------------
    def undo_last_keep(self) -> str:
        """Undo the last keep: restore the state to before that keep. Returns the keep id."""
        with self._mu:
            if not self._history:
                return ""
            rec = self._history.pop()
            # Restore each file to its pre-keep state
            for path, original in rec.snapshots.items():
                try:
                    p = Path(path)
                    if original is not None:
                        _restore_content(p, original)
                    else:
                        # file was created after the keep; delete it
                        if p.exists():
                            if p.is_dir():
                                shutil.rmtree(p)
                            else:
                                p.unlink()
                except Exception:
                    pass
            # Delete files that were created (not in snapshots)
            for path in rec.created_paths:
                try:
                    p = Path(path)
                    if p.exists():
                        if p.is_dir():
                            shutil.rmtree(p)
                        else:
                            p.unlink()
                except Exception:
                    pass
            # Restore moves: delete dest, restore source
            for mv in rec.moves:
                try:
                    dest = Path(mv["dest"])
                    if dest.exists():
                        if dest.is_dir():
                            shutil.rmtree(dest)
                        else:
                            dest.unlink()
                    src = Path(mv["source"])
                    # source content was saved in snapshots
                    if mv["source"] in rec.snapshots and rec.snapshots[mv["source"]] is not None:
                        _restore_content(src, rec.snapshots[mv["source"]])
                except Exception:
                    pass
            self._save()
            return rec.id

    # -- history ---------------------------------------------------------------
    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._mu:
            out = []
            for rec in self._history[-limit:]:
                out.append({
                    "id": rec.id,
                    "message": rec.message,
                    "timestamp": rec.timestamp,
                    "files_changed": len(rec.snapshots) + len(rec.created_paths),
                })
            return list(reversed(out))

    # -- diff (for UI) ----------------------------------------------------------
    def diff_file(self, path: str) -> str:
        """Generate a unified-diff-like view for one pending file."""
        p = Path(path)
        # Find the pending change for this path
        with self._mu:
            change = next((c for c in self._pending if c.path == path), None)
        if change is None:
            return f"# {path}\n\n# (no pending change for this file)"

        if change.op == "write":
            if change.original_exists and change.original_content is not None:
                old_lines = change.original_content.decode(errors="replace").splitlines()
            else:
                old_lines = []
            if p.exists():
                new_lines = p.read_text(errors="replace").splitlines()
            else:
                new_lines = []
            return _unified_diff(path, old_lines, new_lines)
        elif change.op == "delete":
            if change.original_content is not None:
                old_lines = change.original_content.decode(errors="replace").splitlines()
            else:
                old_lines = []
            return _unified_diff(path, old_lines, [])
        elif change.op == "move":
            src_lines = []
            if change.source_original is not None:
                src_lines = change.source_original.decode(errors="replace").splitlines()
            dest_lines = []
            if p.exists():
                dest_lines = p.read_text(errors="replace").splitlines()
            return (f"# moved from {change.source_path}\n"
                    + _unified_diff(path, src_lines, dest_lines))
        elif change.op == "create_dir":
            return f"# {path}\n\n# (directory created)"
        return f"# {path}\n\n# (no diff available)"

    def diff_stats(self) -> dict[str, int]:
        """Aggregate ``{additions, deletions, files}`` across all pending
        changes — the ``+N −M`` summary for a completed run's change chain.

        Reuses :meth:`diff_file` so the counts match exactly what the diff
        modal shows (a single source of truth). ``create_dir`` changes have
        no line diff and are counted in ``files`` only.
        """
        additions = deletions = files = 0
        for c in list(self._pending):
            files += 1
            try:
                diff = self.diff_file(c.path)
            except Exception:
                continue
            for line in diff.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    additions += 1
                elif line.startswith("-") and not line.startswith("---"):
                    deletions += 1
        return {"additions": additions, "deletions": deletions, "files": files}


def _unified_diff(path: str, old_lines: list[str], new_lines: list[str]) -> str:
    """Generate a simple unified diff (no external deps)."""
    import difflib
    diff = difflib.unified_diff(
        old_lines, new_lines,
        fromfile=f"a/{path}", tofile=f"b/{path}",
        lineterm="",
    )
    lines = list(diff)
    if not lines:
        return f"# {path}\n\n# (no changes)"
    return "\n".join(lines)


# ── convenience: record a change from a tool handler ─────────────────────────

def record_file_change(project_id: str, path: str, op: str,
                       original_content: bytes | None,
                       original_exists: bool,
                       session_id: str = "",
                       source_path: str | None = None,
                       source_original: bytes | None = None) -> None:
    """Record a file change in the project's tracker (called by fs tools)."""
    tracker = ChangeTracker.get(project_id)
    if op == "write":
        tracker.record_write(path, original_content, original_exists, session_id)
    elif op == "delete":
        tracker.record_delete(path, original_content, session_id)
    elif op == "move":
        tracker.record_move(path, source_path or "", source_original, session_id)
    elif op == "create_dir":
        tracker.record_create_dir(path, session_id)
