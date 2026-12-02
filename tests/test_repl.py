"""REPL + multi-turn history tests (no LLM, no network).

Locks in:
- runner.start_task(..., history=[...])  ->  LLM sees system + prior turns + new user
- runner._run accepts history=None (one-shot / fresh) without crashing
- the CLI chat command accepts a --fresh flag
"""

from __future__ import annotations

import asyncio
import inspect
from unittest.mock import patch, MagicMock

import pytest

from carrier.core.permissions import Mode
from carrier.agent.runner import AgentRunner
from carrier.core.config import GlobalConfig


class _EchoBackend:
    """Returns the last user message prefixed with 'echo: '. Records every call."""

    def __init__(self) -> None:
        self.calls: list[list[dict]] = []

    def chat(self, messages, tools=None):
        self.calls.append(list(messages))
        last_user = next(
            (m["content"] for m in reversed(messages) if m.get("role") == "user"), ""
        )
        # NOTE: no "role" key — proves the graph normalises the reply.
        return {"content": f"echo: {last_user}", "tool_calls": []}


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
    return AgentRunner(cfg, channels=MagicMock(), registry=registry), proj


def test_history_is_passed_to_llm():
    backend = _EchoBackend()
    runner, proj = _make_runner(backend)
    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid1 = await runner.start_task(proj, "hello", Mode.DIRECTED, "console")
            rr1 = await runner.result(sid1)
            assert rr1.final == "echo: hello"

            history = [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "echo: hello"},
            ]
            sid2 = await runner.start_task(
                proj, "again", Mode.DIRECTED, "console", history=history
            )
            rr2 = await runner.result(sid2)
            assert rr2.final == "echo: again"

        asyncio.run(go())

    msgs = backend.calls[-1]
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user", "assistant", "user"]
    assert msgs[1]["content"] == "hello"
    assert msgs[2]["content"] == "echo: hello"
    assert msgs[3]["content"] == "again"


def test_no_history_still_works():
    backend = _EchoBackend()
    runner, proj = _make_runner(backend)
    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(proj, "hi", Mode.DIRECTED, "console")
            rr = await runner.result(sid)
            assert rr.final == "echo: hi"

        asyncio.run(go())

    msgs = backend.calls[-1]
    assert [m["role"] for m in msgs] == ["system", "user"]


def test_cli_chat_accepts_resume_flag():
    """The chat command exposes --resume, --one-shot, and a positional prompt."""
    import carrier.cli as cli_mod
    fn = cli_mod.chat
    target = getattr(fn, "callback", fn)
    sig = inspect.signature(target)
    assert "resume" in sig.parameters
    assert "one_shot" in sig.parameters
    assert "text" in sig.parameters


def test_runner_start_task_accepts_history_kw():
    sig = inspect.signature(AgentRunner.start_task)
    assert "history" in sig.parameters


def test_notify_chat_finished_success():
    runner, proj = _make_runner(_EchoBackend())
    with patch.object(runner, "_enqueue_notification") as enq:
        runner.notify_chat_finished(
            "p-test", ok=True, final="Done with the fix.",
            duration=12.345, tool_calls=3)
    enq.assert_called_once()
    pid, msg = enq.call_args[0]
    assert pid == "p-test"
    assert msg["type"] == "chat_finished"
    assert msg["ok"] is True
    assert msg["tool_calls"] == 3
    assert "chat finished" in msg["text"]
    assert "Done with the fix." in msg["text"]
    assert "3 tool call(s)" in msg["text"]
    # formatting path renders the pre-built text verbatim
    assert runner._format_notification("p-test", msg) == msg["text"]


def test_notify_chat_finished_stopped():
    runner, _ = _make_runner(_EchoBackend())
    with patch.object(runner, "_enqueue_notification") as enq:
        runner.notify_chat_finished("p-test", ok=False, reason="stopped")
    msg = enq.call_args[0][1]
    assert msg["ok"] is False
    assert msg["reason"] == "stopped"
    assert "stopped" in msg["text"]
    assert "✅" not in msg["text"]
