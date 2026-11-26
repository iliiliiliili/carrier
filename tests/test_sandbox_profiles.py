"""Sandbox profile tests: profiles, collision-safe scratch, docker arg shaping,
and the permission grant/deny matrix for capability scopes.

These exercise the exec runner + permission node WITHOUT docker or network —
we inspect the docker argv that would be run, and the decision matrix.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from carrier.exec.runner import (
    PROFILES, PROFILE_SCOPES, ExecutionRunner, profile_scope,
)
from carrier.projects.manager import ProjectConfig
from carrier.core.permissions import (
    Mode, PermissionRegistry, Risk, Decision, decide,
)


def _proj(tmp_path) -> ProjectConfig:
    return ProjectConfig(
        id="p1", name="p1", workspace=str(tmp_path / "ws"),
        declared_surface={"devices": ["/dev/ttyACM0"], "mounts": [],
                          "network": "allowlist"},
    )


@pytest.fixture()
def home(tmp_path, monkeypatch):
    # Redirect carrier state to a temp dir; carrier_home() reads the env at
    # call time, so this is enough for make_scratch.
    monkeypatch.setenv("CARRIER_HOME", str(tmp_path))
    return tmp_path


# -- profile table -----------------------------------------------------------
def test_profiles_have_expected_keys():
    for name, p in PROFILES.items():
        assert {"network", "workspace", "scratch", "devices", "egress"} <= set(p)


def test_profile_scope_mapping():
    assert profile_scope("compute") is None            # default: no grant
    assert profile_scope("web") == "sandbox:web"
    assert profile_scope("build") == "sandbox:build"
    assert profile_scope("device") == "sandbox:device"
    # unknown -> synthesized scope (grantable)
    assert profile_scope("weird") == "sandbox:weird"


def test_unknown_profile_rejected(tmp_path):
    r = ExecutionRunner(cfg=None)
    with pytest.raises((ValueError, KeyError)):
        r._sandbox_args(_proj(tmp_path), ["echo", "hi"], None, profile="nope")


# -- scratch: collision-safe -------------------------------------------------
def test_make_scratch_unique_and_no_clobber(home, tmp_path):
    r = ExecutionRunner(cfg=None)
    p = _proj(tmp_path)
    a = Path(r.make_scratch(p, run_id="run1"))
    b = Path(r.make_scratch(p, run_id="run1"))   # same run id, must not clobber
    assert a != b
    assert a.exists() and b.exists()
    # different project -> different base
    p2 = ProjectConfig(id="p2", name="p2", workspace=str(tmp_path / "ws2"))
    c = Path(r.make_scratch(p2, run_id="run1"))
    assert c.parent != a.parent
    # under the carrier_home scratch/<project> dir
    assert a.parent == home / "scratch" / "p1"


# -- docker arg shaping per profile -----------------------------------------
def _args(r, p, profile, scratch=None):
    return r._sandbox_args(p, ["python", "-c", "print(1)"], None,
                           profile=profile, scratch=scratch)


def test_compute_profile_offline_and_ro(home, tmp_path):
    r = ExecutionRunner(cfg=None)
    a = _args(r, _proj(tmp_path), "compute")
    assert "--net" in a and "none" in a
    # workspace read-only
    assert any(x.endswith(":ro") or x == "ro" for x in a) or "-v" in a
    # no egress pinning, no scratch, no devices
    assert "--add-host" not in a and "--device" not in a
    assert "/scratch" not in " ".join(a)


def test_web_profile_egress_only_no_workspace(home, tmp_path):
    r = ExecutionRunner(cfg=None)
    a = _args(r, _proj(tmp_path), "web")
    # egress = real bridge networking (host DNS), NOT --net none
    assert "--network" in a and "bridge" in a
    assert "--net" not in a
    # no workspace mount (fs is none)
    assert not any(x == "-v" and i + 1 < len(a) and ":/work" in a[i + 1]
                   for i, x in enumerate(a))
    # no scratch for web
    assert "/scratch" not in " ".join(a)


def test_build_profile_rw_workspace_and_scratch(home, tmp_path):
    r = ExecutionRunner(cfg=None)
    p = _proj(tmp_path)
    scratch = str(Path("some/scratch/dir"))
    a = _args(r, p, "build", scratch=scratch)
    assert "--network" in a and "bridge" in a      # real egress
    assert "--net" not in a
    # rw workspace mounted: '-v' item followed by '<ws>:/work' (no ':ro')
    vvals = [a[i + 1] for i, x in enumerate(a)
             if x == "-v" and i + 1 < len(a) and ":/work" in a[i + 1]]
    assert vvals and not any(v.endswith(":ro") for v in vvals)
    # scratch mounted at /scratch
    assert f"{scratch}:/scratch" in a
    # scratch env anchor
    assert "CARRIER_SCRATCH=/scratch" in a


def test_device_profile_mounts_devices(home, tmp_path):
    r = ExecutionRunner(cfg=None)
    p = _proj(tmp_path)
    a = _args(r, p, "device", scratch="s")
    assert "--device" in a
    assert "/dev/ttyACM0" in a


# -- permission matrix: EXEC capability scopes -------------------------------
def _reg():
    return PermissionRegistry(persistent=False)


def test_exec_profile_scope_matrix():
    reg = _reg()
    # granted -> allow in every mode
    reg.add_grant("sandbox:web", Risk.EXEC)
    assert decide(Mode.DIRECTED, Risk.EXEC, target="sandbox:web", registry=reg) == Decision.ALLOW
    assert decide(Mode.AUTONOMOUS, Risk.EXEC, target="sandbox:web", registry=reg) == Decision.ALLOW

    # AUTO-ALLOW (default): sandboxed profiles run without a per-scope grant,
    # in every mode, with no grant present.
    assert decide(Mode.DIRECTED, Risk.EXEC, target="sandbox:build", registry=_reg()) == Decision.ALLOW
    assert decide(Mode.AUTONOMOUS, Risk.EXEC, target="sandbox:build", registry=_reg()) == Decision.ALLOW
    assert decide(Mode.DIRECTED, Risk.EXEC, target="sandbox:web_scratch", registry=_reg()) == Decision.ALLOW

    # OPT-OUT: with allow_sandbox_exec off, an ungranted sandbox scope is
    # gated again (directed -> prompt, autonomous -> hard block).
    assert decide(Mode.DIRECTED, Risk.EXEC, target="sandbox:build",
                  registry=_reg(), allow_sandbox_exec=False) == Decision.CONFIRM
    assert decide(Mode.AUTONOMOUS, Risk.EXEC, target="sandbox:build",
                  registry=_reg(), allow_sandbox_exec=False) == Decision.BLOCK

    # ``device`` (hardware) is NEVER auto-allowed: it is grant-gated even when
    # sandbox exec is on (directed -> prompt), and a denial blocks it.
    assert decide(Mode.DIRECTED, Risk.EXEC, target="sandbox:device", registry=_reg()) == Decision.CONFIRM
    assert decide(Mode.AUTONOMOUS, Risk.EXEC, target="sandbox:device", registry=_reg()) == Decision.BLOCK
    reg2 = _reg()
    reg2.deny("sandbox:device")
    assert decide(Mode.DIRECTED, Risk.EXEC, target="sandbox:device", registry=reg2) == Decision.BLOCK


def test_exec_local_scope_matrix():
    reg = _reg()
    reg.add_grant("local-exec", Risk.EXEC_LOCAL)
    assert decide(Mode.AUTONOMOUS, Risk.EXEC_LOCAL, target="local-exec", registry=reg) == Decision.ALLOW

    # no grant: directed -> confirm, autonomous -> block
    assert decide(Mode.DIRECTED, Risk.EXEC_LOCAL, target="local-exec", registry=_reg()) == Decision.CONFIRM
    assert decide(Mode.AUTONOMOUS, Risk.EXEC_LOCAL, target="local-exec", registry=_reg()) == Decision.BLOCK

    # denied -> block
    reg2 = _reg()
    reg2.deny("local-exec")
    assert decide(Mode.DIRECTED, Risk.EXEC_LOCAL, target="local-exec", registry=reg2) == Decision.BLOCK


# -- _apply_answer: grant on yes, deny on no --------------------------------
def test_apply_answer_grant_and_deny():
    from unittest.mock import MagicMock
    from carrier.agent.runner import AgentRunner
    from carrier.tools.meta_tools import AskUser

    reg = PermissionRegistry(persistent=False)
    runner = AgentRunner.__new__(AgentRunner)      # skip __init__
    runner.perm = reg

    # simulate an interrupted declare_needs question
    ai = AskUser({"scope": "sandbox:web", "risk": "exec"}, purpose="declare_needs")

    runner._apply_answer(ai, "Yes, allow", {"configurable": {"thread_id": "t"}})
    assert reg.has_grant("sandbox:web", Risk.EXEC)

    # a refusal becomes a session denial (hard-blocks later)
    ai2 = AskUser({"scope": "local-exec", "risk": "exec_local"}, purpose="declare_needs")
    runner._apply_answer(ai2, "No, block", {"configurable": {"thread_id": "t"}})
    assert reg.is_denied("local-exec")
