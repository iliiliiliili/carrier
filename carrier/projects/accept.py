"""Git-based accept/reject/undo flow (ledger: ``carrier.accept``).

The project dir is a git repository (carrier ``git init``s it on creation, or
imports an existing one). The agent's writes land in the worktree:

- ``pending()``            — ``git status`` + ``git diff HEAD`` (uncommitted)
- ``accept(message)``      — ``git add -A && git commit``
- ``reject()``             — ``git restore --staged . && git restore . && git clean -fd``
- ``undo_last_accept()``   — ``git reset --hard HEAD~1`` (deleted files remain
                             reachable; see ``quarantine``)
- ``history()``            — ``git log`` with per-commit stat
- ``restore(path)``        — bring back a quarantined/deleted file

Deleted files are quarantined (copied to ``~/.carrier/quarantine/<project>/``)
before any destructive op and stay restorable until the user accepts or
explicitly purges.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.config import carrier_home


def quarantine_dir(project_id: str) -> Path:
    d = carrier_home() / "quarantine" / project_id
    d.mkdir(parents=True, exist_ok=True)
    return d


# A git op that runs this long is hung (e.g. ``git add -A`` on a huge or
# wedged repo). These run OFF the event loop (asyncio.to_thread in webapp)
# so a slow op no longer freezes the whole server — but a hard timeout still
# protects against a genuinely stuck git.
_GIT_TIMEOUT = 300  # seconds


def _run(ws: Path, *args: str, check: bool = True, timeout: int = _GIT_TIMEOUT) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(ws), *args],
            capture_output=True, text=True, check=check, timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"git {' '.join(args)} timed out after {timeout}s") from e


def _run_bytes(ws: Path, *args: str, check: bool = False,
               timeout: int = _GIT_TIMEOUT) -> subprocess.CompletedProcess:
    """Like :func:`_run` but returns raw bytes (for binary-safe ``git show``)."""
    try:
        return subprocess.run(
            ["git", "-C", str(ws), *args],
            capture_output=True, check=check, timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"git {' '.join(args)} timed out after {timeout}s") from e


@dataclass
class PendingChange:
    status: str            # M | A | D | R | ?
    path: str
    added_lines: int = 0
    deleted_lines: int = 0


@dataclass
class CommitInfo:
    sha: str
    subject: str
    date: str
    stat: str = ""


class GitAccept:
    """Accept flow for one project worktree."""

    def __init__(self, workspace: str, project_id: str) -> None:
        self.ws = Path(workspace).resolve()
        self.project_id = project_id
        self.quarantine = quarantine_dir(project_id)

    # -- lifecycle -------------------------------------------------------------
    def init(self, import_existing: bool = True) -> None:
        if (self.ws / ".git").exists():
            return
        if import_existing and self.ws.exists():
            self.ws.mkdir(parents=True, exist_ok=True)
        else:
            self.ws.mkdir(parents=True, exist_ok=True)
        _run(self.ws, "init", "-q")
        _run(self.ws, "config", "user.email", "carrier@local")
        _run(self.ws, "config", "user.name", "carrier")
        # Baseline commit so there is always a HEAD to diff against.
        _run(self.ws, "add", "-A")
        r = _run(self.ws, "commit", "-q", "-m", "carrier: baseline",
                 "--allow-empty", check=False)
        # (empty commit is fine if the dir had content already committed)

    def _has_head(self) -> bool:
        r = _run(self.ws, "rev-parse", "--verify", "HEAD", check=False)
        return r.returncode == 0

    # -- pending ---------------------------------------------------------------
    def pending(self) -> list[PendingChange]:
        if not self._has_head():
            return []
        # --porcelain -z: NUL-delimited, and it does NOT C-quote special
        # characters, so paths with spaces/unicode survive intact.
        raw = _run(self.ws, "status", "--porcelain", "-z").stdout
        changes: list[PendingChange] = []
        for rec in raw.split("\0"):
            if not rec.strip():
                continue
            status, path = rec[:2], rec[3:]
            changes.append(PendingChange(status.strip(), path))
        # Annotate with +/- line counts for tracked changes. Binary files
        # report ``-`` (non-numeric) and are skipped.
        ns = _run(self.ws, "diff", "--numstat", "HEAD", check=False).stdout
        counts: dict[str, tuple[int, int]] = {}
        for line in ns.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            added, deleted, fpath = parts
            if added.isdigit() and deleted.isdigit():
                counts[fpath] = (int(added), int(deleted))
        for c in changes:
            cnt = counts.get(c.path)
            if cnt:
                c.added_lines, c.deleted_lines = cnt
        return changes

    def diff(self, staged: bool = False) -> str:
        if not self._has_head():
            return ""
        if staged:
            return _run(self.ws, "diff", "--cached").stdout
        return _run(self.ws, "diff", "HEAD").stdout

    def diff_file(self, path: str) -> str:
        """Unified diff for ONE changed file.

        Handles all of ``git status``'s states so the UI always has *something*
        to show: modified → ``git diff HEAD``; untracked/new → full content as
        an all-additive diff; deleted → an all-deletive diff from HEAD.
        """
        if not self._has_head():
            return ""
        p = path.strip()
        r = _run(self.ws, "diff", "HEAD", "--", p, check=False)
        text = r.stdout
        if text.strip():
            return text
        # Untracked file (no HEAD version) — show it as an addition.
        try:
            target = (self.ws / p).resolve()
        except OSError:
            return f"# {p}\n\n# (file not found)"
        if target.is_file():
            content = target.read_text(errors="replace")
            lines = content.splitlines()
            head = (f"diff --git a/{p} b/{p}\nnew file mode 100644\n"
                    f"--- /dev/null\n+++ b/{p}\n"
                    f"@@ -0,0 +1,{len(lines)} @@")
            return head + "".join(f"\n+{ln}" for ln in lines)
        # Deleted file (HEAD version, gone from worktree) — show as removal.
        sh = _run(self.ws, "show", f"HEAD:{p}", check=False)
        if sh.returncode == 0:
            lines = sh.stdout.decode(errors="replace").splitlines()
            head = (f"diff --git a/{p} b/{p}\ndeleted file mode 100644\n"
                    f"--- a/{p}\n+++ /dev/null\n"
                    f"@@ -1,{len(lines)} +0,0 @@")
            return head + "".join(f"\n-{ln}" for ln in lines)
        return f"# {p}\n\n# (no diff available)"

    # -- accept / reject / undo -------------------------------------------------
    def accept(self, message: str = "carrier: accept changes") -> str:
        """Commit all pending changes; return the commit sha."""
        self._quarantine_deleted()
        _run(self.ws, "add", "-A")
        r = _run(self.ws, "commit", "-q", "-m", message, "--allow-empty", check=False)
        if r.returncode != 0:
            return ""
        return _run(self.ws, "rev-parse", "HEAD").stdout.strip()

    def reject(self) -> None:
        """Discard all uncommitted changes (deleted files stay in quarantine)."""
        if not self._has_head():
            return
        self._quarantine_deleted()
        _run(self.ws, "restore", "--staged", ".", check=False)
        _run(self.ws, "restore", ".", check=False)
        _run(self.ws, "clean", "-fd", check=False)

    def undo_last_accept(self) -> str:
        """Reset to the commit before the last accept; return previous sha."""
        if not self._has_head():
            return ""
        _run(self.ws, "reset", "--hard", "HEAD~1", check=False)
        return _run(self.ws, "rev-parse", "HEAD").stdout.strip()

    # -- history -----------------------------------------------------------------
    def history(self, limit: int = 20) -> list[CommitInfo]:
        if not self._has_head():
            return []
        out = _run(self.ws, "log", f"-{limit}", "--pretty=format:%h|%s|%ad",
                   "--date=format:%Y-%m-%d %H:%M").stdout
        commits = []
        for line in out.splitlines():
            if not line.strip():
                continue
            sha, subject, date = (line.split("|", 2) + [""])[:3]
            stat = _run(self.ws, "diff", "--stat", f"{sha}~1", sha,
                        check=False).stdout.strip()
            commits.append(CommitInfo(sha, subject, date, stat))
        return commits

    # -- quarantine ---------------------------------------------------------------
    def _quarantine_deleted(self) -> None:
        """Extract files that are deleted-in-worktree (present in HEAD) into quarantine.

        The worktree copy is already gone, so content is pulled from the HEAD
        tree via ``git show``. Files already quarantined are not overwritten.
        """
        if not self._has_head():
            return
        out = _run(self.ws, "status", "--porcelain").stdout
        for line in out.splitlines():
            if line.startswith(" D") or line.startswith("D "):
                path = line[3:]
                dest = self.quarantine / path
                if dest.exists():
                    continue
                r = _run_bytes(self.ws, "show", f"HEAD:{path}")
                if r.returncode == 0:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(r.stdout)

    def restore(self, path: str) -> bool:
        """Restore a specific deleted file from quarantine or HEAD."""
        q = self.quarantine / path
        if q.exists():
            dest = self.ws / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(q, dest)
            return True
        if self._has_head():
            r = _run(self.ws, "restore", "--source=HEAD", "--", path, check=False)
            return r.returncode == 0
        return False

    def quarantine_list(self) -> list[str]:
        if not self.quarantine.exists():
            return []
        return [str(p.relative_to(self.quarantine)) for p in self.quarantine.rglob("*") if p.is_file()]
