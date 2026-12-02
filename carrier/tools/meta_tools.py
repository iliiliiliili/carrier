"""Meta tools: ask_user, request_allow, notify, report_event, project ops
(ledger: ``carrier.ask_user``, ``carrier.permissions``, ``carrier.projects``).

``ask_user`` raises :class:`AskUser` which the agent runner converts into a
durable LangGraph ``interrupt()`` (question routed to the originating
channel); the answer resumes the run. ``request_allow`` is the
ask-once-then-allow grant path: the user's yes registers a scoped grant in the
permission registry and logs it to the audit trail.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass

from ..core.permissions import PermissionRegistry, Risk
from .base import Tool, ToolContext, ToolResult


class AskUser(Exception):
    """Raised by ask_user/request_allow; the runner turns it into an interrupt."""

    def __init__(self, question: dict, purpose: str = "ask") -> None:
        self.question = question
        self.purpose = purpose
        super().__init__(f"ask_user: {question.get('header', '')}")


def ask_user(args: dict, ctx: ToolContext) -> ToolResult:
    q = {
        "kind": args.get("kind", "single"),          # single | multi | freeform
        "header": args.get("header", "question"),
        "question": args.get("question", ""),
        "options": args.get("options", []),
        "context": args.get("context", ""),
    }
    raise AskUser(q, purpose="ask")


def ask_choice(args: dict, ctx: ToolContext) -> ToolResult:
    """Multiple-choice question: present 2–6 options the user can pick from.

    The user may select several options (returned comma-joined) OR reply
    with free text — the reply is always returned verbatim as the tool
    result, so the model decides how to interpret it.
    """
    opts = [str(o).strip() for o in (args.get("options") or []) if str(o).strip()]
    if len(opts) < 2:
        return ToolResult.failure("ask_choice needs at least 2 options "
                                  f"(got {len(opts)}) — use ask_user for open questions")
    opts = opts[:6]  # keep the card readable
    q = {
        "kind": "multi",
        "header": args.get("header", "choose"),
        "question": args.get("question", ""),
        "options": opts,
        "context": args.get("context", ""),
    }
    raise AskUser(q, purpose="ask")


def _normalize_risks(args: dict) -> list[Risk]:
    """Collect the risk classes a request_allow call is asking for.

    Accepts a single ``risk`` (string or list) and/or a ``risks`` list.
    De-duplicates while preserving order; defaults to WRITE when neither is
    given (legacy behaviour).
    """
    out: list[Risk] = []
    seen: set[str] = set()

    def _add(r: Risk) -> None:
        if r.value not in seen:
            seen.add(r.value)
            out.append(r)

    raw = args.get("risks")
    if raw is None:
        raw = args.get("risk", "write")
    if isinstance(raw, (list, tuple)):
        for item in raw:
            try:
                _add(Risk(item))
            except ValueError:
                continue
    else:
        try:
            _add(Risk(raw))
        except ValueError:
            _add(Risk.WRITE)
    # also honour an explicit `risk` alongside a `risks` list
    if "risk" in args and "risks" in args:
        try:
            _add(Risk(args["risk"]))
        except ValueError:
            pass
    return out or [Risk.WRITE]


def request_allow(args: dict, ctx: ToolContext) -> ToolResult:
    """Ask the user to allow a scoped operation, then register the grant(s).

    ``scope`` is a path prefix (a FILE or a FOLDER, e.g. ``/tmp/<proj>`` or
    ``/home/io/code/other-project``), a device (e.g. ``/dev/ttyACM0``), a
    network host, or a capability scope (``ssh-local``). A folder scope
    covers every path under it — so requesting READ on another project's
    folder once is enough to read any file inside it, instead of asking per
    file.

    ``risk`` (single) or ``risks`` (list) name the operation(s) to allow for
    that scope: ``read`` / ``write`` / ``delete`` / ``exec`` / ``exec_local``
    / ``net``. Pass every risk you need in ONE call so the user approves a
    single, clearly-labelled request (e.g. ``risks: ["read", "write"]`` on a
    folder) rather than being prompted once per risk.

    The grant is recorded with the requesting run and optional TTL, and
    logged to the audit trail.
    """
    scope = args["scope"]
    risks = _normalize_risks(args)
    purpose = args.get("purpose", f"allow {scope}")
    ttl = args.get("ttl_seconds")

    risk_labels = {
        Risk.READ: "read", Risk.WRITE: "write", Risk.DELETE: "delete",
        Risk.EXEC: "exec", Risk.EXEC_LOCAL: "exec (unsandboxed)",
        Risk.NET: "network",
    }
    what = " + ".join(risk_labels.get(r, r.value) for r in risks)
    q = {
        "kind": "single",
        "header": "request allow",
        "question": (f"{purpose}\n"
                     f"Allow **{what}** access to `{scope}` "
                     f"({'for ' + str(ttl) + 's' if ttl else 'for this session'})?"),
        "options": ["Yes, allow", "No"],
        "scope": scope,
        "risk": risks[0].value,
        "risks": [r.value for r in risks],
    }
    raise AskUser(q, purpose="request_allow")


def notify(args: dict, ctx: ToolContext) -> ToolResult:
    """Push a message to the user's channels (not a question — no pause)."""
    message = args.get("message", "")
    if ctx.runner is not None and hasattr(ctx.runner, "notify_message"):
        ctx.runner.notify_message(ctx.project.id, {"type": "message", "text": message})
    return ToolResult.success({"notified": True, "message": message})


def report_event(args: dict, ctx: ToolContext) -> ToolResult:
    """Record an in-project event into the signal log (audit + triage input)."""
    store = ctx.store
    if store is not None:
        store.log_action(ctx.project.id, ctx.session_id, "event", {
            "level": args.get("level", "info"), "event": args.get("event", ""),
            "context": args.get("context", {}), "at": time.time(),
        })
    return ToolResult.success({"recorded": True})


def list_projects(args: dict, ctx: ToolContext) -> ToolResult:
    from ..projects.manager import all_projects
    return ToolResult.success([
        {"id": p.id, "name": p.name, "workspace": p.workspace,
         "mode_default": p.mode_default, "evidence_mcp": p.evidence_mcp}
        for p in all_projects()])


def declare_needs(args: dict, ctx: ToolContext) -> ToolResult:
    """Up-front grant of declared capability scopes (prompt-and-wait).

    The agent is instructed to pass ALL needs it will require in a single call.
    For the first not-yet-granted need this raises :class:`AskUser` — the runner
    interrupts, routes the question to the user's channel, and on resume
    (``_apply_answer``) registers a grant (yes) or a session denial (no). The
    agent then re-calls declare_needs (now that the scope is granted/denied) and
    gets back the final granted/denied summary. Because each scope is either
    granted, denied, or already in use, this converges after at most one prompt
    per distinct scope.
    """
    from ..exec.runner import profile_scope

    perm = ctx.registry  # PermissionRegistry (the gate uses ctx.registry too)

    def _risk(scope: str) -> Risk:
        return Risk.EXEC_LOCAL if scope == "local-exec" else Risk.EXEC

    scopes: list[str] = []
    for n in args.get("needs", []):
        n = str(n).strip()
        if not n:
            continue
        scopes.append(n if n == "local-exec" else profile_scope(n))

    granted, denied = [], []
    for scope in scopes:
        if perm.has_grant(scope, _risk(scope)):
            granted.append(scope)
            continue
        if perm.is_denied(scope):
            denied.append(scope)
            continue
        # Prompt-and-wait: interrupt the run, ask the user, and resume with the
        # grant/deny applied by the runner's _apply_answer.
        q = {
            "kind": "single",
            "header": "capability",
            "question": (f"You need the `{scope}` capability (a sandbox profile "
                         f"or an unsandboxed local run). Allow it for this task?"),
            "options": ["Yes, allow", "No, block"],
            "allow_freeform": False,
            "default": "Yes, allow",
            "purpose": "declare_needs",
            "scope": scope,
            "risk": _risk(scope).value,
        }
        raise AskUser(q, purpose="declare_needs")

    return ToolResult.success({
        "granted": granted,
        "denied": denied,
        "note": ("Granted scopes are allowed for the rest of the session. "
                 "Denied scopes are hard-blocked — do not retry them."),
    })


def propose_toolset(args: dict, ctx: ToolContext) -> ToolResult:
    """Propose a change to the system's toolset (auto-propose mode).

    The agent is working autonomously and hit a wall: a tool failed, or a
    capability it needs does not exist. Rather than silently giving up or
    hacking around it, it STOPS and proposes how to change the toolset so its
    work goes better. This raises :class:`AskUser` — the runner interrupts,
    routes the proposal to the user's channel, and resumes with the answer.

    The proposal is advisory: the user may accept (carrier will be updated to
    add/fix the tool), decline, or reply with their own direction. The answer
    is returned verbatim as the tool result so the model can continue (or
    stop) accordingly.
    """
    problem = (args.get("problem") or "").strip()
    proposal = (args.get("proposal") or "").strip()
    if not problem and not proposal:
        return ToolResult.failure(
            "propose_toolset needs a 'problem' (what failed / what is missing) "
            "and/or a 'proposal' (how to change the toolset to fix it)")
    q = {
        "kind": "freeform",
        "header": "toolset proposal",
        "question": (
            "I'm working autonomously and hit a wall with the toolset.\n\n"
            f"**Problem:** {problem or '(not stated)'}\n\n"
            f"**Proposed change:** {proposal or '(not stated)'}\n\n"
            "Should I make this change to the toolset, or would you prefer a "
            "different approach? (Reply with your decision — accept, decline, "
            "or steer me.)"
        ),
        "context": "auto-propose mode: the agent stopped to propose a toolset change",
        "purpose": "propose_toolset",
    }
    raise AskUser(q, purpose="propose_toolset")


def create_project(args: dict, ctx: ToolContext) -> ToolResult:
    from ..projects.create import CreateProjectSpec, create_project as _create
    cfg = _create(CreateProjectSpec(
        name=args["name"], workspace=args["workspace"],
        language=args.get("language", "python"),
        mode_default=args.get("mode_default", ctx.project.mode_default),
        allowed_apis=args.get("allowed_apis"),
        model=args.get("model", ""),
        evidence_mcp=bool(args.get("evidence_mcp", False)),
        declared_surface=args.get("declared_surface"),
    ))
    return ToolResult.success({"id": cfg.id, "name": cfg.name,
                               "workspace": cfg.workspace})


async def delayed_tool(args: dict, ctx: ToolContext) -> ToolResult:
    """Execute another tool after a delay.

    The inner tool's permission gate is checked BEFORE the delay, so a
    confirmation prompt (if any) happens now — not after the wait. On the
    ALLOW path we sleep, then dispatch the inner tool (which re-runs the gate
    and executes). Because the gate is resolved before the sleep, the sleep
    happens exactly once even if the graph re-dispatches after a user answer.
    """
    from .base import (ToolBlocked, ToolGate, _block_reason, _gate_question,
                       _infer_target)
    from ..core.permissions import decide

    inner = args.get("tool")
    if not inner:
        return ToolResult.failure("delayed_tool needs a 'tool' name")
    inner_args = args.get("args") or {}
    if not isinstance(inner_args, dict):
        return ToolResult.failure("'args' must be an object of the inner tool's arguments")
    try:
        delay = max(0.0, min(float(args.get("delay_seconds", 0)), 3600.0))
    except (TypeError, ValueError):
        return ToolResult.failure("'delay_seconds' must be a number (seconds)")

    reg = getattr(getattr(ctx, "agent", None), "registry", None)
    if reg is None:
        return ToolResult.failure("no tool registry available to dispatch the inner tool")
    try:
        tool = reg.get(inner)
    except Exception:
        return ToolResult.failure(f"unknown tool {inner!r} — check the tool name")

    # Resolve the inner tool's permission decision NOW (before sleeping) so a
    # confirmation prompt is raised immediately. The graph catches ToolGate,
    # asks the user, and re-dispatches THIS tool — at which point the grant is
    # registered, decide() returns ALLOW, and we sleep + execute exactly once.
    from ..core.remote import active_remote
    rc = active_remote(ctx.project)
    remote = rc is not None
    eff_dir = (rc.remote_workspace or ctx.project.workspace) if remote else ctx.project.workspace
    target = _infer_target(inner, inner_args, eff_dir)
    risk = tool.risk
    if remote and risk in (Risk.EXEC, Risk.EXEC_LOCAL):
        # Remote command exec has no sandbox → gate like local-exec (ssh-local).
        target = "ssh-local"
        risk = Risk.EXEC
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
    )
    if decision == "confirm":
        raise ToolGate(inner, _gate_question(tool, inner_args, target))
    if decision == "block":
        raise ToolBlocked(inner, _block_reason(tool, inner_args, target))

    if delay > 0:
        await asyncio.sleep(delay)
    res = await reg.dispatch(inner, inner_args, ctx)
    return res


def tools() -> list[Tool]:
    return [
        Tool("ask_user", "Ask the user a question (single/multi choice or freeform) — pauses the run until answered.",
             {"type": "object", "properties": {
                 "question": {"type": "string"},
                 "header": {"type": "string"},
                 "kind": {"type": "string", "enum": ["single", "multi", "freeform"]},
                 "options": {"type": "array", "items": {"type": "string"}},
                 "context": {"type": "string"}},
              "required": ["question"]},
             ask_user, Risk.META),
        Tool("ask_choice",
             "Ask the user a MULTIPLE-CHOICE question: present 2–6 options to pick "
             "from (they may select several, or reply with free text — either "
             "answer comes back verbatim so you decide how to use it). Use for "
             "decisions with a small known set (which file? which approach?) "
             "instead of open-ended ask_user.",
             {"type": "object", "properties": {
                 "question": {"type": "string"},
                 "header": {"type": "string"},
                 "options": {"type": "array", "items": {"type": "string"},
                             "description": "2–6 short options"},
                 "context": {"type": "string"}},
              "required": ["question", "options"]},
             ask_choice, Risk.META),
        Tool("request_allow",
             "Ask the user to allow a scoped operation, then register a persistent grant. "
             "Use for reading/writing files OUTSIDE the project dir (risk read/write, "
             "scope = the path prefix), a device, an unsandboxed host run "
             "(risk exec_local), a REMOTE (SSH) project's command ops (risk exec, scope "
             "'ssh-local'), OR a network host that is not in the project's API "
             "allowlist (risk net, scope = the host, e.g. support.example.com). "
             "scope may be a FOLDER: a grant on a folder covers every path under it, "
             "so to analyze another project request read (or read+write) on its folder "
             "ONCE instead of asking per file. Pass every risk you need in one call "
             "via `risks` so the user approves a single clearly-labelled request.",
             {"type": "object", "properties": {
                 "scope": {"type": "string",
                           "description": ("a path prefix — a FILE or a FOLDER (e.g. "
                                           "/tmp/proj-x, or another project's folder "
                                           "/home/io/code/other-project; a folder grant "
                                           "covers everything under it), a device "
                                           "(e.g. /dev/ttyACM0), 'ssh-local' for a "
                                           "remote project's command execution, or a "
                                           "network host (e.g. support.example.com) "
                                           "when risk=net")},
                 "risk": {"type": "string",
                          "enum": ["read", "write", "delete", "exec", "exec_local", "net"],
                          "description": "the operation to allow (use `risks` for several)"},
                 "risks": {"type": "array", "items": {"type": "string",
                          "enum": ["read", "write", "delete", "exec", "exec_local", "net"]},
                          "description": ("several operations to allow on this scope in "
                                          "ONE request, e.g. [\"read\", \"write\"] on a "
                                          "folder — preferred over multiple calls")},
                 "purpose": {"type": "string"},
                 "ttl_seconds": {"type": "number"}},
              "required": ["scope", "purpose"]},
             request_allow, Risk.META),
        Tool("notify", "Push a message to the user's channels without pausing.",
             {"type": "object", "properties": {
                 "message": {"type": "string"},
                 "channels": {"type": "array", "items": {"type": "string"}}},
              "required": ["message"]},
             notify, Risk.META),
        Tool("report_event", "Record an in-project event for triage/audit.",
             {"type": "object", "properties": {
                 "event": {"type": "string"},
                 "level": {"type": "string", "enum": ["info", "warn", "error"]},
                 "context": {"type": "object"}},
              "required": ["event"]},
             report_event, Risk.META),
        Tool("list_projects", "List all registered projects.",
             {"type": "object", "properties": {}},
             list_projects, Risk.META),
        Tool("create_project", "Create a new project (workspace, language, evidence MCP opt-in).",
             {"type": "object", "properties": {
                 "name": {"type": "string"},
                 "workspace": {"type": "string"},
                 "language": {"type": "string"},
                 "mode_default": {"type": "string"},
                 "allowed_apis": {"type": "array", "items": {"type": "string"}},
                 "model": {"type": "string"},
                 "evidence_mcp": {"type": "boolean"},
                 "declared_surface": {"type": "object"}},
              "required": ["name", "workspace"]},
             create_project, Risk.META),

        Tool("declare_needs",
             "Declare, UP FRONT, the extra capabilities you will need for this task "
             "(sandbox profiles like web/build/web_scratch/device, or 'local-exec' "
             "for unsandboxed runs). Each one not already granted prompts the user "
             "to allow or block it now — so nothing is interrupted mid-work. "
             "Call once at the start of a task before using those capabilities.",
             {"type": "object", "properties": {
                 "needs": {"type": "array", "items": {"type": "string"},
                           "description": 'capability scopes, e.g. ["web","build","local-exec"]'}},
              "required": ["needs"]},
             declare_needs, Risk.META),
        Tool("propose_toolset",
             "STOP and propose a change to the system's toolset. Use in "
             "auto-propose mode when a tool FAILS or a capability you need "
             "does not EXIST: describe the problem and how to change the "
             "toolset (add/fix a tool, a new parameter, a new profile) so your "
             "work goes better. This pauses the run and asks the user to "
             "accept, decline, or steer — do NOT silently give up or hack "
             "around the gap.",
             {"type": "object", "properties": {
                 "problem": {"type": "string",
                             "description": "what failed or what capability is missing"},
                 "proposal": {"type": "string",
                              "description": "how to change the toolset to fix it (new tool, new parameter, new profile, etc.)"}},
              "required": ["problem", "proposal"]},
             propose_toolset, Risk.META),
        Tool("delayed_tool",
             "Execute another tool after a delay (seconds). The inner tool's "
             "permission check happens NOW (a confirmation prompt, if any, is "
             "raised immediately — not after the wait); the tool itself runs "
             "after the delay. Use for 'do X in N seconds' one-shot delays. "
             "For repeating/polling delays use dww_schedule (browser) or a "
             "bg_run loop instead.",
             {"type": "object", "properties": {
                 "tool": {"type": "string",
                          "description": "the tool to execute (e.g. 'run', 'web_open', 'bg_status')"},
                 "args": {"type": "object",
                          "description": "the inner tool's arguments"},
                 "delay_seconds": {"type": "number",
                                   "description": "how long to wait before executing (0–3600)"}},
              "required": ["tool", "args", "delay_seconds"]},
             delayed_tool, Risk.META),
    ]
