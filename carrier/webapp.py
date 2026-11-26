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


class SteerIn(BaseModel):
    session_id: str
    text: str


class CancelIn(BaseModel):
    session_id: str


class AnswerIn(BaseModel):
    value: Any


# ── admin / project-management bodies (mirror the CLI) ──────────────────────
class ProjectIn(BaseModel):
    name: str
    workspace: str
    language: str = "python"             # python | nodejs | web | hardware
    mode_default: str = "directed"
    model: str = ""
    evidence_mcp: bool = False
    allow_sandbox_exec: bool = True
    allowed_apis: list[str] | None = None


class ProjectPatchIn(BaseModel):
    allow_sandbox_exec: bool | None = None
    evidence_mcp: bool | None = None


class AcceptIn(BaseModel):
    message: str = "carrier: accept changes"


class DeviceIn(BaseModel):
    id: str
    label: str = ""
    address: str = ""
    models: list[str] | None = None
    kv_backend: str = "none"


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


def create_web_app() -> FastAPI:
    cfg = GlobalConfig.load()
    cfg.ensure_dirs()

    hub = WebHub()
    channel = WebChannel(hub)
    workers = WorkerSupervisor()
    _register_puppeteer(workers)

    registry = build_default_registry()
    channels = ChannelRegistry()
    channels.add(channel)
    runner = AgentRunner(cfg, channels, registry)
    runner.workers = workers

    chats = ChatStore()
    # session_id -> (project_id, chat_id): lets the background watcher persist
    # the assistant turn to the right chat even when several runs are in flight.
    _session_chat: dict[str, tuple[str, str]] = {}
    # session_id -> list of progress events, so a page reload can restore the
    # in-flight run's activity (the live progress lines + pause/stop/resume
    # buttons) instead of losing it. Capped so a long run can't grow unbounded.
    _progress: dict[str, list[dict]] = {}
    # project_id -> the session id of its most recent run (drives /state so a
    # reloaded page can tell there is an active run and which one to attach to).
    _active_session: dict[str, str] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        await channel.stop()
        workers.shutdown()

    app = FastAPI(title="carrier web", docs_url="/docs", lifespan=lifespan)

    # Expose core objects for tests + introspection (mirrors api.AppState).
    app.state.cfg = cfg
    app.state.hub = hub
    app.state.channel = channel
    app.state.workers = workers
    app.state.runner = runner
    app.state.chats = chats
    app.state.registry = registry
    app.state.progress = _progress
    app.state.active_session = _active_session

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
        """Toggle per-project settings (allow_sandbox_exec, evidence_mcp)."""
        from .projects.manager import all_projects, register
        p = _require(project_id)
        if body.allow_sandbox_exec is not None:
            p.allow_sandbox_exec = bool(body.allow_sandbox_exec)
        if body.evidence_mcp is not None:
            p.evidence_mcp = bool(body.evidence_mcp)
        register(p)  # persist to projects.yaml
        return p.to_dict()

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
        """Create a project (mirror ``carrier project new`` + git init)."""
        from .projects.accept import GitAccept
        from .projects.create import (
            CreateProjectSpec, ProjectNameTaken, create_project,
        )
        try:
            cfg = create_project(CreateProjectSpec(
                name=body.name, workspace=body.workspace,
                language=body.language, mode_default=body.mode_default,
                model=body.model, evidence_mcp=body.evidence_mcp,
                allow_sandbox_exec=body.allow_sandbox_exec,
                allowed_apis=body.allowed_apis))
        except ProjectNameTaken as e:
            raise HTTPException(409, str(e))
        except Exception as e:
            raise HTTPException(400, str(e))
        GitAccept(cfg.workspace, cfg.id).init()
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

    # ── git accept flow (carrier project pending|accept|reject|undo|history) ─
    def _git(project_id: str):
        from .projects.accept import GitAccept
        return GitAccept(_require(project_id).workspace, project_id)

    # Every git endpoint runs the (blocking, subprocess-based) GitAccept
    # methods in a WORKER THREAD via asyncio.to_thread. Previously these ran
    # synchronously on the event loop, so a slow/hung `git add -A` froze the
    # ENTIRE server (healthz, SSE, all requests). to_thread keeps the loop free.
    async def _git_op(fn, *a, **kw):
        try:
            return await asyncio.to_thread(fn, *a, **kw)
        except RuntimeError as e:
            # git subprocess hit its timeout (or a hung git we can't kill)
            raise HTTPException(504, str(e))

    @app.get("/api/projects/{project_id}/pending")
    async def pending(project_id: str):
        return await _git_op(_git(project_id).pending)

    @app.get("/api/projects/{project_id}/pending/{path:path}")
    async def pending_diff(project_id: str, path: str):
        return {"path": path, "diff": await _git_op(_git(project_id).diff_file, path)}

    @app.post("/api/projects/{project_id}/accept")
    async def accept(project_id: str, body: AcceptIn | None = None):
        msg = (body.message if body else "carrier: accept changes")
        sha = await _git_op(_git(project_id).accept, msg)
        return {"accepted": bool(sha), "sha": sha or None}

    @app.post("/api/projects/{project_id}/reject")
    async def reject(project_id: str):
        await _git_op(_git(project_id).reject)
        return {"rejected": True}

    @app.post("/api/projects/{project_id}/undo")
    async def undo(project_id: str):
        sha = await _git_op(_git(project_id).undo_last_accept)
        return {"undone": bool(sha), "sha": sha or None}

    @app.get("/api/projects/{project_id}/history")
    async def history(project_id: str, limit: int = 20):
        return await _git_op(_git(project_id).history, limit)

    # ── devices (carrier device register / doctor) ───────────────────────────
    @app.get("/api/devices")
    async def list_devices():
        from .core import devices as device_mod
        return [d.to_dict() for d in device_mod.all_devices()]

    @app.post("/api/devices")
    async def upsert_device(body: DeviceIn):
        from .core import devices as device_mod
        from .core import tokens as token_mod
        dev = device_mod.Device(
            id=body.id, label=body.label, address=body.address,
            models=body.models or [], kv_backend=body.kv_backend)
        device_mod.upsert_device(dev)
        token = token_mod.issue_token("device", body.id, "device")
        return {"device": dev.to_dict(), "token": token}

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
    @app.post("/api/projects/{project_id}/send")
    async def send(project_id: str, body: SendIn):
        proj = _require(project_id)
        chat_id = body.chat_id or chats.new(project_id)
        history = chats.to_history(project_id, chat_id)
        mode = Mode(body.mode or proj.mode_default)

        # on_progress fires during the (later) run; the session id only exists
        # after start_task returns, so it's captured in a mutable holder that
        # we fill in right away.
        _sid_box: dict[str, str] = {}

        def on_progress(kind: str, **kw: Any) -> None:
            evt = {"kind": kind, "project_id": proj.id,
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
            hub.broadcast("progress", evt)

        sid = await runner.start_task(proj, body.text, mode, "web",
                                      session_id=None, history=history,
                                      on_progress=on_progress)
        _sid_box["sid"] = sid
        # persist the user turn immediately so the chat shows it while running
        chats.append(project_id, chat_id, "user", body.text)
        # remember which chat this run belongs to (the watcher persists there)
        _session_chat[sid] = (proj.id, chat_id)
        _active_session[proj.id] = sid
        # background watcher: persist the assistant turn + broadcast the result
        asyncio.create_task(_watch(runner, chats, hub, sid),
                            name=f"watch-{sid}")
        return {"session_id": sid, "chat_id": chat_id}

    def _steps_and_prose(sid: str) -> tuple[list[dict], str]:
        """Derive a turn's tool ``steps`` and accumulated ``prose`` from the
        run's recorded progress events (available even after a stop)."""
        evs = runner.run_snapshot(sid)["events"]
        steps: list[dict] = []
        prose: list[str] = []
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
        # a tool that started but never finished (run stopped mid-tool)
        if open_step is not None:
            open_step.setdefault("ok", False)
            open_step["note"] = "stopped before completion"
            steps.append(open_step)
        return steps, "\n\n".join(prose)

    def _persist_partial(project_id: str, chat_id: str, sid: str,
                         note: str) -> None:
        if not chat_id:
            return
        try:
            steps, prose = _steps_and_prose(sid)
            content = (prose + (f"\n\n{note}" if prose else note)).strip()
            if steps or prose:
                chats.append(project_id, chat_id, "assistant", content,
                             steps=steps or None)
        except Exception:
            pass

    async def _watch(runner: AgentRunner, chats: ChatStore, hub: WebHub,
                     sid: str) -> None:
        project_id, chat_id = _session_chat.get(
            sid, ("", None)) or ("", None)
        try:
            try:
                rr = await runner.result(sid)
            except asyncio.CancelledError:
                # Run STOPPED: persist a partial transcript (the prose + tool
                # steps that were done) so a reload after the stop still shows
                # the work.
                _persist_partial(project_id, chat_id, sid, "⏹ run stopped")
                hub.broadcast("result", {"session_id": sid,
                                         "project_id": project_id,
                                         "chat_id": chat_id,
                                         "cancelled": True,
                                         "tokens": runner.run_snapshot(sid)["tokens"]})
                return
            except Exception as e:  # noqa: BLE001 - surface run errors to the UI
                _persist_partial(project_id, chat_id, sid, f"⚠️ run error: {e}")
                hub.broadcast("result", {"session_id": sid,
                                         "project_id": project_id,
                                         "chat_id": chat_id,
                                         "error": str(e),
                                         "tokens": runner.run_snapshot(sid)["tokens"]})
                return
            if chat_id:
                try:
                    steps, _ = _steps_and_prose(sid)
                    chats.append(project_id, chat_id, "assistant", rr.final,
                                 steps=steps or None)
                except Exception:
                    pass
            hub.run_finished(sid, project_id, rr.final, rr.tool_calls,
                             rr.interrupts, rr.duration,
                             tokens=getattr(rr, "tokens", 0),
                             chat_id=chat_id)
        finally:
            # Free the run's per-session snapshot (events + backend ref) so the
            # runner doesn't accumulate unbounded data across many runs.
            runner._backends.pop(sid, None)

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
    async def run_state(project_id: str):
        """The project's active run + paused state (for the control buttons).

        A reload uses this to re-attach to an in-flight run: restore the
        session, show the progress panel (with pause/stop/resume), and replay
        the activity — so neither is lost just because the page refreshed.
        """
        _require(project_id)

        def _live(task) -> bool:
            return not getattr(task, "done", lambda: False)() \
                and not getattr(task, "cancelled", lambda: False)()

        sid = _active_session.get(project_id)
        task = runner._running.get(sid) if sid else None
        active = bool(task) and _live(task)
        paused = bool(sid) and bool(runner.is_paused.get(sid, False))
        chat = _session_chat.get(sid, (None, None))[1] if active else None
        return {"session": sid if active else None,
                "paused": paused if active else False,
                "chat": chat,
                "running": [s for s, t in runner._running.items() if _live(t)]}

    @app.get("/api/projects/{project_id}/progress/{session_id}")
    async def replay_progress(project_id: str, session_id: str):
        """The run's recorded progress events, so a reloaded page can restore
        the activity feed + collapsible tool steps it generated before reload.
        """
        _require(project_id)
        return {"session_id": session_id,
                "events": list(_progress.get(session_id, []))}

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
