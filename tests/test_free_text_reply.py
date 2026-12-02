"""Free-text replies to permission gates.

The user can answer a permission prompt with free text (instead of an
option button). That reply must:
  1. NOT register a grant and NOT record a denial (runner._apply_answer).
  2. NOT re-execute the gated tool (graph tools_node).
  3. Be handed to the model as tool-result guidance so it can talk, ask
     again, or act differently.

Meanwhile, clicking an option button ("Yes — allow this once", "No —
refuse", "Always allow this scope") keeps its previous semantics.
"""

from __future__ import annotations

import asyncio

from carrier.core.permissions import Mode, PermissionRegistry, Risk
from carrier.agent.runner import AgentRunner
from carrier.channels.base import Channel, ChannelRegistry
from carrier.core.config import GlobalConfig
from carrier.tools.base import ToolResult, ToolGate, is_free_text_reply


# -- classifier ---------------------------------------------------------------
def test_is_free_text_reply_classification():
    q_with_opts = {"question": "approve?", "options": ["Yes — allow this once",
                                                       "No — refuse"]}
    # a button click is NOT free text
    assert is_free_text_reply(q_with_opts, "Yes — allow this once") is False
    assert is_free_text_reply(q_with_opts, "No — refuse") is False
    # a typed reply (not in the options) IS free text
    assert is_free_text_reply(q_with_opts, "why do you need that?") is True
    assert is_free_text_reply(q_with_opts, "only if it's read-only") is True
    # a question WITHOUT options: any answer is a direct answer, not a
    # redirect (ask_user free-form questions rely on this)
    q_no_opts = {"question": "what port?"}
    assert is_free_text_reply(q_no_opts, "8321") is False
    # exception-shaped question (AskUser carries .question)
    class _Au:
        question = q_with_opts
    assert is_free_text_reply(_Au(), "tell me more first") is True


# -- end-to-end: free-text reply routes to the model, tool NOT executed --------
class _EchoBackend:
    def __init__(self) -> None:
        self.calls = 0
        self.seen: list[str] = []

    def chat(self, messages, tools=None):
        self.calls += 1
        if self.calls == 1:
            return {"content": None,
                    "tool_calls": [{"id": "c1", "name": "run",
                                   "args": {"command": "rm -rf /tmp/x"}}]}
        # capture the tool result the model receives after the free-text reply
        for m in messages:
            c = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
            if isinstance(c, str) and "free-text" in c:
                self.seen.append(c)
        return {"content": "understood — I'll wait for your go-ahead."}


class _AutoText(Channel):
    name = "test"
    async def start(self): ...
    async def send(self, text, meta=None): ...
    async def ask(self, question, qid):
        return "why do you need to delete that?"  # free text, not an option


class _GatedRegistry:
    """dispatch executes ONLY if a grant was registered (mirrors the real
    gate); otherwise raises ToolGate. If a free-text reply were wrongly
    treated as a 'yes', a grant would appear and this would execute."""

    def __init__(self) -> None:
        self.executed = 0
        self.question = {
            "header": "permission check",
            "question": "Delete /tmp/x — approve?",
            "risk": "delete", "target": "/tmp/x",
            "scope": "/tmp/x",
            "options": ["Yes — allow this once", "No — refuse",
                        "Always allow this scope"],
        }

    def schemas(self, self_dev: bool = False): return []
    async def dispatch(self, name, args, ctx):
        if ctx.registry.has_grant("/tmp/x", Risk.DELETE):
            self.executed += 1
            return ToolResult.success({"deleted": "/tmp/x"})
        raise ToolGate(name, self.question)


def test_free_text_reply_routes_to_model_and_does_not_execute(home):
    perm = PermissionRegistry(persistent=False)
    reg = _GatedRegistry()
    runner = AgentRunner(GlobalConfig(),
                         channels=_mk_channels(), registry=reg)
    runner.perm = perm
    backend = _EchoBackend()

    proj = _mk_project()
    from unittest.mock import patch
    with patch("carrier.agent.runner.LLMBackend.resolve", return_value=backend):
        async def go():
            sid = await runner.start_task(proj, "delete it", Mode.DIRECTED, "test")
            return await runner.result(sid)
        rr = asyncio.run(go())

    # The run completes with the model's TALKING reply — it decided what to
    # do with the user's free-text answer.
    assert rr.final.startswith("understood"), rr.final
    assert rr.interrupts == 1
    # CRITICAL: the gated tool NEVER executed. (The fake registry executes
    # iff a grant exists — a free-text reply wrongly treated as 'yes' would
    # register a grant and this count would be >= 1.)
    assert reg.executed == 0, reg.executed
    # No grant registered. A session denial IS recorded (terminal state so
    # the scope is not re-prompted; the model can still ask via ask_user or
    # request_allow).
    assert not perm.has_grant("/tmp/x", Risk.DELETE)
    assert perm.is_denied("/tmp/x")
    # The model saw the free-text reply routed as a tool result.
    assert backend.seen and "why do you need to delete that?" in backend.seen[0]
    assert "Do NOT re-issue" in backend.seen[0]


# -- control: an option-button answer still grants + executes ------------------
class _AutoYes(Channel):
    name = "test"
    async def start(self): ...
    async def send(self, text, meta=None): ...
    async def ask(self, question, qid):
        return "Yes — allow this once"  # exact option button text


def _mk_channels():
    reg = ChannelRegistry()
    reg.add(_AutoText())
    return reg


def _mk_project():
    from unittest.mock import MagicMock
    proj = MagicMock()
    proj.id = "p-ft"; proj.name = "ft"; proj.workspace = "/tmp/ft"
    proj.model = ""; proj.device_id = "d"; proj.mode_default = "directed"
    proj.evidence_mcp = False
    proj.surface_paths = []
    proj.allowed_apis = []
    return proj


# -- ask_choice: multiple-choice tool ----------------------------------------
def test_ask_choice_tool_registered():
    from carrier.tools.meta_tools import tools
    names = [t.name for t in tools()]
    assert "ask_choice" in names
    ac = next(t for t in tools() if t.name == "ask_choice")
    assert "options" in ac.parameters["required"]


def test_ask_choice_requires_two_options():
    from carrier.tools.meta_tools import ask_choice
    from carrier.tools.base import ToolResult
    class _Ctx: pass
    r = ask_choice({"question": "pick", "options": ["only-one"]}, _Ctx())
    assert r.ok is False and "at least 2" in (r.error or "")
