"""Run modes and the permission node (ledger: ``carrier.modes``, ``carrier.permissions``).

A mode is a per-run permission set, not a separate agent. The single
permission check point is :func:`decide`, which every tool call passes
through before execution:

- ``read``  — always allowed
- ``write``/``delete`` — allowed inside the project dir or any granted scope;
  outside a declared surface, requires a permission grant (ask-once-then-allow)
- ``exec``  — sandboxed: allowed within the project's declared surface, always
  audited; unsandboxed (``local``): within declared surface runs with a
  post-hoc notification, outside it is blocked until a grant exists
- ``net``   — always gated by the project's API allowlist
"""

from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field

from .config import carrier_home
from .config import load_yaml, save_yaml
from .state import StateStore


class Mode(str, enum.Enum):
    DIRECTED = "directed"          # confirm risky actions
    SEMI_AUTO = "semi-auto"        # allowlisted auto
    AUTONOMOUS = "autonomous"      # auto within sandbox policy
    CAUTIOUS = "cautious"          # confirm EVERY gated action, even previously granted ones
    PROACTIVE = "proactive"        # autonomous + agent asks for all needed permissions up front


class Risk(str, enum.Enum):
    READ = "read"
    WRITE = "write"
    DELETE = "delete"
    EXEC = "exec"
    EXEC_LOCAL = "exec_local"
    NET = "net"
    META = "meta"


class Decision(str, enum.Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    BLOCK = "block"


@dataclass
class Grant:
    """A scoped permission grant registered via ask_user (request_allow)."""

    scope: str                      # path prefix or device, e.g. "/tmp/proj-x", "/dev/ttyACM0"
    risk: Risk
    granted_by: str = "user"
    run_id: str | None = None
    expires_at: float | None = None
    created_at: float = field(default_factory=time.time)

    def active(self) -> bool:
        return self.expires_at is None or time.time() < self.expires_at

    def covers(self, target: str) -> bool:
        return target == self.scope or target.startswith(self.scope.rstrip("/") + "/")


def _grants_path() -> "Path":
    from pathlib import Path
    return carrier_home() / "grants.yaml"


class PermissionRegistry:
    """Ask-once-then-allow grants + strictness overrides (ledger: ``carrier.permissions``).

    - Default: the project directory is fully writable/deletable without
      confirmation.
    - Outside the declared surface, a :class:`Grant` is required (registered
      when the user answers the ask_user request_allow question).
    - Strictness overrides (``strict: {delete: [paths...]}``) can forbid an
      otherwise-allowed operation for a subtree.
    - Every grant/override is logged to the project's StateStore actions table.
    """

    def __init__(self, persistent: bool = True) -> None:
        self._persistent = persistent
        data = load_yaml(_grants_path(), {"grants": [], "strict": {}}) if persistent else {"grants": [], "strict": {}}
        self._grants: list[Grant] = [
            Grant(scope=g["scope"], risk=Risk(g["risk"])) for g in data.get("grants", [])
        ]
        self._strict: dict[str, list[str]] = data.get("strict", {})
        # session-scoped denials: a scope the user explicitly refused in this
        # carrier process. Not persisted (a refusal today is not a grant
        # tomorrow), and it prevents re-prompt loops on graph re-dispatch.
        self._denied: set[str] = set()

    # -- denials (session-scoped) ---------------------------------------------
    def deny(self, scope: str) -> None:
        """Record that the user refused ``scope`` in this session."""
        self._denied.add(scope)

    def is_denied(self, scope: str) -> bool:
        return scope in self._denied

    def clear_denials(self) -> None:
        self._denied.clear()

    # -- grants ----------------------------------------------------------------
    def add_grant(self, scope: str, risk: Risk, run_id: str | None = None,
                  ttl_seconds: float | None = None,
                  project_id: str | None = None, store: StateStore | None = None) -> Grant:
        g = Grant(scope=scope, risk=risk, run_id=run_id,
                  expires_at=time.time() + ttl_seconds if ttl_seconds else None)
        self._grants.append(g)
        self._persist()
        if store is not None:
            store.log_action(project_id, run_id, "permission",
                             {"op": "grant", "scope": scope, "risk": risk.value})
        return g

    def revoke_grant(self, scope: str) -> bool:
        before = len(self._grants)
        self._grants = [g for g in self._grants if g.scope != scope]
        changed = len(self._grants) != before
        if changed:
            self._persist()
        return changed

    def grants(self, risk: Risk | None = None) -> list[Grant]:
        active = [g for g in self._grants if g.active()]
        return [g for g in active if risk is None or g.risk == risk]

    def has_grant(self, target: str, risk: Risk) -> bool:
        return any(g.covers(target) for g in self.grants(risk))

    # -- strictness overrides ---------------------------------------------------
    def set_strict(self, risk: str, paths: list[str]) -> None:
        self._strict[risk] = paths
        self._persist()

    def strict_forbidden(self, risk: Risk, target: str) -> bool:
        for p in self._strict.get(risk.value, []):
            if target == p or target.startswith(p.rstrip("/") + "/"):
                return True
        return False

    def _persist(self) -> None:
        save_yaml(_grants_path(), {
            "grants": [
                {"scope": g.scope, "risk": g.risk.value,
                 "created_at": g.created_at, "expires_at": g.expires_at}
                for g in self._grants if g.active()
            ],
            "strict": self._strict,
        })


def decide(mode: Mode, risk: Risk, *,
           target: str | None = None,
           project_dir: str | None = None,
           declared_surface: list[str] | None = None,
           allowlist: list[str] | None = None,
           registry: PermissionRegistry | None = None,
           allow_sandbox_exec: bool = True) -> Decision:
    """Single permission check point for every tool call.

    Returns ALLOW, CONFIRM (ask the user via the originating channel), or
    BLOCK (hard refusal; the agent must request a grant first).

    Mode semantics (the "expected agent behaviour" dial):
    - ``directed``   — confirm any risky action not inside the project home
    - ``semi-auto``  — allowlisted hosts / granted scopes run free, rest confirm
    - ``autonomous`` — never prompts mid-run; anything ungranted is BLOCKED
                       (the agent must have pre-granted via request_allow)
    - ``cautious``   — stricter than directed: a previously granted scope does
                       NOT run silently — write / delete / exec / net all
                       CONFIRM again every time (denials still BLOCK)
    - ``proactive``  — autonomous's gates (no mid-run prompts), PLUS the
                       system prompt obliges the agent to obtain ALL needed
                       grants up front (declare_needs / request_allow)

    When no registry is supplied, an empty (non-persistent) one is used so a
    bare ``decide`` call never reads or writes the shared grants file.

    ``allow_sandbox_exec`` (per-project setting, default True): when True, all
    sandboxed exec profiles — compute / web / web_scratch / build — are allowed
    without a per-scope grant (they are still sandboxed, audited, and never
    touch the host). ``device`` (hardware) is NOT covered and still requires a
    grant; ``local-exec`` (unsandboxed host run) is a different risk level and
    is always gated.
    """
    registry = registry or PermissionRegistry(persistent=False)

    if risk == Risk.READ or risk == Risk.META:
        return Decision.ALLOW

    if risk == Risk.NET:
        # Network egress. Paths (CAUTIOUS re-confirms previously granted hosts;
        # AUTONOMOUS/PROACTIVE never prompt mid-run, they block instead):
        #   1. Host is in the project's API allowlist → ALLOW (declared surface)
        #   2. User granted this host (risk "net") and mode is not cautious → ALLOW
        #   3. Neither → CONFIRM in directed/semi-auto/cautious; BLOCK in
        #      autonomous/proactive (pre-grant via request_allow instead)
        if target is not None:
            if allowlist and _in_allowlist(target, allowlist):
                return Decision.ALLOW
            if mode != Mode.CAUTIOUS and any(
                target == g.scope or target.endswith("." + g.scope)
                for g in registry.grants(Risk.NET)
            ):
                return Decision.ALLOW
            if registry.is_denied(target):
                return Decision.BLOCK
        if mode in (Mode.AUTONOMOUS, Mode.PROACTIVE):
            return Decision.BLOCK
        return Decision.CONFIRM

    if risk in (Risk.WRITE, Risk.DELETE):
        # Inside the project dir: free in all modes (unless a strict override).
        if project_dir and target and (target == project_dir or target.startswith(project_dir.rstrip("/") + "/")):
            if registry.strict_forbidden(risk, target):
                return Decision.CONFIRM
            return Decision.ALLOW
        # Outside the project dir:
        if registry.strict_forbidden(risk, target or ""):
            return Decision.CONFIRM
        if mode != Mode.CAUTIOUS and registry.has_grant(target or "", risk):
            return Decision.ALLOW
        # No grant for an outside scope. Directed/semi-auto/cautious: the
        # agent may ask (ask-once-then-allow). Autonomous/proactive: hard-block
        # — the agent must first obtain a grant via request_allow (no
        # unattended external writes).
        if mode in (Mode.AUTONOMOUS, Mode.PROACTIVE):
            return Decision.BLOCK
        return Decision.CONFIRM

    if risk == Risk.EXEC:
        # Sandboxed exec. Plain ``compute`` profile (no egress, read-only
        # workspace) is the safe default. Non-device capabilities arrive as a
        # scope target (``sandbox:web``, ``sandbox:build``, ``sandbox:
        # web_scratch``). ``sandbox:device`` (hardware) is still grant-gated.
        if target:
            if registry.strict_forbidden(risk, target):
                return Decision.CONFIRM
            if mode != Mode.CAUTIOUS and registry.has_grant(target, Risk.EXEC):
                return Decision.ALLOW
            if registry.is_denied(target):
                return Decision.BLOCK
            # Auto-allow sandboxed exec (compute / web / web_scratch / build) by
            # default — the project can turn this off via ``allow_sandbox_exec``.
            # CAUTIOUS re-confirms even auto-allowed scopes (a deliberate
            # choice to be asked every time). ``device`` (hardware) and
            # ``local-exec`` are NOT covered and still require a grant.
            if mode != Mode.CAUTIOUS and allow_sandbox_exec and target != "sandbox:device":
                return Decision.ALLOW
            if mode in (Mode.AUTONOMOUS, Mode.PROACTIVE):
                return Decision.BLOCK
            return Decision.CONFIRM
        # No target (default compute profile).
        if allow_sandbox_exec:
            return Decision.ALLOW
        if mode == Mode.DIRECTED:
            return Decision.CONFIRM
        return Decision.ALLOW

    if risk == Risk.EXEC_LOCAL:
        # Unsandboxed execution on the host. This is a grantable capability
        # (scope ``local-exec``) available to any agent:
        #   - declared-surface targets (devices/mounts)  -> allowed
        #   - a grant for the scope                      -> allowed (any mode)
        #   - denied this session                        -> blocked
        #   - otherwise                                  -> prompt (directed /
        #     semi-auto) or block (autonomous — never unattended)
        scope = target or "local-exec"
        if declared_surface and target and _in_surface(target, declared_surface):
            return Decision.ALLOW
        if mode != Mode.CAUTIOUS and registry.has_grant(scope, Risk.EXEC_LOCAL):
            return Decision.ALLOW
        if registry.is_denied(scope):
            return Decision.BLOCK
        if mode in (Mode.AUTONOMOUS, Mode.PROACTIVE):
            return Decision.BLOCK
        return Decision.CONFIRM

    return Decision.CONFIRM


def _in_allowlist(target: str, allowlist: list[str]) -> bool:
    for entry in allowlist:
        if entry == target or target.endswith("." + entry.lstrip("*").removeprefix("*.")) \
                or target in entry or entry in target:
            return True
    return False


def _in_surface(target: str | None, surface: list[str]) -> bool:
    if target is None:
        return True
    for s in surface:
        if target == s or target.startswith(s.rstrip("/") + "/"):
            return True
    return False
