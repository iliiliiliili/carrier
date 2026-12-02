"""LoopGuard: cut off a run that degenerates into a repeat loop.

The local 27B model sometimes re-emits the same planning paragraph instead of
acting — the "stuck thinking" failure (seen both within a single streamed turn
and across consecutive short turns). The guard must trip on that, and must NOT
trip a normal multi-step (tool-calling) or a legitimately long explanatory
reply.
"""

from __future__ import annotations

import asyncio
import inspect

from carrier.agent.graph import LoopGuard


def test_within_turn_repeat_detected():
    """detect_repeat: same paragraph copied ≥2× is degenerate."""
    para = ("I'm going to create a ChangeTracker class that maintains a pending "
            "changes list with methods to snapshot files before modification, "
            "record changes, and restore them on reject. For the exec case I'll "
            "do a before/after comparison of the workspace.")
    for k in (2, 3, 4, 6):
        assert LoopGuard.detect_repeat(" ".join([para] * k)), f"x{k} should be a loop"


def test_within_turn_legit_not_detected():
    """Legit planning prose (no copy) must NOT trip, even when long."""
    legit = ("The user wants me to continue. Let me re-read the requirements: "
             "Keep and Reject should not be based on git. Only keep and reject, "
             "no undo. Let me start by exploring the project structure. I need to "
             "read accept.py, the fs tools, and the webapp api surface. Then I "
             "will design a carrier tracked change tracker. Let me read the "
             "current accept.py to understand the git based implementation.")
    assert not LoopGuard.detect_repeat(legit)
    long_legit = " ".join(
        f"Point {i}: consider the tradeoff between approach {i} and the "
        f"alternative of method {i} plus constraint {i}." for i in range(60))
    assert not LoopGuard.detect_repeat(long_legit)


def test_near_exact_drift_detected():
    drift = " ".join(
        [f"step {i}: create a change tracker class that maintains a pending "
         f"changes list with snapshot methods to restore" for i in range(8)])
    assert LoopGuard.detect_repeat(drift)


def test_short_intent_line_repeat_detected():
    """Regression: a *short* intent line echoed 3× (e.g. "Let me read the CSS."
    ×3) used to slip through both guards — it is too short for the n-gram check
    (n < min_total) and only counts as one turn, so the multi-turn guard never
    reached 3. detect_repeat must now catch a 3–10 word phrase appearing ≥ 3×.
    """
    short = "Let me read the CSS."
    assert LoopGuard.detect_repeat(" ".join([short] * 3)), "×3 should trip"
    assert LoopGuard.detect_repeat(" ".join([short] * 4)), "×4 should trip"
    # a *second* distinct short line also repeated should still trip
    assert LoopGuard.detect_repeat(
        " ".join(["Let me check the build output." for _ in range(3)]))


def test_short_line_only_twice_not_detected():
    """Two repetitions of a short line is normal (rephrase/clarify) — do not
    false-positive. The detector requires ≥ 3 occurrences."""
    assert not LoopGuard.detect_repeat("Let me read the CSS. Let me read the CSS.")
    assert not LoopGuard.detect_repeat(
        "Let me read the CSS now. Let me read the CSS again, focusing on the "
        "spacing rules for the composer.")


def test_multi_turn_no_action_loop():
    g = LoopGuard()
    plan = ("I'm going to create a ChangeTracker class and wire it into the "
            "dispatch layer. Let me start implementing this.")
    assert g.note_turn(False, plan) is None      # turn 1
    assert g.note_turn(False, plan) is None      # turn 2
    hit = g.note_turn(False, plan)               # turn 3
    assert hit is not None and hit["reason"] == "repeat"


def test_multi_turn_distinct_not_tripped():
    g = LoopGuard()
    assert g.note_turn(False, "Let me look at the config file first.") is None
    assert g.note_turn(False, "Now I need to check the test suite.") is None
    assert g.note_turn(False, "I will update the README next.") is None


def test_tool_call_resets():
    g = LoopGuard()
    plan = "same short plan"
    assert g.note_turn(False, plan) is None
    assert g.note_turn(True, "") is None          # tool call resets
    assert g.note_turn(False, plan) is None       # window restarts
    assert g.note_turn(False, plan) is None


def test_max_turns_bound():
    g = LoopGuard(max_turns=3)
    assert g.note_turn(False, "a totally different thought one") is None
    assert g.note_turn(False, "an entirely separate consideration two") is None
    assert g.note_turn(False, "yet another unrelated idea three") is None
    hit = g.note_turn(False, "final distinct thought four")
    assert hit is not None and hit["reason"] == "max_turns"


def test_reason_passthrough():
    g = LoopGuard()
    hit = g.note_turn(False, reason="repeat")
    assert hit["reason"] == "repeat"
    assert "repeating" in hit["detail"]


def test_graph_within_turn_cut(home):
    """A backend that streams a repeated paragraph (no tool call) must make the
    graph end that turn with a triage message, not loop forever."""
    from carrier.agent.graph import build_graph
    from carrier.core.permissions import Mode, PermissionRegistry
    from carrier.projects.create import CreateProjectSpec, create_project
    from carrier.tools.base import ToolContext, ToolRegistry
    from carrier.tools import fs, meta_tools
    import tempfile

    proj = create_project(CreateProjectSpec(
        name="lg", workspace=tempfile.mkdtemp(), allowed_apis=["pypi"]))
    reg = ToolRegistry()
    reg.add_many(fs.tools())
    reg.add_many(meta_tools.tools())

    para = ("I'm going to create a ChangeTracker class that maintains a pending "
            "changes list with methods to snapshot files before modification, "
            "record changes, and restore them on reject.")

    class _Backend:
        def __init__(self):
            self.stop_stream = False
            self.calls = 0
        async def chat_stream(self, messages, tools=None, on_delta=None, **k):
            self.calls += 1
            for _ in range(3):
                if on_delta:
                    r = on_delta({"reasoning": para}, None)
                    if inspect.isawaitable(r):
                        await r
                if self.stop_stream:
                    break
            return {"role": "assistant", "content": "", "reasoning": para * 3}

    ctx = type("C", (), {})()
    ctx.registry = reg
    ctx.backend = _Backend()
    ctx.tool_ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO,
                               session_id="s1", registry=PermissionRegistry(persistent=False))
    graph = build_graph(ctx)
    state = {"messages": [{"role": "user", "content": "implement it"}],
             "project_id": proj.id, "project_dir": proj.workspace,
             "mode": "semi-auto", "channel": "console", "session_id": "s1",
             "steer": ""}
    out = asyncio.run(graph.ainvoke(state, {"configurable": {"thread_id": "s1"}}))
    last = out["messages"][-1]
    content = last["content"] if isinstance(last, dict) else getattr(last, "content", "")
    assert "degenerating loop" in content
    # The graph cuts the loop and retries the SAME model ONCE with a
    # break-loop prompt (this fake loops again), then ends with the triage
    # message — so exactly 2 calls, never an infinite loop.
    assert ctx.backend.calls == 2


def test_graph_tool_call_unaffected(home):
    """A normal tool-calling turn must NOT trip the guard."""
    from carrier.agent.graph import build_graph
    from carrier.core.permissions import Mode, PermissionRegistry
    from carrier.projects.create import CreateProjectSpec, create_project
    from carrier.tools.base import ToolContext, ToolRegistry
    from carrier.tools import fs, meta_tools
    import tempfile
    import json as _j

    proj = create_project(CreateProjectSpec(
        name="lg2", workspace=tempfile.mkdtemp(), allowed_apis=["pypi"]))
    reg = ToolRegistry()
    reg.add_many(fs.tools())
    reg.add_many(meta_tools.tools())

    class _Backend:
        def __init__(self):
            self.stop_stream = False
            self.calls = 0
        def chat(self, messages, tools=None, **k):
            self.calls += 1
            if self.calls == 1:
                return {"role": "assistant", "tool_calls": [{
                    "id": "c1",
                    "function": {"name": "write_file",
                                 "arguments": _j.dumps({"path": "o.txt",
                                                        "content": "hi"})}}]}
            return {"role": "assistant", "content": "done"}

    ctx = type("C", (), {})()
    ctx.registry = reg
    ctx.backend = _Backend()
    ctx.tool_ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO,
                               session_id="s1", registry=PermissionRegistry(persistent=False))
    graph = build_graph(ctx)
    state = {"messages": [{"role": "user", "content": "write a file"}],
             "project_id": proj.id, "project_dir": proj.workspace,
             "mode": "semi-auto", "channel": "console", "session_id": "s1",
             "steer": ""}
    out = asyncio.run(graph.ainvoke(state, {"configurable": {"thread_id": "s1"}}))
    from pathlib import Path
    assert (Path(proj.workspace) / "o.txt").read_text() == "hi"
    last = out["messages"][-1]
    content = last["content"] if isinstance(last, dict) else getattr(last, "content", "")
    assert content == "done"


# ---------------------------------------------------------------------------
# Loop strikes: auto-avoid (switch to stronger model) + hard stop at 3.
# ---------------------------------------------------------------------------

def test_loop_strikes_roundtrip(home):
    """The per-project strike counter increments, resets, and survives reopen."""
    from carrier.core.state import StateStore
    from pathlib import Path

    st = StateStore(Path(str(home)) / "state" / "p-x" / "carrier.sqlite")
    assert st.loop_strikes() == 0
    assert st.inc_loop_strikes() == 1
    assert st.inc_loop_strikes() == 2
    # Simulates reopen of the same on-disk store.
    st2 = StateStore(Path(str(home)) / "state" / "p-x" / "carrier.sqlite")
    assert st2.loop_strikes() == 2
    st2.reset_loop_strikes()
    assert StateStore(Path(str(home)) / "state" / "p-x" / "carrier.sqlite")\
        .loop_strikes() == 0


def test_graph_emits_loop_degenerate(home):
    """A degenerated stream must emit a ``loop_degenerate`` run event."""
    from carrier.agent.graph import build_graph
    from carrier.core.permissions import Mode, PermissionRegistry
    from carrier.projects.create import CreateProjectSpec, create_project
    from carrier.tools.base import ToolContext, ToolRegistry
    from carrier.tools import fs, meta_tools
    import tempfile

    proj = create_project(CreateProjectSpec(
        name="lgd", workspace=tempfile.mkdtemp(), allowed_apis=["pypi"]))
    reg = ToolRegistry()
    reg.add_many(fs.tools())
    reg.add_many(meta_tools.tools())

    para = ("I'm going to create a ChangeTracker class that maintains a pending "
            "changes list with methods to snapshot files before modification, "
            "record changes, and restore them on reject.")

    class _Backend:
        def __init__(self):
            self.stop_stream = False
        async def chat_stream(self, messages, tools=None, on_delta=None, **k):
            for _ in range(4):
                if on_delta:
                    r = on_delta({"reasoning": para}, None)
                    if inspect.isawaitable(r):
                        await r
            return {"role": "assistant", "content": "", "reasoning": para * 4}

    ctx = type("C", (), {})()
    ctx.registry = reg
    ctx.backend = _Backend()
    ctx.tool_ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO,
                               session_id="s1", registry=PermissionRegistry(persistent=False))
    ctx.run_events = []
    graph = build_graph(ctx)
    state = {"messages": [{"role": "user", "content": "implement it"}],
             "project_id": proj.id, "project_dir": proj.workspace,
             "mode": "semi-auto", "channel": "console", "session_id": "s1",
             "steer": ""}
    out = asyncio.run(graph.ainvoke(state, {"configurable": {"thread_id": "s1"}}))
    kinds = [e.get("kind") for e in ctx.run_events]
    assert "loop_degenerate" in kinds
    last = out["messages"][-1]
    content = last["content"] if isinstance(last, dict) else getattr(last, "content", "")
    assert "degenerating loop" in content


def test_runner_keeps_project_model_on_strikes(home):
    """After prior degeneration the runner still uses the project's OWN model.

    carrier never escalates to a different model — loop recovery is done in-run
    by re-prompting the same model (see the graph), so the runner always
    resolves the project's configured model.
    """
    from unittest.mock import patch, MagicMock
    from carrier.core.permissions import Mode
    from carrier.agent.runner import AgentRunner
    from carrier.core.config import GlobalConfig
    from carrier.core.state import StateStore
    from pathlib import Path

    proj = MagicMock()
    proj.id = "p-esc"
    proj.name = "esc"
    proj.workspace = str(home)
    proj.model = "qwen3.8:27b"
    proj.device_id = "d"
    proj.mode_default = "directed"
    proj.evidence_mcp = False
    proj.self_dev = False

    store = StateStore(Path(str(home)) / "state" / "p-esc" / "carrier.sqlite")
    store.inc_loop_strikes()
    store.inc_loop_strikes()  # 2 prior strikes

    class _EchoBackend:
        def __init__(self):
            self.total_usage = 0
        def chat(self, messages, tools=None):
            last_user = next((m["content"] for m in reversed(messages)
                              if m.get("role") == "user"), "")
            return {"content": f"echo: {last_user}"}

    backend = _EchoBackend()
    cfg = GlobalConfig()
    registry = MagicMock()
    registry.schemas.return_value = []
    runner = AgentRunner(cfg, channels=MagicMock(),
                         registry=registry, stores={"p-esc": store})

    resolved = []

    def _resolve(model, device_id=None, constraints=None):
        resolved.append(model)
        return backend

    with patch("carrier.agent.runner.LLMBackend.resolve", side_effect=_resolve):
        async def go():
            sid = await runner.start_task(proj, "hello", Mode.DIRECTED, "console")
            await runner.result(sid)
        asyncio.run(go())

    # The run must have been resolved against the project's OWN model (no
    # escalation to a different model).
    assert resolved, "resolve was not called"
    assert resolved[-1] == "qwen3.8:27b", resolved
    # And a clean completion resets the counter.
    assert store.loop_strikes() == 0


def test_runner_resets_strikes_at_three(home):
    """The 3rd consecutive degeneration ends with a give-up and resets the cycle."""
    from unittest.mock import patch, MagicMock
    from carrier.core.permissions import Mode
    from carrier.agent.runner import AgentRunner
    from carrier.core.config import GlobalConfig
    from carrier.core.state import StateStore
    from pathlib import Path

    proj = MagicMock()
    proj.id = "p-stop"
    proj.name = "stop"
    proj.workspace = str(home)
    proj.model = "qwen3.8:27b"
    proj.device_id = "d"
    proj.mode_default = "directed"
    proj.evidence_mcp = False
    proj.self_dev = False

    store = StateStore(Path(str(home)) / "state" / "p-stop" / "carrier.sqlite")
    store.inc_loop_strikes()  # 1
    store.inc_loop_strikes()  # 2  -> this run will be the 3rd

    # A backend that degenerates: repeats a short line in the stream.
    class _DegenBackend:
        def __init__(self):
            self.stop_stream = False
            self.total_usage = 0
        async def chat_stream(self, messages, tools=None, on_delta=None, **k):
            line = "Let me think about how to approach this."
            for _ in range(4):
                if on_delta:
                    r = on_delta({"reasoning": line}, None)
                    if asyncio.iscoroutine(r):
                        await r
            return {"role": "assistant", "content": "", "reasoning": line * 4}

    from carrier.agent.graph import LoopGuard
    assert LoopGuard.detect_repeat(
        " ".join(["Let me think about how to approach this."] * 4))

    backend = _DegenBackend()
    cfg = GlobalConfig()
    registry = MagicMock()
    registry.schemas.return_value = []
    runner = AgentRunner(cfg, channels=MagicMock(),
                         registry=registry, stores={"p-stop": store})

    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(proj, "continue", Mode.DIRECTED, "console")
            return await runner.result(sid)
        rr = asyncio.run(go())

    # Third consecutive degeneration -> cycle resets to a fresh start (0).
    assert store.loop_strikes() == 0
    # And the user-facing final text is the firm give-up message.
    assert "Gave up" in rr.final or "3 times in a row" in rr.final


def test_graph_inrun_autoavoid_recovers(home):
    """The SAME model loops, then recovers after carrier's break-loop prompt.

    carrier never switches models — it retries the project's own model once
    with a prompt that nudges it out of the loop. If the retry acts or answers
    cleanly, the run recovers (NO loop-degenerate signal).
    """
    from carrier.agent.graph import build_graph
    from carrier.core.permissions import Mode, PermissionRegistry
    from carrier.projects.create import CreateProjectSpec, create_project
    from carrier.tools.base import ToolContext, ToolRegistry
    from carrier.tools import fs, meta_tools
    import tempfile

    proj = create_project(CreateProjectSpec(
        name="lgi", workspace=tempfile.mkdtemp(), allowed_apis=["pypi"]))
    reg = ToolRegistry()
    reg.add_many(fs.tools())
    reg.add_many(meta_tools.tools())

    # The SAME model: loops on the first call, then answers cleanly once the
    # break-loop prompt is present in the messages (retry).
    class _SameModel:
        def __init__(self):
            self.stop_stream = False
            self.model = "qwen3.8:27b"
            self.total_usage = 42
            self.calls: list = []
        async def chat_stream(self, messages, tools=None, on_delta=None, **k):
            self.calls.append(list(messages))
            blob = " ".join(str(m.get("content") or "") for m in messages)
            if "break the loop" in blob:  # the retry (break-loop prompt present)
                return {"role": "assistant", "content": "Recovered cleanly."}
            line = "Let me think about how to approach this."
            for _ in range(4):
                if on_delta:
                    r = on_delta({"reasoning": line}, None)
                    if inspect.isawaitable(r):
                        await r
            return {"role": "assistant", "content": "", "reasoning": line * 4}

    model = _SameModel()
    ctx = type("C", (), {})()
    ctx.registry = reg
    ctx.backend = model
    ctx.tool_ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO,
                               session_id="s1", registry=PermissionRegistry(persistent=False))
    ctx.run_events = []

    state = {"messages": [{"role": "user", "content": "implement it"}],
             "project_id": proj.id, "project_dir": proj.workspace,
             "mode": "semi-auto", "channel": "console", "session_id": "s1",
             "steer": ""}
    graph = build_graph(ctx)
    out = asyncio.run(
        graph.ainvoke(state, {"configurable": {"thread_id": "s1"}}))
    kinds = [e.get("kind") for e in ctx.run_events]
    # The model's loop was cut and retried on the SAME model, then recovered.
    assert "loop_degenerate" not in kinds, kinds
    assert "loop_autoavoid" in kinds, kinds
    # The retry used the SAME model (no model switch) — two calls total
    # (initial loop + the break-loop retry).
    assert len(model.calls) == 2, f"expected 2 calls (loop + retry), got {len(model.calls)}"
    # The auto-avoid event carries the cycled text AND the break-loop prompt so
    # the UI can show an expandable "what it cycled through + the prompt" block.
    aa = next(e for e in ctx.run_events if e.get("kind") == "loop_autoavoid")
    attempts = aa.get("attempts") or []
    assert attempts, "loop_autoavoid should carry the cycled attempts"
    assert any("approach this" in (a.get("text") or "") for a in attempts), attempts
    assert aa.get("prompt"), "loop_autoavoid should carry the break-loop prompt"
    assert "break the loop" in aa["prompt"].lower()
    last = out["messages"][-1]
    content = last["content"] if isinstance(last, dict) else getattr(last, "content", "")
    assert "Recovered cleanly." in content


def test_graph_degenerate_event_carries_attempts_and_resolution(home):
    """When the SAME model degenerates on the initial call AND on the
    break-loop retry, the loop_degenerate event must carry the cycled
    attempts, the break-loop prompt, and the resolution message, so the UI can
    expand it and it persists across a chat switch."""
    from carrier.agent.graph import build_graph
    from carrier.core.permissions import Mode, PermissionRegistry
    from carrier.projects.create import CreateProjectSpec, create_project
    from carrier.tools.base import ToolContext, ToolRegistry
    from carrier.tools import fs, meta_tools
    import inspect, tempfile

    proj = create_project(CreateProjectSpec(
        name="lga", workspace=tempfile.mkdtemp(), allowed_apis=["pypi"]))
    reg = ToolRegistry()
    reg.add_many(fs.tools())
    reg.add_many(meta_tools.tools())

    # The SAME model degenerates on BOTH the initial call and the break-loop
    # retry (it always loops). carrier never switches models, so both attempts
    # are recorded under the same model.
    class _LoopingModel:
        def __init__(self):
            self.stop_stream = False
            self.model = "qwen3.8:27b"
            self.total_usage = 0
            self.calls = 0
        async def chat_stream(self, messages, tools=None, on_delta=None, **k):
            self.calls += 1
            line = "Let me examine the relevant files."
            for _ in range(4):
                if on_delta:
                    r = on_delta({"reasoning": line}, None)
                    if inspect.isawaitable(r):
                        await r
            return {"role": "assistant", "content": "", "reasoning": line * 4}

    model = _LoopingModel()
    ctx = type("C", (), {})()
    ctx.registry = reg
    ctx.backend = model
    ctx.tool_ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO,
                               session_id="s2", registry=PermissionRegistry(persistent=False))
    ctx.run_events = []
    state = {"messages": [{"role": "user", "content": "implement it"}],
             "project_id": proj.id, "project_dir": proj.workspace,
             "mode": "semi-auto", "channel": "console", "session_id": "s2",
             "steer": ""}
    graph = build_graph(ctx)
    out = asyncio.run(
        graph.ainvoke(state, {"configurable": {"thread_id": "s2"}}))
    # The same model looped on the initial call AND the retry -> degenerate.
    assert model.calls == 2, f"expected 2 calls (loop + retry), got {model.calls}"
    lds = [e for e in ctx.run_events if e.get("kind") == "loop_degenerate"]
    assert lds, "expected a loop_degenerate event when the model keeps looping"
    ld = lds[-1]
    assert ld.get("attempts"), "loop_degenerate must carry the cycled attempts"
    assert ld.get("resolution"), "loop_degenerate must carry the resolution"
    # The break-loop prompt was sent (from the autoavoid event) and must be
    # visible on expand.
    aas = [e for e in ctx.run_events if e.get("kind") == "loop_autoavoid"]
    assert aas and aas[0].get("prompt"), "autoavoid event must carry the prompt"
    # The resolution is also the assistant message (the chat's final turn).
    last = out["messages"][-1]
    content = last["content"] if isinstance(last, dict) else getattr(last, "content", "")
    assert ld["resolution"] in content or content.strip()


# ---------------------------------------------------------------------------
# Trailing-intent nudge: model announces next step and stops → nudge it to act
# ---------------------------------------------------------------------------

def test_graph_trailing_intent_nudge(home):
    """A run that ends on an intent announcement ("Now let me look at the
    config…") with no tool call must be nudged once to actually act, instead
    of quietly terminating mid-task.
    """
    from carrier.agent.graph import build_graph
    from carrier.core.permissions import Mode, PermissionRegistry
    from carrier.projects.create import CreateProjectSpec, create_project
    from carrier.tools.base import ToolContext, ToolRegistry
    from carrier.tools import fs, meta_tools
    import tempfile
    import json as _j

    proj = create_project(CreateProjectSpec(
        name="tn", workspace=tempfile.mkdtemp(), allowed_apis=["pypi"]))
    reg = ToolRegistry()
    reg.add_many(fs.tools())
    reg.add_many(meta_tools.tools())

    class _Backend:
        def __init__(self):
            self.calls = 0
        def chat(self, messages, tools=None, **k):
            self.calls += 1
            if self.calls == 1:
                # first turn: do some real work (a tool call)
                return {"role": "assistant", "tool_calls": [{
                    "id": "c1",
                    "function": {"name": "write_file",
                                 "arguments": _j.dumps({"path": "o.txt",
                                                        "content": "hi"})}}]}
            if self.calls == 2:
                # second turn: announce the next step and STOP (the bug)
                return {"role": "assistant", "content":
                        "Now let me look at the config to understand how "
                        "notifications are configured."}
            # after the nudge: actually finish
            return {"role": "assistant", "content":
                    "Done. I added the notification on chat finish."}

    ctx = type("C", (), {})()
    ctx.registry = reg
    ctx.backend = _Backend()
    ctx.tool_ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO,
                               session_id="s1", registry=PermissionRegistry(persistent=False))
    ctx.run_events = []
    graph = build_graph(ctx)
    state = {"messages": [{"role": "user", "content": "add notification on chat finish"}],
             "project_id": proj.id, "project_dir": proj.workspace,
             "mode": "semi-auto", "channel": "console", "session_id": "s1",
             "steer": ""}
    out = asyncio.run(graph.ainvoke(state, {"configurable": {"thread_id": "s1"}}))
    kinds = [e.get("kind") for e in ctx.run_events]
    # The trailing intent was caught and the model was nudged exactly once.
    assert "trailing_intent_nudge" in kinds, kinds
    assert kinds.count("trailing_intent_nudge") == 1, kinds
    # The run recovered and produced a real completion, not the intent line.
    last = out["messages"][-1]
    content = last["content"] if isinstance(last, dict) else getattr(last, "content", "")
    assert "Done. I added the notification" in content
    assert "Now let me look at the config" not in content


def test_graph_trailing_intent_does_not_fire_on_clean_finish(home):
    """A run that finishes with a genuine completion must NOT be nudged."""
    from carrier.agent.graph import build_graph
    from carrier.core.permissions import Mode, PermissionRegistry
    from carrier.projects.create import CreateProjectSpec, create_project
    from carrier.tools.base import ToolContext, ToolRegistry
    from carrier.tools import fs, meta_tools
    import tempfile
    import json as _j

    proj = create_project(CreateProjectSpec(
        name="tn2", workspace=tempfile.mkdtemp(), allowed_apis=["pypi"]))
    reg = ToolRegistry()
    reg.add_many(fs.tools())
    reg.add_many(meta_tools.tools())

    class _Backend:
        def __init__(self):
            self.calls = 0
        def chat(self, messages, tools=None, **k):
            self.calls += 1
            if self.calls == 1:
                return {"role": "assistant", "tool_calls": [{
                    "id": "c1",
                    "function": {"name": "write_file",
                                 "arguments": _j.dumps({"path": "o.txt",
                                                        "content": "hi"})}}]}
            return {"role": "assistant", "content":
                    "Done. I added the notification on chat finish."}

    ctx = type("C", (), {})()
    ctx.registry = reg
    ctx.backend = _Backend()
    ctx.tool_ctx = ToolContext(project=proj, mode=Mode.SEMI_AUTO,
                               session_id="s1", registry=PermissionRegistry(persistent=False))
    ctx.run_events = []
    graph = build_graph(ctx)
    state = {"messages": [{"role": "user", "content": "add notification on chat finish"}],
             "project_id": proj.id, "project_dir": proj.workspace,
             "mode": "semi-auto", "channel": "console", "session_id": "s1",
             "steer": ""}
    out = asyncio.run(graph.ainvoke(state, {"configurable": {"thread_id": "s1"}}))
    kinds = [e.get("kind") for e in ctx.run_events]
    assert "trailing_intent_nudge" not in kinds, kinds
    last = out["messages"][-1]
    content = last["content"] if isinstance(last, dict) else getattr(last, "content", "")
    assert "Done. I added the notification" in content
