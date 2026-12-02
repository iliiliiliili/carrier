"""Tool base, context, registry, and the permission gate (ledger: ``carrier.tools``, ``carrier.modes``).

Every tool has a name, a JSON schema (for the LLM's function-calling), a risk
class, and a handler. Dispatch is the single choke point: before any handler
runs, :func:`carrier.core.permissions.decide` is consulted.

- ``ALLOW``   -> handler runs
- ``CONFIRM`` -> a :class:`ToolGate` is raised; the agent graph catches it and
                 turns it into an ``ask_user`` interrupt routed to the
                 originating channel
- ``BLOCK``   -> a :class:`ToolBlocked` is raised with a reason; the agent is
                 expected to call ``request_allow`` first
"""

from __future__ import annotations

import abc
import asyncio
import inspect
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.permissions import Decision, Mode, PermissionRegistry, Risk, decide
from ..projects.manager import ProjectConfig


@dataclass
class ToolContext:
    """Per-call context passed to every tool handler."""

    project: ProjectConfig
    mode: Mode
    session_id: str
    channel: str = "console"
    registry: PermissionRegistry = field(default_factory=PermissionRegistry)
    # runtime collaborators (injected by the runner)
    store: Any = None                 # StateStore
    ask: Callable[[dict], Any] | None = None   # raises interrupt; returns answer
    workers: Any = None              # WorkerSupervisor
    runner: Any = None               # ExecutionRunner
    evidence: Any = None             # ProjectEvidence (in-process evidence toolset), if adopted
    agent: Any = None                # AgentRunner (self) — for self-dev run inspection


class ToolGate(Exception):
    """Raised when a tool needs confirmation before it may run."""

    def __init__(self, tool: str, question: dict[str, Any]) -> None:
        self.tool = tool
        self.question = question
        super().__init__(f"tool {tool!r} requires confirmation")


class ToolBlocked(Exception):
    """Raised when a tool is hard-blocked by policy (no grant / not allowlisted)."""

    def __init__(self, tool: str, reason: str) -> None:
        self.tool = tool
        self.reason = reason
        super().__init__(f"tool {tool!r} blocked: {reason}")


@dataclass
class ToolResult:
    ok: bool
    data: Any = None
    error: str | None = None

    @classmethod
    def success(cls, data: Any = None) -> "ToolResult":
        return cls(ok=True, data=data)

    @classmethod
    def failure(cls, error: str) -> "ToolResult":
        return cls(ok=False, error=error)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]       # JSON schema
    handler: Callable[[dict, ToolContext], ToolResult]
    risk: Risk = Risk.READ
    selfdev: bool = False            # True = only visible/dispatchable on self_dev projects

    def to_llm(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters or {"type": "object", "properties": {}},
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def add(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def add_many(self, tools: list[Tool]) -> None:
        for t in tools:
            self.add(t)

    def get(self, name: str) -> Tool:
        return self._tools[name]

    def names(self) -> list[str]:
        return list(self._tools)

    def schemas(self, self_dev: bool = False) -> list[dict[str, Any]]:
        """Tool schemas for the LLM.

        When ``self_dev`` is False (the default), tools flagged
        ``selfdev=True`` are EXCLUDED so the model never even sees them.
        """
        return [t.to_llm() for t in self._tools.values()
                if self_dev or not t.selfdev]

    # -- dispatch with the permission gate -------------------------------------
    async def dispatch(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        tool = self.get(name)
        # Self-dev tools are hard-blocked on non-self_dev projects (belt +
        # braces in case the model hallucinates a call to a hidden tool).
        if tool.selfdev and not getattr(ctx.project, "self_dev", False):
            raise ToolBlocked(name, "self-dev tool — requires a self_dev project")
        from ..core.remote import active_remote
        rc = active_remote(ctx.project)
        remote = rc is not None
        # A remote project is treated EXACTLY like a local one: the remote
        # workspace is the "project home" (free writes inside, grant-gated
        # outside) and exec uses per-host scopes (``ssh:compute``, …).
        eff_dir = (rc.remote_workspace or ctx.project.workspace) if remote else ctx.project.workspace
        target = _infer_target(name, args, eff_dir)
        risk = tool.risk
        if remote:
            # Over SSH there is NO sandbox — every command runs directly on the
            # remote host. So ALL remote command execution is gated like local
            # unsandboxed exec (``local-exec``): a single ``ssh-local`` scope,
            # ask-once-then-allow. File ops are gated by path (the remote
            # workspace is the project home). This is honest about the blast
            # radius and avoids "one permission = everything auto".
            if risk in (Risk.EXEC, Risk.EXEC_LOCAL):
                target = "ssh-local"
                risk = Risk.EXEC
        # The per-run scratch dir lives OUTSIDE the project workspace
        # (carrier_home()/scratch/<project.id>/...). Reading the agent's own
        # scratch results must stay free, so exempt that prefix from the
        # "read outside project requires permission" gate.
        free_read: list[str] = []
        try:
            from ..core.config import carrier_home
            free_read = [str(carrier_home() / "scratch" / ctx.project.id)]
        except Exception:
            free_read = []
        decision = decide(
            ctx.mode, risk,
            target=target,
            project_dir=eff_dir,
            declared_surface=ctx.project.surface_paths,
            allowlist=ctx.project.allowed_apis,
            registry=ctx.registry,
            allow_sandbox_exec=bool(getattr(ctx.project, "allow_sandbox_exec", True)),
            remote=remote,
            remote_workspace=eff_dir,
            free_read_prefixes=free_read,
        )
        if decision == Decision.ALLOW:
            result = tool.handler(args, ctx)
            if inspect.isawaitable(result):
                result = await result
            return result
        if decision == Decision.CONFIRM:
            # Remote uses the SAME scope logic as local: exec is the
            # ``ssh-local`` scope, write/delete are per-path. "Yes" registers a
            # scoped grant (ask-once-then-allow), "No" a denial.
            q = _gate_question(tool, args, target)
            # Keep the grant's risk consistent with the normalized decision risk
            # (remote exec is gated as Risk.EXEC under the ``ssh-local`` scope).
            if risk != tool.risk:
                q["risk"] = risk.value
            raise ToolGate(name, q)
        raise ToolBlocked(name, _block_reason(tool, args, target))

    def dispatch_sync(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """Convenience for non-async callers (CLI, tests)."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.dispatch(name, args, ctx))
        raise RuntimeError("call the async dispatch() inside a running loop")


def _infer_target(name: str, args: dict[str, Any], project_dir: str | None = None) -> str | None:
    for key in ("path", "file", "dir", "target"):
        if key in args and isinstance(args[key], str):
            val = args[key]
            # resolve relative paths against the project dir so the
            # inside-project boundary check is correct
            if not os.path.isabs(val) and project_dir:
                val = os.path.normpath(os.path.join(project_dir, val))
            return val
    if "device" in args and isinstance(args["device"], str):
        return args["device"]
    # network tools with a fixed provider host: target = that host, so the
    # API allowlist check applies to the real destination
    _provider_hosts = {
        "web_search": "duckduckgo.com",
        "paper_search": "api.openalex.org",
        # whatsapp_send: a fixed grantable scope so the inline gate can
        # register a real net grant (otherwise target=None -> _apply_answer
        # records nothing on "Yes" -> re-dispatch re-raises ToolGate ->
        # "user declined to allow 'whatsapp_send'").
        "whatsapp_send": "whatsapp",
    }
    if name in _provider_hosts:
        return _provider_hosts[name]
    # run / bg_run / exec_code / pytest: scope = the capability being
    # exercised (sandbox profile, or the unsandboxed local-exec scope).
    # compute = default (no target needed).
    if name in ("run", "bg_run", "terminal_start", "exec_code", "pytest"):
        if args.get("execution") == "local":
            return "local-exec"
        from ..exec.runner import profile_scope
        return profile_scope(args.get("profile", "compute"))
    if "url" in args and isinstance(args["url"], str):
        from urllib.parse import urlparse
        host = urlparse(args["url"]).netloc
        if host:
            return host
    # fetch_batch: a LIST of urls — gate on the first URL's host (the inline
    # allow-once flow then covers it; the handler enforces per-host).
    if name == "fetch_batch" and isinstance(args.get("urls"), list) and args["urls"]:
        from urllib.parse import urlparse
        host = urlparse(str(args["urls"][0])).netloc
        if host:
            return host
    # ev_record: a Risk.WRITE tool with NO path arg (it writes to the project's
    # evidence ledger, not a file). Give it a fixed grantable scope so the
    # inline gate can register a real grant on "Yes" (otherwise target=None ->
    # _apply_answer records nothing -> re-dispatch re-raises ToolGate ->
    # "user declined to allow 'ev_record'" forever). Mirrors whatsapp_send.
    if name == "ev_record":
        return "evidence-ledger"
    if name in ("git_push", "git_pr"):
        import subprocess
        try:
            out = subprocess.run(["git", "remote", "get-url",
                                  args.get("remote", "origin")],
                                 capture_output=True, text=True, timeout=5).stdout
            host = out.strip().split("@")[-1].split(":")[-1].split("/")[0]
            return host
        except Exception:
            return None
    return None


def _gate_question(tool: Tool, args: dict[str, Any], target: str | None) -> dict[str, Any]:
    """Build a human-readable confirmation question (rendered by the channel)."""
    # surface the most relevant arg (command, path, URL, etc.)
    detail = ""
    for key in ("command", "path", "file", "dir", "url", "device", "text"):
        if key in args and isinstance(args[key], str):
            detail = args[key]
            break
    if not detail and args:
        detail = ", ".join(f"{k}={v!r}" for k, v in list(args.items())[:3])

    risk_label = {
        Risk.READ: "Read a file outside the project",
        Risk.EXEC: "Run a command (sandboxed)",
        Risk.EXEC_LOCAL: "Run a command on the host (unsandboxed)",
        Risk.WRITE: "Write to a file",
        Risk.DELETE: "Delete a file",
        Risk.NET: "Make a network request",
    }.get(tool.risk, f"Use the '{tool.name}' tool")

    # complementary context that isn't already shown in the detail line
    ctx_bits = []
    if tool.risk in (Risk.EXEC, Risk.EXEC_LOCAL):
        ctx_bits.append(args.get("execution", "sandbox") + " execution")
    if args.get("env"):
        ctx_bits.append(f"env: {args['env']}")
    if args.get("cwd"):
        ctx_bits.append(f"cwd: {args['cwd']}")
    # Remote (SSH) project: make it explicit that this reaches a remote host.
    if target and (target.startswith("ssh:") or target == "ssh-local"):
        ctx_bits.append("REMOTE host (ssh)")
    desc = " · ".join(ctx_bits) if ctx_bits else tool.description

    options = ["Yes — allow this once", "No — refuse"]
    if tool.risk in (Risk.READ, Risk.WRITE, Risk.DELETE, Risk.EXEC, Risk.EXEC_LOCAL, Risk.NET) and target:
        options.append("Always allow this scope")
    q = {
        "kind": "single",
        "header": "permission check",
        "action": risk_label,
        "tool": tool.name,
        "description": desc,
        "detail": detail,
        "risk": tool.risk.value,
        "question": (f"{risk_label}\n"
                     f"  {detail if detail else tool.description}\n"
                     f"Approve?"),
        "options": options,
        "args": args,
        "target": target,
    }
    # A grantable scope means "Yes" can register an ask-once-then-allow grant
    # and "No" records a session denial. Applies to exec, local-exec, net, and
    # write/delete (so "Always allow this scope" can register a persistent
    # grant for a path or a fixed scope like the evidence ledger).
    if target and tool.risk in (Risk.EXEC, Risk.EXEC_LOCAL, Risk.NET, Risk.WRITE, Risk.DELETE):
        q["scope"] = target
    return q


def is_free_text_reply(question: Any, answer: Any) -> bool:
    """True iff the user answered a permission/confirmation prompt with FREE
    TEXT rather than clicking one of its predefined option buttons.

    - Question *has* options, answer matches one → False (a button click)
    - Question *has* options, answer is none of them → True (free text)
    - Question has *no* options (e.g. an ``ask_user`` free-form question) →
      False — any reply to such a question is a direct answer, not a
      "redirect the model" signal.

    When this returns True on a permission gate, the model is expected to
    TALK or ACT DIFFERENTLY based on the user's text — NOT to re-issue the
    gated call and NOT to treat the text as a plain accept/decline.
    """
    q = getattr(question, "question", None)
    q = q if isinstance(q, dict) else (question if isinstance(question, dict) else {})
    opts = q.get("options") or []
    if not opts:
        return False
    s = str(answer).strip()
    return not any(s == str(o).strip() for o in opts)


def _block_reason(tool: Tool, args: dict[str, Any], target: str | None) -> str:
    if tool.risk == Risk.NET:
        return f"{target or 'this endpoint'} is not in the project's API allowlist"
    if tool.risk == Risk.EXEC_LOCAL:
        return f"unsandboxed exec of {target!r} is outside the declared surface; call request_allow first"
    return f"{target or 'this operation'} is outside the declared surface; call request_allow first"


# ---- registration of the standard tool families -------------------------------

def build_default_registry() -> ToolRegistry:
    from . import (dww, env_tools, evidence, exec_tools, fs, git_tools,
                   meta_tools, net_tools, pytest_tools, search, selfdev,
                   todolist, web_tools, whatsapp_tools)

    reg = ToolRegistry()
    reg.add_many(fs.tools())
    reg.add_many(search.tools())
    reg.add_many(evidence.tools())
    reg.add_many(exec_tools.tools())
    reg.add_many(pytest_tools.tools())
    reg.add_many(git_tools.tools())
    reg.add_many(env_tools.tools())
    reg.add_many(meta_tools.tools())
    reg.add_many(web_tools.tools())
    reg.add_many(net_tools.tools())
    reg.add_many(dww.tools())
    reg.add_many(whatsapp_tools.tools())
    reg.add_many(todolist.tools())
    # carrier self-dev tools (service mgmt, run/chat inspection). They are
    # always REGISTERED but only VISIBLE/dispatchable on self_dev projects
    # (gated in ToolRegistry.schemas + dispatch).
    reg.add_many(selfdev.tools())
    return reg
