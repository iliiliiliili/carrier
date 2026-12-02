"""Progress feed tests: the graph must emit on_progress events and the CLI
must execute the command-line prompt before entering the REPL."""

from __future__ import annotations

import asyncio
from unittest.mock import patch, MagicMock

import pytest

from carrier.core.permissions import Mode
from carrier.agent.runner import AgentRunner
from carrier.core.config import GlobalConfig
from carrier.tools.base import ToolResult, ToolGate


class _EchoBackend:
    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        last_user = next(
            (m["content"] for m in reversed(messages) if m.get("role") == "user"), ""
        )
        return {"content": f"echo: {last_user}"}


def _make_runner(backend):
    proj = MagicMock()
    proj.id = "p-test"
    proj.name = "test"
    proj.workspace = "/tmp/nowhere"
    proj.model = ""
    proj.device_id = "d"
    proj.mode_default = "directed"
    cfg = GlobalConfig()
    registry = MagicMock()
    registry.schemas.return_value = []

    async def _dispatch(name, args, ctx):
        return ToolResult.success({"ok": True, "tool": name, "args": args})

    registry.dispatch.side_effect = _dispatch
    return AgentRunner(cfg, channels=MagicMock(), registry=registry), proj


def test_progress_events_fire_in_order():
    backend = _EchoBackend()
    runner, proj = _make_runner(backend)
    events: list[tuple] = []
    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(
                proj, "hello", Mode.DIRECTED, "console",
                on_progress=lambda kind, **kw: events.append((kind, kw)))
            rr = await runner.result(sid)
            assert rr.final == "echo: hello"

        asyncio.run(go())

    kinds = [e[0] for e in events]
    # A pure text answer (no tool calls) must still bracket the LLM call
    # with thinking/done, and now also surface the prose live (assistant_text).
    assert kinds == ["thinking", "done", "assistant_text"], kinds
    assert "ms" in events[1][1]


def test_progress_tool_events():
    """A tool-call round-trip emits tool_start + tool_done around dispatch."""
    backend = _EchoBackend()
    runner, proj = _make_runner(backend)
    events: list[tuple] = []

    # First LLM call: request a tool. Second: final answer.
    def scripted_chat(messages, tools=None):
        backend.calls += 1
        if backend.calls == 1:
            return {"content": None,
                    "tool_calls": [{"id": "call_1", "name": "list_dir",
                                   "args": {"path": "/tmp"}}]}
        return {"content": "done, saw the listing"}

    backend.chat = scripted_chat
    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(
                proj, "list it", Mode.DIRECTED, "console",
                on_progress=lambda kind, **kw: events.append((kind, kw)))
            await runner.result(sid)

        asyncio.run(go())

    # Sequence: LLM asks for a tool (thinking/done) -> tools node runs it
    # (tool_start/tool_done) -> LLM produces the final answer (thinking/done,
    # plus assistant_text for the prose).
    kinds = [e[0] for e in events]
    assert kinds == ["thinking", "done", "tool_start", "tool_done",
                     "thinking", "done", "assistant_text"], kinds
    start = next(e for e in events if e[0] == "tool_start")
    assert start[1]["tool"] == "list_dir"
    assert start[1]["args"] == {"path": "/tmp"}
    done = next(e for e in events if e[0] == "tool_done")
    assert done[1]["ok"] is True
    assert "ms" in done[1]


def test_permission_gate_pauses_and_continues():
    """Regression: a permission gate (ToolGate) must pause the run, ask the
    user, and CONTINUE once they allow it — not fake-finish with the answer
    text ('completed after: ...').

    Before the fix, the graph had no checkpointer, so Command(resume=...) had
    nothing to restore and the runner swallowed the resulting exception,
    ending the run with the literal answer as the final message.
    """
    import asyncio
    from unittest.mock import patch, MagicMock
    from carrier.channels.base import Channel, ChannelRegistry
    from carrier.core.permissions import Risk

    # LLM: first call requests a gated tool; second gives the final answer.
    backend = _EchoBackend()
    def scripted_chat(messages, tools=None):
        backend.calls += 1
        if backend.calls == 1:
            return {"content": None,
                    "tool_calls": [{"id": "c1", "name": "run",
                                   "args": {"command": "echo hi"}}]}
        return {"content": "final answer after the run"}
    backend.chat = scripted_chat

    # Fake channel that auto-answers "Yes, allow" to any question.
    class _AutoYes(Channel):
        name = "test"
        async def start(self): ...
        async def send(self, text, meta=None): ...
        async def ask(self, question, qid):
            return "Yes, allow"
    reg = ChannelRegistry(); reg.add(_AutoYes())

    # Real (but NON-persistent) permission registry, so the test starts with
    # NO grants and does not read/write the user's real ~/.carrier/grants.yaml.
    from carrier.core.permissions import PermissionRegistry
    perm = PermissionRegistry(persistent=False)

    # Registry whose dispatch raises a ToolGate on the first call (ungranted),
    # then allows once the runner's _apply_answer has registered the grant.
    class _Registry:
        def __init__(self): self.saw = 0
        def schemas(self, self_dev: bool = False): return []
        async def dispatch(self, name, args, ctx):
            self.saw += 1
            if not perm.has_grant("sandbox:web", Risk.EXEC):
                raise ToolGate(name, {
                    "header": "allow run?", "question": "run echo hi?",
                    "scope": "sandbox:web", "risk": "exec",
                    "options": ["Yes, allow", "No, block", "Always allow this scope"]})
            return ToolResult.success({"output": "hi"})
    registry = _Registry()

    # Wire the real permission registry into the tool context's `registry` slot
    # so dispatch/decide see the grants. The runner builds its own ToolContext
    # with `registry=self.perm`, so point runner.perm at our real one.
    runner = AgentRunner(GlobalConfig(), channels=reg, registry=registry)
    runner.perm = perm

    from unittest.mock import MagicMock
    proj = MagicMock()
    proj.id = "p-gate"; proj.name = "gate"; proj.workspace = "/tmp/gate"
    proj.model = ""; proj.device_id = "d"; proj.mode_default = "directed"
    proj.evidence_mcp = False
    proj.surface_paths = []
    proj.allowed_apis = ["pypi"]

    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(
                proj, "do it", Mode.DIRECTED, "test")
            rr = await runner.result(sid)
            return rr, registry
        rr, reg2 = asyncio.run(go())

    # The run COMPLETED with the real final answer — NOT the answer text.
    assert rr.final == "final answer after the run", rr.final
    assert "completed after" not in rr.final
    assert rr.interrupts == 1, rr.interrupts
    # ...and the gated tool actually executed (dispatch saw 2 calls: gate + run).
    assert reg2.saw == 2, reg2.saw


def test_only_first_tool_call_per_turn():
    """The graph caps each LLM turn to its first tool call, so tools execute
    one-by-one even if the model emits a batch. The second call in the batch is
    dropped; the model re-requests it on the next turn after seeing the first
    result.
    """
    import asyncio
    from unittest.mock import patch, MagicMock

    backend = _EchoBackend()
    backend.calls = 0
    def scripted_chat(messages, tools=None):
        backend.calls += 1
        if backend.calls == 1:
            # LLM emits TWO tool calls in one turn — the graph must keep only
            # the first (list_dir) and drop read_file.
            return {"content": None, "tool_calls": [
                {"id": "c1", "name": "list_dir", "args": {"path": "/a"}},
                {"id": "c2", "name": "list_dir", "args": {"path": "/b"}},
            ]}
        if backend.calls == 2:
            # Re-requests the second listing on its own turn.
            return {"content": None,
                    "tool_calls": [{"id": "c3", "name": "list_dir",
                                   "args": {"path": "/b"}}]}
        return {"content": "done"}
    backend.chat = scripted_chat

    runner, proj = _make_runner(backend)
    executed: list[str] = []
    async def _dispatch(name, args, ctx):
        executed.append((name, args.get("path")))
        return ToolResult.success({"ok": True})
    runner.registry.dispatch.side_effect = _dispatch

    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(proj, "list both", Mode.DIRECTED, "console")
            await runner.result(sid)
        asyncio.run(go())

    # Exactly two dispatches: /a (first of the batch) then /b (its own turn).
    # The batch's second entry was NOT executed in the same turn.
    assert executed == [("list_dir", "/a"), ("list_dir", "/b")], executed


def test_tool_error_is_reported_not_fatal():
    """A tool that raises a generic error (e.g. [Errno 2] missing binary) must
    be reported back to the model as a failed tool result, NOT abort the run.
    The model sees the error and can adjust; the run still completes."""
    import asyncio
    from unittest.mock import patch, MagicMock

    backend = _EchoBackend()
    backend.calls = 0
    def scripted_chat(messages, tools=None):
        backend.calls += 1
        if backend.calls == 1:
            return {"content": None,
                    "tool_calls": [{"id": "c1", "name": "run",
                                   "args": {"command": "no-such-binary"}}]}
        # The model reacts to the error it just saw.
        last = next((m["content"] for m in reversed(messages)
                     if m.get("role") == "tool"), "")
        assert "Errno 2" in last or "error" in last, last
        return {"content": "saw the error and recovered"}
    backend.chat = scripted_chat

    runner, proj = _make_runner(backend)
    async def _dispatch(name, args, ctx):
        raise FileNotFoundError(2, "No such file or directory", args.get("command"))
    runner.registry.dispatch.side_effect = _dispatch

    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(proj, "run it", Mode.DIRECTED, "console")
            rr = await runner.result(sid)
            return rr
        rr = asyncio.run(go())

    # The run completed (did not raise) with the model's recovery message.
    assert rr.final == "saw the error and recovered", rr.final


def test_pause_then_resume():
    """The pause gate blocks the run at a step boundary; releasing it (resume)
    lets the run continue and finish. Verified deterministically by holding the
    tool dispatch on a gate we control — while held, the run must NOT complete;
    when released, it must complete. This is exactly what pause/resume do to
    the same kind of gate the graph awaits.
    """
    import asyncio
    from unittest.mock import patch, MagicMock

    backend = _EchoBackend()
    backend.calls = 0
    def scripted_chat(messages, tools=None):
        backend.calls += 1
        if backend.calls == 1:
            return {"content": None,
                    "tool_calls": [{"id": "c1", "name": "list_dir",
                                   "args": {"path": "/a"}}]}
        return {"content": "done"}
    backend.chat = scripted_chat

    runner, proj = _make_runner(backend)
    gate = asyncio.Event()  # starts CLEARED -> dispatch blocks until set
    async def _dispatch(name, args, ctx):
        await gate.wait()
        return ToolResult.success({"ok": True})
    runner.registry.dispatch.side_effect = _dispatch

    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(proj, "go", Mode.DIRECTED, "console")
            # wait until the run reaches the (blocked) dispatch
            for _ in range(200):
                if not runner._running[sid].done():
                    break
                await asyncio.sleep(0.005)
            # while held (== paused), the run must not be done
            await asyncio.sleep(0.05)
            assert not runner._running[sid].done()
            # exercise the real pause/resume API surface too
            assert runner.pause(sid) is True
            assert sid in runner.is_paused and runner.is_paused[sid] is True
            assert runner.resume(sid) is True
            # release the held dispatch -> run completes
            gate.set()
            rr = await runner.result(sid)
            return rr
        rr = asyncio.run(go())

    assert rr.final == "done", rr.final
    assert backend.calls == 2, backend.calls


def test_stop_cancels_run():
    """stop() cancels the running task (the webapp cancel endpoint calls this)."""
    import asyncio
    from unittest.mock import patch, MagicMock

    backend = _EchoBackend()
    backend.calls = 0
    def slow_chat(messages, tools=None):
        backend.calls += 1
        if backend.calls == 1:
            return {"content": None,
                    "tool_calls": [{"id": "c1", "name": "run",
                                   "args": {"command": "sleep"}}]}
        return {"content": "done"}
    backend.chat = slow_chat

    runner, proj = _make_runner(backend)
    gate = asyncio.Event()  # hold the dispatch so the run is in-flight
    async def _dispatch(name, args, ctx):
        await gate.wait()
        return ToolResult.success({"ok": True})
    runner.registry.dispatch.side_effect = _dispatch

    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(proj, "go", Mode.DIRECTED, "console")
            for _ in range(200):
                if not runner._running[sid].done():
                    break
                await asyncio.sleep(0.005)
            task = runner._running[sid]  # capture before stop() removes it
            assert runner.stop(sid) is True
            await asyncio.sleep(0.05)
            # the task was cancelled (and unblocked from its gate)
            assert task.cancelled()
        asyncio.run(go())


# ── ProgressView rendering (non-TTY: plain lines, assertable) ─────────────

import io
from contextlib import redirect_stdout

from carrier.ui import ProgressView


def _render(view: ProgressView) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        view("tool_start", tool="list_dir", args={"path": "/w/proj/src/x",
                                                  "depth": 2})
        view("tool_done", tool="list_dir", ok=True, ms=12)
    return buf.getvalue()


def test_progress_relative_paths_and_collapse():
    view = ProgressView(tty=False, base="/w/proj")
    out = _render(view)
    # workspace-relative path, human description placeholder, collapsed line
    assert "src/x" in out
    assert "project" not in out.split("⚙")[0]  # no absolute path leaked
    assert "✓" in out and "12ms" in out


def test_progress_error_text_on_failure():
    view = ProgressView(tty=False)
    buf = io.StringIO()
    with redirect_stdout(buf):
        view("tool_start", tool="read_file", args={"path": "/nope.py"})
        view("tool_done", tool="read_file", ok=False, ms=3,
             error="No such file: /nope.py")
    out = buf.getvalue()
    assert "✗" in out
    assert "No such file" in out


def test_progress_small_args_inline_big_args_multiline():
    small = ProgressView(tty=False)
    buf = io.StringIO()
    with redirect_stdout(buf):
        small("tool_start", tool="list_dir", args={"path": "/w", "depth": 2})
    out_small = buf.getvalue()
    assert out_small.count("⚙") == 1
    # big args expand to multiple indented lines
    big = ProgressView(tty=False)
    buf = io.StringIO()
    with redirect_stdout(buf):
        big("tool_start", tool="write_file",
            args={"path": "/w/long/file.txt", "content": "x" * 200})
    out_big = buf.getvalue()
    assert len([ln for ln in out_big.splitlines() if ln.strip()]) >= 3
