"""Exec tools: run, background session, send_stdin, kill (ledger: ``carrier.tools``, ``carrier.exec``).

``run`` is the primary command tool — env-aware (conda/venv/node), sandbox by
default, with timeout and streaming. A persistent named terminal
(``terminal_start`` / ``send_stdin`` / ``terminal_kill``) supports hardware
REPLs and interactive CLIs that must stay alive across tool calls.
"""

from __future__ import annotations

import asyncio

from ..core.permissions import Risk
from ..core.remote import RemoteError, active_remote, ssh_argv
from ..exec.runner import ExecutionRunner
from .base import Tool, ToolContext, ToolResult


def _runner(ctx: ToolContext) -> ExecutionRunner:
    if ctx.runner is None:
        raise RuntimeError("no execution runner attached")
    return ctx.runner


def _remote_ctx(ctx: ToolContext):
    """(RemoteConfig, remote_workspace) for a remote project, else (None, None)."""
    rc = active_remote(ctx.project)
    if rc is None:
        return None, None
    return rc, (rc.remote_workspace or ctx.project.workspace)


def _shq(s: str) -> str:
    import shlex
    return shlex.quote(str(s))


async def _ssh_run(ctx: ToolContext, command: str, cwd: str | None,
                   timeout: float) -> dict:
    """Run a command on the remote host via ssh. Returns a run-shaped dict."""
    rc, rws = _remote_ctx(ctx)
    cwd_abs = cwd or rws
    argv = ssh_argv(rc, command, cwd_abs)
    t0 = asyncio.get_event_loop().time()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
        return {
            "exit_code": proc.returncode or 0,
            "stdout": out.decode(errors="replace")[-20000:],
            "stderr": err.decode(errors="replace")[-20000:],
            "timed_out": False, "duration": round(asyncio.get_event_loop().time() - t0, 2),
            "profile": "ssh", "remote": True,
        }
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"exit_code": 124, "stdout": "", "stderr": "timed out",
                "timed_out": True, "duration": round(timeout, 2),
                "profile": "ssh", "remote": True}


async def bg_run(args: dict, ctx: ToolContext) -> ToolResult:
    """Launch a LONG-RUNNING command in the background and return IMMEDIATELY.

    The command keeps running while you do other work; when it exits you get
    a signal (a [background command … finished] note on your next step). Use
    bg_status to poll and bg_output to read the result. Use for builds, test
    suites, installs, training, downloads, servers you want to smoke-test —
    anything expected to take longer than ~30s.
    """
    # Remote project: launch the command on the remote host over ssh in the
    # background (the ssh process is the background task).
    if active_remote(ctx.project) is not None:
        rc, rws = _remote_ctx(ctx)
        argv = ssh_argv(rc, args["command"], args.get("cwd") or rws)
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        import uuid
        bid = uuid.uuid4().hex[:8]
        r = _runner(ctx)
        from ..exec.runner import BgTask
        import time
        task = BgTask(bid=bid, command=args["command"], execution="ssh",
                      profile="ssh", session_id=ctx.session_id,
                      started_at=time.time(), proc=proc)
        r._bg[bid] = task
        asyncio.get_running_loop().create_task(r._watch_bg(bid), name=f"bgwatch-{bid}")
        return ToolResult.success({
            "background_id": bid, "command": args["command"], "state": "running",
            "note": ("started on the REMOTE host over ssh — you will get a signal "
                     "when it finishes. Keep working; check with bg_status / read "
                     "with bg_output. Kill early with bg_kill if no longer needed."),
        })
    r = _runner(ctx)
    profile = args.get("profile", "compute")
    res = await r.start_bg(
        project=ctx.project, command=args["command"],
        execution=args.get("execution", "sandbox"), profile=profile,
        env_name=args.get("env"), cwd=args.get("cwd"),
        session_id=ctx.session_id, label=args.get("label"))
    return ToolResult.success({
        "background_id": res.bid,
        "command": res.command,
        "state": res.state,
        "note": ("started — you will get a signal when it finishes. "
                 "Keep working; check with bg_status / read with bg_output. "
                 "Kill early with bg_kill if it is no longer needed."),
        "scratch": res.scratch,
    })


async def bg_status(args: dict, ctx: ToolContext) -> ToolResult:
    r = _runner(ctx)
    bid = args.get("terminal_id")
    if not bid:   # no id → list all of this session's background commands
        return ToolResult.success({"tasks": r.bg_list(session_id=ctx.session_id)})
    d = r.bg_get(bid)
    if d is None:
        return ToolResult.failure(f"no background command {bid!r} — "
                                  "list all with bg_status (no terminal_id)")
    return ToolResult.success(d)


async def bg_output(args: dict, ctx: ToolContext) -> ToolResult:
    r = _runner(ctx)
    bid = args["terminal_id"]
    d = r.bg_get(bid, include_output=True)
    if d is None:
        return ToolResult.failure(f"no background command {bid!r}")
    return ToolResult.success(d)


async def bg_kill(args: dict, ctx: ToolContext) -> ToolResult:
    r = _runner(ctx)
    killed = r.bg_kill(args["terminal_id"])
    if not killed:
        # maybe already finished (state != running) — report its state
        d = r.bg_get(args["terminal_id"])
        if d:
            return ToolResult.success({"killed": False, **d,
                                       "note": "not running (already finished?)"})
        return ToolResult.failure(f"no background command {args['terminal_id']!r}")
    return ToolResult.success({"killed": True, "background_id": args["terminal_id"]})


async def bg_list(args: dict, ctx: ToolContext) -> ToolResult:
    r = _runner(ctx)
    tasks = r.bg_list(session_id=ctx.session_id)
    if not tasks:
        return ToolResult.success({"tasks": [],
                                   "note": "no background commands in this session"})
    return ToolResult.success({"tasks": tasks})


async def run(args: dict, ctx: ToolContext) -> ToolResult:
    # Remote project: run the command on the remote host over ssh.
    if active_remote(ctx.project) is not None:
        out = await _ssh_run(ctx, args["command"], args.get("cwd"),
                             args.get("timeout", 120.0))
        out["note"] = ("ran on the REMOTE host over ssh (project remote). "
                       "File tools also operate on the remote host.")
        return ToolResult.success(out)
    r = _runner(ctx)
    profile = args.get("profile", "compute")
    res = await r.run(
        project=ctx.project, command=args["command"],
        execution=args.get("execution", "sandbox"),
        profile=profile,
        env_name=args.get("env"), cwd=args.get("cwd"),
        timeout=args.get("timeout", 120.0), stdin=args.get("stdin"),
        project_id=ctx.project.id, session_id=ctx.session_id, store=ctx.store)
    out = {
        "exit_code": res.exit_code, "stdout": res.stdout[-20000:],
        "stderr": res.stderr[-20000:], "timed_out": res.timed_out,
        "duration": res.duration, "profile": res.profile,
    }
    if res.scratch:
        out["scratch"] = res.scratch
        out["note"] = ("scratch dir is read by everyone on the host; read your "
                       "results from it with read_file/glob (path above).")
    return ToolResult.success(out)


async def terminal_start(args: dict, ctx: ToolContext) -> ToolResult:
    # Remote project: start the persistent terminal over ssh.
    if active_remote(ctx.project) is not None:
        rc, rws = _remote_ctx(ctx)
        argv = ssh_argv(rc, args["command"], args.get("cwd") or rws)
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.PIPE)
        import uuid
        bid = uuid.uuid4().hex[:8]
        r = _runner(ctx)
        r._background[bid] = proc
        return ToolResult.success({"terminal_id": bid, "remote": True})
    r = _runner(ctx)
    bid = await r.start_background(ctx.project, args["command"],
                                   args.get("execution", "sandbox"),
                                   args.get("env"))
    return ToolResult.success({"terminal_id": bid})


async def send_stdin(args: dict, ctx: ToolContext) -> ToolResult:
    r = _runner(ctx)
    await r.send_stdin(args["terminal_id"], args.get("text", "\n"))
    return ToolResult.success({"sent": True})


async def terminal_kill(args: dict, ctx: ToolContext) -> ToolResult:
    r = _runner(ctx)
    killed = await r.kill(args["terminal_id"])
    return ToolResult.success({"killed": killed})


_LANG_BIN = {"python": "python3", "python3": "python3",
             "nodejs": "node", "node": "node"}


async def exec_code(args: dict, ctx: ToolContext) -> ToolResult:
    """Run a Python or Node.js program directly — no shell-quoting a script.

    The code is piped straight to the interpreter's stdin, so it sidesteps
    shell-escaping pitfalls AND file-mount issues (works in the sandbox, which
    is run with ``-i``). Use instead of inlining a multi-line program in a
    ``run`` command; it's the natural tool for batch/data work.

    NOTE: the sandbox image ships python3 but NOT node — so use
    ``execution=local`` (unsandboxed host run) for nodejs.
    """
    code = args.get("code", "")
    lang = (args.get("language") or "python").lower()
    if lang not in _LANG_BIN:
        return ToolResult.failure(f"unsupported language {lang!r}; use 'python' or 'nodejs'")
    bin_ = _LANG_BIN[lang]
    profile = args.get("profile", "compute")
    execution = args.get("execution", "sandbox")

    # Remote project: pipe the program to the interpreter over ssh (stdin is
    # forwarded through the ssh channel). No sandbox/node restriction applies —
    # the remote host runs whatever it has installed.
    if active_remote(ctx.project) is not None:
        rc, rws = _remote_ctx(ctx)
        argv = [bin_, "-"]
        if args.get("args"):
            argv += [str(a) for a in args["args"]]
        cwd_abs = args.get("cwd") or rws
        full = " ".join(_shq(a) for a in argv)
        timeout = args.get("timeout", 300.0)
        t0 = asyncio.get_event_loop().time()
        ssh_args = ssh_argv(rc, full, cwd_abs)
        try:
            proc = await asyncio.create_subprocess_exec(
                *ssh_args, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(
                proc.communicate(code.encode()), timeout)
            res_out = {"language": lang, "execution": "ssh", "code": code,
                       "exit_code": proc.returncode or 0,
                       "stdout": out.decode(errors="replace")[-20000:],
                       "stderr": err.decode(errors="replace")[-20000:],
                       "timed_out": False,
                       "duration": round(asyncio.get_event_loop().time() - t0, 2),
                       "profile": "ssh", "remote": True}
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            res_out = {"language": lang, "execution": "ssh", "code": code,
                       "exit_code": 124, "stdout": "", "stderr": "timed out",
                       "timed_out": True, "duration": round(timeout, 2),
                       "profile": "ssh", "remote": True}
        return ToolResult.success(res_out)

    if lang in ("nodejs", "node") and execution == "sandbox":
        return ToolResult.failure(
            "the sandbox image has python3 but not node. Re-run with "
            "execution='local' (unsandboxed host run) to use nodejs.")

    # interpreter + '-' = read the program from stdin (already open via docker -i)
    argv = [bin_, "-"]
    if args.get("args"):
        argv += [str(a) for a in args["args"]]

    r = _runner(ctx)
    res = await r.run(
        project=ctx.project, command=argv, execution=execution, profile=profile,
        env_name=args.get("env"), cwd=args.get("cwd"),
        timeout=args.get("timeout", 300.0), stdin=code,
        project_id=ctx.project.id, session_id=ctx.session_id, store=ctx.store)
    out = {
        "language": lang, "execution": execution,
        # Echo the source so the UI can render it (syntax-highlighted,
        # expandable) inside the tool step — args are truncated for replay,
        # the result is the reliable copy.
        "code": code,
        "exit_code": res.exit_code,
        "stdout": res.stdout[-20000:], "stderr": res.stderr[-20000:],
        "timed_out": res.timed_out, "duration": res.duration, "profile": res.profile,
    }
    if res.scratch:
        out["scratch"] = res.scratch
    return ToolResult.success(out)


def tools() -> list[Tool]:
    return [
        Tool("run",
             "Run a command. Pick the smallest sandbox profile that covers what "
             "you need: compute (no net, ro workspace), web (egress only), "
             "web_scratch (web + isolated rw scratch dir), build (rw workspace "
             "+ pypi + scratch), device (hardware). execution=local = unsandboxed "
             "host run. Scratch dir (when the profile has one) is readable by all "
             "agents and returned in the result.",
             {"type": "object", "properties": {
                 "command": {"type": "string"},
                 "execution": {"type": "string", "enum": ["sandbox", "local"]},
                 "profile": {"type": "string",
                             "enum": ["compute", "web", "web_scratch", "build", "device"],
                             "description": "capability scope (sandbox); default compute"},
                 "env": {"type": "string"},
                 "cwd": {"type": "string"},
                 "timeout": {"type": "number"},
                 "stdin": {"type": "string"}},
              "required": ["command"]},
             run, Risk.EXEC),
        Tool("bg_run",
             "Launch a LONG-RUNNING command in the BACKGROUND and return "
             "immediately. You keep working; when the command finishes you get "
             "a signal on your next step (\"[background command … finished]\") "
             "and can read the result with bg_output. Use for anything expected "
             "to take >30s: builds, full test suites, installs, downloads. "
             "Short/interactive commands should use `run` instead.",
             {"type": "object", "properties": {
                 "command": {"type": "string"},
                 "label": {"type": "string",
                           "description": "short human name for the task (shown in signals)"},
                 "execution": {"type": "string", "enum": ["sandbox", "local"]},
                 "profile": {"type": "string",
                             "enum": ["compute", "web", "web_scratch", "build", "device"]},
                 "env": {"type": "string"},
                 "cwd": {"type": "string"}},
              "required": ["command"]},
             bg_run, Risk.EXEC),
        Tool("bg_status",
             "Check a background command's state (running/done, exit code, "
             "elapsed). Call with no terminal_id to list all of this "
             "session's background commands.",
             {"type": "object", "properties": {
                 "terminal_id": {"type": "string",
                                 "description": "background_id from bg_run (omit to list all)"}},
              "required": []},
             bg_status, Risk.READ),
        Tool("bg_output",
             "Read a background command's stdout/stderr (+ exit code, scratch "
             "dir). Safe to call while it is still running (returns partial "
             "output).",
             {"type": "object", "properties": {
                 "terminal_id": {"type": "string"}},
              "required": ["terminal_id"]},
             bg_output, Risk.READ),
        Tool("bg_kill", "Kill a running background command.",
             {"type": "object", "properties": {
                 "terminal_id": {"type": "string"}},
              "required": ["terminal_id"]},
             bg_kill, Risk.EXEC),
        Tool("terminal_start", "Start a persistent background terminal (hardware REPLs, interactive CLIs).",
             {"type": "object", "properties": {
                 "command": {"type": "string"},
                 "execution": {"type": "string", "enum": ["sandbox", "local"]},
                 "env": {"type": "string"}},
              "required": ["command"]},
             terminal_start, Risk.EXEC_LOCAL),
        Tool("send_stdin", "Send input to a persistent terminal (optionally just Enter).",
             {"type": "object", "properties": {
                 "terminal_id": {"type": "string"}, "text": {"type": "string"}},
              "required": ["terminal_id"]},
             send_stdin, Risk.EXEC_LOCAL),
        Tool("terminal_kill", "Kill a persistent terminal.",
             {"type": "object", "properties": {"terminal_id": {"type": "string"}},
              "required": ["terminal_id"]},
             terminal_kill, Risk.EXEC_LOCAL),
        Tool("exec_code",
             "Run a Python (or Node.js) program directly. The code is piped to the "
             "interpreter's stdin — no shell quoting, no temp files. Use for "
             "batch/data work instead of inlining a script in `run`. The sandbox "
             "has python3 but NOT node — for nodejs set execution=local (unsandboxed).",
             {"type": "object", "properties": {
                 "code": {"type": "string", "description": "the program source"},
                 "language": {"type": "string", "enum": ["python", "nodejs"],
                              "description": "default python"},
                 "args": {"type": "array", "items": {"type": "string"},
                          "description": "extra CLI args to the interpreter/program"},
                 "execution": {"type": "string", "enum": ["sandbox", "local"],
                               "description": "default sandbox; nodejs requires local"},
                 "profile": {"type": "string",
                             "enum": ["compute", "web", "web_scratch", "build", "device"]},
                 "env": {"type": "string"},
                 "cwd": {"type": "string"},
                 "timeout": {"type": "number"}},
              "required": ["code"]},
             exec_code, Risk.EXEC),
    ]
