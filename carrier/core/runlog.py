"""Durable per-run step log (ledger: ``carrier.core``, ``carrier_web``).

Each run's progress events (tool_start / tool_done / thinking / assistant_text /
loop_autoavoid / …) are appended to a JSONL file **as they happen**, so they
survive a service restart. The web UI uses this for:

- **Replay** after a page reload (when the in-memory buffer is gone).
- **Orphan recovery** at startup: a run that was in flight when the service
  restarted has its steps persisted to the chat instead of being lost.

The file is deleted (``finalize``) once the steps are safely written to the
chat transcript, so it doesn't accumulate.

Location: ``~/.carrier/runs/<session_id>.jsonl``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .config import carrier_home


def _runs_dir() -> Path:
    d = carrier_home() / "runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def path_for(session_id: str) -> Path:
    return _runs_dir() / f"{session_id}.jsonl"


def _meta_path(session_id: str) -> Path:
    return _runs_dir() / f"{session_id}.meta.json"


def write_meta(session_id: str, project_id: str, chat_id: str) -> None:
    """Record which project/chat a run writes to (durable across restarts)."""
    try:
        _meta_path(session_id).write_text(
            json.dumps({"project_id": project_id, "chat_id": chat_id},
                       ensure_ascii=False))
    except Exception:
        pass


def read_meta(session_id: str) -> dict | None:
    """Read the run's {project_id, chat_id}, or None if not recorded."""
    p = _meta_path(session_id)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return None


_MAX_BYTES = 1_500_000  # ~1.5MB cap per run log (steps are small; this bounds a very long run)


def append(session_id: str, event: dict) -> None:
    """Append one event to the run's durable log (best-effort, size-capped).

    The in-memory list already holds the full run, so truncating the disk log
    (keeping the most recent events) is safe — it only bounds disk usage for an
    exceptionally long run.
    """
    try:
        p = path_for(session_id)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        if p.stat().st_size > _MAX_BYTES:
            with open(p, encoding="utf-8") as f:
                lines = f.readlines()
            # keep the most recent half of the lines (the tail, which is what
            # replay / orphan recovery cares about most).
            lines = lines[len(lines) // 2:]
            tmp = p.with_suffix(".jsonl.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines)
            os.replace(tmp, p)
    except Exception:
        pass


def read(session_id: str) -> list[dict]:
    """Read all events for a run (empty list if the file doesn't exist)."""
    p = path_for(session_id)
    if not p.exists():
        return []
    out: list[dict] = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return out


def finalize(session_id: str) -> None:
    """Delete the run log + meta (its steps have been persisted to the chat)."""
    for p in (path_for(session_id), _meta_path(session_id)):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def list_pending() -> list[str]:
    """List session_ids that have a durable log (i.e. not yet finalized)."""
    d = _runs_dir()
    if not d.exists():
        return []
    out = []
    try:
        for f in sorted(d.glob("*.jsonl")):
            if f.stat().st_size > 0:
                out.append(f.stem)
    except OSError:
        pass
    return out


def cleanup_all() -> int:
    """Delete ALL run logs + meta. Returns the number of files removed."""
    d = _runs_dir()
    if not d.exists():
        return 0
    n = 0
    try:
        for f in d.glob("*.jsonl"):
            f.unlink()
            n += 1
        for f in d.glob("*.meta.json"):
            f.unlink()
            n += 1
    except OSError:
        pass
    return n
