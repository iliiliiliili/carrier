"""Meta tools: ask_user, request_allow, notify, report_event, project ops
(ledger: ``carrier.ask_user``, ``carrier.permissions``, ``carrier.projects``).

``ask_user`` raises :class:`AskUser` which the agent runner converts into a
durable LangGraph ``interrupt()`` (question routed to the originating
channel); the answer resumes the run. ``request_allow`` is the
ask-once-then-allow grant path: the user's yes registers a scoped grant in the
permission registry and logs it to the audit trail.
"""

from __future__ import annotations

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


def request_allow(args: dict, ctx: ToolContext) -> ToolResult:
    """Ask the user to allow a scoped operation, then register the grant.

    ``scope`` is a path prefix (e.g. ``/tmp/<proj>``) or a device
    (e.g. ``/dev/ttyACM0``); the grant is recorded with the requesting run
    and optional TTL, and logged to the audit trail.
    """
    scope = args["scope"]
    risk = Risk(args.get("risk", "write"))
    purpose = args.get("purpose", f"allow {scope}")
    ttl = args.get("ttl_seconds")
    q = {
        "kind": "single",
        "header": "request allow",
        "question": (f"{purpose}. Allow access to `{scope}` "
                     f"({'for ' + str(ttl) + 's' if ttl else 'for this session'})?"),
        "options": ["Yes, allow", "No"],
        "scope": scope, "risk": risk.value,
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
             "Use for out-of-surface file writes, a device, an unsandboxed host run "
             "(risk exec_local), OR a network host that is not in the project's API "
             "allowlist (risk net, scope = the host, e.g. support.example.com).",
             {"type": "object", "properties": {
                 "scope": {"type": "string",
                           "description": ("path prefix (e.g. /tmp/proj-x), a device "
                                           "(e.g. /dev/ttyACM0), or a network host "
                                           "(e.g. support.example.com) when risk=net")},
                 "risk": {"type": "string",
                          "enum": ["write", "delete", "exec_local", "net"]},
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
    ]
