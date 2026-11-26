"""Integration checks: the FastAPI app builds and the LangGraph graph compiles."""

from __future__ import annotations

import pytest


def test_app_builds(home):
    from carrier.api import CreateApp
    app = CreateApp().build()
    routes = {r.path for r in app.routes}
    for expected in ("/healthz", "/projects", "/signals",
                     "/projects/{project_id}/accept"):
        assert expected in routes, f"missing route {expected}"


def test_graph_compiles(home):
    """The agent graph must build without a live backend (nodes are closures)."""
    from carrier.agent.graph import build_graph

    class _FakeCtx:
        registry = None
        tool_ctx = None
        backend = None

    from carrier.tools.base import ToolRegistry
    from carrier.tools import fs
    reg = ToolRegistry(); reg.add_many(fs.tools())
    # a minimal fake backend (not invoked during build)
    class _Backend:
        def chat(self, *a, **k):
            return {"role": "assistant", "content": "ok"}

    ctx = _FakeCtx()
    ctx.registry = reg
    ctx.backend = _Backend()
    graph = build_graph(ctx)
    assert graph is not None


def test_agent_roundtrip_with_fake_backend(home):
    """Drive one full agent->tools->agent cycle with a fake LLM backend."""
    import asyncio
    from carrier.agent.graph import build_graph
    from carrier.core.permissions import Mode, PermissionRegistry
    from carrier.projects.create import CreateProjectSpec, create_project
    from carrier.tools.base import ToolContext, ToolRegistry
    from carrier.tools import fs, meta_tools

    proj = create_project(CreateProjectSpec(name="rt", workspace=str(
        __import__("tempfile").mkdtemp()), allowed_apis=["pypi"]))

    reg = ToolRegistry(); reg.add_many(fs.tools()); reg.add_many(meta_tools.tools())

    class _Backend:
        def __init__(self):
            self.calls = 0
        def chat(self, messages, tools=None, **k):
            self.calls += 1
            if self.calls == 1:
                # ask the LLM to use a tool: write a file inside the project
                return {"role": "assistant", "tool_calls": [{
                    "id": "c1",
                    "function": {"name": "write_file",
                                "arguments": __import__("json").dumps({
                                    "path": "out.txt", "content": "hello"
                                })}}]}
            return {"role": "assistant", "content": "done"}

    ctx_obj = type("C", (), {})()
    ctx_obj.registry = reg
    ctx_obj.backend = _Backend()
    ctx_obj.tool_ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO,
                                   session_id="s1", registry=PermissionRegistry(persistent=False))
    graph = build_graph(ctx_obj)

    state = {"messages": [{"role": "user", "content": "write a file"}],
             "project_id": proj.id, "project_dir": proj.workspace,
             "mode": "semi-auto", "channel": "console", "session_id": "s1",
             "steer": ""}
    out = asyncio.run(graph.ainvoke(state, {"configurable": {"thread_id": "s1"}}))
    # the file should have been written by the tools node
    from pathlib import Path
    assert (Path(proj.workspace) / "out.txt").read_text() == "hello"
    # final message content (object or dict)
    last = out["messages"][-1]
    content = last["content"] if isinstance(last, dict) else getattr(last, "content", "")
    assert content == "done"
