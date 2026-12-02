"""Carrier self-development tools (ledger: ``carrier.selfdev``).

Available ONLY on projects flagged ``self_dev: true`` (e.g. the Carrier project
itself). Lets the model upgrade / operate / debug carrier from inside carrier:

- ``selfdev_service``  — manage the carrier-web systemd user service:
  status / start / stop / restart / install / logs.
- ``selfdev_status``   — a one-shot "is my change live?" probe: running
  process start-time vs newest ``carrier/*.py`` mtime (stale check),
  project state (pending changes, active runs, paused state), last few
  actions. Catches the exact failure where a run finishes but the running
  service is still on old code.
- ``selfdev_runs``     — list the active/recent runs for this project with
  progress event count, tokens, and a summary line.
- ``selfdev_chats``    — list or inspect a project's chat transcripts (turns,
  steps, content) — useful when the model needs to look at "what happened
  earlier in another chat".

Risk class: READ across the board. Gating on self_dev projects is the
authorization mechanism (enforced in ``ToolRegistry.dispatch`` + schema
gating in ``tools.base``) — the ``self_dev`` flag is the explicit opt-in
for carrier to operate itself. ``selfdev_service`` is READ (not EXEC_LOCAL)
on purpose: it manages exactly one known systemd unit (carrier-web.service)
and has no grantable scope, so the EXEC_LOCAL per-scope grant path in
``decide()`` would register nothing on "Yes" and re-prompt forever.

A destructive action (restart / stop / uninstall) called FROM INSIDE an
active run is DEFERRED and applied after the run finishes (see
``pending_actions`` / ``apply_pending_service_action``) — the run's process
IS the carrier-web service, so restarting it synchronously would kill the
run mid-execution and lose its in-progress output (thinking / tool steps /
live text, which live only in SSE + memory until the watcher persists them).
"""

from __future__ import annotations

import glob
import json
import os
import time
from typing import Any

from .base import Risk, Tool, ToolContext, ToolResult

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _repo_root() -> str:
    """carrier package dir (parent of the ``carrier`` dir)."""
    import pathlib
    return str(pathlib.Path(__file__).resolve().parents[2])


def _newest_py_mtime(root: str) -> float:
    """Newest mtime among carrier/*.py files."""
    newest = 0.0
    for f in glob.glob(os.path.join(root, "carrier", "**", "*.py"), recursive=True):
        try:
            newest = max(newest, os.path.getmtime(f))
        except OSError:
            pass
    return newest


def _web_proc_age() -> float | None:
    """Seconds since the running carrier-web process started (None if not found)."""
    import subprocess
    try:
        pids = subprocess.run(
            ["pgrep", "-f", "carrier web"], capture_output=True, text=True,
        ).stdout.split()
    except Exception:
        return None
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", "r") as f:
                fields = f.read().split()
            starttime = int(fields[21])          # field 22 (1-indexed), in ticks
            with open("/proc/uptime", "r") as f:
                system_uptime = float(f.read().split()[0])
            # /proc clock tick rate: 100 Hz on all common Linux kernels.
            return max(0.0, system_uptime - starttime / 100.0)
        except (OSError, IndexError, ValueError):
            continue
    return None


def _project_state_summary(project_id: str) -> dict[str, Any]:
    """A compact view of a project's carrier state (no raw blobs)."""
    out: dict[str, Any] = {}
    try:
        from ..projects.changes import ChangeTracker
        tr = ChangeTracker.get(project_id)
        out["pending_changes"] = len(tr._pending)
        out["keep_history"] = len(tr._history)
    except Exception:
        out["pending_changes"] = None
        out["keep_history"] = None

    # active runs + paused state
    try:
        from ..core.config import GlobalConfig
        cfg = GlobalConfig.load()
        # use a fresh (non-persistent) registry so we don't write grants.yaml
        from ..core.permissions import PermissionRegistry
        from ..agent.runner import AgentRunner
        # We can't easily reach the LIVE runner here — this helper is used by
        # selfdev_status which is called FROM inside a runner. Fall back to
        # the on-disk state only.
        out["note"] = "run-level state is available via selfdev_runs (live process)"
    except Exception:
        pass
    return out


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------

def _systemctl(args: list[str], timeout: float = 30.0) -> tuple[int, str]:
    """Run a systemctl command and capture output quietly (no console echo)."""
    import subprocess
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except FileNotFoundError:
        return 127, "systemctl not available"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"


# ---------------------------------------------------------------------------
# deferred destructive service actions
# ---------------------------------------------------------------------------
# A destructive ``selfdev_service`` action (restart / stop / uninstall) called
# from inside an active run is DEFERRED and applied after the run finishes.
# The run's process IS the carrier-web service, so restarting it synchronously
# would kill the run mid-execution and lose its in-progress output (thinking /
# tool steps / live text — all live only in SSE + memory until the watcher
# persists the turn). Deferring lets the watcher persist the output first,
# then restart into the new code. ``webapp._watch`` calls
# ``apply_pending_service_action`` in its ``finally`` (after persisting the
# turn), which is exactly the "run finished" moment.

_PENDING_SERVICE_ACTIONS: list[str] = []


def pending_service_actions() -> list[str]:
    """Destructive service actions queued but not yet applied."""
    return list(_PENDING_SERVICE_ACTIONS)


def apply_pending_service_action() -> dict[str, Any]:
    """Apply the most recently queued destructive service action, if any.

    Called by ``webapp._watch`` after the run's output is persisted. Returns
    ``{"applied": None}`` when nothing is pending (the common case).
    """
    if not _PENDING_SERVICE_ACTIONS:
        return {"applied": None}
    action = _PENDING_SERVICE_ACTIONS.pop()
    try:
        from .. import setup as setup_mod
        unit = setup_mod.UNIT_NAME
        if action in ("restart", "stop", "uninstall"):
            _systemctl(["systemctl", "--user", "daemon-reload"])
        if action == "restart":
            _systemctl(["systemctl", "--user", "enable", unit])
        if action in ("restart", "stop"):
            _systemctl(["systemctl", "--user", action, unit])
        if action == "uninstall":
            _systemctl(["systemctl", "--user", "disable", unit])
        return {"applied": action}
    except Exception as e:  # noqa: BLE001
        return {"applied": action, "error": str(e)}


def apply_deferred_service_actions(project_id: str = "", chat_id: str = "",
                                   channel: str = "", sender: str = "") -> dict:
    """Apply a deferred service action, requesting continuation if it's a restart.

    The restart KILLS the process serving the run — so before it fires, a
    continuation request is written to disk (survives the restart). The new
    process, on startup, reads it and signals this very chat to resume the
    work. stop/uninstall leave the service down, so there is no process to
    continue in and no request is written.
    """
    pending = _PENDING_SERVICE_ACTIONS
    if "restart" in pending and project_id and chat_id:
        request_continuation(project_id, chat_id,
                             channel=channel, sender=sender)
    return apply_pending_service_action()


# ---------------------------------------------------------------------------
# continuation after self-restart
# ---------------------------------------------------------------------------
# The carrier-web service IS the process running the model. When a restart is
# deferred and then applied, that process is killed — so the chat that
# initiated the restart cannot receive an in-process signal after the fact
# (the process is gone). Instead, a continuation REQUEST is written to disk
# (which survives the restart) and the NEW process — on startup — reads it and
# starts a continuation run in that chat with a "you just restarted — check
# your work" signal. This is the only way to "notify the chat once the
# restart is done": the signal crosses the process boundary via the file.

def _continuation_path() -> "Path":
    from ..core.config import carrier_home
    return carrier_home() / "continuation.json"


def request_continuation(project_id: str, chat_id: str,
                          message: str = "",
                          channel: str = "", sender: str = "") -> None:
    """Persist a continuation request to be acted on after a self-restart.

    Called by ``webapp._watch`` right before applying a deferred restart.
    The file survives the process restart; the new process reads it on
    startup (see ``load_and_clear_continuation``) and starts a run in the
    given chat with a continuation signal.

    ``channel`` / ``sender`` record the originating channel (e.g. "whatsapp")
    and the inbound sender number, so the resumed run's final answer is
    delivered back to the SAME channel/number the user was on — not just the
    web UI. Without this, a WhatsApp-originated run that triggers a restart
    would resume as a "web" run and its reply would never reach the phone.
    """
    import pathlib
    path = _continuation_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "project_id": project_id,
        "chat_id": chat_id,
        "message": message or "",
        "channel": channel or "",
        "sender": sender or "",
        "requested_at": time.time(),
    }
    try:
        path.write_text(json.dumps(data, indent=2))
    except OSError:
        pass


def load_and_clear_continuation() -> dict[str, Any] | None:
    """Read and remove the pending continuation request (if any).

    Returns the dict ``{project_id, chat_id, message}`` or ``None``.
    Called exactly once by the new process on startup after a restart.
    """
    import pathlib
    path = _continuation_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        data = None
    try:
        path.unlink()
    except OSError:
        pass
    if data and data.get("project_id") and data.get("chat_id"):
        return data
    return None


def continuation_signal_text() -> str:
    """The message sent to the model when a continuation run starts.

    This is delivered as an automated SYSTEM NOTICE (not a user turn) — it
    explicitly says so, because the continuation run arrives in the same
    user-message slot a real user message would, and the model must not
    mistake it for the user saying "carrier-web restarted".

    Gives the model enough context to understand *why* it is being called:
    the previous run ended because it triggered a self-restart, the process
    is now fresh with the new code, and it should verify the change is live
    and continue the work.
    """
    return (
        "[SYSTEM NOTICE — automated, not typed by the user]\n"
        "carrier-web (the carrier web service) restarted itself to pick up "
        "the latest code changes you made. This is an automatic continuation "
        "prompt injected by the system when the new process came online — it "
        "is NOT a message from the user. Do not treat it as user input or "
        "respond to it as if the user asked. Next steps: verify the change "
        "is live (use selfdev_status), then continue the work you were doing "
        "in this chat."
    )


def _service(args: dict, ctx: ToolContext) -> ToolResult:
    """Manage the carrier-web systemd user service.

    Uses quiet ``subprocess`` (not setup.py's console-printing helpers) so the
    tool result stays clean for the LLM. ``status`` and ``logs`` are read-only
    and always execute. Destructive actions (start/stop/restart/install/
    uninstall) run immediately when there is no active run — but when called
    from inside an active run (``ctx.agent`` reachable with a live session) they
    are DEFERRED via :data:`_PENDING_SERVICE_ACTIONS` and applied by
    ``webapp._watch`` after the run's output is persisted, so the restart does
    not kill the run that requested it (and its output is saved).
    """
    from .. import setup as setup_mod
    unit = setup_mod.UNIT_NAME
    action = args.get("action", "status")
    allowed = {"status", "start", "stop", "restart", "install", "logs", "uninstall"}
    if action not in allowed:
        return ToolResult.failure(
            f"unknown action {action!r}; must be one of {sorted(allowed)}")

    if action == "status":
        active, detail = setup_mod.status()
        return ToolResult.success({"active": active, "detail": detail, "unit": unit})

    if action == "logs":
        n = int(args.get("lines", 50))
        code, out = _systemctl(
            ["journalctl", "--user", "-u", unit, "-n", str(n), "--no-pager"],
            timeout=10)
        return ToolResult.success({"lines": n, "log": out[-4000:]})

    if action in ("start", "stop", "restart", "install", "uninstall"):
        # A destructive action (restart/stop/uninstall) called from inside an
        # ACTIVE run would restart/stop the very process serving this run —
        # killing the run mid-execution and losing its in-progress output
        # (thinking / tool steps / live text), because those are only persisted
        # by the watcher at run completion. Defer it: queue the action and let
        # ``webapp._watch`` apply it in its finally block, after the run's
        # output is persisted. (start/install don't kill the process, so they
        # can still run immediately.)
        if action in ("restart", "stop", "uninstall"):
            agent = getattr(ctx, "agent", None)
            running = list(getattr(agent, "_running", {}) or {}) \
                if agent is not None else []
            if running:
                _PENDING_SERVICE_ACTIONS.append(action)
                return ToolResult.success({
                    "action": action,
                    "deferred": True,
                    "applied_after": f"after the current run ({len(running)} active)",
                    "detail": (f"service '{action}' is DEFERRED — it will apply "
                               f"immediately after this run completes, so the "
                               f"run's output is persisted before the service "
                               f"restarts. Do NOT restart it now.")})
        # not deferred (start/install, or no active run) — execute immediately
        if action == "install" or action == "restart":
            _systemctl(["systemctl", "--user", "daemon-reload"])
            _systemctl(["systemctl", "--user", "enable", unit])
        if action == "uninstall":
            _systemctl(["systemctl", "--user", "stop", unit])
            _systemctl(["systemctl", "--user", "disable", unit])
            _systemctl(["systemctl", "--user", "daemon-reload"])
        if action in ("start", "restart", "install"):
            _systemctl(["systemctl", "--user", action, unit])
        if action == "stop":
            _systemctl(["systemctl", "--user", "stop", unit])
        active, detail = setup_mod.status()
        return ToolResult.success(
            {"action": action, "active": active, "detail": detail, "unit": unit})

    return ToolResult.failure("unreachable")


def _status(args: dict, ctx: ToolContext) -> ToolResult:
    """One-shot "is my change live?" probe for this project."""
    root = _repo_root()
    mtime = _newest_py_mtime(root)
    age = _web_proc_age()
    stale = False
    if mtime and age is not None:
        # if the newest .py is NEWER than the running process started, the
        # running code is stale relative to the source.
        stale = (mtime > (time.time() - age))
    out: dict[str, Any] = {
        "repo_root": root,
        "newest_py_mtime": mtime,
        "newest_py_age_s": round(time.time() - mtime, 1) if mtime else None,
        "web_proc_age_s": round(age, 1) if age is not None else None,
        "stale": stale,
        "hint": ("the running carrier-web is OLDER than your latest .py edit — "
                 "restart via selfdev_service(action='restart') to apply"
                 if stale else
                 "the running carrier-web is up to date with your code"),
    }
    if args.get("project_id"):
        out["project_state"] = _project_state_summary(args["project_id"])
    return ToolResult.success(out)


def _runs(args: dict, ctx: ToolContext) -> ToolResult:
    """List the active/recent runs for the current project with progress.

    Reaches the live :class:`AgentRunner` via ``ctx.agent`` (injected by the
    runner itself) — no circular imports, no webapp dependency.
    """
    runner = getattr(ctx, "agent", None)
    if runner is None:
        return ToolResult.failure("live runner not reachable (selfdev_runs requires "
                                  "a running carrier agent)")
    project_id = ctx.project.id
    out_runs = []
    for sid, task in list(getattr(runner, "_running", {}).items()):
        snap = (getattr(runner, "_backends", {}) or {}).get(sid) or {}
        events = list(snap.get("events") or [])
        backend = snap.get("backend")
        tokens = int(getattr(backend, "total_usage", 0) or 0) if backend else 0
        # ``last_usage`` = the most recent API call's total_tokens (prompt +
        # completion) — i.e. the size of the context the model is *currently*
        # working with, as opposed to ``total_usage`` (the whole chat's total).
        context_tokens = int(getattr(backend, "last_usage", 0) or 0) if backend else 0
        paused_ev = (getattr(runner, "_paused", {}) or {}).get(sid)
        out_runs.append({
            "session_id": sid,
            "done": bool(getattr(task, "done", None) and task.done()),
            "cancelled": bool(getattr(task, "cancelled", None) and task.cancelled()),
            "paused": bool(paused_ev is not None and not paused_ev.is_set()),
            "events": len(events),
            "tokens": tokens,
            "context_tokens": context_tokens,
        })
    return ToolResult.success({"project_id": project_id, "runs": out_runs})


def _chats(args: dict, ctx: ToolContext) -> ToolResult:
    """List or inspect a project's chat transcripts."""
    from ..core.chats import ChatStore
    cs = ChatStore()
    project_id = args.get("project_id") or ctx.project.id
    action = args.get("action", "list")
    if action == "list":
        out = []
        for c in cs.list(project_id):
            out.append({"num": c.get("num"),
                        "title": c.get("title", ""),
                        "turns": len(c.get("turns", [])),
                        "updated_at": c.get("updated_at")})
        return ToolResult.success({
            "project_id": project_id,
            "note": "num 1 = most recent chat; select with chat_id=<num>",
            "chats": out})
    if action == "show":
        cid = args.get("chat_id") or "latest"
        resolved = cs.resolve(project_id, cid)
        chat = cs.get(project_id, resolved)
        n_turns = int(args.get("n_turns", 20))
        turns = chat.get("turns", [])[-n_turns:]
        return ToolResult.success({
            "project_id": project_id, "chat_id": resolved,
            "title": chat.get("title", ""),
            "n_turns_shown": len(turns),
            "turns": [{"role": t["role"],
                       "content": (t.get("content") or "")[:2000],
                       "n_steps": len(t.get("steps") or [])}
                      for t in turns],
        })
    return ToolResult.failure(f"unknown action {action!r}; must be list|show")


def tools() -> list[Tool]:
    return [
        Tool(
            name="selfdev_service",
            description=(
                "Manage the carrier-web systemd user service. Actions: "
                "status, start, stop, restart, install, logs, uninstall. "
                "Use 'restart' after editing carrier/*.py to apply the change "
                "to the running web UI. Self-dev only."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["status", "start", "stop", "restart",
                                        "install", "logs", "uninstall"],
                               "default": "status"},
                    "host": {"type": "string", "default": "127.0.0.1"},
                    "port": {"type": "integer", "default": 8321},
                    "lines": {"type": "integer", "default": 50,
                              "description": "for action=logs"},
                },
                "required": ["action"],
            },
            handler=_service,
            # Risk.READ: the self_dev project flag is the authorization gate
            # (enforced in ToolRegistry.dispatch + schema gating). EXEC_LOCAL
            # would trigger the per-scope grant mechanism in decide(), but
            # selfdev_service has no grantable scope (_infer_target returns
            # None) — "Yes" / "Always allow" would register no grant, the
            # re-dispatch would hit the gate again, and the user would get
            # "declined" forever. The tool manages exactly one known systemd
            # unit (carrier-web.service), not arbitrary host commands.
            risk=Risk.READ,
            selfdev=True,
        ),
        Tool(
            name="selfdev_status",
            description=(
                "One-shot 'is my change live?' probe: compares the running "
                "carrier-web process start-time against the newest "
                "carrier/*.py mtime (stale = restart needed), plus project "
                "state (pending carrier-tracked changes, keep history). "
                "Self-dev only."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "project_id": {"type": "string",
                                   "description": "project to inspect "
                                                   "(default: current project)"},
                },
            },
            handler=_status,
            risk=Risk.READ,
            selfdev=True,
        ),
        Tool(
            name="selfdev_runs",
            description=(
                "List the active/recent carrier runs for this project with "
                "progress event counts, token usage, paused state. "
                "Self-dev only."
            ),
            parameters={
                "type": "object",
                "properties": {},
            },
            handler=_runs,
            risk=Risk.READ,
            selfdev=True,
        ),
        Tool(
            name="selfdev_chats",
            description=(
                "List or show a project's carrier chat transcripts (turns, "
                "steps, content) — useful when you need to look at what "
                "happened in a previous chat. Actions: list | show. "
                "Self-dev only."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "show"],
                               "default": "list"},
                    "project_id": {"type": "string"},
                    "chat_id": {"type": "string",
                                "description": ("for action=show; 'latest', "
                                                 "a number (1 = most recent "
                                                 "chat), or a chat id")},
                    "n_turns": {"type": "integer", "default": 20},
                },
                "required": ["action"],
            },
            handler=_chats,
            risk=Risk.READ,
            selfdev=True,
        ),
    ]
