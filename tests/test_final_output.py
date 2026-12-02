"""A run must ALWAYS end with visible output.

The model sometimes ends a multi-tool run with a reasoning-only final turn
(empty content) — the "no output given" bug: the user sees tool steps but no
summary. The runner must synthesize a completion summary in that case (and fall
back to a deterministic message if the summary call itself fails).
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch, MagicMock

from carrier.core.permissions import Mode
from carrier.agent.runner import AgentRunner
from carrier.core.config import GlobalConfig


class _SummaryBackend:
    """Any chat call returns a recognisable summary line (no tools)."""

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools=None, **k):
        self.calls += 1
        return {"content": "I finished the work as requested. [summary-ok]"}

    async def chat_async(self, messages, tools=None, **k):
        return self.chat(messages, tools=tools, **k)


def _runner(backend):
    proj = MagicMock()
    proj.id = "p-test"
    proj.name = "test"
    proj.workspace = "/tmp/nowhere"
    proj.model = ""
    proj.device_id = "d"
    proj.mode_default = "directed"
    proj.evidence_mcp = False
    cfg = GlobalConfig()
    registry = MagicMock()
    registry.schemas.return_value = []
    return AgentRunner(cfg, channels=MagicMock(), registry=registry), proj


def _fake_state_with_tools(final_content: str):
    """A run that used tools but whose LAST message has the given content."""
    return {
        "messages": [
            {"role": "user", "content": "do the task"},
            {"role": "assistant",
             "content": final_content,
             "tool_calls": [{"name": "write_file",
                             "args": {"path": "out.txt", "content": "hi"}}]},
        ]
    }


def _run_with_fake_graph(backend, final_state: dict):
    runner, proj = _runner(backend)
    graph = MagicMock()
    graph.ainvoke = MagicMock(return_value=asyncio.sleep(0, result=final_state))
    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend), \
         patch("carrier.agent.runner.build_graph", return_value=graph):
        async def go():
            sid = await runner.start_task(proj, "do the task", Mode.DIRECTED, "console")
            return await runner.result(sid)
        return asyncio.run(go())


def test_empty_final_becomes_summary(home):
    backend = _SummaryBackend()
    rr = _run_with_fake_graph(backend, _fake_state_with_tools(""))
    # the model's empty final was replaced by the summary line
    assert "[summary-ok]" in rr.final
    assert "I finished the work" in rr.final
    # the summary call was made (no tools)
    assert backend.calls >= 1


def test_nonempty_final_untouched(home):
    backend = _SummaryBackend()
    rr = _run_with_fake_graph(backend, _fake_state_with_tools("All done, see out.txt"))
    assert rr.final == "All done, see out.txt"
    # no summary call needed
    assert backend.calls == 0


def test_fallback_when_summary_call_fails(home):
    class _Broken:
        def chat(self, messages, tools=None, **k):
            raise RuntimeError("llm down")
        async def chat_async(self, messages, tools=None, **k):
            raise RuntimeError("llm down")

    rr = _run_with_fake_graph(_Broken(), _fake_state_with_tools(""))
    # deterministic fallback, so there is ALWAYS output
    assert rr.final
    assert "Completed 1 action" in rr.final


def test_no_tools_no_synthesis(home):
    """A plain answer with NO tool calls should not trigger the summary pass."""
    backend = _SummaryBackend()
    state = {"messages": [{"role": "user", "content": "hi"},
                          {"role": "assistant", "content": "hello"}]}
    rr = _run_with_fake_graph(backend, state)
    assert rr.final == "hello"
    assert backend.calls == 0
