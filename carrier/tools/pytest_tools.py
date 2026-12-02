"""Pytest tool: run the project's test suite (ledger: ``carrier.tools``, ``carrier.exec``).

A purpose-built wrapper over the execution runner so the agent can run pytest
with a clean, well-named tool instead of hand-rolling a ``run`` command. It
builds the ``python -m pytest`` invocation, applies the requested options, and
returns a parsed summary (passed/failed/errored/skipped) alongside the raw
output.

Defaults to the ``build`` sandbox profile: running tests usually needs to
write ``.pytest_cache`` / ``__pycache__`` and may import the project, so a
read-only ``compute`` profile would fail. Pass ``profile`` to override.
"""

from __future__ import annotations

import re
import shlex

from ..core.permissions import Risk
from ..core.remote import active_remote
from ..exec.runner import ExecutionRunner
from .base import Tool, ToolContext, ToolResult


def _runner(ctx: ToolContext) -> ExecutionRunner:
    if ctx.runner is None:
        raise RuntimeError("no execution runner attached")
    return ctx.runner


def _build_command(args: dict) -> str:
    """Assemble the ``python -m pytest ...`` shell command (env-activatable).

    Returns a STRING (not an argv list) so :func:`_expand_env` can wrap it in
    the requested conda/venv activation. Every user-supplied fragment is
    shell-quoted so it cannot inject.
    """
    parts = ["python", "-m", "pytest"]
    if args.get("verbose"):
        parts.append("-v")
    if args.get("last_failed"):
        parts.append("--lf")
    if args.get("fail_fast"):
        parts.append("-x")
    if args.get("quiet"):
        parts.append("-q")
    # extra raw pytest args (e.g. "-k", "my_test", "-m", "slow")
    for a in (args.get("args") or []):
        parts.append(shlex.quote(str(a)))
    # the test target (file / dir / node id); default to the whole project
    target = args.get("test_path") or "."
    parts.append(shlex.quote(str(target)))
    return " ".join(parts)


# "3 passed, 1 failed, 2 skipped in 1.23s" / "no tests ran in 0.01s"
_SUMMARY_RE = re.compile(
    r"(\d+)\s+(passed|failed|error|errors|skipped|deselected|warnings?|xfailed|xpassed)"
)


def _parse_summary(stdout: str) -> dict:
    """Extract a small structured summary from pytest's final status line."""
    counts: dict[str, int] = {}
    for m in _SUMMARY_RE.finditer(stdout):
        counts[m.group(2).rstrip("s")] = int(m.group(1))
    # normalise the "error(s)" plural into a single key
    if "errors" in counts:
        counts["error"] = counts.pop("errors")
    summary = {
        "passed": counts.get("passed", 0),
        "failed": counts.get("failed", 0),
        "error": counts.get("error", 0),
        "skipped": counts.get("skipped", 0),
    }
    summary["ok"] = summary["failed"] == 0 and summary["error"] == 0
    return summary


async def pytest(args: dict, ctx: ToolContext) -> ToolResult:
    """Run the project's pytest suite and return a parsed summary + raw output."""
    # Remote project: run pytest on the remote host over ssh.
    if active_remote(ctx.project) is not None:
        from .exec_tools import _ssh_run
        cmd = _build_command(args)
        out = await _ssh_run(ctx, cmd, args.get("cwd"), args.get("timeout", 600.0))
        out["command"] = cmd
        out["summary"] = _parse_summary(out.get("stdout", ""))
        out["note"] = "ran pytest on the REMOTE host over ssh."
        return ToolResult.success(out)
    r = _runner(ctx)
    profile = args.get("profile", "build")
    cmd = _build_command(args)
    res = await r.run(
        project=ctx.project, command=cmd,
        execution=args.get("execution", "sandbox"),
        profile=profile,
        env_name=args.get("env"), cwd=args.get("cwd"),
        timeout=args.get("timeout", 600.0),
        project_id=ctx.project.id, session_id=ctx.session_id, store=ctx.store)
    out = {
        "command": cmd,
        "exit_code": res.exit_code,
        "stdout": res.stdout[-20000:],
        "stderr": res.stderr[-20000:],
        "timed_out": res.timed_out,
        "duration": res.duration,
        "profile": res.profile,
        "summary": _parse_summary(res.stdout),
    }
    if res.scratch:
        out["scratch"] = res.scratch
    return ToolResult.success(out)


def tools() -> list[Tool]:
    return [
        Tool("pytest",
             "Run the project's pytest test suite. Returns a parsed summary "
             "(passed/failed/error/skipped) plus the raw output. Defaults to the "
             "'build' sandbox profile (rw workspace + pypi) since tests usually "
             "write caches and import the project. Use test_path to target a "
             "file/dir/node, args for extra pytest flags (e.g. -k, -m, --lf).",
             {"type": "object", "properties": {
                 "test_path": {"type": "string",
                               "description": "file, dir, or node id to run (default: whole project)"},
                 "args": {"type": "array", "items": {"type": "string"},
                          "description": "extra pytest args, e.g. ['-k', 'test_foo', '-m', 'slow']"},
                 "verbose": {"type": "boolean", "description": "add -v"},
                 "quiet": {"type": "boolean", "description": "add -q"},
                 "last_failed": {"type": "boolean", "description": "add --lf (only re-run last failures)"},
                 "fail_fast": {"type": "boolean", "description": "add -x (stop at first failure)"},
                 "execution": {"type": "string", "enum": ["sandbox", "local"],
                               "description": "default sandbox"},
                 "profile": {"type": "string",
                             "enum": ["compute", "web", "web_scratch", "build", "device"],
                             "description": "sandbox profile; default build"},
                 "env": {"type": "string", "description": "conda env name or venv path"},
                 "cwd": {"type": "string"},
                 "timeout": {"type": "number", "description": "seconds (default 600)"}},
              "required": []},
             pytest, Risk.EXEC),
    ]
