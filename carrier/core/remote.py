"""Remote (SSH) project transport (ledger: ``carrier.projects``, ``carrier.exec``).

A project may declare a remote SSH endpoint. When set, the agent's file and
command tools operate on the REMOTE host instead of the local workspace:

- file ops  -> ``ssh`` (cat / base64 / test / find / stat / mv / rm)
- exec      -> ``ssh user@host <command>`` (the command is prefixed with the
               ssh invocation; the existing ExecutionRunner is reused for local)

The local path is still the project's ``workspace`` (for state, change
tracking, git). Only the *content* of the tools is redirected.

Auth: key-based by default (``ssh`` uses the host's ``~/.ssh`` config and
agent). A password is NOT stored; the user is expected to have key auth or an
ssh-agent / ``~/.ssh/config`` entry for the host. ``ssh_config`` may name a
specific ``Host`` block in ``~/.ssh/config`` (e.g. a jump host or a named
alias) — when set, that alias is used as the target.

Security: remote operations are gated by the permission node EXACTLY like a
local project (see ``carrier.core.permissions``). The remote workspace is the
"project home" — file writes/deletes inside it are free, outside it are
grant-gated. Command execution over SSH has no sandbox (it runs directly on
the remote host), so it is gated like local unsandboxed exec (``local-exec``)
under the ``ssh-local`` scope: ask-once-then-allow, blocked in autonomous
without a grant.
"""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass
from typing import Any


@dataclass
class RemoteConfig:
    """SSH endpoint for a project. ``enabled`` gates whether it is used."""

    enabled: bool = False
    host: str = ""                 # hostname or IP (or an ssh-config alias)
    port: int = 22
    user: str = ""                 # remote user (empty = current user)
    remote_workspace: str = ""     # absolute path on the remote host
    ssh_config: str = ""           # optional: a Host alias in ~/.ssh/config
    identity_file: str = ""        # optional: explicit key path
    timeout: int = 30              # per-command ssh/scp timeout (seconds)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "RemoteConfig":
        if not d:
            return cls()
        return cls(**{k: d[k] for k in d if k in cls.__dataclass_fields__})

    @property
    def target(self) -> str:
        """The ssh/scp target: ``user@host`` (or just host)."""
        alias = self.ssh_config or self.host
        if not alias:
            return ""
        return f"{self.user}@{alias}" if self.user else alias

    def _base_args(self) -> list[str]:
        """Common ssh/scp args (port, identity, batch, timeout)."""
        args = ["-p", str(self.port),
                "-o", "BatchMode=yes",          # never prompt for a password
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", f"ConnectTimeout={self.timeout}"]
        if self.identity_file:
            args += ["-i", self.identity_file]
        return args


class RemoteError(RuntimeError):
    """A remote operation failed (connection, auth, or command error)."""


def _run(args: list[str], stdin: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run a local subprocess (ssh/scp) and return the completed process.

    Raises RemoteError on a non-zero exit, surfacing stderr to the caller.
    """
    try:
        cp = subprocess.run(args, input=stdin.encode() if stdin is not None else None,
                            capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise RemoteError(f"remote command timed out after {timeout}s") from e
    except FileNotFoundError as e:
        raise RemoteError(f"ssh/scp not available: {e}") from e
    if cp.returncode != 0:
        err = (cp.stderr or cp.stdout or b"").decode(errors="replace").strip()
        raise RemoteError(f"remote command failed (exit {cp.returncode}): {err[:2000]}")
    return cp


class RemoteTransport:
    """File + command operations against a remote host over SSH.

    All methods raise :class:`RemoteError` on failure. Paths are REMOTE
    absolute paths (the caller resolves them against ``remote_workspace``).
    """

    def __init__(self, cfg: RemoteConfig) -> None:
        self.cfg = cfg
        if not cfg.enabled or not cfg.host:
            raise RemoteError("remote is not configured (no host)")

    # -- low-level -----------------------------------------------------------
    def _ssh(self, command: str, stdin: str | None = None,
             timeout: int | None = None) -> subprocess.CompletedProcess:
        """Run a single REMOTE shell command string over ssh.

        The whole command is one argument to ssh, so the remote shell
        interprets it (pipes, ``&&``, redirection, etc.).
        """
        args = ["ssh", *self.cfg._base_args(), self.cfg.target, command]
        return _run(args, stdin=stdin, timeout=timeout or self.cfg.timeout)

    # -- file ops ------------------------------------------------------------
    def read(self, path: str) -> bytes:
        """Read a remote file's bytes (via ``cat`` over ssh)."""
        cp = self._ssh(f"cat {shlex.quote(path)}")
        return cp.stdout

    def write(self, path: str, data: bytes) -> None:
        """Write bytes to a remote file (base64 to survive binary content)."""
        self.write_bytes(path, data)

    def write_bytes(self, path: str, data: bytes) -> None:
        """Write raw bytes to a remote file.

        The bytes are base64-encoded and piped to ``base64 -d`` on the remote
        host, so arbitrary (binary) content survives the ssh channel intact.
        """
        import base64
        b64 = base64.b64encode(data).decode()
        cmd = f"mkdir -p {shlex.quote(_dirname(path))} && base64 -d > {shlex.quote(path)}"
        self._ssh(cmd, stdin=b64)

    def exists(self, path: str) -> bool:
        try:
            self._ssh(f"test -e {shlex.quote(path)}")
            return True
        except RemoteError:
            return False

    def is_file(self, path: str) -> bool:
        try:
            self._ssh(f"test -f {shlex.quote(path)}")
            return True
        except RemoteError:
            return False

    def is_dir(self, path: str) -> bool:
        try:
            self._ssh(f"test -d {shlex.quote(path)}")
            return True
        except RemoteError:
            return False

    def mkdir(self, path: str) -> None:
        self._ssh(f"mkdir -p {shlex.quote(path)}")

    def delete(self, path: str) -> None:
        # rm -f works for both files and (with -r) dirs; detect dir first.
        if self.is_dir(path):
            self._ssh(f"rm -rf {shlex.quote(path)}")
        else:
            self._ssh(f"rm -f {shlex.quote(path)}")

    def move(self, src: str, dst: str) -> None:
        self.mkdir(_dirname(dst))
        self._ssh(f"mv -f {shlex.quote(src)} {shlex.quote(dst)}")

    def stat(self, path: str) -> dict[str, Any]:
        """Return size, mtime, is_file, is_dir for a remote path."""
        # stat -c '%s %Y %F'  (GNU stat; %F = file type)
        cp = self._ssh(f"stat -c '%s %Y %F' {shlex.quote(path)}")
        size_s, mtime_s, ftype = cp.stdout.decode().strip().split(" ", 2)
        return {
            "size": int(size_s),
            "mtime": int(mtime_s),
            "is_file": ftype == "regular file",
            "is_dir": ftype == "directory",
        }

    def list(self, path: str) -> list[dict[str, Any]]:
        """List a remote directory (name, is_dir, size)."""
        cp = self._ssh(
            f"find {shlex.quote(path)} -maxdepth 1 -mindepth 1 "
            f"-printf '%y\\t%s\\t%f\\n'")
        out = []
        for line in cp.stdout.decode(errors="replace").splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            ftype, size_s, name = parts
            out.append({
                "name": name,
                "is_dir": ftype == "d",
                "size": int(size_s) if size_s.isdigit() else 0,
            })
        return out

    # -- exec ----------------------------------------------------------------
    def exec_command(self, command: str, cwd: str | None = None,
                     timeout: int = 120) -> tuple[int, str, str]:
        """Run a shell command on the remote host. Returns (exit, stdout, stderr).

        ``cwd`` is a REMOTE absolute path (the project's remote_workspace).
        Unlike the other ops, a non-zero exit is NOT an error here — the
        command's own exit code is returned to the caller.
        """
        full = command
        if cwd:
            full = f"cd {shlex.quote(cwd)} && {command}"
        args = ["ssh", *self.cfg._base_args(), self.cfg.target, "/bin/sh", "-c", full]
        try:
            cp = subprocess.run(args, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {timeout}s"
        except FileNotFoundError as e:
            raise RemoteError(f"ssh not available: {e}") from e
        return (cp.returncode or 0,
                cp.stdout.decode(errors="replace"),
                cp.stderr.decode(errors="replace"))

    def ping(self) -> None:
        """Verify connectivity (raises RemoteError on failure)."""
        self._ssh("true")


def _dirname(p: str) -> str:
    """Remote path's directory (POSIX)."""
    i = p.rfind("/")
    return p[:i] if i > 0 else "/"


def ssh_argv(rc: RemoteConfig, command: str, cwd: str | None = None) -> list[str]:
    """Build the local argv to run ``command`` on the remote host via ssh.

    ``cwd`` is a REMOTE absolute path. Returns a list suitable for
    ``subprocess`` / ``asyncio.create_subprocess_exec``.
    """
    full = command
    if cwd:
        full = f"cd {shlex.quote(cwd)} && {command}"
    return ["ssh", *rc._base_args(), rc.target, "/bin/sh", "-c", full]


# ── Remote file operations (used by carrier.tools.fs) ────────────────────────
# Each mirrors the local fs tool's result shape so the UI renders them the same.

_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__",
              ".evidence", ".pytest_cache", "dist", "build"}


def remote_resolve(rc: RemoteConfig, path: str) -> str:
    """Resolve a tool path against the remote workspace (absolute stays as-is)."""
    if path.startswith("/"):
        return path
    base = rc.remote_workspace.rstrip("/") or "/"
    rel = path.lstrip("/")
    if not rel:
        return base
    return f"{base}/{rel}"


def remote_read_file(t: RemoteTransport, path: str,
                     start_line: int = 1, end_line: int | None = None) -> dict:
    if not t.is_file(path):
        raise RemoteError(f"not a file: {path}")
    text = t.read(path).decode(errors="replace")
    lines = text.splitlines(keepends=True)
    start = max(0, start_line - 1)
    end = len(lines) if end_line is None else end_line
    chunk = "".join(lines[start:end])
    return {"path": path, "start_line": start + 1,
            "end_line": start + len(lines[start:end]),
            "content": chunk, "total_lines": len(lines)}


def remote_write_file(t: RemoteTransport, path: str, content: str) -> dict:
    t.write(path, content.encode())
    st = t.stat(path)
    return {"path": path, "bytes": st["size"]}


def remote_insert_after_line(t: RemoteTransport, path: str, line: int,
                             content: str) -> dict:
    if not t.exists(path):
        raise RemoteError(f"no such file: {path}")
    lines = t.read(path).decode(errors="replace").splitlines(keepends=True)
    idx = max(0, line - 1)
    text = content
    if text and not text.endswith("\n"):
        text += "\n"
    lines[idx:idx] = [text]
    t.write(path, "".join(lines).encode())
    return {"path": path, "inserted_after": idx, "lines": len(lines)}


def remote_replace_string(t: RemoteTransport, path: str, old: str,
                          new: str = "") -> dict:
    if not t.exists(path):
        raise RemoteError(f"no such file: {path}")
    text = t.read(path).decode(errors="replace")
    count = text.count(old)
    if count == 0:
        raise RemoteError("old_string not found (must match exactly once)")
    if count > 1:
        raise RemoteError(f"old_string matches {count} times; provide more context")
    t.write(path, text.replace(old, new, 1).encode())
    return {"path": path, "replaced": 1}


def remote_move_file(t: RemoteTransport, src: str, dst: str) -> dict:
    if not t.exists(src):
        raise RemoteError(f"no such file: {src}")
    t.move(src, dst)
    return {"from": src, "to": dst}


def remote_create_dir(t: RemoteTransport, path: str) -> dict:
    t.mkdir(path)
    return {"path": path}


def remote_delete(t: RemoteTransport, path: str) -> dict:
    if not t.exists(path):
        raise RemoteError(f"no such path: {path}")
    t.delete(path)
    return {"path": path, "deleted": True}


def remote_list_dir(t: RemoteTransport, path: str, depth: int = 1,
                    max_entries: int = 200, include_hidden: bool = False) -> dict:
    if not t.is_dir(path):
        raise RemoteError(f"not a directory: {path}")
    entries: list[dict] = []
    truncated = False

    def _walk(d: str, cur_depth: int, prefix: str) -> bool:
        nonlocal truncated
        try:
            items = sorted(t.list(d), key=lambda x: (not x["is_dir"], x["name"].lower()))
        except RemoteError:
            return True
        for it in items:
            if not include_hidden and it["name"].startswith(".") and cur_depth == 0:
                continue
            if it["name"] in _SKIP_DIRS:
                continue
            entries.append({"name": it["name"], "path": prefix + it["name"],
                            "is_dir": it["is_dir"], "size": it["size"]})
            if len(entries) >= max_entries:
                truncated = True
                return False
            if it["is_dir"] and cur_depth < depth:
                if not _walk(d.rstrip("/") + "/" + it["name"], cur_depth + 1,
                             prefix + it["name"] + "/"):
                    return False
        return True

    _walk(path, 0, "")
    return {"path": path, "entries": entries, "total": len(entries),
            "truncated": truncated}


def remote_file_info(t: RemoteTransport, path: str) -> dict:
    if not t.exists(path):
        raise RemoteError(f"no such path: {path}")
    st = t.stat(path)
    import datetime
    info = {"path": path, "is_file": st["is_file"], "is_dir": st["is_dir"],
            "size": st["size"],
            "modified": datetime.datetime.fromtimestamp(st["mtime"]).isoformat(timespec="seconds")}
    if st["is_dir"]:
        n_files = n_dirs = 0
        for _dp, _dn, fn in remote_walk(t, path):
            n_dirs += len(_dn)
            n_files += len(fn)
        info["file_count"] = n_files
        info["dir_count"] = n_dirs
    return info


def remote_walk(t: RemoteTransport, root: str):
    """os.walk-like over a remote dir: yields (dirpath, dirnames, filenames)."""
    try:
        items = t.list(root)
    except RemoteError:
        return
    dirs = [it["name"] for it in items if it["is_dir"]]
    files = [it["name"] for it in items if not it["is_dir"]]
    yield root, dirs, files
    for d in dirs:
        yield from remote_walk(t, root.rstrip("/") + "/" + d)


def remote_for(project: Any) -> RemoteConfig | None:
    """The project's remote config, or None if not enabled."""
    rc = getattr(project, "remote", None)
    if rc is None:
        return None
    if isinstance(rc, dict):
        rc = RemoteConfig.from_dict(rc)
    return rc if rc.enabled and rc.host else None


def active_remote(project: Any) -> RemoteConfig | None:
    """The project's ACTIVE remote config, or None.

    Type-safe: returns the config only when it is a real, enabled
    :class:`RemoteConfig` (so a ``MagicMock`` test ctx or a disabled/empty
    config never accidentally routes a tool down the ssh path).
    """
    rc = getattr(project, "remote_config", None)
    if isinstance(rc, RemoteConfig) and rc.enabled and rc.host:
        return rc
    return None
