"""Durable per-project state (ledger: ``carrier.state``).

SQLite per project at ``~/.carrier/state/<project>/carrier.sqlite``:
signal log, pending questions (durable ``interrupt()``), action audit trail
(every unsandboxed exec, permission grant, notification), and trigger
definitions. LangGraph checkpoints live in ``checkpoints.sqlite`` alongside.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY,
    seq INTEGER,
    kind TEXT, project_id TEXT, source TEXT,
    payload TEXT, status TEXT, session_id TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    session_id TEXT, channel TEXT, payload TEXT,
    status TEXT DEFAULT 'pending',       -- pending | answered | expired
    answer TEXT,
    created_at REAL, resolved_at REAL
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT, session_id TEXT,
    category TEXT,                       -- exec_local | permission | notification | ...
    detail TEXT,
    at REAL
);
CREATE TABLE IF NOT EXISTS triggers (
    id TEXT PRIMARY KEY,
    project_id TEXT, type TEXT,          -- schedule | chain
    spec TEXT,
    enabled INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS kv (
    project_id TEXT, key TEXT, value TEXT,
    PRIMARY KEY (project_id, key)
);
"""


class StateStore:
    """One SQLite database per project."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(str(path))
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # -- generic per-project key/value (counters, flags) ---------------------
    def get_kv(self, key: str, default: str = "") -> str:
        row = self._conn.execute(
            "SELECT value FROM kv WHERE project_id='__global__' AND key=?",
            (key,)).fetchone()
        return row[0] if row is not None else default

    def set_kv(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO kv (project_id, key, value) VALUES ('__global__', ?, ?) "
            "ON CONFLICT(project_id, key) DO UPDATE SET value=excluded.value",
            (key, str(value)))
        self._conn.commit()

    # -- consecutive-degeneration (loop) counter ------------------------------
    _LOOP_KEY = "loop_strikes"

    def loop_strikes(self) -> int:
        try:
            return int(self.get_kv(self._LOOP_KEY, "0") or 0)
        except (TypeError, ValueError):
            return 0

    def inc_loop_strikes(self) -> int:
        self.set_kv(self._LOOP_KEY, str(self.loop_strikes() + 1))
        return self.loop_strikes()

    def reset_loop_strikes(self) -> None:
        self.set_kv(self._LOOP_KEY, "0")

    # -- signals --------------------------------------------------------------
    def log_signal(self, signal: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO signals VALUES (?,?,?,?,?,?,?,?,?)",
            (
                signal["id"], signal.get("seq"), signal["kind"],
                signal.get("project_id"), signal.get("source"),
                json.dumps(signal.get("payload", {})), signal.get("status"),
                signal.get("session_id"), signal.get("created_at", time.time()),
            ),
        )
        self._conn.commit()

    def signals(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, kind, source, payload, status, session_id, created_at "
            "FROM signals ORDER BY seq DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "id": r[0], "kind": r[1], "source": r[2],
                "payload": json.loads(r[3] or "{}"), "status": r[4],
                "session_id": r[5], "created_at": r[6],
            }
            for r in rows
        ]

    # -- durable questions (ask_user interrupt) --------------------------------
    def save_question(self, qid: str, session_id: str, channel: str, payload: dict) -> None:
        self._conn.execute(
            "INSERT INTO questions (id, session_id, channel, payload, created_at) "
            "VALUES (?,?,?,?,?)",
            (qid, session_id, channel, json.dumps(payload), time.time()),
        )
        self._conn.commit()

    def pending_questions(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id is None:
            rows = self._conn.execute(
                "SELECT id, session_id, channel, payload FROM questions WHERE status='pending'"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT id, session_id, channel, payload FROM questions "
                "WHERE status='pending' AND session_id=?",
                (session_id,),
            ).fetchall()
        return [
            {"id": r[0], "session_id": r[1], "channel": r[2], "payload": json.loads(r[3])}
            for r in rows
        ]

    def resolve_question(self, qid: str, answer: Any) -> None:
        self._conn.execute(
            "UPDATE questions SET status='answered', answer=?, resolved_at=? WHERE id=?",
            (json.dumps(answer), time.time(), qid),
        )
        self._conn.commit()

    # -- action audit (exec_local, permission grants, notifications) ------------
    def log_action(self, project_id: str | None, session_id: str | None,
                   category: str, detail: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO actions (project_id, session_id, category, detail, at) "
            "VALUES (?,?,?,?,?)",
            (project_id, session_id, category, json.dumps(detail), time.time()),
        )
        self._conn.commit()

    def actions(self, category: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if category is None:
            rows = self._conn.execute(
                "SELECT project_id, session_id, category, detail, at FROM actions "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT project_id, session_id, category, detail, at FROM actions "
                "WHERE category=? ORDER BY id DESC LIMIT ?",
                (category, limit),
            ).fetchall()
        return [
            {"project_id": r[0], "session_id": r[1], "category": r[2],
             "detail": json.loads(r[3]), "at": r[4]}
            for r in rows
        ]

    # -- trigger definitions -----------------------------------------------------
    def upsert_trigger(self, tid: str, project_id: str, ttype: str, spec: dict) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO triggers VALUES (?,?,?,?,1)",
            (tid, project_id, ttype, json.dumps(spec)),
        )
        self._conn.commit()

    def disable_trigger(self, tid: str) -> None:
        self._conn.execute("UPDATE triggers SET enabled=0 WHERE id=?", (tid,))
        self._conn.commit()

    def triggers(self, project_id: str | None = None) -> list[dict[str, Any]]:
        if project_id is None:
            rows = self._conn.execute(
                "SELECT id, project_id, type, spec FROM triggers WHERE enabled=1"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT id, project_id, type, spec FROM triggers "
                "WHERE enabled=1 AND project_id=?",
                (project_id,),
            ).fetchall()
        return [{"id": r[0], "project_id": r[1], "type": r[2], "spec": json.loads(r[3])} for r in rows]

    def close(self) -> None:
        self._conn.close()
