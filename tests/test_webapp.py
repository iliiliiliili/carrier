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
        id="webtest", name="webtest",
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
    assert any(p["id"] == "webtest"
               for p in client.get("/api/projects").json())


def test_one_project_and_404(client):
    assert client.get("/api/projects/webtest").status_code == 200
    assert client.get("/api/projects/nope").status_code == 404


def test_patch_mode_default(client):
    pid = _pid(client)
    # starts as "directed" (see fixture)
    assert client.get(f"/api/projects/{pid}").json()["mode_default"] == "directed"
    r = client.patch(f"/api/projects/{pid}", json={"mode_default": "semi-auto"})
    assert r.status_code == 200
    assert r.json()["mode_default"] == "semi-auto"
    # persisted: a fresh GET reflects the change
    assert client.get(f"/api/projects/{pid}").json()["mode_default"] == "semi-auto"


def test_patch_mode_default_rejects_unknown(client):
    pid = _pid(client)
    r = client.patch(f"/api/projects/{pid}", json={"mode_default": "bogus"})
    assert r.status_code == 400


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
                              history=None, on_progress=None, images=None):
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


def test_send_with_images_forwards_and_persists_multimodal(client):
    """A send carrying pasted images forwards them to the runner and stores
    the user turn as a multimodal content list (text + image_url parts)."""
    from carrier.agent.runner import RunResult
    app = client.app
    runner = app.state.runner
    fake_sid = "sess-fakeimg"
    captured: dict = {}

    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None, images=None):
        captured["text"] = text
        captured["images"] = images
        return fake_sid

    async def fake_result(session_id):
        return RunResult(session_id, "described the image", 0, 0, 0.1)

    runner.start_task = fake_start_task
    runner.result = fake_result

    pid = _pid(client)
    data_url = "data:image/png;base64,QUJD"
    r = client.post(f"/api/projects/{pid}/send",
                    json={"text": "what is this?", "images": [data_url]})
    assert r.status_code == 200
    cid = r.json()["chat_id"]

    # the runner got the images + text
    assert captured["text"] == "what is this?"
    assert captured["images"] == [data_url]

    # the persisted user turn is a multimodal content list with both parts
    chat = app.state.chats.get(pid, cid)
    user_turn = next(t for t in chat["turns"] if t["role"] == "user")
    content = user_turn["content"]
    assert isinstance(content, list), "image turn must be a content list"
    types = [p.get("type") for p in content]
    assert "text" in types and "image_url" in types
    img = next(p for p in content if p.get("type") == "image_url")
    assert img["image_url"]["url"] == data_url

    # and the text is recoverable for titles/tails (no crash on list content)
    from carrier.core.chats import _text_of
    assert _text_of(content) == "what is this?"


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
                              history=None, on_progress=None, images=None):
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


# ─── WhatsApp inbound: mark the message read when the model starts output ───
def test_whatsapp_inbound_marks_read_on_first_output(home):
    """An inbound WhatsApp message is marked READ (worker `read` RPC) the
    moment the model starts producing output — not when the run finishes."""
    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump({
        "whatsapp": {"enabled": True, "target": "+15551234567",
                     "project_id": "webtest"},
    }))
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="webtest", name="webtest",
        workspace=str(home / "ws"), mode_default="directed",
        allowed_apis=["pypi"], model="m"))
    wa = a.state.wa_channel
    assert wa is not None, "whatsapp channel should be registered"

    # fake worker supervisor: record the `read` RPC
    class FakeWorkers:
        def __init__(self):
            self.calls = []
        async def call_async(self, kind, method, params=None, **kw):
            self.calls.append((kind, method, params))
            if method == "status":
                return {"logged_in": True, "me": "123@s.whatsapp.net"}
            if method == "send":
                return {"sent": True, "to": params.get("to")}
            if method == "read":
                return {"read": True}
            return {}
    fw = FakeWorkers()
    wa._workers = fw

    from carrier.agent.runner import RunResult
    fake_sid = "sess-wa0001"
    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None, images=None,
                              on_first=None):
        # the model "starts producing output" -> first progress event
        if on_progress:
            on_progress("thinking")
        return fake_sid
    async def fake_result(session_id):
        return RunResult(session_id, "done", 0, 0, 0.1)
    a.state.runner.start_task = fake_start_task
    a.state.runner.result = fake_result

    with TestClient(a) as c:
        r = c.post("/signals", json={
            "kind": "task", "source": "whatsapp",
            "payload": {"text": "do the thing",
                        "from": "+491609998887",
                        "lid": "491609998887@s.whatsapp.net",
                        "msg_id": "MSGID-ABC"},
        })
        assert r.json().get("posted") == "started"

    # the worker got a `read` RPC for the inbound message (jid + msg_id)
    reads = [p for (k, m, p) in fw.calls if m == "read"]
    assert reads, "expected a `read` RPC to mark the message read"
    assert reads[0]["msg_id"] == "MSGID-ABC"
    assert reads[0]["jid"] == "491609998887@s.whatsapp.net"


def test_whatsapp_inbound_no_read_when_no_msg_id(home):
    """If the worker didn't include a msg_id, no `read` RPC is attempted."""
    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump({
        "whatsapp": {"enabled": True, "target": "+15551234567",
                     "project_id": "webtest"},
    }))
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="webtest", name="webtest",
        workspace=str(home / "ws"), mode_default="directed",
        allowed_apis=["pypi"], model="m"))
    wa = a.state.wa_channel
    assert wa is not None

    class FakeWorkers:
        def __init__(self):
            self.calls = []
        async def call_async(self, kind, method, params=None, **kw):
            self.calls.append((kind, method, params))
            return {}
    fw = FakeWorkers()
    wa._workers = fw

    from carrier.agent.runner import RunResult
    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None, images=None,
                              on_first=None):
        if on_progress:
            on_progress("thinking")
        return "sess-wa0002"
    async def fake_result(session_id):
        return RunResult(session_id, "done", 0, 0, 0.1)
    a.state.runner.start_task = fake_start_task
    a.state.runner.result = fake_result

    with TestClient(a) as c:
        c.post("/signals", json={
            "kind": "task", "source": "whatsapp",
            "payload": {"text": "do the thing",
                        "from": "+491609998887",
                        "lid": "491609998887@s.whatsapp.net"},
        })
    assert not any(m == "read" for (_, m, _) in fw.calls)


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


def test_run_state_scoped_to_chat(client):
    """GET /state?chat_id=... reports THAT chat's live run, not the newest.

    Regression: two concurrent chats in the same project both have runs in
    flight. The project's ``active_session`` slot points at the NEWER chat's
    run. Switching back to the OLDER chat (which still has a live run) must
    still report that run's session — otherwise the UI drops its live steps
    (the "chat A's tool calls disappeared" bug).
    """
    app = client.app
    runner = app.state.runner

    class _Task:
        def done(self): return False
        def cancelled(self): return False

    pid = _pid(client)
    # Both chats have a live run; the newer (sess-b) holds the active slot.
    runner._running["sess-a"] = _Task()
    runner._running["sess-b"] = _Task()
    app.state.session_chat["sess-a"] = (pid, "chat-A")
    app.state.session_chat["sess-b"] = (pid, "chat-B")
    app.state.active_session[pid] = "sess-b"  # most recent = chat B

    # Without chat_id (legacy / project-level) → the newest run.
    base = client.get(f"/api/projects/{pid}/state").json()
    assert base["session"] == "sess-b"

    # Scoped to chat A → returns chat A's OWN live run, even though B is newer.
    a = client.get(f"/api/projects/{pid}/state?chat_id=chat-A").json()
    assert a["session"] == "sess-a"
    assert a["chat"] == "chat-A"

    # Scoped to chat B → chat B's run.
    b = client.get(f"/api/projects/{pid}/state?chat_id=chat-B").json()
    assert b["session"] == "sess-b"
    assert b["chat"] == "chat-B"

    # A chat with no live run → null session (don't borrow another chat's run).
    c = client.get(f"/api/projects/{pid}/state?chat_id=chat-C").json()
    assert c["session"] is None


def test_todolist_endpoint_empty(client):
    """GET /todolist returns an empty list when the agent has not written one."""
    pid = _pid(client)
    r = client.get(f"/api/projects/{pid}/todolist")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 0
    assert body["done"] == 0
    assert body["pending"] == 0
    assert body["items"] == []


def test_todolist_endpoint_reflects_store(client):
    """GET /todolist mirrors the items the ``todolist`` tool wrote to the store."""
    import json
    import sqlite3
    from carrier.core.config import carrier_home
    pid = _pid(client)
    # Write the list the same way the tool does (kv key "todolist"), via a
    # fresh connection (the endpoint reads with its own fresh connection).
    db = carrier_home() / "state" / pid / "carrier.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    items = [
        {"text": "write tests", "done": False, "created_at": 0},
        {"text": "refactor db", "done": True, "created_at": 0},
        {"text": "deploy", "done": False, "created_at": 0},
    ]
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kv (project_id TEXT, key TEXT, value TEXT, "
        "PRIMARY KEY (project_id, key))")
    conn.execute(
        "INSERT INTO kv (project_id, key, value) VALUES ('__global__', 'todolist', ?) "
        "ON CONFLICT(project_id, key) DO UPDATE SET value=excluded.value",
        (json.dumps(items),))
    conn.commit()
    conn.close()

    r = client.get(f"/api/projects/{pid}/todolist")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 3
    assert body["done"] == 1
    assert body["pending"] == 2
    assert [it["text"] for it in body["items"]] == ["write tests", "refactor db", "deploy"]
    assert [it["done"] for it in body["items"]] == [False, True, False]


def test_todolist_endpoint_404_unknown_project(client):
    """GET /todolist for an unknown project -> 404."""
    assert client.get("/api/projects/nope/todolist").status_code == 404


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
    # the carrier change-tracker state dir was created (no git needed)
    import pathlib
    from carrier.core.config import carrier_home
    assert (carrier_home() / "changes" / pid).exists()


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


def test_create_project_duplicate_name_allowed(client, home):
    # "webtest" is registered by the `app` fixture (id webtest).
    # Duplicate names are now allowed — the new project gets a numbered id.
    r = client.post("/api/projects", json={
        "name": "webtest", "workspace": _new_ws(home, "dup")})
    assert r.status_code == 200, r.text
    assert r.json()["id"] != "webtest"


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


def _model_write(pid: str, relpath: str, content: str) -> None:
    """Make the model write a file via the real ``write_file`` tool, so the
    carrier change-tracker records it (the only way changes are tracked now)."""
    import pathlib
    from carrier.projects.manager import get as get_project
    from carrier.tools.base import ToolContext
    from carrier.core.permissions import Mode
    from carrier.tools import fs as fs_tools
    proj = get_project(pid)
    ctx = ToolContext(project=proj, mode=Mode.DIRECTED, session_id="test",
                      channel="test")
    p = pathlib.Path(proj.workspace) / relpath
    fs_tools.write_file({"path": str(p), "content": content}, ctx)


def test_change_accept_flow(client, home):
    ws = _new_ws(home, "git")
    pid = client.post("/api/projects", json={
        "name": "gitproj", "workspace": ws}).json()["id"]
    # the model writes a new file (recorded by the carrier tracker)
    _model_write(pid, "hello.txt", "hi\n")
    # pending now lists the new file
    pend = client.get(f"/api/projects/{pid}/pending").json()
    assert any(c["path"].endswith("hello.txt") for c in pend)
    # accept -> keep id
    r = client.post(f"/api/projects/{pid}/accept", json={"message": "m"})
    assert r.status_code == 200 and r.json()["accepted"] is True
    assert r.json()["sha"]
    # history has >= 1 keep
    hist = client.get(f"/api/projects/{pid}/history").json()
    assert len(hist) >= 1
    # undo last keep -> back to pre-keep state
    u = client.post(f"/api/projects/{pid}/undo").json()
    assert u["undone"] is True


def test_change_reject_flow(client, home):
    ws = _new_ws(home, "gitrej")
    pid = client.post("/api/projects", json={
        "name": "gitrej", "workspace": ws}).json()["id"]
    # the model writes a new file (recorded by the carrier tracker)
    _model_write(pid, "temp.txt", "x\n")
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


def test_devices_edit_probe_delete(client):
    # register
    client.post("/api/devices", json={
        "id": "dedit", "address": "http://127.0.0.1:1/v1",
        "models": ["m1"], "kv_backend": "none"})
    # edit (PUT) overrides fields
    r = client.put("/api/devices/dedit", json={
        "id": "dedit", "label": "renamed", "address": "http://127.0.0.1:2/v1",
        "models": ["m1", "m2"], "kv_backend": "llama-server"})
    assert r.status_code == 200
    d = r.json()["device"]
    assert d["label"] == "renamed" and d["models"] == ["m1", "m2"]
    assert d["kv_backend"] == "llama-server"
    # edit unknown -> 404
    assert client.put("/api/devices/nope", json={"id": "nope"}).status_code == 404
    # probe: nothing listening on 127.0.0.1:2 -> offline (never raises)
    r = client.post("/api/devices/dedit/probe")
    assert r.status_code == 200
    assert r.json()["device"]["status"] in ("online", "offline")
    # delete
    assert client.delete("/api/devices/dedit").status_code == 200
    ids = [x["id"] for x in client.get("/api/devices").json()]
    assert "dedit" not in ids


def test_devices_parallel_and_shared_warning(client):
    # two devices pointing at the SAME endpoint (same ip:port)
    client.post("/api/devices", json={
        "id": "dup-a", "address": "http://10.9.8.7:8080/v1",
        "models": ["m1"], "parallel": 1})
    client.post("/api/devices", json={
        "id": "dup-b", "address": "http://10.9.8.7:8080/v1",
        "models": ["m1"], "parallel": 3})
    # a device on a DIFFERENT endpoint
    client.post("/api/devices", json={
        "id": "solo", "address": "http://10.9.8.9:8080/v1",
        "models": ["m1"], "parallel": 2})

    devs = {d["id"]: d for d in client.get("/api/devices").json()}
    # parallel field round-trips (default 1 when omitted)
    assert devs["dup-a"]["parallel"] == 1
    assert devs["dup-b"]["parallel"] == 3
    assert devs["solo"]["parallel"] == 2

    # shared-endpoint warning present on the two dups, absent on solo
    assert "dup-b" in devs["dup-a"].get("shared_with", [])
    assert "dup-a" in devs["dup-b"].get("shared_with", [])
    assert "warning" in devs["dup-a"] and "warning" in devs["dup-b"]
    assert "shared_with" not in devs["solo"] and "warning" not in devs["solo"]

    # edit parallel via PUT
    r = client.put("/api/devices/dup-a", json={
        "id": "dup-a", "address": "http://10.9.8.7:8080/v1",
        "models": ["m1"], "parallel": 5})
    assert r.json()["device"]["parallel"] == 5

    # backend concurrency limit reflects the max parallel for that endpoint
    from carrier.core import devices as dmod
    assert dmod.parallel_for("http://10.9.8.7:8080/v1") == 5  # max(1,3,5)
    # a different endpoint is unaffected
    assert dmod.parallel_for("http://10.9.8.9:8080/v1") == 2

    # cleanup
    for i in ("dup-a", "dup-b", "solo"):
        client.delete(f"/api/devices/{i}")


def test_save_yaml_is_atomic_and_roundtrips(home):
    """Regression: a non-atomic ``save_yaml`` left ``~/.carrier/devices.yaml``
    torn (a stray trailing ``e``) when the service was SIGKILL'd mid-write —
    the next load then failed with a YAML parse error ("while scanning a
    simple key"). The fix writes to a sibling temp file and ``os.replace``-es
    it into place (atomic on POSIX), so a crash leaves either the old or the
    new complete file, never a torn one — and no ``.tmp`` is left behind.
    """
    from carrier.core.config import save_yaml, load_yaml
    p = home / "devices.yaml"
    save_yaml(p, {"devices": [{"id": "a"}, {"id": "b"}]})

    # round-trips
    d = load_yaml(p, {"devices": []})
    assert [x["id"] for x in d["devices"]] == ["a", "b"]

    # no temp file is left behind (atomic rename consumed it)
    assert not p.with_suffix(".yaml.tmp").exists(), "temp file was not cleaned up"

    # a second save overwrites cleanly
    save_yaml(p, {"devices": [{"id": "c"}]})
    assert [x["id"] for x in load_yaml(p, {})["devices"]] == ["c"]
    assert not p.with_suffix(".yaml.tmp").exists()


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


def test_continue_after_restart_starts_run_in_chat(app):
    """Startup wiring for the continuation-after-self-restart feature.

    When a run defers a restart and the watcher applies it (killing the
    process), a continuation request is written to disk first. The NEW
    process, on startup, must read it and start a "verify & continue" run in
    that exact chat — so the chat that initiated the restart is resumed.

    This drives the real FastAPI lifespan (``create_web_app``) with a pending
    continuation request on disk and a stubbed runner, then asserts the
    continuation run was started in the right chat with the right signal.
    """
    import time as _time
    from fastapi.testclient import TestClient
    from carrier.tools import selfdev as sd

    PID = "webtest"
    chats = app.state.chats
    cid = chats.new(PID, title="cont-test")
    chats.append(PID, cid, "user", "earlier turn")

    # the previous run deferred a restart and the watcher wrote the request
    # to disk just before applying it (survives the process restart).
    sd.request_continuation(PID, cid)
    assert sd._continuation_path().exists()

    # stub the runner: no LLM; make the (fake) run end immediately so _watch
    # exits fast via its error path instead of hanging.
    calls: dict = {}
    async def fake_start_task(proj, text, mode, surface, **kw):
        calls["text"] = text
        calls["pid"] = proj.id
        return "sid-cont"
    async def fake_result(sid, **kw):
        raise RuntimeError("no real run in test")
    app.state.runner.start_task = fake_start_task
    app.state.runner.result = fake_result

    with TestClient(app) as c:  # lifespan runs -> schedules _continue_after_restart
        # pump (real wall-clock elapses) until the 3s startup delay fires the
        # continuation run.
        t0 = _time.time()
        while "text" not in calls and _time.time() - t0 < 6.0:
            c.get("/healthz")
            _time.sleep(0.2)

    assert "text" in calls, "continuation run was not started after restart"
    assert calls["pid"] == PID
    assert "restarted" in calls["text"].lower(), (
        f"continuation signal must explain the restart, got: {calls['text']!r}")
    # the user turn for the continuation signal was persisted in this chat
    hist = chats.to_history(PID, cid)
    assert any("restarted" in (h.get("content") or "").lower()
               for h in hist), "continuation user turn not persisted in chat"
    # and the request file was consumed (load_and_clear returns None)


def test_continue_after_restart_preserves_whatsapp_channel(app):
    """Regression: a WhatsApp-originated run that triggers a self-restart must
    resume as a WhatsApp run, so its final answer is delivered back to the
    user's phone (not just the web UI).

    The continuation request must carry the originating channel + sender, and
    the startup path must pass them into ``_start_run`` so ``_session_channel``
    is set to "whatsapp" for the resumed run.
    """
    import time as _time
    from fastapi.testclient import TestClient
    from carrier.tools import selfdev as sd

    PID = "webtest"
    chats = app.state.chats
    cid = chats.new(PID, title="cont-wa")
    chats.append(PID, cid, "user", "earlier turn")

    # the previous run was on WhatsApp and deferred a restart; the watcher
    # writes the request with the channel + sender before applying it.
    sd.request_continuation(PID, cid, channel="whatsapp", sender="+15550001111")
    data = __import__("json").loads(sd._continuation_path().read_text())
    assert data["channel"] == "whatsapp"
    assert data["sender"] == "+15550001111"

    calls: dict = {}
    async def fake_start_task(proj, text, mode, surface, **kw):
        calls["channel"] = surface  # channel is passed positionally
        calls["sender"] = kw.get("sender")
        calls["text"] = text
        return "sid-cont-wa"
    async def fake_result(sid, **kw):
        raise RuntimeError("no real run in test")
    app.state.runner.start_task = fake_start_task
    app.state.runner.result = fake_result

    with TestClient(app) as c:
        t0 = _time.time()
        while "text" not in calls and _time.time() - t0 < 6.0:
            c.get("/healthz")
            _time.sleep(0.2)

    assert "text" in calls, "continuation run was not started after restart"
    # The channel is the essential piece: _deliver_whatsapp only fires when
    # _session_channel[sid] == "whatsapp", so the resumed run MUST keep it or
    # the final answer never reaches the phone (the reported bug).
    assert calls.get("channel") == "whatsapp", (
        f"resumed run must keep the whatsapp channel, got {calls.get('channel')!r}")
    assert sd.load_and_clear_continuation() is None


def test_web_run_in_whatsapp_bound_chat_delivers_to_phone(home):
    """A run started from the web UI in a chat that the WhatsApp account is
    bound to must still deliver its final answer to the phone.

    The WhatsApp account (the user's phone) is bound to a chat via
    ``_wa_sender_chat`` (set when they message from the phone). If a run in
    that same chat finishes — even one started from the web UI — its answer
    should still reach the phone ("only if this chat is active there").
    """
    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump({
        "whatsapp": {"enabled": True, "target": "+15551234567",
                     "project_id": "webtest"},
    }))
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="webtest", name="webtest",
        workspace=str(home / "ws"), mode_default="directed",
        allowed_apis=["pypi"], model="m"))
    wa = a.state.wa_channel
    assert wa is not None, "whatsapp channel should be registered"

    # fake worker supervisor: record the `send` RPC
    class FakeWorkers:
        def __init__(self):
            self.sends = []
        async def call_async(self, kind, method, params=None, **kw):
            if method == "send":
                self.sends.append(params)
            return {}
    fw = FakeWorkers()
    wa._workers = fw

    from carrier.agent.runner import RunResult
    fake_sid = "sess-webwa01"
    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None, images=None,
                              on_first=None):
        return fake_sid
    async def fake_result(session_id):
        return RunResult(session_id, "the final answer", 1, 0, 0.2)
    a.state.runner.start_task = fake_start_task
    a.state.runner.result = fake_result

    # Bind the WhatsApp account to a specific chat (as if the user messaged
    # from the phone and got assigned this chat).
    pid = "webtest"
    cid = a.state.chats.new(pid, title="bound-chat")
    a.state.wa_sender_chat["+491609998887"] = cid

    with TestClient(a) as c:
        # Start a run from the WEB channel in that same chat.
        r = c.post(f"/api/projects/{pid}/send",
                   json={"text": "hi from web", "chat_id": cid})
        assert r.status_code == 200
        assert r.json()["session_id"] == fake_sid

        # Pump the portal loop so the background watcher finalizes.
        import time as _time
        t0 = _time.time()
        while not fw.sends and _time.time() - t0 < 3.0:
            c.get("/healthz")
            _time.sleep(0.1)

    # The final answer was delivered to the WhatsApp-bound sender.
    assert fw.sends, "expected a WhatsApp send for the web-originated run"
    assert fw.sends[-1]["to"] == "+491609998887"
    assert "the final answer" in fw.sends[-1]["text"]

    assert "the final answer" in fw.sends[-1]["text"]


def test_web_run_in_whatsapp_bound_chat_delivers_to_lid_not_phone(home):
    """Regression: a run's final answer must be delivered to the sender's
    LID (the JID the E2E session is keyed by), NOT the phone number.

    Sending to the phone-number JID uses a stale/closed libsignal session
    -> "Bad MAC" -> "Waiting for this message" on the phone. This is the
    "Waiting for this message" bug that appeared after the user switched to
    a different project/chat (the run then delivers via the chat-binding
    path, _wa_sender_for_chat, instead of the sender's own active run).
    """
    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump({
        "whatsapp": {"enabled": True, "target": "+15551234567",
                     "project_id": "webtest"},
    }))
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="webtest", name="webtest",
        workspace=str(home / "ws"), mode_default="directed",
        allowed_apis=["pypi"], model="m"))
    wa = a.state.wa_channel
    assert wa is not None

    class FakeWorkers:
        def __init__(self):
            self.sends = []
        async def call_async(self, kind, method, params=None, **kw):
            if method == "send":
                self.sends.append(params)
            return {}
    fw = FakeWorkers()
    wa._workers = fw

    from carrier.agent.runner import RunResult
    fake_sid = "sess-webwa-lid"
    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None, images=None,
                              on_first=None):
        return fake_sid
    async def fake_result(session_id):
        return RunResult(session_id, "the final answer", 1, 0, 0.2)
    a.state.runner.start_task = fake_start_task
    a.state.runner.result = fake_result

    # Bind the WhatsApp account to a chat (as if the user messaged from the
    # phone) AND record the LID learned from that inbound message.
    pid = "webtest"
    cid = a.state.chats.new(pid, title="bound-chat")
    a.state.wa_sender_chat["+491609998887"] = cid
    a.state.wa_sender_lid["+491609998887"] = "146291334078549@lid"

    with TestClient(a) as c:
        r = c.post(f"/api/projects/{pid}/send",
                   json={"text": "hi from web", "chat_id": cid})
        assert r.status_code == 200
        assert r.json()["session_id"] == fake_sid
        import time as _time
        t0 = _time.time()
        while not fw.sends and _time.time() - t0 < 3.0:
            c.get("/healthz")
            _time.sleep(0.1)

    # The final answer must go to the LID, not the phone number.
    assert fw.sends, "expected a WhatsApp send for the web-originated run"
    assert fw.sends[-1]["to"] == "146291334078549@lid"
    assert fw.sends[-1]["to"] != "+491609998887"
    assert "the final answer" in fw.sends[-1]["text"]

def test_whatsapp_originated_run_delivers_to_lid_not_phone(home):
    """Regression: a run that ORIGINATED on WhatsApp delivers its final
    answer via _session_sender (the raw inbound phone JID). That path must
    also be normalized to the LID, else it hits a stale/closed libsignal
    session -> "Bad MAC" -> "Waiting for this message" on the phone.

    This is the path the earlier fix missed: _wa_sender_for_chat was
    corrected, but _session_sender (set for whatsapp-originated runs) was
    still used verbatim as the send target.
    """
    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump({
        "whatsapp": {"enabled": True, "target": "+15551234567",
                     "project_id": "webtest"},
    }))
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="webtest", name="webtest",
        workspace=str(home / "ws"), mode_default="directed",
        allowed_apis=["pypi"], model="m"))
    wa = a.state.wa_channel
    assert wa is not None

    class FakeWorkers:
        def __init__(self):
            self.sends = []
        async def call_async(self, kind, method, params=None, **kw):
            if method == "send":
                self.sends.append(params)
            return {}
    fw = FakeWorkers()
    wa._workers = fw

    from carrier.agent.runner import RunResult
    fake_sid = "sess-wa-origin-lid"
    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None, images=None,
                              on_first=None):
        return fake_sid
    async def fake_result(session_id):
        return RunResult(session_id, "the final answer", 1, 0, 0.2)
    a.state.runner.start_task = fake_start_task
    a.state.runner.result = fake_result

    # Simulate a whatsapp-originated run: _session_sender holds the raw
    # inbound phone JID, and the LID was learned from that inbound message.
    a.state.wa_sender_lid["+491609998887"] = "146291334078549@lid"
    a.state.session_sender[fake_sid] = "+491609998887"
    a.state.session_channel[fake_sid] = "whatsapp"
    a.state.session_chat[fake_sid] = ("webtest", "some-chat")

    import asyncio
    async def go():
        await a.state._deliver_whatsapp(fake_sid, "the final answer")
    asyncio.run(go())

    assert fw.sends, "expected a WhatsApp send for the whatsapp-originated run"
    assert fw.sends[-1]["to"] == "146291334078549@lid"
    assert fw.sends[-1]["to"] != "+491609998887"
    assert "the final answer" in fw.sends[-1]["text"]

def test_whatsapp_delivery_failure_is_logged_not_swallowed(home, caplog):
    """Regression: a final-answer delivery failure must be LOGGED, not
    silently swallowed (the old `except: pass` meant a failed send left no
    trace — the user saw nothing and there was nothing to diagnose). The
    worker already clears the E2E session, reconnects, and retries once; if
    it STILL fails we want a warning with the recipient + error.
    """
    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump({
        "whatsapp": {"enabled": True, "target": "+15551234567",
                     "project_id": "webtest"},
    }))
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="webtest", name="webtest",
        workspace=str(home / "ws"), mode_default="directed",
        allowed_apis=["pypi"], model="m"))
    wa = a.state.wa_channel
    assert wa is not None

    class FailingWorkers:
        async def call_async(self, kind, method, params=None, **kw):
            raise RuntimeError("Bad MAC: session closed")
    wa._workers = FailingWorkers()

    fake_sid = "sess-wa-fail"
    a.state.wa_sender_lid["+491609998887"] = "146291334078549@lid"
    a.state.session_sender[fake_sid] = "+491609998887"
    a.state.session_channel[fake_sid] = "whatsapp"
    a.state.session_chat[fake_sid] = ("webtest", "some-chat")

    import asyncio
    with caplog.at_level("WARNING", logger="carrier"):
        # Must NOT raise (a delivery failure must never break the run),
        # but MUST log a warning so it is diagnosable.
        asyncio.run(a.state._deliver_whatsapp(fake_sid, "the final answer"))

    assert any("delivery failed" in r.message for r in caplog.records), \
        "expected a logged warning on delivery failure, got: " + \
        "; ".join(r.message for r in caplog.records)
    # The warning should name the recipient so we can see WHICH JID failed.
    assert any("146291334078549@lid" in r.getMessage() for r in caplog.records)

def test_web_run_in_unbound_chat_does_not_deliver_to_phone(home):
    """A run started from the web UI in a chat NOT bound to WhatsApp must NOT
    deliver to the phone (no spurious WhatsApp messages for unrelated chats).
    """
    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump({
        "whatsapp": {"enabled": True, "target": "+15551234567",
                     "project_id": "webtest"},
    }))
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="webtest", name="webtest",
        workspace=str(home / "ws"), mode_default="directed",
        allowed_apis=["pypi"], model="m"))
    wa = a.state.wa_channel
    assert wa is not None

    class FakeWorkers:
        def __init__(self):
            self.sends = []
        async def call_async(self, kind, method, params=None, **kw):
            if method == "send":
                self.sends.append(params)
            return {}
    fw = FakeWorkers()
    wa._workers = fw

    from carrier.agent.runner import RunResult
    fake_sid = "sess-webwa02"
    async def fake_start_task(project, text, mode, channel, session_id=None,
                              history=None, on_progress=None, images=None,
                              on_first=None):
        return fake_sid
    async def fake_result(session_id):
        return RunResult(session_id, "the final answer", 1, 0, 0.2)
    a.state.runner.start_task = fake_start_task
    a.state.runner.result = fake_result

    # Bind the WhatsApp account to a DIFFERENT chat.
    pid = "webtest"
    cid_bound = a.state.chats.new(pid, title="bound-chat")
    a.state.wa_sender_chat["+491609998887"] = cid_bound
    # Start a run in a chat that is NOT the bound one.
    cid_unbound = a.state.chats.new(pid, title="unbound-chat")

    with TestClient(a) as c:
        r = c.post(f"/api/projects/{pid}/send",
                   json={"text": "hi from web", "chat_id": cid_unbound})
        assert r.status_code == 200

        import time as _time
        t0 = _time.time()
        while _time.time() - t0 < 1.0:
            c.get("/healthz")
            _time.sleep(0.1)

    # No WhatsApp send should have been made for the unbound chat.
    assert not fw.sends, (
        f"unexpected WhatsApp sends for unbound chat: {fw.sends}")
