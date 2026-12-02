"""Git tools for autonomous development (ledger: ``carrier.accept``).

branch/commit are auto per mode; push and PR are publication events — gated by
the permission node (branch-push auto, main/PR confirm by default, with a
user-requested allow-all override registered in the permission registry).
"""

from __future__ import annotations

import shlex
import subprocess

from ..core.permissions import Risk
from ..core.remote import active_remote
from .base import Tool, ToolContext, ToolResult


# A git op this long is hung (e.g. `git add -A` on a huge/wedged repo).
_GIT_TIMEOUT = 300  # seconds


def _git(ctx: ToolContext, *args: str, check: bool = True) -> str:
    # Remote project: run git on the remote host (the repo lives there).
    if active_remote(ctx.project) is not None:
        from ..core.remote import RemoteTransport, RemoteError
        rc = active_remote(ctx.project)
        t = RemoteTransport(rc)
        ws = rc.remote_workspace or ctx.project.workspace
        cmd = " ".join(["git", "-C", ws] + [shlex.quote(a) for a in args])
        try:
            cp = t._ssh(cmd)
        except RemoteError as e:
            if check:
                raise RuntimeError(str(e))
            return ""
        return cp.stdout.decode(errors="replace")
    try:
        r = subprocess.run(["git", "-C", ctx.project.workspace, *args],
                           capture_output=True, text=True, check=check,
                           timeout=_GIT_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"git {' '.join(args)} timed out after {_GIT_TIMEOUT}s") from e
    if r.returncode != 0 and check:
        raise RuntimeError(r.stderr.strip() or r.stdout.strip())
    return r.stdout


def git_status(args: dict, ctx: ToolContext) -> ToolResult:
    return ToolResult.success({"status": _git(ctx, "status", "--porcelain", check=False),
                               "branch": _git(ctx, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()})


def git_diff(args: dict, ctx: ToolContext) -> ToolResult:
    staged = bool(args.get("staged", False))
    a = ["diff", "--cached"] if staged else ["diff", "HEAD"]
    return ToolResult.success({"diff": _git(ctx, *a, check=False)})


def git_commit(args: dict, ctx: ToolContext) -> ToolResult:
    msg = args.get("message", "carrier: commit")
    _git(ctx, "add", "-A", check=False)
    sha = _git(ctx, "commit", "-m", msg, "--allow-empty", check=False).strip()
    return ToolResult.success({"message": msg, "sha": sha or None})


def git_branch(args: dict, ctx: ToolContext) -> ToolResult:
    op = args.get("op", "list")
    name = args.get("name")
    if op == "list":
        return ToolResult.success({"branches": _git(ctx, "branch", "-a", check=False).splitlines()})
    if op == "create":
        _git(ctx, "checkout", "-b", name, check=False)
        return ToolResult.success({"branch": name})
    if op == "switch":
        _git(ctx, "checkout", name, check=False)
        return ToolResult.success({"branch": name})
    return ToolResult.failure(f"unknown branch op: {op}")


def git_push(args: dict, ctx: ToolContext) -> ToolResult:
    # Gated: the permission node checks Risk.NET for this (remote host must be
    # allowlisted); branch-push auto vs main/PR confirm is a mode policy.
    remote = args.get("remote", "origin")
    branch = args.get("branch", "HEAD")
    out = _git(ctx, "push", remote, branch, check=False)
    return ToolResult.success({"pushed": True, "output": out})


def git_pr(args: dict, ctx: ToolContext) -> ToolResult:
    # Always a confirmation-level publication event in v1.
    base = args.get("base", "main")
    head = _git(ctx, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
    return ToolResult.success({
        "note": f"open a PR from {head} -> {base} via your git host",
        "base": base, "head": head,
        "command_hint": f"gh pr create --base {base} --head {head}"})


def tools() -> list[Tool]:
    return [
        Tool("git_status", "Show working tree status and current branch.",
             {"type": "object", "properties": {}}, git_status, Risk.READ),
        Tool("git_diff", "Show diff (staged or vs HEAD).",
             {"type": "object", "properties": {"staged": {"type": "boolean"}}},
             git_diff, Risk.READ),
        Tool("git_commit", "Stage all and commit with a message.",
             {"type": "object", "properties": {"message": {"type": "string"}},
              "required": ["message"]},
             git_commit, Risk.WRITE),
        Tool("git_branch", "List, create, or switch branches.",
             {"type": "object", "properties": {
                 "op": {"type": "string", "enum": ["list", "create", "switch"]},
                 "name": {"type": "string"}}, "required": ["op"]},
             git_branch, Risk.WRITE),
        Tool("git_push", "Push a branch to a remote (gated by API allowlist).",
             {"type": "object", "properties": {
                 "remote": {"type": "string"}, "branch": {"type": "string"}}},
             git_push, Risk.NET),
        Tool("git_pr", "Prepare a pull/merge request (base<-head).",
             {"type": "object", "properties": {"base": {"type": "string"}, "head": {"type": "string"}}},
             git_pr, Risk.NET),
    ]
