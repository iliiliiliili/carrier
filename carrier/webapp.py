"""Web interface (ledger: ``carrier_web``).

A self-contained web UI for carrier: pick a project, manage multiple chats,
send messages, watch the live progress feed, answer permission / questions
from the browser, and inspect DWW walk status.

Served by a thin FastAPI app:
- ``GET  /``                              static SPA (``static/index.html``)
- ``GET  /static/<file>``                 JS / CSS assets
- ``GET  /healthz``                       liveness + subscriber / DWW counts
- ``GET  /api/projects``                  list projects
- ``GET  /api/projects/{id}``             one project
- ``GET  /api/projects/{id}/chats``       list chats (most recent first)
- ``GET  /api/projects/{id}/chats/{cid}`` one chat (full turns)
- ``POST /api/projects/{id}/chats``       create chat
- ``DELETE /api/projects/{id}/chats/{cid}``delete chat
- ``POST /api/projects/{id}/chats/{cid}/title``  set chat title
- ``POST /api/projects/{id}/send``        run a turn -> {session_id, chat_id}
- ``GET  /api/projects/{id}/result/{sid}``await a finished run (poll fallback)
- ``POST /api/projects/{id}/steer``       steer a running session
- ``GET  /api/questions``                 pending questions
- ``POST /api/questions/{qid}/answer``    answer a question
- ``GET  /events``                        SSE stream (progress/question/result)
- ``GET  /api/dww/status``                DWW walk status (proxied to worker)
- ``GET  /api/dww/sessions``              DWW session list

Flow: ``/send`` starts the run on the ``web`` channel with an
``on_progress`` hook that broadcasts each super-step to the SSE hub, then
spawns a background watcher that awaits the :class:`RunResult`, persists the
assistant turn to the chat, and broadcasts a ``result`` event. The browser
receives the final answer live via SSE (the ``/result`` endpoint is a poll
fallback). Questions raised mid-run are broadcast as ``question`` events and
answered via ``/api/questions/{qid}/answer``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from .agent.runner import AgentRunner
from .channels.base import ChannelRegistry
from .channels.web import WebChannel, WebHub
from .channels.whatsapp import WhatsAppChannel
from .core import busmod
from .core.chats import ChatStore
from .core.config import GlobalConfig
from .core.permissions import Mode
from .core.signals import Signal, SignalKind
from .projects.manager import all_projects, get as get_project
from .tools.base import build_default_registry
from .workers.supervisor import WorkerSpec, WorkerSupervisor

#: Static assets live in ``carrier/static`` (co-located with the package).
STATIC_DIR = Path(__file__).resolve().parent / "static"


# ── request bodies ────────────────────────────────────────────────────────────
class SendIn(BaseModel):
    text: str
    chat_id: str | None = None
    mode: str | None = None
    # base64 data-URLs of images pasted/attached in the composer, e.g.
    # "data:image/png;base64,...." (OpenAI-compatible vision format).
    images: list[str] | None = None


class SteerIn(BaseModel):
    session_id: str
    text: str


class CancelIn(BaseModel):
    session_id: str


class AnswerIn(BaseModel):
    value: Any


# ── admin / project-management bodies (mirror the CLI) ──────────────────────
class RemoteIn(BaseModel):
    enabled: bool = False
    host: str = ""
    port: int = 22
    user: str = ""
    remote_workspace: str = ""
    ssh_config: str = ""
    identity_file: str = ""
    timeout: int = 30


class ProjectIn(BaseModel):
    name: str
    workspace: str
    language: str = "python"             # python | nodejs | web | hardware
    mode_default: str = "semi-auto"
    model: str = ""
    evidence_mcp: bool = False
    allow_sandbox_exec: bool = True
    allowed_apis: list[str] | None = None
    device_constraints: dict | None = None
    remote: RemoteIn | None = None


class ProjectPatchIn(BaseModel):
    allow_sandbox_exec: bool | None = None
    evidence_mcp: bool | None = None
    device_constraints: dict | None = None
    remote: RemoteIn | None = None
    mode_default: str | None = None


class AcceptIn(BaseModel):
    message: str = "carrier: accept changes"


class DeviceIn(BaseModel):
    id: str
    label: str = ""
    address: str = ""
    models: list[str] | None = None
    kv_backend: str = "none"
    parallel: int = 1                          # max concurrent requests to this endpoint
    endpoints: dict[str, str] | None = None   # model -> base url (optional)
    # tags (used by project device-constraints)
    speed: str = "normal"                      # slow | normal | fast
    cost: str = "none"                         # none | low | medium | high
    privacy: str = "normal"                    # safe | normal | risky | public
    region: str = ""                           # data residency ("" = unknown)
    gpu: str = "none"                          # none | shared | dedicated
    tags: list[str] | None = None              # free-form text tags


class TokenIn(BaseModel):
    kind: str = "device"                 # device | project
    owner: str


class WebIn(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8321


class NewChatIn(BaseModel):
    title: str = ""
    model: str = ""
    mode: str = ""


class TitleIn(BaseModel):
    title: str


def _register_puppeteer(workers: WorkerSupervisor) -> None:
    """Attach the puppeteer worker (idempotent) so DWW tools work in the web app.

    ``webapp.py`` lives at ``<repo>/carrier/webapp.py`` (package-internal), so
    the repo root is two dirname() calls up (mirrors ``api._register_workers``).
    """
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    node = os.environ.get("NODE", "node")
    workers.register(WorkerSpec(
        kind="puppeteer",
        command=[node, f"{base}/workers/puppeteer/worker.js"],
        lifecycle="long-lived",
    ))


def _register_whatsapp(workers: WorkerSupervisor, cfg: GlobalConfig) -> None:
    """Attach the whatsapp worker (idempotent) so the WhatsApp channel works.

    The worker POSTs inbound messages to the core REST API (``/signals``), so
    it needs the core URL. In the web app the core IS this process, so point
    it at the web app's own listen address.
    """
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    node = os.environ.get("NODE", "node")
    workers.register(WorkerSpec(
        kind="whatsapp",
        command=[node, f"{base}/workers/whatsapp/worker.js"],
        lifecycle="long-lived",
        env={"CARRIER_CORE_URL": f"http://{cfg.listen_host}:{cfg.listen_port}"},
    ))


def create_web_app() -> FastAPI:
    cfg = GlobalConfig.load()
    cfg.ensure_dirs()

    hub = WebHub()
    channel = WebChannel(hub)
    workers = WorkerSupervisor()
    _register_puppeteer(workers)
    if cfg.whatsapp_enabled:
        _register_whatsapp(workers, cfg)

    registry = build_default_registry()
    channels = ChannelRegistry()
    channels.add(channel)
    wa_channel = None
    if cfg.whatsapp_enabled:
        wa_channel = WhatsAppChannel(
            workers, target=cfg.whatsapp_target,
            project_id=cfg.whatsapp_project_id,
            password=cfg.whatsapp_password)
        channels.add(wa_channel)
    # The web channel must be in the notification fan-out list, otherwise the
    # out-of-band pings (chat-finished, unsandboxed-exec) target only "console"
    # (not registered here) and are silently dropped — the browser never gets
    # notified that a run finished. Add it (idempotently) so those reach the
    # connected page as a `message` event (toast) + a system Notification.
    if "web" not in cfg.notify_channels:
        cfg.notify_channels = list(cfg.notify_channels) + ["web"]
    runner = AgentRunner(cfg, channels, registry)
    runner.workers = workers

    chats = ChatStore()
    # session_id -> (project_id, chat_id): lets the background watcher persist
    # the assistant turn to the right chat even when several runs are in flight.
    _session_chat: dict[str, tuple[str, str]] = {}
    # session_id -> channel name ("web" | "whatsapp"): lets the watcher send
    # the final answer back to the originating channel (e.g. WhatsApp number).
    _session_channel: dict[str, str] = {}
    # session_id -> sender JID (e.g. "380973602207@s.whatsapp.net"): the
    # number that originated the inbound WhatsApp message. The watcher replies
    # to THIS number, not the configured target.
    _session_sender: dict[str, str] = {}
    # sender JID -> chat_id: each WhatsApp sender gets their own persistent
    # chat thread (so follow-up messages continue the same conversation
    # instead of spawning a new chat every time).
    _wa_sender_chat: dict[str, str] = {}
    # sender JID -> LID (Linked Identity JID, e.g. "146291334078549@lid"):
    # the JID the WhatsApp E2E session is keyed by. Replies MUST be sent to
    # this LID (not the phone number) or libsignal uses the wrong/stale
    # session -> "Bad MAC" -> "Waiting for this message". Populated from the
    # `lid` field of every inbound message. Persisted to disk so the mapping
    # survives service restarts (a restart would otherwise lose the LID and
    # fall back to the phone number -> the "Waiting for this message" bug).
    _wa_sender_lid: dict[str, str] = {}
    # sender JID -> project_id: which project a sender's messages route to.
    # Defaults to the configured whatsapp.project_id; /project switches it.
    # Persisted to disk so the choice survives service restarts.
    _wa_sender_project: dict[str, str] = {}
    # session_id -> list of intermediate assistant texts already pushed to the
    # phone. Lets _on_progress forward the model's step-by-step narration to
    # WhatsApp (so the user sees progress on their phone, not just the final
    # answer) without duplicating the final answer at the end of the run.
    _wa_sent: dict[str, list[str]] = {}
    # The sender currently being handled (set by the command handler so the
    # help text can show the active project).
    _wa_cur_sender: str = ""

    def _wa_project_path():
        from .core.config import carrier_home
        return carrier_home() / "whatsapp_sender_project.yaml"

    def _load_wa_projects() -> None:
        try:
            from .core.config import load_yaml
            data = load_yaml(_wa_project_path(), {"senders": {}})
            for k, v in (data.get("senders") or {}).items():
                if v:
                    _wa_sender_project[str(k)] = str(v)
        except Exception:
            pass

    def _save_wa_projects() -> None:
        try:
            from .core.config import save_yaml
            save_yaml(_wa_project_path(), {"senders": dict(_wa_sender_project)})
        except Exception:
            pass

    def _wa_lid_path():
        from .core.config import carrier_home
        return carrier_home() / "whatsapp_sender_lid.yaml"

    def _load_wa_lids() -> None:
        try:
            from .core.config import load_yaml
            data = load_yaml(_wa_lid_path(), {"senders": {}})
            for k, v in (data.get("senders") or {}).items():
                if v:
                    _wa_sender_lid[str(k)] = str(v)
        except Exception:
            pass

    def _save_wa_lids() -> None:
        try:
            from .core.config import save_yaml
            save_yaml(_wa_lid_path(), {"senders": dict(_wa_sender_lid)})
        except Exception:
            pass

    _load_wa_projects()
    _load_wa_lids()
    # session_id -> list of progress events, so a page reload can restore the
    # in-flight run's activity (the live progress lines + pause/stop/resume
    # buttons) instead of losing it. Capped so a long run can't grow unbounded.
    _progress: dict[str, list[dict]] = {}
    # project_id -> the session id of its most recent run (drives /state so a
    # reloaded page can tell there is an active run and which one to attach to).
    _active_session: dict[str, str] = {}
    # project_id -> the most recent finished run's result event. Persisted so a
    # page whose SSE connection dropped (and thus missed the live `result`
    # event) can reconcile on reconnect: if the UI still thinks a run is in
    # flight but the server says it's done, the browser applies this result and
    # clears the "working…" state instead of staying stuck.
    _last_result: dict[str, dict] = {}

    async def _recover_orphaned_runs() -> None:
        """Persist the steps of any run that was in flight when we last died.

        A run that was still working when the service restarted (or crashed)
        never reached the ``_watch`` finalization that writes its steps to the
        chat. Its events are still on disk (the durable run log). Reconstruct
        those steps and write a partial assistant turn to the chat so the work
        isn't lost, then drop the durable log. Runs whose steps were already
        persisted (finalized) have no log and are skipped — so a clean
        completed run is never double-written.
        """
        from .core import runlog as _runlog
        try:
            pids = _runlog.list_pending()
        except Exception:
            return
        for sid in pids:
            meta = _runlog.read_meta(sid) or {}
            project_id = meta.get("project_id")
            chat_id = meta.get("chat_id")
            if not project_id or not chat_id:
                # Can't route it to a chat — leave the log (it's harmless).
                continue
            try:
                steps, prose, loop = _steps_and_prose(sid)
                content = (prose + "\n\n⏹ run was interrupted by a service "
                           "restart — steps recovered").strip()
                if steps or prose or loop:
                    chats.append(project_id, chat_id, "assistant", content,
                                 steps=steps or None, loop=loop)
            except Exception:
                continue
            _runlog.finalize(sid)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # One-time migration of legacy uuid project ids to name-based ids
        # (demo, demo-1, ...). Idempotent and runs before any run is active,
        # so the active project's state dirs are moved safely in the new process.
        try:
            from .projects.manager import migrate_project_ids
            migrate_project_ids()
        except Exception:
            import logging
            logging.getLogger("carrier").warning("project id migration failed",
                                                 exc_info=True)
        # After a self-restart (carrier-web.service IS the model's process), the
        # chat that initiated the restart needs a signal to continue. The signal
        # cannot cross the process boundary in-memory (the old process is dead),
        # so a continuation request file is written just before the restart (in
        # _watch), and THIS startup task reads it and starts a continuation run
        # in that chat. Delayed briefly so the service is fully up first.
        _cont_task = asyncio.create_task(_continue_after_restart(),
                                         name="continue-after-restart")
        # Recover steps of runs that were in flight when the service last died
        # (their events are still on disk in the durable run log).
        _orphan_task = asyncio.create_task(_recover_orphaned_runs(),
                                           name="recover-orphaned-runs")
        # Eagerly start the WhatsApp worker so it is ALIVE AND CONNECTED before
        # any inbound message arrives. The worker is otherwise spawned lazily on
        # first RPC, which means inbound messages (which the worker POSTs to us)
        # are silently dropped whenever nothing has called it yet. Spawning it
        # now also lets it auto-connect (saved auth) and start its watchdog.
        if cfg.whatsapp_enabled:
            async def _start_whatsapp_worker() -> None:
                try:
                    await workers.ensure_async("whatsapp")
                except Exception as e:
                    # best-effort: a failed spawn must not break startup; the
                    # worker will still be spawned lazily on first use.
                    import logging
                    logging.getLogger("carrier").warning(
                        "whatsapp worker eager start failed: %s", e)
            _wa_task = asyncio.create_task(_start_whatsapp_worker(),
                                           name="start-whatsapp-worker")
        else:
            _wa_task = None
        yield
        await channel.stop()
        workers.shutdown()
        _cont_task.cancel()
        _orphan_task.cancel()
        if _wa_task is not None:
            _wa_task.cancel()

    async def _continue_after_restart() -> None:
        """Start a continuation run in the chat that requested a self-restart.

        Called once at startup. Reads the continuation request file (written by
        ``_watch`` before the restart killed the previous process), and if
        present, starts a new run in that chat with a "you just restarted —
        verify and continue" signal. The delay lets the service finish coming
        up (port bound, old process released) before the run starts.
        """
        await asyncio.sleep(3)
        try:
            from .tools import selfdev as _selfdev
            req = _selfdev.load_and_clear_continuation()
            if not req:
                return
            project_id = req["project_id"]
            chat_id = req["chat_id"]
            try:
                proj = get_project(project_id)
            except Exception:
                return
            signal = _selfdev.continuation_signal_text()
            mode = Mode(proj.mode_default)
            # Preserve the originating channel + sender so the resumed run's
            # final answer is delivered back to the SAME channel (e.g. the
            # user's WhatsApp number) — not just the web UI. A WhatsApp
            # run that triggered the restart must still reply on WhatsApp.
            ch = req.get("channel") or ""
            snd = req.get("sender") or ""
            # reuse the same run-start path as /send (persists the user turn,
            # wires the watcher + progress broadcast) so the continuation run
            # is indistinguishable from a normal one.
            await _start_run(project_id, chat_id, signal, mode,
                             channel=ch, sender=snd)
        except Exception:
            pass  # continuation is best-effort; a failure must not break startup

    app = FastAPI(title="carrier web", docs_url="/docs", lifespan=lifespan)

    # Expose core objects for tests + introspection (mirrors api.AppState).
    app.state.cfg = cfg
    app.state.hub = hub
    app.state.channel = channel
    app.state.wa_channel = wa_channel
    app.state.workers = workers
    app.state.runner = runner
    app.state.chats = chats
    app.state.registry = registry
    app.state.progress = _progress
    app.state.active_session = _active_session
    app.state.last_result = _last_result
    app.state.session_chat = _session_chat
    app.state.wa_sender_chat = _wa_sender_chat
    app.state.wa_sender_lid = _wa_sender_lid
    app.state.session_sender = _session_sender
    app.state.session_channel = _session_channel

    # -- signal bus: drive the runner directly from /send, but also honour
    #    STEER / CANCEL posted via the shared bus so both entry points work.
    bus = busmod.get_bus()

    async def _on_signal(sig: Signal):
        if sig.kind == SignalKind.STEER and sig.session_id:
            runner.steer(sig.session_id, sig.payload.get("text", ""))
        elif sig.kind == SignalKind.CANCEL and sig.session_id:
            task = runner._running.get(sig.session_id)
            if task:
                task.cancel()
        # TASK signals are driven through /send on the web channel directly;
        # ignore them here to avoid double-running.
    bus.register_source("web", _on_signal)

    # -- inbound WhatsApp: the worker POSTs a task signal here. If a question
    #    is pending on the whatsapp channel the reply is the answer (resolve
    #    it); otherwise start a run on the configured project.
    def _wa_help_text() -> str:
        cur_pid = _wa_sender_project.get(_wa_cur_sender) or wa_channel.project_id
        cur_name = ""
        try:
            cur_name = get_project(cur_pid).name if cur_pid else ""
        except Exception:
            cur_name = cur_pid or ""
        return (
            "Carrier WhatsApp commands:\n"
            "  /new [title]    start a fresh chat\n"
            "  /list           list your chats\n"
            "  /use <id>       switch to a chat (id or prefix)\n"
            "  /show <id>      show the tail of a chat\n"
            "  /delete <id>    delete a chat\n"
            "  /reconnect      force a WhatsApp reconnect (if messages stop arriving)\n"
            "  /projects       list available projects\n"
            "  /project <name> switch which project you talk to\n"
            "  /help           show this help\n"
            "  /commands       show this help\n"
            f"Current project: {cur_name or '(none)'}\n"
            "Any other message is sent to the agent in your current chat."
        )

    async def _wa_handle_command(pid: str, sender: str, text: str) -> tuple[bool, str]:
        """Handle a WhatsApp slash-command. Returns (handled, reply).

        ``handled`` is True if the message was a command (the caller should
        NOT start a run); ``reply`` is the text to send back to the sender.
        """
        global _wa_cur_sender
        _wa_cur_sender = sender
        t = text.strip()
        if not t.startswith("/"):
            return False, ""
        parts = t.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        try:
            if cmd in ("/help", "/?", "/commands"):
                return True, _wa_help_text()
            if cmd == "/projects":
                ps = all_projects()
                if not ps:
                    return True, "No projects registered."
                cur = _wa_sender_project.get(sender) or wa_channel.project_id
                lines = ["Available projects:"]
                for p in ps[:20]:
                    mark = "*" if p.id == cur else " "
                    lines.append(f"  {mark} {p.name}  ({p.id})")
                lines.append("Use /project <name> to switch.")
                return True, "\n".join(lines)
            if cmd == "/project":
                if not arg:
                    return True, "Usage: /project <name or id or prefix>"
                proj = get_project(arg)
                _wa_sender_project[sender] = proj.id
                _save_wa_projects()
                # Reset the sender's active chat to the new project's space.
                _wa_sender_chat.pop(sender, None)
                return True, f"Switched to project: {proj.name} ({proj.id})"
            if cmd == "/new":
                cid = chats.new(pid, title=arg)
                _wa_sender_chat[sender] = cid
                return True, f"Started a new chat: {cid}"
            if cmd == "/list":
                cs = chats.list(pid)
                if not cs:
                    return True, "No chats yet. Send /new to start one."
                cur = _wa_sender_chat.get(sender)
                lines = [f"Your chats ({len(cs)}):"]
                for c in cs[:15]:
                    mark = "*" if c["id"] == cur else " "
                    title = (c.get("title") or "(untitled)")[:40]
                    lines.append(f"  {mark} {c.get('num', '')}  {title}  ({c['n_turns']} turns)")
                lines.append("Use /use <number> to switch (1 = most recent).")
                return True, "\n".join(lines)
            if cmd == "/use":
                if not arg:
                    return True, "Usage: /use <id or prefix>"
                cid = chats.resolve(pid, arg)
                _wa_sender_chat[sender] = cid
                return True, f"Switched to chat {cid}."
            if cmd == "/show":
                if not arg:
                    return True, "Usage: /show <id or prefix>"
                cid = chats.resolve(pid, arg)
                tail = chats.tail(pid, cid, 6)
                return True, f"Chat {cid}:\n{tail}"
            if cmd == "/delete":
                if not arg:
                    return True, "Usage: /delete <id or prefix>"
                cid = chats.resolve(pid, arg)
                chats.delete(pid, cid)
                if _wa_sender_chat.get(sender) == cid:
                    _wa_sender_chat.pop(sender, None)
                return True, f"Deleted chat {cid}."
            if cmd == "/reconnect":
                # Force a clean reconnect of the WhatsApp socket. Use this if
                # messages are not being received (the socket can become a
                # zombie: reports "open" but is not actually receiving).
                try:
                    out = await wa_channel.reconnect()
                    return True, f"Reconnected. logged_in={out.get('logged_in')}"
                except Exception as e:
                    return True, f"Reconnect failed: {e}"
            return True, f"Unknown command {cmd}. Send /help for the list."
        except (KeyError, ValueError) as e:
            return True, f"Command error: {e}"

    @app.post("/signals")
    async def post_signals(sig: dict):
        kind = sig.get("kind", "task")
        source = sig.get("source", "")
        payload = sig.get("payload", {}) or {}
        if kind == "task" and source == "whatsapp" and wa_channel is not None:
            text = payload.get("text", "")
            sender = payload.get("from", "")
            # The LID (Linked Identity) is the JID the E2E session is keyed by.
            # Replies MUST go to this JID (not the phone number) or libsignal
            # uses the wrong session -> "Bad MAC" -> "Waiting for this message".
            reply_to = payload.get("lid") or sender
            # Remember the LID for this sender so LATER deliveries (the run's
            # final answer, progress, notifications) can also target the LID —
            # not just this immediate reply. Without this, a run that finishes
            # after the user has switched to another project/chat falls back to
            # the phone-number JID (via _wa_sender_for_chat) and hits the stale
            # E2E session -> "Waiting for this message".
            if sender and payload.get("lid"):
                if _wa_sender_lid.get(sender) != payload["lid"]:
                    _wa_sender_lid[sender] = payload["lid"]
                    _save_wa_lids()
            handled, reply, task_text = wa_channel.route_inbound(text, payload, sender=sender)
            if handled:
                # The reply answered a pending prompt (ask_user / request_allow).
                # Mark it READ now so the sender's phone shows the double-check
                # (the run is already producing output for it) — otherwise the
                # reply stays "delivered" (single check) forever.
                _rid = payload.get("msg_id") or ""
                _rjid = reply_to or sender
                if _rid and _rjid:
                    asyncio.ensure_future(wa_channel.mark_read(_rjid, _rid))
                if reply and reply_to:
                    try:
                        await wa_channel._rpc("send", {"to": reply_to, "text": reply})
                    except Exception:
                        pass
                return {"posted": "answered"}
            text = task_text
            # Per-sender project (set via /project), falling back to the
            # configured default. This lets different numbers talk to
            # different projects.
            pid = _wa_sender_project.get(sender) or wa_channel.project_id or sig.get("project_id")
            if not pid:
                return {"posted": "ignored", "reason": "no project configured"}
            # Slash-commands are handled locally (no agent run).
            cmd_handled, cmd_reply = await _wa_handle_command(pid, sender, text)
            if cmd_handled:
                if reply_to and cmd_reply:
                    try:
                        await wa_channel._rpc("send", {"to": reply_to, "text": cmd_reply})
                    except Exception:
                        pass
                return {"posted": "command"}
            # Route outbound (questions, notifications) to this sender for the
            # duration of the run, so ask_user / request_allow reach the person
            # who messaged us — not the owner's own number.
            if reply_to:
                wa_channel.current_sender = reply_to
            # Mark the inbound message as READ the moment the model starts
            # producing output (first progress event), so the sender's phone
            # shows the double-check then — not when the run finishes.
            _msg_id = payload.get("msg_id") or ""
            _read_jid = reply_to or sender
            def _mark_read() -> None:
                if _msg_id and _read_jid:
                    asyncio.ensure_future(wa_channel.mark_read(_read_jid, _msg_id))
            # Per-sender chat: reuse the sender's active chat, or start one.
            chat_id = _wa_sender_chat.get(sender)
            if not chat_id:
                chat_id = chats.new(pid)
                _wa_sender_chat[sender] = chat_id
            # If the sender's current chat already has a LIVE run, steer it
            # (continue the conversation) instead of spawning a parallel run.
            # The liveness check is essential: a run that has finished (or hung
            # waiting on a prompt) must NOT swallow new messages as steers —
            # that is the "no response until I send /help" bug (slash-commands
            # are handled before this steer path, which is why they still work).
            active_sid = _active_session.get(pid)
            _active_task = runner._running.get(active_sid) if active_sid else None
            _active_live = bool(_active_task) and not _active_task.done() \
                and not _active_task.cancelled()
            if (active_sid and _active_live
                    and _session_chat.get(active_sid, ("", None))[1] == chat_id):
                chats.append(pid, chat_id, "user", text)
                runner.steer(active_sid, text)
                # The run is already active and about to produce output — mark
                # the message read now (the model is already "giving output").
                if _msg_id and _read_jid:
                    asyncio.ensure_future(wa_channel.mark_read(_read_jid, _msg_id))
                return {"posted": "steered", "session_id": active_sid}
            proj = get_project(pid)
            mode = Mode(payload.get("mode", proj.mode_default))
            # Pass the LID as the reply target so the final answer is delivered
            # to the JID the E2E session is keyed by (not the phone number).
            await _start_run(pid, chat_id, text, mode, channel="whatsapp",
                             sender=reply_to, on_first=_mark_read)
            return {"posted": "started", "project_id": pid}
        # other sources: post to the shared bus (steer/cancel handled above)
        signal = Signal(kind=SignalKind(kind), project_id=sig.get("project_id"),
                        source=source, payload=payload)
        await bus.post(signal)
        return {"posted": signal.id}

    # ── static ────────────────────────────────────────────────────────────────
    @app.get("/", response_class=HTMLResponse)
    async def index():
        f = STATIC_DIR / "index.html"
        if not f.exists():
            return _missing_ui()
        html = f.read_text()
        # Cache-bust the JS/CSS by appending a version query-string computed
        # from the file's mtime. Browsers aggressively cache <script src=...>
        # (sometimes past `no-store` via heuristics/etag), which is why UI fixes
        # "don't take effect" until a hard reload. A changing ?v= bypasses the
        # cache, so the fresh bundle is always fetched. (Also set on the
        # /static route as a belt-and-braces.)
        import os as _os
        def _v(name: str) -> int:
            try:
                return int(_os.stat(STATIC_DIR / name).st_mtime)
            except OSError:
                return 0
        html = html.replace('href="/static/style.css"',
                            f'href="/static/style.css?v={_v("style.css")}"')
        html = html.replace('src="/static/app.js"',
                            f'src="/static/app.js?v={_v("app.js")}"')
        return HTMLResponse(html, headers={"Cache-Control": "no-store, must-revalidate",
                                           "Pragma": "no-cache"})

    @app.get("/static/{name:path}")
    async def static(name: str):
        f = (STATIC_DIR / name).resolve()
        if not str(f).startswith(str(STATIC_DIR)) or not f.exists():
            raise HTTPException(404, "not found")
        media = {".js": "application/javascript", ".css": "text/css",
                 ".html": "text/html", ".svg": "image/svg+xml",
                 ".json": "application/json"}.get(f.suffix, "application/octet-stream")
        # Never let the browser cache JS/CSS — otherwise edits ship to disk but
        # the open page keeps running the stale bundle (the #1 cause of "I fixed
        # it but the UI still does the old thing").
        return FileResponse(str(f), media_type=media,
                            headers={"Cache-Control": "no-store, must-revalidate",
                                     "Pragma": "no-cache"})

    # ── WhatsApp login page + API ─────────────────────────────────────────────
    @app.get("/whatsapp")
    async def whatsapp_page():
        f = STATIC_DIR / "whatsapp.html"
        if not f.exists():
            raise HTTPException(404, "whatsapp page not found")
        return HTMLResponse(f.read_text(), headers={"Cache-Control": "no-store, must-revalidate"})

    @app.get("/api/whatsapp/status")
    async def whatsapp_status():
        if wa_channel is None:
            raise HTTPException(409, "whatsapp channel not enabled")
        return await wa_channel.status()

    @app.post("/api/whatsapp/login")
    async def whatsapp_login():
        if wa_channel is None:
            raise HTTPException(409, "whatsapp channel not enabled")
        return await wa_channel.login()

    @app.post("/api/whatsapp/logout")
    async def whatsapp_logout():
        if wa_channel is None:
            raise HTTPException(409, "whatsapp channel not enabled")
        return await wa_channel.logout()

    @app.post("/api/whatsapp/reconnect")
    async def whatsapp_reconnect():
        """Force a clean reconnect of the WhatsApp socket (zombie recovery)."""
        if wa_channel is None:
            raise HTTPException(409, "whatsapp channel not enabled")
        return await wa_channel.reconnect()

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "subscribers": hub.count(),
                "dww_walks": await _dww_walks(workers)}

    # ── projects ──────────────────────────────────────────────────────────────
    @app.get("/api/projects")
    async def list_projects():
        return [p.to_dict() for p in all_projects()]

    @app.get("/api/projects/{project_id}")
    async def one_project(project_id: str):
        try:
            return get_project(project_id).to_dict()
        except Exception:
            raise HTTPException(404, "no such project")

    @app.patch("/api/projects/{project_id}")
    async def patch_project(project_id: str, body: ProjectPatchIn):
        """Toggle per-project settings (allow_sandbox_exec, evidence_mcp, remote,
        mode_default)."""
        from .projects.manager import all_projects, register
        p = _require(project_id)
        if body.allow_sandbox_exec is not None:
            p.allow_sandbox_exec = bool(body.allow_sandbox_exec)
        if body.evidence_mcp is not None:
            p.evidence_mcp = bool(body.evidence_mcp)
        if body.device_constraints is not None:
            p.device_constraints = dict(body.device_constraints or {})
        if body.remote is not None:
            p.remote = body.remote.model_dump()
        if body.mode_default is not None:
            from .core.permissions import Mode
            try:
                p.mode_default = Mode(body.mode_default).value
            except ValueError:
                raise HTTPException(400, f"unknown mode {body.mode_default!r}")
        register(p)  # persist to projects.yaml
        return p.to_dict()

    @app.post("/api/projects/{project_id}/remote/test")
    async def test_remote(project_id: str):
        """Verify SSH connectivity to the project's remote host (no changes)."""
        from .core.remote import RemoteTransport, RemoteError
        p = _require(project_id)
        rc = p.remote_config
        if rc is None:
            raise HTTPException(400, "no remote configured for this project")
        try:
            RemoteTransport(rc).ping()
            return {"ok": True, "target": rc.target,
                    "note": "connected — ssh auth works"}
        except RemoteError as e:
            return {"ok": False, "target": rc.target, "error": str(e)}

    @app.get("/api/projects/{project_id}/capabilities")
    async def project_capabilities(project_id: str):
        """A human-readable summary of this project's allowed capability
        groups, for the composer footer. Each entry carries a short ``group``
        label (shown as a chip) and a ``detail`` line (shown on hover).

        The sandbox exec groups are auto-allowed unless the project turns
        ``allow_sandbox_exec`` off — in which case they are listed as gated
        (a chip, but flagged ``granted: false``) so the user knows they will
        prompt.
        """
        from .exec.runner import PROFILES
        p = _require(project_id)
        sandbox_on = bool(p.allow_sandbox_exec)
        out: list[dict[str, Any]] = []
        # core groups (always on)
        out.append({"group": "files", "granted": True,
                    "detail": ("Read and write files inside the project workspace "
                               "are always allowed. Writes outside the project "
                               "need a one-time grant.")})
        out.append({"group": "network", "granted": True,
                    "detail": ("Network calls are limited to the project's API "
                               f"allowlist: {', '.join(p.allowed_apis) or '(none)'}.")})
        # sandbox exec profiles
        for name, prof in PROFILES.items():
            if name == "device":
                out.append({"group": "device", "granted": False,
                            "detail": ("Hardware access (project devices). Always "
                                       "grant-gated — not covered by sandbox "
                                       "auto-allow.")})
            else:
                out.append({"group": name, "granted": sandbox_on,
                            "detail": (prof["desc"] + ("  — auto-allowed for this "
                                                      "project." if sandbox_on
                                                      else "  — will prompt on use."))})
        out.append({"group": "local-exec", "granted": False,
                    "detail": ("Unsandboxed host execution (real hardware/software). "
                               "Always grant-gated — never auto-allowed.")})
        return {"project_id": p.id, "sandbox_auto_allowed": sandbox_on,
                "groups": out}

    # ── project management (carrier project *) ────────────────────────────────
    @app.post("/api/projects")
    async def create_project(body: ProjectIn):
        """Create a project (mirror ``carrier project new``)."""
        from .projects.create import (
            CreateProjectSpec, ProjectNameTaken, create_project,
        )
        try:
            cfg = create_project(CreateProjectSpec(
                name=body.name, workspace=body.workspace,
                language=body.language, mode_default=body.mode_default,
                model=body.model, evidence_mcp=body.evidence_mcp,
                allow_sandbox_exec=body.allow_sandbox_exec,
                allowed_apis=body.allowed_apis,
                device_constraints=body.device_constraints,
                remote=body.remote.model_dump() if body.remote else None))
        except ProjectNameTaken as e:
            raise HTTPException(409, str(e))
        except Exception as e:
            raise HTTPException(400, str(e))
        # Ensure the carrier change-tracker state dir exists (no git needed).
        from .projects.changes import ChangeTracker
        ChangeTracker.get(cfg.id)
        return cfg.to_dict()

    @app.delete("/api/projects/{project_id}")
    async def delete_project(project_id: str):
        """Deregister a project (workspace + state dirs are left on disk)."""
        from .core.config import carrier_home, load_yaml, save_yaml
        p = _require(project_id)
        path = carrier_home() / "projects.yaml"
        data = load_yaml(path, {"projects": []})
        kept = [d for d in data.get("projects", []) if d.get("id") != p.id]
        if len(kept) == len(data.get("projects", [])):
            raise HTTPException(404, "no such project")
        save_yaml(path, {"projects": kept})
        return {"deleted": True, "id": p.id, "workspace": p.workspace}

    # ── carrier change tracking (pending|accept|reject|undo|history) ──────────
    def _tracker(project_id: str):
        from .projects.changes import ChangeTracker
        return ChangeTracker.get(project_id)

    # Every endpoint runs the (blocking, file-IO) ChangeTracker methods in a
    # WORKER THREAD via asyncio.to_thread so a slow restore never freezes the
    # event loop (healthz, SSE, all requests).
    async def _change_op(fn, *a, **kw):
        try:
            return await asyncio.to_thread(fn, *a, **kw)
        except RuntimeError as e:
            raise HTTPException(504, str(e))

    @app.get("/api/projects/{project_id}/pending")
    async def pending(project_id: str):
        return await _change_op(_tracker(project_id).pending)

    @app.get("/api/projects/{project_id}/diff-stats")
    async def diff_stats(project_id: str):
        """Aggregate +/− line counts across pending changes (for the
        completed-run change chain's "+N −M" summary)."""
        return await _change_op(_tracker(project_id).diff_stats)

    @app.get("/api/projects/{project_id}/pending/{path:path}")
    async def pending_diff(project_id: str, path: str):
        return {"path": path, "diff": await _change_op(_tracker(project_id).diff_file, path)}

    @app.post("/api/projects/{project_id}/accept")
    async def accept(project_id: str, body: AcceptIn | None = None):
        msg = (body.message if body else "carrier: accept changes")
        kid = await _change_op(_tracker(project_id).keep, msg)
        return {"accepted": bool(kid), "sha": kid or None}

    @app.post("/api/projects/{project_id}/reject")
    async def reject(project_id: str):
        n = await _change_op(_tracker(project_id).reject)
        return {"rejected": True, "restored": n}

    @app.post("/api/projects/{project_id}/undo")
    async def undo(project_id: str):
        kid = await _change_op(_tracker(project_id).undo_last_keep)
        return {"undone": bool(kid), "sha": kid or None}

    @app.get("/api/projects/{project_id}/history")
    async def history(project_id: str, limit: int = 20):
        return await _change_op(_tracker(project_id).history, limit)

    # ── devices (carrier device register / doctor) ───────────────────────────
    @app.get("/api/devices")
    async def list_devices(probe: bool = True):
        from .core import devices as device_mod
        devices = device_mod.all_devices()
        if probe:
            # reflect real reachability (status was previously never updated)
            await asyncio.gather(*[
                asyncio.to_thread(device_mod.refresh_status, d) for d in devices])
            devices = device_mod.all_devices()
        # Warn about devices that share one physical endpoint: they all hit the
        # same model instance, so they do NOT give parallelism — they just
        # double the chance of contention on a single host.
        shared = device_mod.shared_endpoints()
        out = []
        for d in devices:
            dd = d.to_dict()
            key = device_mod.endpoint_key(d)
            others = [x for x in shared.get(key, []) if x != d.id]
            if others:
                dd["shared_with"] = others
                dd["warning"] = (
                    f"shares endpoint {key} with {', '.join(others)} — "
                    f"same model instance, no extra parallelism")
            out.append(dd)
        return out

    @app.get("/api/devices/vocab")
    async def device_vocab():
        """Tag vocabularies + constraint keys, so the UI can build selects and
        constraint forms without hardcoding them."""
        from .core import devices as device_mod
        return {
            "speed": device_mod.SPEED_LEVELS,
            "cost": device_mod.COST_LEVELS,
            "privacy": device_mod.PRIVACY_LEVELS,
            "gpu": device_mod.GPU_LEVELS,
            "constraint_keys": [
                "min_speed", "max_cost", "min_privacy", "max_privacy",
                "region", "min_gpu", "require_tags", "forbid_tags",
            ],
        }

    @app.post("/api/devices/check")
    async def check_devices(body: dict):
        """Preview which registered devices satisfy a constraint dict.

        Body: ``{"constraints": {...}}``. Returns the matching device ids and
        the full list with a ``matches`` flag, so the UI can show a live
        "N of M devices eligible" readout while editing a project's constraints.
        """
        from .core import devices as device_mod
        c = body.get("constraints") or {}
        out = []
        for d in device_mod.all_devices():
            ok = device_mod.device_matches_constraints(d, c)
            out.append({"id": d.id, "label": d.label, "matches": ok})
        return {"constraints": c,
                "matching": [x["id"] for x in out if x["matches"]],
                "devices": out}

    @app.post("/api/devices")
    async def upsert_device(body: DeviceIn):
        from .core import devices as device_mod
        from .core import tokens as token_mod
        dev = device_mod.Device(
            id=body.id, label=body.label, address=body.address,
            models=body.models or [], kv_backend=body.kv_backend,
            parallel=max(1, int(body.parallel or 1)),
            endpoints=body.endpoints or {},
            speed=body.speed, cost=body.cost, privacy=body.privacy,
            region=body.region, gpu=body.gpu,
            tags=[t.strip() for t in (body.tags or []) if t.strip()])
        device_mod.upsert_device(dev)
        token = token_mod.issue_token("device", body.id, "device")
        return {"device": dev.to_dict(), "token": token}

    @app.put("/api/devices/{device_id}")
    async def edit_device(device_id: str, body: DeviceIn):
        """Edit an existing device (id is the path param; body fields override)."""
        from .core import devices as device_mod
        existing = next((d for d in device_mod.all_devices() if d.id == device_id), None)
        if existing is None:
            raise HTTPException(404, f"no device {device_id!r}")
        dev = device_mod.Device(
            id=device_id,
            label=body.label or existing.label,
            address=body.address or existing.address,
            models=body.models if body.models is not None else existing.models,
            kv_backend=body.kv_backend or existing.kv_backend,
            parallel=max(1, int(body.parallel or existing.parallel or 1)),
            endpoints=body.endpoints if body.endpoints is not None else existing.endpoints,
            vision=existing.vision,
            last_seen=existing.last_seen,
            status=existing.status,
            speed=body.speed or existing.speed,
            cost=body.cost or existing.cost,
            privacy=body.privacy or existing.privacy,
            region=body.region if body.region is not None else existing.region,
            gpu=body.gpu or existing.gpu,
            tags=[t.strip() for t in (body.tags or []) if t.strip()]
                  if body.tags is not None else existing.tags)
        device_mod.upsert_device(dev)
        return {"device": dev.to_dict()}

    @app.post("/api/devices/{device_id}/probe")
    async def probe_device(device_id: str):
        """Live reachability check; persists the resulting status."""
        from .core import devices as device_mod
        dev = next((d for d in device_mod.all_devices() if d.id == device_id), None)
        if dev is None:
            raise HTTPException(404, f"no device {device_id!r}")
        dev = await asyncio.to_thread(device_mod.refresh_status, dev)
        return {"device": dev.to_dict()}

    @app.delete("/api/devices/{device_id}")
    async def delete_device(device_id: str):
        from .core import devices as device_mod
        devices = [d for d in device_mod.all_devices() if d.id != device_id]
        device_mod._save(devices)
        return {"deleted": device_id}

    @app.get("/api/doctor")
    async def doctor():
        from .core import devices as device_mod
        from .agent.backend import LLMBackend
        import os
        model = getattr(cfg, "default_model", GlobalConfig().default_model)
        # probe the LLM host: env override, else the first device's endpoint
        base = os.environ.get("CARRIER_LLM_BASE_URL", "").rstrip("/")
        if not base:
            for d in device_mod.all_devices():
                if d.endpoints:
                    base = next(iter(d.endpoints.values())).rstrip("/")
                    break
        reachable = False
        if base:
            try:
                b = LLMBackend(base_url=base if base.endswith("/v1")
                               else base + "/v1", model=model)
                reachable = bool(b.health())
            except Exception:
                reachable = False
        return {
            "projects": len(all_projects()),
            "devices": [d.to_dict() for d in device_mod.all_devices()],
            "llm": {"host": base or "(not set)", "model": model,
                    "reachable": reachable},
            "subscribers": hub.count(),
        }

    # ── tokens (carrier token <kind> <owner>) ────────────────────────────────
    @app.post("/api/tokens")
    async def issue_token(body: TokenIn):
        from .core import tokens as token_mod
        tok = token_mod.issue_token(body.kind, body.owner)
        return {"token": tok, "kind": body.kind, "owner": body.owner}

    # ── web service (carrier setup web) ──────────────────────────────────────
    @app.get("/api/web/service")
    async def web_service_status():
        from . import setup as setup_mod
        active, detail = setup_mod.status()
        return {"active": active, "detail": detail,
                "unit": setup_mod.UNIT_NAME,
                "port_in_use": setup_mod.port_in_use(cfg.listen_host,
                                                     cfg.listen_port)}

    @app.post("/api/web/service")
    async def web_service_set(body: WebIn):
        from . import setup as setup_mod
        setup_mod.install(body.host, body.port)
        setup_mod.start_now(body.host, body.port)
        active, detail = setup_mod.status()
        return {"active": active, "detail": detail}

    @app.delete("/api/web/service")
    async def web_service_uninstall():
        from . import setup as setup_mod
        setup_mod.uninstall()
        return {"removed": True}

    # ── chats ─────────────────────────────────────────────────────────────────
    @app.get("/api/projects/{project_id}/chats")
    async def list_chats(project_id: str):
        _require(project_id)
        return chats.list(project_id)

    @app.get("/api/projects/{project_id}/chats/{chat_id}")
    async def get_chat(project_id: str, chat_id: str):
        _require(project_id)
        try:
            return chats.get(project_id, chat_id)
        except KeyError:
            raise HTTPException(404, "no such chat")

    @app.post("/api/projects/{project_id}/chats")
    async def new_chat(project_id: str, body: NewChatIn | None = None):
        _require(project_id)
        body = body or NewChatIn()
        return {"chat_id": chats.new(project_id, title=body.title,
                                     model=body.model, mode=body.mode)}

    @app.delete("/api/projects/{project_id}/chats/{chat_id}")
    async def del_chat(project_id: str, chat_id: str):
        _require(project_id)
        try:
            chats.delete(project_id, chat_id)
            return {"deleted": True}
        except KeyError:
            raise HTTPException(404, "no such chat")

    @app.post("/api/projects/{project_id}/chats/{chat_id}/title")
    async def set_title(project_id: str, chat_id: str, body: TitleIn):
        _require(project_id)
        try:
            chats.set_title(project_id, chat_id, body.title)
            return chats.get(project_id, chat_id)
        except KeyError:
            raise HTTPException(404, "no such chat")

    # ── send / steer / result ─────────────────────────────────────────────────
    async def _forward_whatsapp(sender: str, text: str) -> None:
        """Send a run's intermediate narration to the user's phone (best-effort).

        Uses the channel's public ``send()`` (applies WhatsApp markdown
        conversion and routes to the active sender / configured target). A
        failure is swallowed — a progress ping must never break the run.
        """
        if wa_channel is None:
            return
        if not (sender or wa_channel.target):
            return
        try:
            if sender:
                wa_channel.current_sender = sender
            await wa_channel.send(text)
        except Exception as e:
            # A swallowed send failure is the "no reply until I resend" bug —
            # the user sees nothing and there is no trace. Log it loudly so it
            # is diagnosable (the worker now retries + reconnects, so this
            # should be rare; if it still happens we want to see it).
            import logging
            logging.getLogger("carrier").warning(
                "whatsapp send failed (len=%d): %s", len(text or ""), e)

    def _on_progress(project_id: str, chat_id: str, _sid_box: dict,
                     on_first: Any = None, channel: str = "web",
                     sender: str = "") -> Any:
        """Build an on_progress callback for a run (shared by /send and the
        post-restart continuation).

        ``on_first`` is an optional one-shot callback fired exactly once, on
        the FIRST progress event of the run (i.e. the moment the model starts
        producing output). Used to mark the originating WhatsApp message as
        read at that point.

        For WhatsApp runs, every ``assistant_text`` event (the model's prose
        between tool calls) is ALSO forwarded to the phone, so the user sees
        step-by-step progress on their phone rather than only the final answer.
        The final answer is itself an ``assistant_text`` event, so it is
        forwarded here too; ``_watch`` dedupes it via ``_wa_sent`` so it is not
        sent twice.
        """
        fired_first = {"done": False}
        def on_progress(kind: str, **kw: Any) -> None:
            if on_first is not None and not fired_first["done"]:
                fired_first["done"] = True
                try:
                    res = on_first()
                    if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                        asyncio.ensure_future(res)
                except Exception:
                    pass
            evt = {"kind": kind, "project_id": project_id,
                   "chat_id": chat_id, "t": time.time(), **kw}
            # Streaming deltas (thinking_delta/text_delta) are LIVE-ONLY:
            # broadcast to the connected browser but NOT buffered for replay —
            # they would flood the 500-event replay buffer. The turn's final
            # full events (`thinking`, `assistant_text`) are always buffered,
            # so a reload restores the complete text.
            if kind not in ("thinking_delta", "text_delta"):
                run_id = _sid_box.get("sid") or f"_pending-{project_id}"
                _progress.setdefault(run_id, []).append(evt)
                if len(_progress[run_id]) > 500:
                    del _progress[run_id][:50]
            # Forward the model's narration to WhatsApp (progress on the phone).
            # Fires for WhatsApp-originated runs AND for runs started elsewhere
            # (e.g. the web UI) whose chat is the one the WhatsApp account is
            # bound to — so the phone still gets step-by-step progress.
            if (kind == "assistant_text" and wa_channel is not None
                    and (channel == "whatsapp"
                         or _wa_sender_for_chat(chat_id))):
                txt = (kw.get("text") or "").strip()
                if txt:
                    sid = _sid_box.get("sid") or ""
                    _wa_sent.setdefault(sid, []).append(txt)
                    # For a web-originated run, `sender` is "" — use the
                    # WhatsApp-bound sender for this chat instead.
                    _to = sender or _wa_sender_for_chat(chat_id)
                    asyncio.ensure_future(_forward_whatsapp(_to, txt))
            hub.broadcast("progress", evt)
        return on_progress

    async def _start_run(project_id: str, chat_id: str, text: str,
                         mode: Mode, images: list[str] | None = None,
                         channel: str = "web",
                         sender: str = "",
                         on_first: Any = None) -> str:
        """Start a run on the given channel and wire up persistence + the
        background watcher. Shared by /send and the post-restart continuation
        so the two paths stay in lock-step. Returns the session id.

        ``on_first`` is a one-shot callback fired on the run's first progress
        event (the moment the model starts producing output) — used to mark
        the originating WhatsApp message as read at that point."""
        proj = get_project(project_id)
        history = chats.to_history(project_id, chat_id)
        _sid_box: dict[str, str] = {}
        on_progress = _on_progress(project_id, chat_id, _sid_box, on_first=on_first,
                                   channel=channel, sender=sender)
        sid = await runner.start_task(
            proj, text, mode, channel,
            session_id=None, history=history, on_progress=on_progress,
            images=images)
        _sid_box["sid"] = sid
        # Record which project/chat this run writes to (durable). On the next
        # startup, orphan-recovery uses this to route a restarted-in-flight
        # run's steps to the right chat.
        from .core import runlog as _runlog
        _runlog.write_meta(sid, project_id, chat_id)
        # persist the user turn immediately so the chat shows it while running.
        # If images were pasted, store the multimodal content (text + image_url
        # parts) so a reloaded chat can hand the picture to the model again.
        if images:
            user_content: Any = ([{"type": "text", "text": text}]
                                if text else [])
            for url in images:
                user_content.append({"type": "image_url",
                                     "image_url": {"url": url}})
            chats.append(project_id, chat_id, "user", user_content)
        else:
            chats.append(project_id, chat_id, "user", text)
        # remember which chat this run belongs to (the watcher persists there)
        _session_chat[sid] = (project_id, chat_id)
        _session_channel[sid] = channel
        if sender:
            _session_sender[sid] = sender
        _active_session[project_id] = sid
        # background watcher: persist the assistant turn + broadcast the result
        asyncio.create_task(_watch(runner, chats, hub, sid),
                            name=f"watch-{sid}")
        return sid

    @app.post("/api/projects/{project_id}/send")
    async def send(project_id: str, body: SendIn):
        proj = _require(project_id)
        chat_id = body.chat_id or chats.new(project_id)
        mode = Mode(body.mode or proj.mode_default)
        images = [u for u in (body.images or []) if u and isinstance(u, str)]
        sid = await _start_run(project_id, chat_id, body.text, mode,
                               images=images or None)
        return {"session_id": sid, "chat_id": chat_id}

    def _steps_and_prose(sid: str) -> tuple[list[dict], str, dict | None]:
        """Derive a turn's tool ``steps``, accumulated ``prose``, and any
        ``loop`` info from the run's recorded progress events (available even
        after a stop).

        The loop info (in-run auto-avoid: which model(s) cycled, the text they
        repeated, and the resolution) is captured so it survives a chat switch
        — otherwise the user only sees the recovery's generic prose and loses
        the evidence of the loop.
        """
        evs = runner.run_snapshot(sid)["events"]
        steps: list[dict] = []
        prose: list[str] = []
        loop: dict | None = None
        open_step: dict | None = None
        for e in evs:
            k = e.get("kind")
            if k == "tool_start":
                open_step = {"tool": e.get("tool"), "args": e.get("args")}
            elif k == "tool_done":
                s = open_step if open_step is not None else {"tool": e.get("tool")}
                s["ok"] = e.get("ok")
                if e.get("error"):
                    s["error"] = e.get("error")
                if e.get("result"):
                    s["result"] = e.get("result")
                if "ms" in e:
                    s["ms"] = e.get("ms")
                steps.append(s)
                open_step = None
            elif k == "assistant_text" and (e.get("text") or "").strip():
                prose.append(e["text"].strip())
            elif k in ("loop_autoavoid", "loop_degenerate", "loop_recover"):
                # Keep the richest loop event: prefer a degenerate (gave up)
                # over an autoavoid (recovered), and merge attempts/resolution/
                # prompt. The break-loop ``prompt`` comes from the autoavoid
                # event; a later degenerate event (retry also looped) must not
                # drop it — ``base = dict(loop)`` preserves it.
                base = dict(loop) if loop else {}
                if e.get("attempts"):
                    base["attempts"] = e["attempts"]
                if e.get("resolution"):
                    base["resolution"] = e["resolution"]
                if e.get("prompt"):
                    base["prompt"] = e["prompt"]
                base["kind"] = k
                for f in ("detail", "model", "strike", "repeat"):
                    if e.get(f) is not None:
                        base[f] = e[f]
                loop = base
        # a tool that started but never finished (run stopped mid-tool)
        if open_step is not None:
            open_step.setdefault("ok", False)
            open_step["note"] = "stopped before completion"
            steps.append(open_step)
        return steps, "\n\n".join(prose), loop

    def _persist_partial(project_id: str, chat_id: str, sid: str,
                         note: str) -> None:
        if not chat_id:
            return
        try:
            steps, prose, loop = _steps_and_prose(sid)
            content = (prose + (f"\n\n{note}" if prose else note)).strip()
            if steps or prose or loop:
                chats.append(project_id, chat_id, "assistant", content,
                             steps=steps or None, loop=loop)
        except Exception:
            pass

    def _wa_sender_for_chat(chat_id: str) -> str:
        """Return the WhatsApp JID to deliver to for the chat bound to ``chat_id``.

        The WhatsApp account (the user's phone) is bound to a chat via
        ``_wa_sender_chat`` (set when they message from the phone, or via
        /new / /use). If a run in that same chat finishes — even one started
        from the web UI — its answer should still reach the phone.

        IMPORTANT: this must return the sender's **LID** (the JID the E2E
        session is keyed by), NOT the phone number. Sending to the phone-number
        JID uses a stale/closed libsignal session -> "Bad MAC" -> "Waiting for
        this message" on the phone. The LID is learned from inbound messages
        (``_wa_sender_lid``) and persisted, so it survives restarts. Falls back
        to the phone number only if no LID has been seen for that sender.
        """
        if not chat_id:
            return ""
        for sender, cid in _wa_sender_chat.items():
            if cid == chat_id:
                return _wa_sender_lid.get(sender) or sender
        return ""

    def _wa_deliverable(sid: str) -> bool:
        """True if a run's final answer should be delivered to WhatsApp.

        Either the run originated on the whatsapp channel, OR the run's chat
        is the one the WhatsApp account is currently bound to — so a
        web-initiated run in that chat still reaches the phone ("only if this
        chat is active there").
        """
        if wa_channel is None:
            return False
        if _session_channel.get(sid) == "whatsapp":
            return True
        chat_id = _session_chat.get(sid, ("", None))[1]
        return bool(_wa_sender_for_chat(chat_id))

    async def _deliver_whatsapp(sid: str, text: str) -> None:
        """Send a run's final answer to the user's WhatsApp number (best-effort).

        Fires for runs that originated on the whatsapp channel, AND for runs
        started elsewhere (e.g. the web UI) whose chat is the one the WhatsApp
        account is bound to — so the phone still gets the answer. The web
        surface already shows the result live via SSE; this is the out-of-band
        delivery to the phone.
        """
        if not _wa_deliverable(sid):
            return
        # Reply to the number that sent the inbound message. For a
        # web-originated run in a WhatsApp-bound chat, use the bound sender
        # (the phone JID). Fall back to the configured target only if we have
        # neither (e.g. a run started on the web but tagged whatsapp).
        to = (_session_sender.get(sid)
              or _wa_sender_for_chat(_session_chat.get(sid, ("", None))[1])
              or wa_channel.target)
        if not to:
            return
        # Deliver to the LID (the JID the E2E session is keyed by), not the
        # phone-number JID. _session_sender holds the raw inbound sender
        # (phone JID); sending to that uses a stale/closed libsignal session
        # -> "Bad MAC" -> "Waiting for this message" on the phone.
        to = _wa_sender_lid.get(to) or to
        import logging
        log = logging.getLogger("carrier")
        try:
            from .channels.whatsapp_md import markdown_to_whatsapp
            await wa_channel._rpc("send", {"to": to, "text": markdown_to_whatsapp(text)})
        except Exception as e:
            # A swallowed send failure is the "no reply until I resend" bug —
            # the user sees nothing and there is no trace. Log it loudly so it
            # is diagnosable. The worker already clears the E2E session, forces
            # a clean reconnect, and retries once; if it STILL fails we want
            # to see exactly why (recipient, error) rather than drop it.
            log.warning("whatsapp final-answer delivery failed (to=%s, len=%d): %s",
                        to, len(text or ""), e)

    app.state._deliver_whatsapp = _deliver_whatsapp

    async def _watch(runner: AgentRunner, chats: ChatStore, hub: WebHub,
                     sid: str) -> None:
        project_id, chat_id = _session_chat.get(
            sid, ("", None)) or ("", None)

        def _emit_result(payload: dict) -> None:
            """Broadcast the result to live browsers AND record it per-project
            so a page that missed the live event (SSE dropped) can reconcile
            on reconnect instead of staying stuck on 'working…'."""
            hub.broadcast("result", payload)
            if project_id:
                _last_result[project_id] = {
                    **payload, "at": time.time()}

        try:
            try:
                rr = await runner.result(sid)
            except asyncio.CancelledError:
                # Run STOPPED: persist a partial transcript (the prose + tool
                # steps that were done) so a reload after the stop still shows
                # the work.
                _persist_partial(project_id, chat_id, sid, "⏹ run stopped")
                _emit_result({"session_id": sid,
                              "project_id": project_id,
                              "chat_id": chat_id,
                              "cancelled": True,
                              "tokens": runner.run_snapshot(sid)["tokens"]})
                # Skip the notify fan-out for WhatsApp runs (channel.send()
                # would target the owner's own number, not the sender).
                if project_id and not _wa_deliverable(sid):
                    runner.notify_chat_finished(project_id, ok=False,
                                                reason="stopped")
                return
            except Exception as e:  # noqa: BLE001 - surface run errors to the UI
                _persist_partial(project_id, chat_id, sid, f"⚠️ run error: {e}")
                _emit_result({"session_id": sid,
                              "project_id": project_id,
                              "chat_id": chat_id,
                              "error": str(e),
                              "tokens": runner.run_snapshot(sid)["tokens"]})
                if _wa_deliverable(sid):
                    # Deliver the error to the *sender* (not the owner's own
                    # number) and skip the notify fan-out (which would target
                    # the owner).
                    await _deliver_whatsapp(sid, f"⚠️ run error: {e}")
                elif project_id:
                    runner.notify_chat_finished(project_id, ok=False,
                                                reason=f"error: {e}")
                return
            if chat_id:
                try:
                    steps, _prose, loop = _steps_and_prose(sid)
                    chats.append(project_id, chat_id, "assistant", rr.final,
                                 steps=steps or None, loop=loop)
                except Exception:
                    pass
            hub.run_finished(sid, project_id, rr.final, rr.tool_calls,
                             rr.interrupts, rr.duration,
                             tokens=getattr(rr, "tokens", 0),
                             chat_id=chat_id)
            # Out-of-band delivery to the WhatsApp phone. Fires for WhatsApp
            # runs AND for runs started elsewhere (e.g. the web UI) whose chat
            # is the one the WhatsApp account is bound to — so the phone still
            # gets the answer. We then SKIP notify_chat_finished below, because
            # that path fans out via channel.send() which always targets the
            # configured number — producing a duplicate reply in the owner's
            # own chat.
            is_wa = _wa_deliverable(sid)
            # The final answer is itself an assistant_text event, so it was
            # already forwarded to the phone by _on_progress (and recorded in
            # _wa_sent). Skip the duplicate delivery here; only deliver if it
            # was NOT already sent (e.g. a run whose final turn produced no
            # assistant_text event, or a post-restart continuation).
            _sent = _wa_sent.get(sid) or []
            _final_already = bool((rr.final or "").strip()) and _sent \
                and _sent[-1].strip() == (rr.final or "").strip()
            if not _final_already:
                await _deliver_whatsapp(sid, rr.final)
            if project_id and not is_wa:
                runner.notify_chat_finished(
                    project_id, ok=True, final=rr.final,
                    duration=rr.duration, tool_calls=rr.tool_calls)
            # run_finished already broadcast the live `result` event; record it
            # here so a page that missed it (SSE dropped) can reconcile.
            if project_id:
                _last_result[project_id] = {
                    "session_id": sid, "project_id": project_id,
                    "chat_id": chat_id, "final": rr.final,
                    "tool_calls": rr.tool_calls,
                    "interrupts": rr.interrupts, "duration": rr.duration,
                    "tokens": getattr(rr, "tokens", 0), "at": time.time()}
        finally:
            # Clear this run's "active session" slot (if it still points here)
            # so a finished/hung run can't keep swallowing new WhatsApp
            # messages as steers. Only clear if it still points at THIS run —
            # a newer run may have already taken the slot.
            if _active_session.get(project_id) == sid:
                _active_session.pop(project_id, None)
            # Free the run's per-session snapshot (events + backend ref) so the
            # runner doesn't accumulate unbounded data across many runs.
            runner._backends.pop(sid, None)
            # Drop this run's forwarded-text record (no longer needed once the
            # run has ended and its final answer has been delivered/deduped).
            _wa_sent.pop(sid, None)
            # The run's steps are now safely in the chat transcript, so drop the
            # durable on-disk log (it existed to survive a mid-run restart).
            try:
                from .core import runlog as _runlog
                _runlog.finalize(sid)
            except Exception:
                pass
            # Apply a self-dev service action the model deferred (restart/stop/
            # uninstall) — now that the run's output is persisted above, it is
            # safe to restart the service (this process) into the new code.
            # A restart also drops a continuation request (inside the helper)
            # so the fresh process signals THIS chat to resume after booting.
            try:
                from .tools import selfdev as _selfdev
                _selfdev.apply_deferred_service_actions(
                    project_id, chat_id,
                    channel=_session_channel.get(sid, ""),
                    sender=_session_sender.get(sid, ""))
            except Exception:
                pass

    @app.get("/api/projects/{project_id}/result/{session_id}")
    async def result(project_id: str, session_id: str):
        _require(project_id)
        task = runner._running.get(session_id)
        if task is None:
            raise HTTPException(404, "no such session")
        rr = await runner.result(session_id)
        return rr.__dict__

    @app.post("/api/projects/{project_id}/steer")
    async def steer(project_id: str, body: SteerIn):
        _require(project_id)
        runner.steer(body.session_id, body.text)
        return {"steered": True}

    @app.post("/api/projects/{project_id}/cancel")
    async def cancel(project_id: str, body: CancelIn):
        """Cancel a running session (the watcher broadcasts a result event)."""
        _require(project_id)
        task = runner._running.get(body.session_id)
        if task is None:
            raise HTTPException(404, "no such running session")
        task.cancel()
        return {"cancelled": True}

    @app.post("/api/projects/{project_id}/pause")
    async def pause(project_id: str, body: CancelIn):
        """Pause a running session at the next step boundary."""
        _require(project_id)
        if not runner.pause(body.session_id):
            raise HTTPException(404, "no such running session")
        hub.broadcast("progress", {"kind": "paused", "project_id": project_id,
                                   "session_id": body.session_id})
        return {"paused": True}

    @app.post("/api/projects/{project_id}/resume")
    async def resume(project_id: str, body: CancelIn):
        """Resume a paused session."""
        _require(project_id)
        if not runner.resume(body.session_id):
            raise HTTPException(404, "no such running session")
        hub.broadcast("progress", {"kind": "resumed", "project_id": project_id,
                                   "session_id": body.session_id})
        return {"resumed": True}

    @app.get("/api/projects/{project_id}/state")
    async def run_state(project_id: str, chat_id: str | None = None):
        """The project's active run + paused state (for the control buttons).

        A reload / chat-switch uses this to re-attach to an in-flight run:
        restore the session, show the progress panel (with pause/stop/resume),
        and replay the activity — so neither is lost just because the page
        refreshed or the user switched chats.

        CONCURRENT CHATS: runs are per-chat, so the "active" run is scoped to
        the ``chat_id`` in the query (when given). Without this, the single
        ``_active_session`` slot (the project's most recent run) points at the
        NEWEST chat's run, and switching BACK to an older chat that still has a
        run in flight reported "nothing in flight" — the UI then dropped that
        chat's live steps (they only live in the SSE stream + that run's
        progress buffer). This is what made chat A's tool calls disappear when
        a message was sent in chat B.
        """
        _require(project_id)

        def _live(task) -> bool:
            return not getattr(task, "done", lambda: False)() \
                and not getattr(task, "cancelled", lambda: False)()

        def _is_live(sid) -> bool:
            t = runner._running.get(sid)
            return bool(sid) and bool(t) and _live(t)

        # Resolve the active session for THIS chat. When a chat_id is given,
        # scope strictly to that chat (a different chat's run must NOT be
        # reported — that would smear chat B's run into chat A). When no
        # chat_id is given (legacy project-level client), fall back to the
        # project's most recent run.
        sid = None
        if chat_id:
            for cand, meta in _session_chat.items():
                if meta[0] == project_id and meta[1] == chat_id and _is_live(cand):
                    sid = cand
                    break
        elif sid is None:
            sid = _active_session.get(project_id)
        active = _is_live(sid)
        paused = bool(sid) and bool(runner.is_paused.get(sid, False))
        chat = _session_chat.get(sid, (None, None))[1] if active else None
        # last_result: the most recent finished run for this project (with its
        # session id + timestamp). A page whose SSE connection dropped and thus
        # missed the live `result` event uses this to reconcile: if it still
        # thinks a run is in flight but the server says it's done, it applies
        # this result and clears the "working…" state (the "stuck on working"
        # bug).
        last = _last_result.get(project_id)
        return {"session": sid if active else None,
                "paused": paused if active else False,
                "chat": chat,
                "running": [s for s, t in runner._running.items() if _live(t)],
                "last_result": last}

    @app.get("/api/projects/{project_id}/todolist")
    async def project_todolist(project_id: str):
        """The project's durable todo list (the ``todolist`` tool's state).

        Read-only: returns the items (text + done flag) so the web UI can show
        a collapsible todo panel next to the "working" row. The list lives in
        the project's key/value store (``carrier.sqlite``), the same place the
        ``todolist`` tool writes to, so this reflects the agent's live list.
        """
        _require(project_id)
        # Read the kv value with a FRESH connection (not the runner's cached
        # StateStore): SQLite connections are thread-bound, and this endpoint
        # runs in a different thread than the one that created the store, so
        # reusing it raises ProgrammingError. A short-lived read-only conn is
        # safe and avoids touching the shared store at all.
        from .core.config import carrier_home
        db = carrier_home() / "state" / project_id / "carrier.sqlite"
        items: list[dict] = []
        if db.exists():
            import sqlite3
            try:
                conn = sqlite3.connect(str(db))
                row = conn.execute(
                    "SELECT value FROM kv WHERE project_id='__global__' AND key='todolist'"
                ).fetchone()
                conn.close()
            except Exception:
                row = None
            if row and row[0]:
                try:
                    data = json.loads(row[0])
                    if isinstance(data, list):
                        items = data
                except (ValueError, TypeError):
                    items = []
        done = sum(1 for it in items if it.get("done"))
        return {
            "count": len(items),
            "done": done,
            "pending": len(items) - done,
            "items": [{"text": it.get("text", ""), "done": bool(it.get("done"))}
                      for it in items],
        }

    @app.get("/api/agents")
    async def list_agents():
        """Every agent currently working, across ALL projects.

        Drives the bottom-left "active agents" panel: one row per live run,
        with its project name + the chat it is writing into. A run is "live"
        while its task is neither done nor cancelled. The project is resolved
        from the web session map (``_session_chat``); a run started outside the
        web channel (e.g. the CLI) has no project here and is skipped.
        """
        def _live(task) -> bool:
            return not getattr(task, "done", lambda: False)() \
                and not getattr(task, "cancelled", lambda: False)()

        def _device_for(backend) -> str:
            """The device label serving this run's model (from the backend's
            base_url). Empty string if it can't be resolved (env fallback)."""
            base = getattr(backend, "base_url", "") or ""
            if not base:
                return ""
            try:
                from .core import devices as _dev
                import urllib.parse
                p = urllib.parse.urlsplit(base if "://" in base else "http://" + base)
                key = (p.hostname or "").lower() + ":" + str(p.port or 80)
                for d in _dev.all_devices():
                    if _dev.endpoint_key(d) == key:
                        return d.id or d.label
            except Exception:
                pass
            return ""

        out: list[dict] = []
        for sid, task in runner._running.items():
            if not _live(task):
                continue
            meta = _session_chat.get(sid)
            if not meta:
                continue  # not a web-channel run (no project to show)
            project_id, chat_id = meta
            try:
                name = get_project(project_id).name
            except Exception:
                name = project_id
            backend = (runner._backends.get(sid) or {}).get("backend")
            out.append({
                "session_id": sid,
                "project_id": project_id,
                "project": name,
                "chat_id": chat_id,
                "paused": bool(runner.is_paused.get(sid, False)),
                "device": _device_for(backend),
            })
        return {"agents": out}

    @app.get("/api/projects/{project_id}/progress/{session_id}")
    async def replay_progress(project_id: str, session_id: str):
        """The run's recorded progress events, so a reloaded page can restore
        the activity feed + collapsible tool steps it generated before reload.
        """
        _require(project_id)
        events = list(_progress.get(session_id, []))
        if not events:
            # In-memory buffer is gone (e.g. the service restarted, or this is
            # a fresh page load long after the run started) — recover the steps
            # from the durable run log on disk.
            events = runner.run_snapshot(session_id).get("events") or []
        return {"session_id": session_id, "events": events}

    # ── questions ─────────────────────────────────────────────────────────────
    @app.get("/api/questions")
    async def pending_questions():
        return channel.pending()

    @app.post("/api/questions/{qid}/answer")
    async def answer(qid: str, body: AnswerIn):
        if channel.answer(qid, body.value):
            return {"answered": True}
        raise HTTPException(404, "no pending question with that id")

    # ── SSE ───────────────────────────────────────────────────────────────────
    @app.get("/events")
    async def events(request: Request):
        sid = hub.subscribe()
        async def gen():
            try:
                async for chunk in hub.stream(sid):
                    if await request.is_disconnected():
                        break
                    yield chunk
            finally:
                hub.unsubscribe(sid)
        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                     "X-Accel-Buffering": "no"},
        )

    # ── DWW status ────────────────────────────────────────────────────────────
    @app.get("/api/dww/status")
    async def dww_status(walk_id: str = ""):
        return await _dww_status(workers, walk_id)

    @app.get("/api/dww/sessions")
    async def dww_sessions():
        return {"walks": await _dww_walks(workers)}

    return app


def _require(project_id: str):
    try:
        return get_project(project_id)
    except Exception:
        raise HTTPException(404, f"no project {project_id!r}")


def _missing_ui() -> str:
    return ("<!doctype html><meta charset=utf-8><title>carrier web</title>"
            "<h1>carrier web UI not found</h1>"
            "<p>The static assets under <code>carrier/static</code> "
            "(<code>index.html</code>, <code>app.js</code>, "
            "<code>style.css</code>) are missing. "
            "The REST + SSE API is still available under "
            "<code>/api/*</code> and <code>/events</code>.</p>")


# ── DWW helpers (synchronous worker RPC, wrapped in asyncio.to_thread) ──────
async def _dww_walks(workers: WorkerSupervisor) -> list:
    try:
        res = await asyncio.to_thread(
            workers.call, "puppeteer", "dww_sessions", {})
        return res.get("walks", [])
    except Exception:
        return []


async def _dww_status(workers: WorkerSupervisor, walk_id: str) -> dict:
    try:
        return await asyncio.to_thread(
            workers.call, "puppeteer", "dww_status", {"walk_id": walk_id or None})
    except Exception as e:
        return {"error": str(e)}


def build_web_app() -> FastAPI:
    """Factory used by the ``carrier web`` CLI command."""
    return create_web_app()
