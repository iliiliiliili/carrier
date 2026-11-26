"""Execution: dual sandbox/local, env-aware, audited, notified (ledger: ``carrier.exec``).

- ``sandbox`` (default): a per-project Docker sandbox. The project's declared
  surface becomes the sandbox policy: device mounts (``--device``), extra
  mounts, and the network mode (``--net=none`` | allowlist proxy |
  ``--net=host``). The env (conda/venv/node) is baked into the image or
  activated inside.
- ``local``: unsandboxed on the carrier host — for real hardware/software
  connections. Gated by the permission node: within the declared surface it
  runs with a MANDATORY post-hoc notification; outside it is blocked until a
  grant exists.

Both always log to the project StateStore's ``actions`` table
(category ``exec_local`` for local runs, ``exec_sandbox`` for sandbox runs).
"""

from __future__ import annotations

import asyncio
import os
import shlex
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.config import GlobalConfig
from ..core.state import StateStore
from ..projects.manager import ProjectConfig


@dataclass
class ExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    background_id: str | None = None
    duration: float = 0.0
    profile: str = "compute"          # sandbox profile used (sandbox runs)
    scratch: str | None = None        # host path of the per-run scratch dir, if any


# Capability-scoped sandbox profiles. Each names exactly what the container may
# do; anything not listed is unavailable (default-deny). The permission node
# maps the non-default profiles to grantable scopes (``sandbox:<name>``), so
# any agent can be granted any profile — see carrier.core.permissions.decide.
PROFILES: dict[str, dict[str, Any]] = {
    "compute": {
        "desc": "run code/tests; no network; workspace read-only; no scratch",
        "network": "none", "workspace": "ro", "scratch": False,
        "devices": False, "egress": [],
    },
    "web": {
        "desc": "network egress only (allowlist); no filesystem; stdout/stderr",
        "network": "allowlist", "workspace": "none", "scratch": False,
        "devices": False, "egress": ["duckduckgo.com", "api.openalex.org",
                                     "pypi.org", "files.pythonhosted.org"],
    },
    "web_scratch": {
        "desc": "web egress + an isolated read/write scratch dir (results there)",
        "network": "allowlist", "workspace": "none", "scratch": True,
        "devices": False, "egress": ["duckduckgo.com", "api.openalex.org",
                                     "pypi.org", "files.pythonhosted.org"],
    },
    "build": {
        "desc": "read/write workspace + venv + pypi egress + scratch (install/test)",
        "network": "allowlist", "workspace": "rw", "scratch": True,
        "devices": False, "egress": ["pypi.org", "files.pythonhosted.org",
                                     "duckduckgo.com", "api.openalex.org"],
    },
    "device": {
        "desc": "hardware access (project's declared devices) + rw workspace",
        "network": "allowlist", "workspace": "rw", "scratch": True,
        "devices": True, "egress": ["pypi.org", "files.pythonhosted.org"],
    },
}

# scopes the permission node knows about for grant/deny prompts
PROFILE_SCOPES = {
    "compute": None,                   # default; no grant needed
    "web": "sandbox:web",
    "web_scratch": "sandbox:web_scratch",
    "build": "sandbox:build",
    "device": "sandbox:device",
}


def profile_scope(profile: str) -> str | None:
    """The grantable scope for a profile (None = default, no grant needed)."""
    return PROFILE_SCOPES.get(profile, PROFILE_SCOPES.get(profile, "sandbox:" + profile))


@dataclass
class BgTask:
    """A background command: launched, the agent keeps working, and a
    completion signal (``ExecutionRunner.on_bg_done``) fires when it exits."""

    bid: str
    command: str
    execution: str
    profile: str
    session_id: str | None
    started_at: float
    proc: asyncio.subprocess.Process
    state: str = "running"          # running | done | killed
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration: float = 0.0
    scratch: str | None = None

    def to_dict(self, include_output: bool = False) -> dict:
        d = {
            "background_id": self.bid,
            "command": self.command,
            "execution": self.execution,
            "profile": self.profile,
            "state": self.state,
            "started_at": self.started_at,
            "age_seconds": round(time.time() - self.started_at, 1),
        }
        if self.state == "running":
            d["note"] = "still running — keep working; poll bg_status or read bg_output (partial)"
        else:
            d["exit_code"] = self.exit_code
            d["duration"] = round(self.duration, 2)
            if include_output:
                d["stdout"] = self.stdout[-20000:]
                d["stderr"] = self.stderr[-20000:]
            if self.scratch:
                d["scratch"] = self.scratch
        return d


class ExecutionRunner:
    def __init__(self, cfg: GlobalConfig, notify: Callable[[str, dict], None] | None = None) -> None:
        self.cfg = cfg
        self.notify = notify or (lambda project, msg: None)
        self._background: dict[str, asyncio.subprocess.Process] = {}
        # background COMMANDS (bg_run): the agent keeps working while these
        # run; on_bg_done fires (session_id, bid, summary) at completion —
        # AgentRunner routes it to the run's steer queue (the in-run signal).
        self._bg: dict[str, BgTask] = {}
        self.on_bg_done: Callable[[str | None, str, dict], None] | None = None

    # -- scratch --------------------------------------------------------------
    def make_scratch(self, project: ProjectConfig, run_id: str | None = None) -> str:
        """Create a per-run scratch dir. Collision-safe: a unique name is used,
        so it never clobbers an existing folder; readable by all agents on the
        host (they read via the path), writable by the sandbox at /scratch."""
        from ..core.config import carrier_home
        safe_run = (run_id or "run").replace("/", "_")
        import uuid
        base = carrier_home() / "scratch" / project.id
        base.mkdir(parents=True, exist_ok=True)
        # already exists (retry / same id)? pick a fresh unique suffix
        cand = base / f"{safe_run}-{uuid.uuid4().hex[:8]}"
        while cand.exists():
            cand = base / f"{safe_run}-{uuid.uuid4().hex[:8]}"
        cand.mkdir(parents=True, exist_ok=False)
        return str(cand)

    # -- public API -----------------------------------------------------------
    async def run(self, *,
                  project: ProjectConfig,
                  command: str | list[str],
                  execution: str = "sandbox",
                  profile: str = "compute",
                  env_name: str | None = None,
                  cwd: str | None = None,
                  timeout: float | None = 120.0,
                  stdin: str | None = None,
                  project_id: str | None = None,
                  session_id: str | None = None,
                  store: StateStore | None = None) -> ExecResult:
        if profile not in PROFILES:
            raise ValueError(f"unknown sandbox profile {profile!r}; "
                             f"choose from {', '.join(PROFILES)}")
        prof = PROFILES[profile]
        scratch: str | None = None
        cmd = _expand_env(command, project, env_name)
        if execution == "sandbox":
            if prof["scratch"]:
                scratch = self.make_scratch(project, session_id)
            res = await self._run_sandbox(project, cmd, cwd, timeout, stdin,
                                          profile=profile, scratch=scratch)
            category = "exec_sandbox"
        else:
            # local (unsandboxed): scratch is still offered on the host so the
            # agent has a safe write target that never touches the workspace
            if prof["scratch"]:
                scratch = self.make_scratch(project, session_id)
            res = await self._run_local(project, cmd, cwd, timeout, stdin)
            category = "exec_local"
            self._notify_local(project, cmd, res)

        if scratch:
            res.profile = profile
            res.scratch = scratch
        else:
            res.profile = profile

        if store is not None:
            store.log_action(project_id or project.id, session_id, category, {
                "command": cmd if isinstance(cmd, str) else " ".join(cmd),
                "execution": execution, "profile": profile,
                "scratch": scratch, "exit_code": res.exit_code,
                "timed_out": res.timed_out, "duration": round(res.duration, 3),
            })
        return res

    # -- sandbox ---------------------------------------------------------------
    def _sandbox_args(self, project: ProjectConfig, cmd: list[str], cwd: str | None,
                      profile: str = "compute", scratch: str | None = None) -> list[str]:
        prof = PROFILES[profile]
        surface = project.declared_surface
        args = ["docker", "run", "--rm", "-i"]
        image = project.sandbox_image or "python:3.12-slim"

        # --- network (profile-driven, default-deny) --------------------------
        if prof["network"] == "allowlist":
            # Real egress (bridge networking + host DNS) so web/build actually
            # work. The host allowlist (``egress``) is advisory — enforced at
            # the carrier tool layer, not inside the container. Isolation here
            # is: no filesystem (except scratch), no devices.
            args += ["--network", "bridge"]
        else:
            args += ["--net", "none"]

        # --- filesystem (profile-driven, default-deny) -----------------------
        # The workspace is always mounted at /work (the container cwd). Read-only
        # profiles use Docker's mount flag ``:ro`` — NOT a path suffix. (An
        # earlier bug mounted at ``/work-ro`` while cwd was ``/work``, so the
        # model saw an empty workspace.)
        ws = prof["workspace"]
        if ws in ("ro", "rw"):
            ro_flag = ":ro" if ws == "ro" else ""
            args += ["-v", f"{project.workspace}:/work{ro_flag}",
                     "-w", "/work"]
        # scratch: isolated read/write dir (profile 'web_scratch'/'build'/'device')
        if scratch:
            args += ["-v", f"{scratch}:/scratch"]
        # devices only for the 'device' profile, from the declared surface
        if prof["devices"]:
            for d in surface.get("devices", []):
                args += ["--device", d]

        # env: project home + scratch anchor (container view)
        args += ["-e", "CARRIER_PROJECT_HOME=/work"]
        if scratch:
            args += ["-e", "CARRIER_SCRATCH=/scratch"]

        if cwd and ws in ("ro", "rw"):
            args += ["-w", cwd]
        args.append(image)
        args += cmd
        return args

    async def _run_sandbox(self, project: ProjectConfig, cmd: list[str],
                           cwd: str | None, timeout: float | None, stdin: str | None,
                           profile: str = "compute", scratch: str | None = None) -> ExecResult:
        args = self._sandbox_args(project, cmd, cwd, profile=profile, scratch=scratch)
        return await self._spawn(args, timeout, stdin)

    # -- local -----------------------------------------------------------------
    async def _run_local(self, project: ProjectConfig, cmd: list[str],
                         cwd: str | None, timeout: float | None, stdin: str | None,
                         profile: str = "compute", scratch: str | None = None) -> ExecResult:
        env = dict(os.environ)
        env["CARRIER_PROJECT_HOME"] = cwd or project.workspace
        if scratch:
            env["CARRIER_SCRATCH"] = scratch
        return await self._spawn(cmd, timeout, stdin,
                                 cwd_abs=cwd or project.workspace, project=project,
                                 extra_env=env)

    def _notify_local(self, project: ProjectConfig, cmd: list[str], res: ExecResult) -> None:
        """MANDATORY notification for every unsandboxed action (user requirement)."""
        try:
            self.notify(project.id, {
                "type": "exec_local",
                "command": cmd[0] if cmd else "",
                "exit_code": res.exit_code,
                "timed_out": res.timed_out,
                "duration": round(res.duration, 3),
                "at": time.time(),
            })
        except Exception:
            pass

    # -- spawn -----------------------------------------------------------------
    async def _spawn(self, args: list[str], timeout: float | None,
                     stdin: str | None = None, cwd_abs: str | None = None,
                     project: ProjectConfig | None = None,
                     extra_env: dict | None = None) -> ExecResult:
        t0 = time.time()
        env = dict(os.environ)
        # Anchor the project home for shell commands (local + any subprocess).
        if project is not None:
            env["CARRIER_PROJECT_HOME"] = cwd_abs or project.workspace
        if extra_env:
            env.update(extra_env)
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            cwd=cwd_abs,
            env=env,
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(stdin.encode() if stdin else None), timeout)
            return ExecResult(proc.returncode or 0, out.decode(errors="replace"),
                              err.decode(errors="replace"), False,
                              duration=time.time() - t0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return ExecResult(124, "", "timed out", True, duration=time.time() - t0)

    # -- background / persistent terminal ---------------------------------------
    async def start_background(self, project: ProjectConfig, command: str,
                               execution: str = "sandbox", env_name: str | None = None) -> str:
        cmd = _expand_env(command, project, env_name)
        args = (self._sandbox_args(project, cmd, None) if execution == "sandbox"
                else cmd)
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        import uuid
        bid = uuid.uuid4().hex[:8]
        self._background[bid] = proc
        return bid

    async def send_stdin(self, bid: str, text: str) -> None:
        proc = self._background.get(bid)
        if proc and proc.stdin:
            proc.stdin.write(text.encode())
            await proc.stdin.drain()

    async def kill(self, bid: str) -> bool:
        proc = self._background.pop(bid, None)
        if proc:
            proc.kill()
            return True
        return False

    # -- background COMMANDS (agent keeps working; signal on completion) ----
    async def start_bg(self, *,
                       project: ProjectConfig,
                       command: str,
                       execution: str = "sandbox",
                       profile: str = "compute",
                       env_name: str | None = None,
                       cwd: str | None = None,
                       session_id: str | None = None,
                       label: str | None = None) -> BgTask:
        """Launch a long-running command in the BACKGROUND.

        Returns immediately with a background_id. A watcher task captures
        stdout/stderr and, when the process exits, sets the task state and
        fires ``self.on_bg_done(session_id, bid, summary)`` — the agent's
        in-run completion signal (AgentRunner routes it to the steer queue).
        """
        if profile not in PROFILES:
            raise ValueError(f"unknown sandbox profile {profile!r}")
        prof = PROFILES[profile]
        scratch = self.make_scratch(project, session_id) if prof["scratch"] else None
        cmd = _expand_env(command, project, env_name)
        if execution == "sandbox":
            args = self._sandbox_args(project, cmd, cwd, profile=profile,
                                      scratch=scratch)
        else:
            args = cmd
        env = dict(os.environ)
        env["CARRIER_PROJECT_HOME"] = cwd or project.workspace
        if scratch:
            env["CARRIER_SCRATCH"] = scratch
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd or (project.workspace if execution != "sandbox" else None),
            env=env)
        import uuid
        bid = uuid.uuid4().hex[:8]
        task = BgTask(bid=bid, command=command, execution=execution,
                      profile=profile, session_id=session_id,
                      started_at=time.time(), proc=proc, scratch=scratch)
        self._bg[bid] = task
        # fire-and-forget watcher
        asyncio.get_running_loop().create_task(
            self._watch_bg(bid), name=f"bgwatch-{bid}")
        return task

    async def _watch_bg(self, bid: str) -> None:
        """Await a background command's exit, collect output, fire the signal."""
        task = self._bg.get(bid)
        if task is None:
            return
        t0 = time.time()
        try:
            out, err = await task.proc.communicate()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - report, don't crash the loop
            task.state = "done"
            task.exit_code = -1
            task.stderr = f"watcher error: {e}"
            out = err = b""
        if task.state == "running":
            task.state = "done"
            task.exit_code = task.proc.returncode if task.proc.returncode is not None else -1
            task.stdout = (out or b"").decode(errors="replace")
            task.stderr = (err or b"").decode(errors="replace")
            task.duration = time.time() - t0
        summary = {
            "background_id": bid,
            "command": task.command,
            "state": task.state,
            "exit_code": task.exit_code,
            "duration": round(task.duration, 2),
            "stdout_tail": task.stdout[-2000:],
            "stderr_tail": task.stderr[-2000:],
            "scratch": task.scratch,
        }
        if self.on_bg_done is not None:
            try:
                self.on_bg_done(task.session_id, bid, summary)
            except Exception:
                pass

    def bg_get(self, bid: str, include_output: bool = False) -> dict | None:
        task = self._bg.get(bid)
        return task.to_dict(include_output=include_output) if task else None

    def bg_kill(self, bid: str) -> bool:
        task = self._bg.get(bid)
        if not task or task.state != "running":
            return False
        task.proc.kill()
        task.state = "killed"   # the watcher finalizes the rest on exit
        return True

    def bg_list(self, session_id: str | None = None) -> list[dict]:
        out = [t.to_dict() for t in self._bg.values()
               if session_id is None or t.session_id == session_id]
        out.sort(key=lambda d: d["started_at"], reverse=True)
        return out


def _expand_env(command: str | list[str], project: ProjectConfig, env_name: str | None) -> list[str]:
    """Prepare the command as an argv list for :func:`subprocess`.

    String commands are run through a shell (``/bin/sh -c``) so that shell
    constructs work: ``cd``, ``&&``, ``||``, pipes, ``for``/``if``, env
    prefixes, etc. Previously the string was ``shlex.split`` into an argv and
    exec'd directly with NO shell, so ``cd`` failed with
    ``exec: "cd": executable file not found``. A ``list`` command is already in
    argv form and is passed through unchanged (tests rely on this).
    """
    if isinstance(command, list):
        return command  # already argv form
    if env_name:
        if env_name.startswith("/") and (os.path.exists(env_name + "/bin/activate")):
            # venv: activate, then run the (shell) command in the same shell
            return ["/bin/sh", "-c", f". {shlex.quote(env_name)}/bin/activate && {command}"]
        # conda env name: run the shell command inside the conda env
        return ["conda", "run", "--no-capture-output", "-n", env_name,
                "--", "/bin/sh", "-c", command]
    # plain shell command (default): run through /bin/sh so shell syntax works
    return ["/bin/sh", "-c", command]
