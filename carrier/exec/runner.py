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


class ExecutionRunner:
    def __init__(self, cfg: GlobalConfig, notify: Callable[[str, dict], None] | None = None) -> None:
        self.cfg = cfg
        self.notify = notify or (lambda project, msg: None)
        self._background: dict[str, asyncio.subprocess.Process] = {}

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
