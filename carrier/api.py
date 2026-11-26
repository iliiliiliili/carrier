"""FastAPI application (ledger: ``carrier.core``, ``carrier.auth``, ``carrier_report``).

Endpoints:
- ``POST /signals``                 inbound signals (channels, reporters)
- ``POST /projects/{id}/events``    reporter event -> triage
- ``POST /projects/{id}/task``      start a run
- ``POST /projects/{id}/steer``     steer a running session
- ``GET  /projects/{id}/status``    non-disruptive status
- ``GET  /projects``                list projects
- ``POST /projects``                create project
- ``GET  /projects/{id}/pending``  git pending changes
- ``POST /projects/{id}/accept``   accept (commit)
- ``POST /projects/{id}/reject``   reject (restore)
- ``POST /projects/{id}/undo``     undo last accept
- ``GET  /projects/{id}/history``  commit history
- ``POST /questions/{qid}/answer`` answer a pending question
- ``POST /device/register``        device self-registration
- ``GET  /devices``                device list
- ``GET  /healthz``
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from .agent.runner import AgentRunner
from .channels.base import ChannelRegistry
from .channels.console import ConsoleChannel
from .core import busmod
from .core.apicatalog import load_catalog
from .core.config import GlobalConfig
from .core.permissions import Mode, PermissionRegistry
from .core.scheduler import Scheduler
from .core.signals import Signal, SignalKind
from .core.state import StateStore
from .core import tokens as token_mod
from .core import devices as device_mod
from .projects.accept import GitAccept
from .projects.create import CreateProjectSpec, create_project
from .projects.manager import all_projects, get as get_project
from .tools.base import build_default_registry
from .workers.supervisor import WorkerSpec, WorkerSupervisor


@dataclass
class AppState:
    cfg: GlobalConfig
    channels: ChannelRegistry
    registry: Any
    runner: AgentRunner | None = None
    scheduler: Scheduler | None = None
    workers: WorkerSupervisor | None = None


def _auth(authorization: str | None, kind: str) -> str:
    if not authorization:
        raise HTTPException(401, "missing bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    rec = token_mod.verify_token(token)
    if rec is None or rec.kind != kind:
        raise HTTPException(401, "invalid token")
    return rec.owner


class TaskIn(BaseModel):
    text: str
    mode: str | None = None
    session_id: str | None = None


class SteerIn(BaseModel):
    session_id: str
    text: str


class EventIn(BaseModel):
    level: str = "info"
    event: str = ""
    context: dict = {}


class AnswerIn(BaseModel):
    value: Any


class ProjectIn(BaseModel):
    name: str
    workspace: str
    language: str = "python"
    mode_default: str = "directed"
    allowed_apis: list[str] | None = None
    model: str = ""
    evidence_mcp: bool = False
    declared_surface: dict | None = None


class CreateApp:
    def __init__(self) -> None:
        self.cfg = GlobalConfig()
        self.cfg.ensure_dirs()
        self.state = AppState(
            cfg=self.cfg,
            channels=ChannelRegistry(),
            registry=build_default_registry(),
            runner=None,  # set in lifespan
            scheduler=None,
            workers=WorkerSupervisor(),
        )

    @asynccontextmanager
    async def lifespan(self, app: FastAPI):
        # wire runner + workers + scheduler + channels
        runner = AgentRunner(self.cfg, self.state.channels, self.state.registry)
        runner.workers = self.state.workers
        self.state.runner = runner

        self.state.channels.add(ConsoleChannel())
        _register_workers(self.state.workers, self.cfg)

        scheduler = Scheduler(runner.stores, runner.start_task)
        self.state.scheduler = scheduler

        bus = busmod.get_bus()

        async def _on_signal(sig: Signal):
            if sig.kind == SignalKind.TASK and sig.project_id:
                mode = Mode(sig.payload.get("mode", self.cfg.default_mode))
                await runner.start_task(get_project(sig.project_id),
                                        sig.payload.get("text", ""), mode,
                                        sig.source, sig.payload.get("session_id"))
            elif sig.kind == SignalKind.STEER and sig.session_id:
                runner.steer(sig.session_id, sig.payload.get("text", ""))
            elif sig.kind == SignalKind.CANCEL and sig.session_id:
                task = runner._running.get(sig.session_id)
                if task:
                    task.cancel()
        bus.register_source("*", _on_signal)

        await scheduler.start()
        yield
        await scheduler.stop()
        self.state.workers.shutdown()

    def build(self) -> FastAPI:
        app = FastAPI(title="carrier", lifespan=self.lifespan)
        st = self.state

        @app.get("/healthz")
        async def healthz():
            return {"status": "ok", "version": __import__("carrier").__version__}

        @app.post("/signals")
        async def post_signals(sig: dict, authorization: str | None = Header(None)):
            _auth(authorization, "device")
            kind = SignalKind(sig.get("kind", "task"))
            signal = Signal(kind=kind, project_id=sig.get("project_id"),
                            source=sig.get("source", "reporter"),
                            payload=sig.get("payload", {}))
            await busmod.get_bus().post(signal)
            return {"posted": signal.id}

        @app.post("/projects/{project_id}/events")
        async def project_event(project_id: str, ev: EventIn,
                               authorization: str | None = Header(None)):
            owner = _auth(authorization, "project")
            if owner != project_id:
                raise HTTPException(403, "token does not match project")
            store = st.runner.store(project_id)
            store.log_action(project_id, None, "event", ev.model_dump())
            actionable = await _triage(ev)
            if actionable:
                mode = Mode(get_project(project_id).mode_default)
                await st.runner.start_task(get_project(project_id),
                                           f"Event: {ev.event} {ev.context}", mode, "reporter")
            return {"recorded": True, "actionable": actionable}

        @app.post("/projects/{project_id}/task")
        async def project_task(project_id: str, t: TaskIn,
                              authorization: str | None = Header(None)):
            owner = _auth(authorization, "project")
            proj = get_project(project_id)
            mode = Mode(t.mode or proj.mode_default)
            sid = await st.runner.start_task(proj, t.text, mode, "api", t.session_id)
            return {"session_id": sid}

        @app.post("/projects/{project_id}/steer")
        async def project_steer(project_id: str, s: SteerIn):
            st.runner.steer(s.session_id, s.text)
            return {"steered": True}

        @app.get("/projects/{project_id}/status")
        async def project_status(project_id: str):
            proj = get_project(project_id)
            store = st.runner.store(project_id)
            accept = GitAccept(proj.workspace, project_id)
            return {
                "project": proj.to_dict(),
                "pending": [p.__dict__ for p in accept.pending()],
                "recent_actions": store.actions(limit=20),
            }

        @app.get("/projects")
        async def list_projects():
            return [p.to_dict() for p in all_projects()]

        @app.post("/projects")
        async def new_project(p: ProjectIn):
            cfg = create_project(CreateProjectSpec(
                name=p.name, workspace=p.workspace, language=p.language,
                mode_default=p.mode_default, allowed_apis=p.allowed_apis,
                model=p.model, evidence_mcp=p.evidence_mcp,
                declared_surface=p.declared_surface))
            accept = GitAccept(cfg.workspace, cfg.id)
            accept.init()
            return cfg.to_dict()

        @app.get("/projects/{project_id}/pending")
        async def pending(project_id: str):
            proj = get_project(project_id)
            return [p.__dict__ for p in GitAccept(proj.workspace, project_id).pending()]

        @app.post("/projects/{project_id}/accept")
        async def accept(project_id: str, msg: str = "carrier: accept changes"):
            proj = get_project(project_id)
            sha = GitAccept(proj.workspace, project_id).accept(msg)
            return {"accepted": bool(sha), "sha": sha or None}

        @app.post("/projects/{project_id}/reject")
        async def reject(project_id: str):
            proj = get_project(project_id)
            GitAccept(proj.workspace, project_id).reject()
            return {"rejected": True}

        @app.post("/projects/{project_id}/undo")
        async def undo(project_id: str):
            proj = get_project(project_id)
            sha = GitAccept(proj.workspace, project_id).undo_last_accept()
            return {"undone": bool(sha), "sha": sha or None}

        @app.get("/projects/{project_id}/history")
        async def history(project_id: str):
            proj = get_project(project_id)
            return [c.__dict__ for c in GitAccept(proj.workspace, project_id).history()]

        @app.post("/questions/{qid}/answer")
        async def answer_question(qid: str, a: AnswerIn):
            for ch in st.channels.names():
                if st.channels.get(ch).answer(qid, a.value):
                    return {"answered": True}
            raise HTTPException(404, "no pending question with that id")

        @app.post("/device/register")
        async def device_register(d: dict, authorization: str | None = Header(None)):
            owner = _auth(authorization, "device")
            dev = device_mod.Device(id=owner, address=d.get("address", ""),
                                    models=d.get("models", []),
                                    endpoints=d.get("endpoints", {}),
                                    kv_backend=d.get("kv_backend", "none"))
            device_mod.upsert_device(dev)
            token = token_mod.issue_token("device", owner, "device")
            return {"registered": True, "device_token": token}

        @app.get("/devices")
        async def devices():
            return [d.to_dict() for d in device_mod.all_devices()]

        @app.get("/catalog")
        async def catalog():
            return {name: {"description": e.description, "hosts": list(e.hosts)}
                    for name, e in load_catalog().items()}

        return app


def _register_workers(workers: WorkerSupervisor, cfg: GlobalConfig) -> None:
    import os
    # repo root = <repo>/carrier/api.py -> two dirname() up from carrier/api.py
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    node = os.environ.get("NODE", "node")
    workers.register(WorkerSpec(
        kind="puppeteer", command=[node, f"{base}/workers/puppeteer/worker.js"],
        lifecycle="long-lived"))
    workers.register(WorkerSpec(
        kind="whatsapp", command=[node, f"{base}/workers/whatsapp/worker.js"],
        lifecycle="long-lived",
        env={"CARRIER_CORE_URL": f"http://{cfg.listen_host}:{cfg.listen_port}"}))


async def _triage(ev: EventIn) -> bool:
    from .core.scheduler import triage_event
    return await triage_event(None, ev.model_dump())
