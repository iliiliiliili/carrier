"""Persistent per-project chat history (ledger: ``carrier.core``, ``carrier.cli``).

A *chat* is a named conversation thread for one project, stored on disk under
``CARRIER_HOME/state/<project_id>/chats/<chat_id>.json`` so it survives process
restarts. Each chat is an ordered list of user/assistant turns.

This is what backs:
- multiple concurrent chats per project (the REPL's ``/new``, ``/chats``)
- resuming a previous chat (``carrier chat <project> --resume <chat>``)
- reading full history (``carrier chats show``)
- showing the recent tail when a new chat continues an old one (CLI)

Design notes:
- one JSON file per chat (cheap to read/replace; atomic via write-then-rename)
- ``id`` is a short uuid; ``resolve`` accepts full id, unique prefix, or
  ``"latest"`` / ``"new"``
- only ``user`` / ``assistant`` roles are stored (tool calls stay in the
  per-run StateStore; they are not part of the human-readable transcript)
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from .config import carrier_home


def _chat_dir(project_id: str) -> Path:
    d = carrier_home() / "state" / project_id / "chats"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _new_id() -> str:
    return "c-" + uuid.uuid4().hex[:8]


def _text_of(content: Any) -> str:
    """The human-readable text of a turn's content.

    ``content`` is usually a plain string; but a turn that carried pasted
    images stores a multimodal content list (``[{"type":"text",...},
    {"type":"image_url",...}, ...]``) so the model can see the picture on
    reload. Extract just the text parts for titles / tails / display.
    """
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content
                       if isinstance(p, dict) and p.get("type") == "text")
    return str(content or "")


def _atomic_write(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


class ChatStore:
    """Durable chat transcripts for one or more projects.

    All methods are synchronous (file I/O); call from the CLI/REPL thread.
    """

    # -- lifecycle -----------------------------------------------------------
    def new(self, project_id: str, title: str = "",
            model: str = "", mode: str = "") -> str:
        cid = _new_id()
        now = time.time()
        chat = {"id": cid, "project_id": project_id, "title": title,
                "model": model, "mode": mode,
                "created_at": now, "updated_at": now, "turns": []}
        _atomic_write(_chat_dir(project_id) / f"{cid}.json", chat)
        return cid

    def get(self, project_id: str, chat_id: str) -> dict[str, Any]:
        path = _chat_dir(project_id) / f"{chat_id}.json"
        if not path.exists():
            raise KeyError(f"no chat {chat_id!r} for project {project_id}")
        return json.loads(path.read_text())

    def delete(self, project_id: str, chat_id: str) -> None:
        path = _chat_dir(project_id) / f"{chat_id}.json"
        if path.exists():
            path.unlink()

    # -- turns ----------------------------------------------------------------
    def append(self, project_id: str, chat_id: str, role: str,
               content: Any, steps: list[dict] | None = None,
               loop: dict | None = None) -> dict[str, Any]:
        """Append a turn. ``content`` is the message text, or a multimodal
        content list (``[{"type":"text","text":...},
        {"type":"image_url","image_url":{"url":...}}, ...]``) when the turn
        carried pasted images. ``steps`` (optional) is the run's tool-call
        steps (``[{tool, args, status, ...}]``) so a reloaded chat can restore
        the collapsible tool steps — including for a run that was STOPPED
        before it produced a final answer. ``loop`` (optional) captures an
        in-run loop-avoidance event (which model(s) cycled, the repeated text,
        and the resolution) so the expandable "loop" block survives a chat
        switch / reload.
        """
        if role not in ("user", "assistant"):
            raise ValueError("role must be user or assistant")
        chat = self.get(project_id, chat_id)
        turn = {"role": role, "content": content, "at": time.time()}
        if steps:
            turn["steps"] = steps
        if loop:
            turn["loop"] = loop
        chat["turns"].append(turn)
        chat["updated_at"] = time.time()

        # auto-title from the first user turn if none set
        if not chat.get("title"):
            first_user = next((_text_of(t["content"]) for t in chat["turns"]
                               if t["role"] == "user"), "")
            if first_user:
                chat["title"] = first_user.strip().splitlines()[0][:60]
        _atomic_write(_chat_dir(project_id) / f"{chat_id}.json", chat)
        return chat

    def add_pair(self, project_id: str, chat_id: str, user: str,
                 assistant: str) -> dict[str, Any]:
        self.append(project_id, chat_id, "user", user)
        return self.append(project_id, chat_id, "assistant", assistant)

    def set_title(self, project_id: str, chat_id: str, title: str) -> None:
        chat = self.get(project_id, chat_id)
        chat["title"] = title[:80]
        _atomic_write(_chat_dir(project_id) / f"{chat_id}.json", chat)

    # -- queries --------------------------------------------------------------
    def list(self, project_id: str) -> list[dict[str, Any]]:
        d = _chat_dir(project_id)
        out = []
        for f in d.glob("c-*.json"):
            try:
                c = json.loads(f.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            c["n_turns"] = len(c.get("turns", []))
            c["last"] = (_text_of(c["turns"][-1]["content"])[:80]
                         if c.get("turns") else "")
            out.append(c)
        out.sort(key=lambda c: c.get("updated_at", 0), reverse=True)
        for i, c in enumerate(out, start=1):
            c["num"] = i          # 1 = most recently updated chat
        return out

    def resolve(self, project_id: str, ref: str) -> str:
        """Map a user reference to a chat id.

        ``"new"``        -> create a fresh chat
        ``"latest"``     -> most recently updated chat (or a fresh one)
        ``"1"`` / ``2``  -> the Nth most recently updated chat (1 = latest)
        ``"c-abc123"``   -> exact id
        ``"abc123"``     -> unique id-prefix match
        """
        ref = (ref or "").strip()
        if not ref or ref.lower() in ("new", "+"):
            return self.new(project_id)
        allc = self.list(project_id)
        if ref.lower() == "latest":
            return allc[0]["id"] if allc else self.new(project_id)
        # numeric reference: 1 = most recently updated chat, 2 = next, ...
        if ref.isdigit():
            n = int(ref)
            if 1 <= n <= len(allc):
                return allc[n - 1]["id"]
            raise KeyError(
                f"chat number {n} out of range for project {project_id} "
                f"({len(allc)} chat(s) available)")
        # accept the full id, the bare hex (id minus "c-"), or a unique prefix
        def _matches(c: dict) -> bool:
            cid = c["id"]
            hexpart = cid[2:] if cid.startswith("c-") else cid
            if ref == cid or ref == hexpart:
                return True
            return cid.startswith(ref) or hexpart.startswith(ref)

        matches = [c for c in allc if _matches(c)]
        if len(matches) == 1:
            return matches[0]["id"]
        if len(matches) > 1:
            raise ValueError(
                f"ambiguous chat reference {ref!r}: " +
                ", ".join(c["id"] for c in matches))
        avail = ", ".join(c["id"] for c in allc[:8]) or "(none)"
        raise KeyError(f"no chat matching {ref!r} for project {project_id}; available: {avail}")

    # -- history shaping for the runner --------------------------------------
    def to_history(self, project_id: str, chat_id: str) -> list[dict[str, str]]:
        """Flatten a chat into the ``[{role, content}]`` list the runner takes.

        Defensive: a missing/deleted chat yields ``[]`` (start fresh) rather
        than crashing a live run.
        """
        try:
            chat = self.get(project_id, chat_id)
        except KeyError:
            return []
        return [{"role": t["role"], "content": t["content"]}
                for t in chat.get("turns", [])]

    def tail(self, project_id: str, chat_id: str, n: int = 6) -> str:
        """Human-readable tail of a chat (for 'showing the previous part')."""
        chat = self.get(project_id, chat_id)
        turns = chat.get("turns", [])
        if not turns:
            return "(empty chat)"
        lines = []
        for t in turns[-n:]:
            who = "you" if t["role"] == "user" else "carrier"
            text = " ".join(t["content"].split())
            if len(text) > 120:
                text = text[:119] + "…"
            lines.append(f"  {who}: {text}")
        head = f"{len(turns) - n} earlier message(s) …\n" if len(turns) > n else ""
        return head + "\n".join(lines)
