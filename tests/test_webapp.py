"""Web interface tests (carrier/webapp.py + channels/web.py).

Covers (no real LLM, no real puppeteer worker):
- WebHub fan-out: subscribe/broadcast/stream, run_finished
- WebChannel ask/answer (future resolves when answer() is called)
- static index + /healthz + /api/projects
- chat lifecycle: new / list / get / append / title / delete
- /send starts a run (stubbed runner) and the watcher persists the user
  turn + the assistant result
- /result 404 for unknown session
- steer endpoint routes to runner.steer
- DWW status endpoint (worker mocked), incl. graceful error path
- question answer endpoint resolves a pending waiter
"""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from carrier.core import busmod
from carrier.projects.manager import ProjectConfig, register
from carrier.webapp import create_web_app


# ────────────────────────────────────────────────────────────────────────────
# fixtures
# ────────────────────────────────────────────────────────────────────────────
@pytest.fixture()
def app(home):
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="p-webtest-123456", name="webtest",
        workspace=str(home / "ws"), mode_default="directed",
        allowed_apis=["pypi"], model="m"))
    return a


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


def _pid(client) -> str:
    return client.get("/api/projects").json()[0]["id"]


def _pump(app, seconds: float = 0.2) -> None:
    """Let portal-loop background tasks (the run watcher) make progress."""
    t0 = time.time()
    while time.time() - t0 < seconds:
        with TestClient(app) as c:
            c.get("/healthz")


# ────────────────────────────────────────────────────────────────────────────
# WebHub
# ────────────────────────────────────────────────────────────────────────────
def test_hub_subscribe_broadcast_and_stream():
    from carrier.channels.web import WebHub
    hub = WebHub()
    sid = hub.subscribe()
    assert hub.count() == 1
    hub.broadcast("progress", {"kind": "thinking"})

    async def run():
        gen = hub.stream(sid)
        assert 'event: ready' in await gen.__anext__()
        assert 'event: progress' in await gen.__anext__()
        await gen.aclose()
    asyncio.run(run())
    assert hub.count() == 0  # stream closed -> unsubscribed


def test_hub_run_finished_shape():
    from carrier.channels.web import WebHub
    hub = WebHub()
    sid = hub.subscribe()
    hub.run_finished("s1", "p1", "hello", 3, 1, 2.5)

    async def run():
        gen = hub.stream(sid)
        await gen.__anext__()
        msg = await gen.__anext__()
        assert 'event: result' in msg and '"hello"' in msg
        await gen.aclose()
    asyncio.run(run())


# ────────────────────────────────────────────────────────────────────────────
# WebChannel ask/answer
# ────────────────────────────────────────────────────────────────────────────
def test_channel_ask_answer():
    from carrier.channels.web import WebHub, WebChannel
    h = WebHub()
    ch = WebChannel(h)

    async def run():
        async def answer_later():
            while ch.pending_question_id is None:
                await asyncio.sleep(0.01)
            ch.answer(ch.pending_question_id, "Yes")
        a = asyncio.create_task(answer_later())
        got = await asyncio.wait_for(ch.ask({"question": "do it?"}, "qid-1"),
                                     timeout=2.0)
        await a
        return got
    assert asyncio.run(run()) == "Yes"


def test_channel_answer_unknown_is_false():
    from carrier.channels.web import WebHub, WebChannel
    ch = WebChannel(WebHub())
    assert ch.answer("nope", "x") is False


def test_channel_pending_includes_question_payload():
    """pending() carries the question so a reloaded page can re-render it.

    (The run is still blocked on ch.ask after a page reload; the UI re-serves
    the prompt from this payload instead of leaving the run looking 'stuck'.)
    """
    from carrier.channels.web import WebHub, WebChannel
    ch = WebChannel(WebHub())
    assert ch.active_question() is None  # nothing pending

    async def run():
        async def answer_later():
            while ch.pending_question_id is None:
                await asyncio.sleep(0.01)
            # while the ask is still pending, the payload must be recoverable
            pend = ch.pending()
            assert "qid-1" in pend and pend["qid-1"]["pending"] is True
            assert pend["qid-1"]["question"]["question"] == "do it?"
            assert ch.active_question() == {"qid": "qid-1",
                                            "question": {"question": "do it?"}}
            ch.answer(ch.pending_question_id, "Yes")
        a = asyncio.create_task(answer_later())
        await asyncio.wait_for(ch.ask({"question": "do it?"}, "qid-1"), timeout=2.0)
        await a
        # once answered, it is no longer pending
        assert ch.pending() == {}
        assert ch.active_question() is None
    asyncio.run(run())


# ────────────────────────────────────────────────────────────────────────────
# static + basic endpoints
# ────────────────────────────────────────────────────────────────────────────
def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "carrier" in r.text


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_list_projects(client):
    assert any(p["id"] == "p-webtest-123456"
               for p in client.get("/api/projects").json())


def test_one_project_and_404(client):
    assert client.get("/api/projects/p-webtest-123456").status_code == 200
    assert client.get("/api/projects/nope").status_code == 404


# ────────────────────────────────────────────────────────────────────────────
# chat lifecycle
# ────────────────────────────────────────────────────────────────────────────
def test_chat_lifecycle(client):
    pid = _pid(client)
    cid = client.post(f"/api/projects/{pid}/chats", json={}).json()["chat_id"]
    assert cid.startswith("c-")
    assert client.get(f"/api/projects/{pid}/chats").json()
    assert client.get(f"/api/projects/{pid}/chats/{cid}").json()["turns"] == []

    client.app.state.chats.append(pid, cid, "user", "hello")
    assert client.get(f"/api/projects/{pid}/chats/{cid}") \
        .json()["turns"][-1]["content"] == "hello"

    client.post(f"/api/projects/{pid}/chats/{cid}/title", json={"title": "my chat"})
    assert client.get(f"/api/projects/{pid}/chats/{cid}").json()["title"] == "my chat"

    assert client.delete(f"/api/projects/{pid}/chats/{cid}").json() == {"deleted": True}
    assert client.get(f"/api/projects/{pid}/chats/{cid}").status_code == 404


# ────────────────────────────────────────────────────────────────────────────
# send -> run -> result (stubbed runner, no LLM)
# ────────────────────────────────────────────────────────────────────────────
def test_send_persists_user_and_assistant(client):
    from carrier.agent.runner import RunResult
    app = client.app
    runner = app.state.runner
    fake_sid = "sess-fake0001"

    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None):
        if on_progress:
            on_progress("thinking")
            on_progress("tool_start", tool="echo")
        return fake_sid

    async def fake_result(session_id):
        await asyncio.sleep(0)
        return RunResult(session_id, "the final answer", 1, 0, 0.2)

    runner.start_task = fake_start_task
    runner.result = fake_result

    pid = _pid(client)
    r = client.post(f"/api/projects/{pid}/send", json={"text": "hi there"})
    body = r.json()
    assert body["session_id"] == fake_sid
    cid = body["chat_id"]

    # pump the portal loop so the background watcher persists the assistant turn
    chat = app.state.chats.get(pid, cid)
    for _ in range(40):
        _pump(app, 0.05)
        chat = app.state.chats.get(pid, cid)
        if any(t["role"] == "assistant" for t in chat["turns"]):
            break

    assert any(t["role"] == "user" and t["content"] == "hi there"
               for t in chat["turns"]), "user turn should be persisted"
    assert any(t["role"] == "assistant" and t["content"] == "the final answer"
               for t in chat["turns"]), "assistant turn should be persisted"


def test_send_broadcasts_progress_to_subscribers(client):
    """Progress events from the run are fanned out to connected SSE clients."""
    from carrier.channels.web import WebHub
    app = client.app
    hub = app.state.hub
    seen: list[dict] = []

    sid = hub.subscribe()
    q = hub._subs[sid]
    # drain whatever's there, then read the progress frames we're about to emit
    while not q.empty():
        q.get_nowait()

    def fake_on_progress(kind, **kw):
        pass

    runner = app.state.runner
    from carrier.agent.runner import RunResult
    captured = []

    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None):
        assert on_progress is not None
        on_progress("thinking")
        on_progress("tool_start", tool="echo")
        on_progress("tool_done", tool="echo", duration=0.1)
        return "sess-fake9"

    async def fake_result(session_id):
        return RunResult(session_id, "done", 1, 0, 0.1)

    runner.start_task = fake_start_task
    runner.result = fake_result

    pid = _pid(client)
    client.post(f"/api/projects/{pid}/send", json={"text": "go"})

    # the three progress frames should be queued for our subscriber
    kinds = []
    while not q.empty():
        event, data = q.get_nowait()
        if event == "progress":
            kinds.append(data["kind"])
    assert ["thinking", "tool_start", "tool_done"] == kinds
    hub.unsubscribe(sid)


def test_result_endpoint_404_for_unknown(client):
    assert client.get(f"/api/projects/{_pid(client)}/result/never") \
        .status_code == 404


# ────────────────────────────────────────────────────────────────────────────
# steer
# ────────────────────────────────────────────────────────────────────────────
def test_steer_routes_to_runner(client):
    app = client.app
    calls = []
    app.state.runner.steer = lambda sid, text: calls.append((sid, text))
    pid = _pid(client)
    r = client.post(f"/api/projects/{pid}/steer",
                    json={"session_id": "s1", "text": "go faster"})
    assert r.json() == {"steered": True}
    assert calls == [("s1", "go faster")]


def test_cancel_endpoint_cancels_running_task(client):
    """POST /cancel calls cancel() on the session task (404 for unknown)."""
    app = client.app
    class _Task:
        cancelled = False
        def cancel(self):
            self.cancelled = True
    task = _Task()
    app.state.runner._running["sess-x"] = task

    pid = _pid(client)
    r = client.post(f"/api/projects/{pid}/cancel",
                    json={"session_id": "sess-x"})
    assert r.status_code == 200 and r.json() == {"cancelled": True}
    assert task.cancelled is True

    # unknown session -> 404
    r2 = client.post(f"/api/projects/{pid}/cancel",
                     json={"session_id": "never"})
    assert r2.status_code == 404


def test_pause_resume_endpoints(client):
    """POST /pause and /resume drive the runner's pause/resume for a session."""
    app = client.app
    calls = []
    app.state.runner._running["sess-y"] = object()
    # Realistic mocks: return True only for a session that exists (the real
    # runner.pause/resume check `session_id in self._running`).
    app.state.runner.pause = lambda sid: (calls.append(("pause", sid))
                                         or (sid in app.state.runner._running))
    app.state.runner.resume = lambda sid: (calls.append(("resume", sid))
                                          or (sid in app.state.runner._running))

    pid = _pid(client)
    assert client.post(f"/api/projects/{pid}/pause",
                       json={"session_id": "sess-y"}).json() == {"paused": True}
    assert client.post(f"/api/projects/{pid}/resume",
                       json={"session_id": "sess-y"}).json() == {"resumed": True}
    assert calls == [("pause", "sess-y"), ("resume", "sess-y")]

    # unknown session -> 404
    assert client.post(f"/api/projects/{pid}/pause",
                       json={"session_id": "nope"}).status_code == 404


def test_run_state_endpoint(client):
    """GET /state reports the active session, paused flag, and running set."""
    app = client.app
    runner = app.state.runner

    class _Task:
        def done(self): return False
        def cancelled(self): return False

    runner._running["sess-z"] = _Task()
    app.state.active_session[_pid(client)] = "sess-z"

    pid = _pid(client)
    r = client.get(f"/api/projects/{pid}/state")
    assert r.status_code == 200
    body = r.json()
    assert body["session"] == "sess-z"
    assert "sess-z" in body["running"]
    assert isinstance(body["paused"], bool)


def test_run_state_no_active_session(client):
    """With no active run, /state reports a null session."""
    pid = _pid(client)
    r = client.get(f"/api/projects/{pid}/state")
    assert r.status_code == 200
    assert r.json()["session"] is None
    assert r.json()["paused"] is False


def test_progress_replay_endpoint(client):
    """GET /progress/{sid} returns the run's recorded events in order."""
    app = client.app
    sid = "sess-p"
    app.state.progress[sid] = [
        {"kind": "tool_start", "tool": "echo", "args": {}},
        {"kind": "tool_done", "tool": "echo", "ms": 5, "ok": True,
         "error": "", "result": "hi"},
        {"kind": "assistant_text", "text": "hello"},
    ]
    pid = _pid(client)
    r = client.get(f"/api/projects/{pid}/progress/{sid}")
    assert r.status_code == 200
    body = r.json()
    assert body["session_id"] == sid
    assert [e["kind"] for e in body["events"]] == \
        ["tool_start", "tool_done", "assistant_text"]


def test_progress_replay_empty(client):
    """A session with no recorded events returns an empty list."""
    pid = _pid(client)
    r = client.get(f"/api/projects/{pid}/progress/never-ran")
    assert r.status_code == 200
    assert r.json()["events"] == []


# ────────────────────────────────────────────────────────────────────────────
# DWW status (worker mocked)
# ────────────────────────────────────────────────────────────────────────────
def test_dww_sessions_and_status(client):
    app = client.app
    def fake_call(kind, method, params=None, timeout=60.0):
        if method == "dww_sessions":
            return {"walks": [{"walk_id": "w1", "status": "idle"}]}
        if method == "dww_status":
            return {"walk_id": "w1", "status": "idle",
                    "page": {"url": "https://x.dk", "title": "t"}}
        return {"ok": True}
    app.state.workers.call = fake_call

    assert len(client.get("/api/dww/sessions").json()["walks"]) == 1
    assert client.get("/api/dww/status").json()["walk_id"] == "w1"


def test_dww_status_error_is_graceful(client):
    app = client.app
    def boom(kind, method, params=None, timeout=60.0):
        raise RuntimeError("worker down")
    app.state.workers.call = boom
    r = client.get("/api/dww/status")
    assert r.status_code == 200 and "worker down" in r.json()["error"]


def test_dww_sessions_empty_when_worker_down(client):
    app = client.app
    def boom(kind, method, params=None, timeout=60.0):
        raise RuntimeError("worker down")
    app.state.workers.call = boom
    assert client.get("/api/dww/sessions").json()["walks"] == []


# ────────────────────────────────────────────────────────────────────────────
# question answer endpoint
# ────────────────────────────────────────────────────────────────────────────
def test_question_answer_endpoint_resolves_waiter(client):
    """Seeding a pending waiter (what ask() creates) then answering resolves it."""
    ch = client.app.state.channel
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
    fut: asyncio.Future = loop.create_future()
    ch._answer_waiters["qid-99"] = fut

    r = client.post("/api/questions/qid-99/answer", json={"value": "Yes"})
    assert r.status_code == 200 and r.json() == {"answered": True}
    assert fut.result() == "Yes"


def test_answer_unknown_qid_404(client):
    assert client.post("/api/questions/nope/answer", json={"value": "x"}) \
        .status_code == 404


# ────────────────────────────────────────────────────────────────────────────
# /events route is wired (we don't consume the infinite stream here —
# hub.stream behaviour is covered by the WebHub tests above)
# ────────────────────────────────────────────────────────────────────────────
def test_events_route_registered(app):
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/events" in paths


# ────────────────────────────────────────────────────────────────────────────
# admin endpoints (all CLI functions reachable over the web)
# ────────────────────────────────────────────────────────────────────────────
def _new_ws(home, name) -> str:
    return str(home / f"ws-{name}")


def test_create_project(client, home):
    ws = _new_ws(home, "new")
    r = client.post("/api/projects", json={
        "name": "webnew", "workspace": ws, "language": "python"})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    # appears in the project list
    ids = [p["id"] for p in client.get("/api/projects").json()]
    assert pid in ids
    # git was initialised in the workspace
    import pathlib
    assert (pathlib.Path(ws) / ".git").exists()


def test_create_project_expands_tilde(client, home):
    """'~/x' must resolve under the real home, not a literal '~' dir in cwd."""
    import pathlib
    import shutil
    r = client.post("/api/projects", json={
        "name": "tildeproj", "workspace": "~/carrier-tilde-test"})
    assert r.status_code == 200, r.text
    ws = r.json()["workspace"]
    # must be an absolute path under the real home ...
    assert ws.startswith(pathlib.Path.home().as_posix()), ws
    # ... and must NOT be a literal cwd + '/~' (the old bug)
    assert f"/{pathlib.Path.cwd().name}/~/" not in ws and "/~" not in ws, ws
    # no stray literal '~' directory was created in the cwd
    assert not (pathlib.Path.cwd() / "~").exists()
    # clean up: deregister the project + remove the dir create_project made
    client.delete(f"/api/projects/{r.json()['id']}")
    shutil.rmtree(ws, ignore_errors=True)


def test_create_project_name_taken_409(client, home):
    # "webtest" is registered by the `app` fixture
    r = client.post("/api/projects", json={
        "name": "webtest", "workspace": _new_ws(home, "dup")})
    assert r.status_code == 409


def test_delete_project(client, home):
    ws = _new_ws(home, "del")
    pid = client.post("/api/projects", json={
        "name": "todelete", "workspace": ws}).json()["id"]
    r = client.delete(f"/api/projects/{pid}")
    assert r.status_code == 200 and r.json()["deleted"] is True
    # gone from the list now
    ids = [p["id"] for p in client.get("/api/projects").json()]
    assert pid not in ids


def test_delete_unknown_project_404(client):
    assert client.delete("/api/projects/p-nope").status_code == 404


def test_git_accept_flow(client, home):
    ws = _new_ws(home, "git")
    pid = client.post("/api/projects", json={
        "name": "gitproj", "workspace": ws}).json()["id"]
    import pathlib
    p = pathlib.Path(ws) / "hello.txt"
    p.write_text("hi\n")
    # pending now lists the new file
    pend = client.get(f"/api/projects/{pid}/pending").json()
    assert any(c["path"] == "hello.txt" for c in pend)
    # accept -> sha
    r = client.post(f"/api/projects/{pid}/accept", json={"message": "m"})
    assert r.status_code == 200 and r.json()["accepted"] is True
    assert r.json()["sha"]
    # history has >= 2 commits (baseline + accept)
    hist = client.get(f"/api/projects/{pid}/history").json()
    assert len(hist) >= 2
    # undo last accept -> back to baseline
    u = client.post(f"/api/projects/{pid}/undo").json()
    assert u["undone"] is True


def test_git_reject_flow(client, home):
    ws = _new_ws(home, "gitrej")
    pid = client.post("/api/projects", json={
        "name": "gitrej", "workspace": ws}).json()["id"]
    import pathlib
    (pathlib.Path(ws) / "temp.txt").write_text("x\n")
    assert client.get(f"/api/projects/{pid}/pending").json()
    r = client.post(f"/api/projects/{pid}/reject")
    assert r.status_code == 200 and r.json()["rejected"] is True
    assert client.get(f"/api/projects/{pid}/pending").json() == []


def test_devices_get_and_post(client):
    # GET is a list (possibly empty in the isolated home)
    assert isinstance(client.get("/api/devices").json(), list)
    # POST registers + returns a device token
    r = client.post("/api/devices", json={
        "id": "dweb", "address": "http://x:11434/v1",
        "models": ["m1", "m2"]})
    assert r.status_code == 200
    assert r.json()["device"]["id"] == "dweb"
    assert r.json()["token"].startswith("ct_")
    # now visible in the list
    ids = [d["id"] for d in client.get("/api/devices").json()]
    assert "dweb" in ids


def test_doctor_shape(client):
    d = client.get("/api/doctor").json()
    assert set(d) >= {"projects", "devices", "llm", "subscribers"}
    assert set(d["llm"]) >= {"host", "model", "reachable"}
    assert isinstance(d["projects"], int)


def test_issue_token(client):
    r = client.post("/api/tokens", json={"kind": "device", "owner": "ow"})
    assert r.status_code == 200
    assert r.json()["token"].startswith("ct_")
    assert r.json()["owner"] == "ow"


def test_web_service_status_shape(client):
    # Hits real systemd on this host — assert shape, not the value.
    d = client.get("/api/web/service").json()
    assert "active" in d and "detail" in d and "unit" in d
    assert d["unit"] == "carrier-web.service"


def test_web_service_set_and_uninstall(monkeypatch, client):
    from carrier import setup as setup_mod
    calls = []
    monkeypatch.setattr(setup_mod, "install", lambda h, p: calls.append(("install", h, p)))
    monkeypatch.setattr(setup_mod, "start_now", lambda h, p: calls.append(("start", h, p)))
    monkeypatch.setattr(setup_mod, "uninstall", lambda: calls.append(("uninstall",)))
    monkeypatch.setattr(setup_mod, "status", lambda: (True, "active (running)"))
    r = client.post("/api/web/service", json={"host": "127.0.0.1", "port": 8321})
    assert r.status_code == 200 and r.json()["active"] is True
    assert ("install", "127.0.0.1", 8321) in calls
    d = client.delete("/api/web/service")
    assert d.status_code == 200 and d.json()["removed"] is True
    assert ("uninstall",) in calls
