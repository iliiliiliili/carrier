"""Exec tools: run, background session, send_stdin, kill (ledger: ``carrier.tools``, ``carrier.exec``).

``run`` is the primary command tool — env-aware (conda/venv/node), sandbox by
default, with timeout and streaming. A persistent named terminal
(``terminal_start`` / ``send_stdin`` / ``terminal_kill``) supports hardware
REPLs and interactive CLIs that must stay alive across tool calls.
"""

from __future__ import annotations

from ..core.permissions import Risk
from ..exec.runner import ExecutionRunner
from .base import Tool, ToolContext, ToolResult


def _runner(ctx: ToolContext) -> ExecutionRunner:
    if ctx.runner is None:
        raise RuntimeError("no execution runner attached")
    return ctx.runner


async def run(args: dict, ctx: ToolContext) -> ToolResult:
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
