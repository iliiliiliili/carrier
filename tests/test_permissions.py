"""Tests for the permission gate (ledger: carrier.modes, carrier.permissions)."""

from __future__ import annotations

import pytest

from carrier.core.permissions import (
    Decision,
    Mode,
    PermissionRegistry,
    Risk,
    decide,
)


def test_read_always_allowed():
    # No project_dir supplied -> boundary unknown -> allow (bare decide call).
    assert decide(Mode.DIRECTED, Risk.READ, target="/etc/secret") == Decision.ALLOW


def test_read_inside_project_allowed():
    assert decide(Mode.DIRECTED, Risk.READ,
                  target="/proj/src/main.py", project_dir="/proj") == Decision.ALLOW


def test_read_outside_project_confirms_semi_auto():
    # Reading OUTSIDE the project dir now requires permission (ask-once-then-allow).
    assert decide(Mode.SEMI_AUTO, Risk.READ,
                  target="/etc/passwd", project_dir="/proj") == Decision.CONFIRM


def test_read_outside_project_confirms_directed():
    assert decide(Mode.DIRECTED, Risk.READ,
                  target="/etc/passwd", project_dir="/proj") == Decision.CONFIRM


def test_read_outside_project_blocks_autonomous():
    assert decide(Mode.AUTONOMOUS, Risk.READ,
                  target="/etc/passwd", project_dir="/proj") == Decision.BLOCK


def test_read_outside_project_grant_allows():
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/etc", Risk.READ)
    assert decide(Mode.SEMI_AUTO, Risk.READ,
                  target="/etc/passwd", project_dir="/proj",
                  registry=reg) == Decision.ALLOW


def test_read_outside_project_grant_is_risk_scoped():
    # A WRITE grant for the path must NOT satisfy a READ gate.
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/etc", Risk.WRITE)
    assert decide(Mode.SEMI_AUTO, Risk.READ,
                  target="/etc/passwd", project_dir="/proj",
                  registry=reg) == Decision.CONFIRM


def test_read_free_prefix_allowed():
    # A free-read prefix (e.g. the scratch dir) stays free even outside the project.
    assert decide(Mode.DIRECTED, Risk.READ,
                  target="/home/io/.carrier/scratch/proj1/out.txt",
                  project_dir="/proj",
                  free_read_prefixes=["/home/io/.carrier/scratch/proj1"]) == Decision.ALLOW


def test_read_outside_free_prefix_still_gated():
    # A different scratch project's dir is NOT free for this project.
    assert decide(Mode.DIRECTED, Risk.READ,
                  target="/home/io/.carrier/scratch/other/out.txt",
                  project_dir="/proj",
                  free_read_prefixes=["/home/io/.carrier/scratch/proj1"]) == Decision.CONFIRM


def test_write_inside_project_allowed():
    assert decide(Mode.DIRECTED, Risk.WRITE,
                  target="/proj/src/main.py", project_dir="/proj") == Decision.ALLOW


def test_write_outside_project_confirms_semi_auto():
    # semi-auto: the agent may ask the user (ask-once-then-allow)
    assert decide(Mode.SEMI_AUTO, Risk.WRITE,
                  target="/tmp/other/x.py", project_dir="/proj") == Decision.CONFIRM


def test_write_outside_project_blocks_autonomous():
    # autonomous: hard-block until a grant is obtained via request_allow
    assert decide(Mode.AUTONOMOUS, Risk.WRITE,
                  target="/tmp/other/x.py", project_dir="/proj") == Decision.BLOCK


def test_write_outside_with_grant_allowed():
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/tmp/other", Risk.WRITE)
    assert decide(Mode.DIRECTED, Risk.WRITE,
                  target="/tmp/other/x.py", project_dir="/proj", registry=reg) == Decision.ALLOW


def test_net_requires_allowlist():
    assert decide(Mode.AUTONOMOUS, Risk.NET,
                  target="pypi.org", allowlist=["pypi"]) == Decision.ALLOW
    assert decide(Mode.AUTONOMOUS, Risk.NET,
                  target="evil.example", allowlist=["pypi"]) == Decision.BLOCK


def test_net_grant_allows_non_allowlisted_host():
    """A user-granted host (risk net) is allowed even outside the allowlist,
    in any mode — mirroring ask-once-then-allow for other risk classes."""
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("support.travian.com", Risk.NET)
    assert decide(Mode.DIRECTED, Risk.NET,
                  target="support.travian.com", allowlist=["pypi"],
                  registry=reg) == Decision.ALLOW
    assert decide(Mode.AUTONOMOUS, Risk.NET,
                  target="support.travian.com", allowlist=["pypi"],
                  registry=reg) == Decision.ALLOW


def test_net_grant_subdomain_covered():
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("travian.com", Risk.NET)
    assert decide(Mode.AUTONOMOUS, Risk.NET,
                  target="support.travian.com", allowlist=["pypi"],
                  registry=reg) == Decision.ALLOW


def test_net_directed_confirms_when_not_allowlisted_or_granted():
    """DIRECTED/SEMI_AUTO: an un-allowlisted, un-granted host asks the user
    (CONFIRM) so it can be granted inline, rather than hard-blocking."""
    reg = PermissionRegistry(persistent=False)
    assert decide(Mode.DIRECTED, Risk.NET,
                  target="evil.example", allowlist=["pypi"],
                  registry=reg) == Decision.CONFIRM
    assert decide(Mode.SEMI_AUTO, Risk.NET,
                  target="evil.example", allowlist=["pypi"],
                  registry=reg) == Decision.CONFIRM


def test_net_denied_blocks():
    reg = PermissionRegistry(persistent=False)
    reg.deny("evil.example")
    assert decide(Mode.DIRECTED, Risk.NET,
                  target="evil.example", allowlist=["pypi"],
                  registry=reg) == Decision.BLOCK


def test_exec_local_within_surface_allowed():
    assert decide(Mode.AUTONOMOUS, Risk.EXEC_LOCAL,
                  target="/dev/ttyACM0", declared_surface=["/dev/ttyACM0"]) == Decision.ALLOW


def test_exec_local_outside_blocked_without_grant():
    assert decide(Mode.AUTONOMOUS, Risk.EXEC_LOCAL,
                  target="/dev/ttyS0", declared_surface=["/dev/ttyACM0"]) == Decision.BLOCK


def test_exec_local_outside_allowed_with_grant():
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/dev/ttyS0", Risk.EXEC_LOCAL)
    assert decide(Mode.AUTONOMOUS, Risk.EXEC_LOCAL,
                  target="/dev/ttyS0", declared_surface=["/dev/ttyACM0"],
                  registry=reg) == Decision.ALLOW


def test_delete_strict_override_confirms():
    reg = PermissionRegistry(persistent=False)
    reg.set_strict("delete", ["/proj/data"])
    assert decide(Mode.AUTONOMOUS, Risk.DELETE,
                  target="/proj/data/important.db", project_dir="/proj",
                  registry=reg) == Decision.CONFIRM


# -- mode semantics: cautious + proactive (the behaviour-mode dial) ----------
def test_cautious_reconfirms_granted_net_host():
    """CAUTIOUS: a previously granted host must CONFIRM again, not run silently."""
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("support.travian.com", Risk.NET)
    assert decide(Mode.CAUTIOUS, Risk.NET,
                  target="support.travian.com", allowlist=["pypi"],
                  registry=reg) == Decision.CONFIRM
    # ...but allowlisted (declared surface) hosts still run free
    assert decide(Mode.CAUTIOUS, Risk.NET,
                  target="pypi.org", allowlist=["pypi"],
                  registry=reg) == Decision.ALLOW


def test_cautious_reconfirms_granted_write_outside():
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/tmp/other", Risk.WRITE)
    assert decide(Mode.CAUTIOUS, Risk.WRITE,
                  target="/tmp/other/x.py", project_dir="/proj",
                  registry=reg) == Decision.CONFIRM
    # ...while directed still honors the grant
    assert decide(Mode.DIRECTED, Risk.WRITE,
                  target="/tmp/other/x.py", project_dir="/proj",
                  registry=reg) == Decision.ALLOW


def test_cautious_reconfirms_autoallowed_sandbox_exec():
    """CAUTIOUS: even auto-allowed sandboxed exec scopes confirm again."""
    assert decide(Mode.CAUTIOUS, Risk.EXEC,
                  target="sandbox:web", allow_sandbox_exec=True) == Decision.CONFIRM


def test_directed_confirms_sandbox_exec_but_grant_allows():
    """DIRECTED: sandboxed exec confirms (ask-once-then-allow); a grant allows it."""
    assert decide(Mode.DIRECTED, Risk.EXEC,
                  target="sandbox:web", allow_sandbox_exec=True) == Decision.CONFIRM
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("sandbox:web", Risk.EXEC)
    assert decide(Mode.DIRECTED, Risk.EXEC,
                  target="sandbox:web", allow_sandbox_exec=True, registry=reg) == Decision.ALLOW
    # default compute profile (no target) also confirms in directed
    assert decide(Mode.DIRECTED, Risk.EXEC, allow_sandbox_exec=True) == Decision.CONFIRM


def test_proactive_blocks_ungranted_like_autonomous():
    reg = PermissionRegistry(persistent=False)
    # ungranted outside-surface write: BLOCK (no mid-run prompts)
    assert decide(Mode.PROACTIVE, Risk.WRITE,
                  target="/tmp/other/x.py", project_dir="/proj",
                  registry=reg) == Decision.BLOCK
    # ungranted net host: BLOCK
    assert decide(Mode.PROACTIVE, Risk.NET,
                  target="evil.example", allowlist=["pypi"],
                  registry=reg) == Decision.BLOCK


def test_proactive_allows_granted_after_upfront_ask():
    """PROACTIVE: once the grant is obtained up front (request_allow), it runs."""
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/tmp/other", Risk.WRITE)
    reg.add_grant("support.travian.com", Risk.NET)
    assert decide(Mode.PROACTIVE, Risk.WRITE,
                  target="/tmp/other/x.py", project_dir="/proj",
                  registry=reg) == Decision.ALLOW
    assert decide(Mode.PROACTIVE, Risk.NET,
                  target="support.travian.com", allowlist=["pypi"],
                  registry=reg) == Decision.ALLOW


def test_mode_from_string():
    assert Mode("cautious") is Mode.CAUTIOUS


def test_one_shot_allow_consumed_once():
    """Regression: a "Yes — allow this once" answer to a target-without-scope
    gate (write/delete to an outside path) must allow that ONE re-dispatch,
    then require confirmation again — not be reported as "declined".

    The bug: _apply_answer registered nothing for a write gate (scope=None),
    so the re-dispatch re-raised ToolGate and the user's "yes" surfaced as
    "user declined to allow 'write_file'".
    """
    reg = PermissionRegistry(persistent=False)
    target = "/home/io/.carrier/config.yaml"
    # before the one-shot allow: CONFIRM (outside project dir)
    assert decide(Mode.DIRECTED, Risk.WRITE, target=target,
                  project_dir="/proj", registry=reg) == Decision.CONFIRM
    # user clicks "Yes — allow this once" -> runner records a one-shot allow
    reg.one_shot_allow(target, Risk.WRITE)
    # re-dispatch passes the gate exactly once
    assert decide(Mode.DIRECTED, Risk.WRITE, target=target,
                  project_dir="/proj", registry=reg) == Decision.ALLOW
    # ...and is consumed: the next call confirms again
    assert decide(Mode.DIRECTED, Risk.WRITE, target=target,
                  project_dir="/proj", registry=reg) == Decision.CONFIRM


def test_one_shot_allow_is_risk_scoped():
    """A one-shot allow for WRITE must not leak to DELETE on the same target."""
    reg = PermissionRegistry(persistent=False)
    target = "/home/io/.carrier/config.yaml"
    reg.one_shot_allow(target, Risk.WRITE)
    assert decide(Mode.DIRECTED, Risk.WRITE, target=target,
                  project_dir="/proj", registry=reg) == Decision.ALLOW
    assert decide(Mode.DIRECTED, Risk.DELETE, target=target,
                  project_dir="/proj", registry=reg) == Decision.CONFIRM


# -- folder-level permissions (request a folder once, not per file) ----------
def test_folder_read_grant_covers_files_under_it():
    """A READ grant on a FOLDER covers every file under it — so analyzing
    another project needs ONE request, not one per file."""
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/home/io/code/other-project", Risk.READ)
    # a file deep inside the folder is covered
    assert decide(Mode.SEMI_AUTO, Risk.READ,
                  target="/home/io/code/other-project/src/main.py",
                  project_dir="/proj", registry=reg) == Decision.ALLOW
    assert decide(Mode.AUTONOMOUS, Risk.READ,
                  target="/home/io/code/other-project/tests/test_x.py",
                  project_dir="/proj", registry=reg) == Decision.ALLOW


def test_folder_grant_does_not_cover_siblings_or_parent():
    """A folder grant is scoped to that folder — not its parent or siblings."""
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/home/io/code/other-project", Risk.READ)
    # a sibling project is NOT covered
    assert decide(Mode.SEMI_AUTO, Risk.READ,
                  target="/home/io/code/another-project/src/main.py",
                  project_dir="/proj", registry=reg) == Decision.CONFIRM
    # the parent dir itself is NOT covered (grant is on the child folder)
    assert decide(Mode.SEMI_AUTO, Risk.READ,
                  target="/home/io/code/secret.txt",
                  project_dir="/proj", registry=reg) == Decision.CONFIRM


def test_folder_grant_is_risk_scoped():
    """A READ grant on a folder must NOT satisfy a WRITE gate on the same path."""
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/home/io/code/other-project", Risk.READ)
    assert decide(Mode.SEMI_AUTO, Risk.READ,
                  target="/home/io/code/other-project/src/main.py",
                  project_dir="/proj", registry=reg) == Decision.ALLOW
    assert decide(Mode.SEMI_AUTO, Risk.WRITE,
                  target="/home/io/code/other-project/src/main.py",
                  project_dir="/proj", registry=reg) == Decision.CONFIRM


def test_request_allow_risks_list_question():
    """request_allow with a `risks` list produces a single clearly-labelled
    question carrying every requested risk."""
    from carrier.tools.meta_tools import request_allow, AskUser

    class _Ctx:
        pass

    with pytest.raises(AskUser) as exc:
        request_allow({"scope": "/home/io/code/other-project",
                       "purpose": "analyze another project",
                       "risks": ["read", "write"]}, _Ctx())
    q = exc.value.question
    assert q["scope"] == "/home/io/code/other-project"
    assert q["risks"] == ["read", "write"]
    # the question text names both operations clearly
    assert "read" in q["question"] and "write" in q["question"]


def test_request_allow_single_risk_defaults():
    """A single `risk` (legacy) still works and yields a one-element risks list."""
    from carrier.tools.meta_tools import request_allow, AskUser

    class _Ctx:
        pass

    with pytest.raises(AskUser) as exc:
        request_allow({"scope": "/tmp/proj-x", "purpose": "p",
                       "risk": "read"}, _Ctx())
    assert exc.value.question["risks"] == ["read"]


def test_apply_answer_multi_risk_grants_every_risk():
    """A 'yes' on a multi-risk request_allow grants EVERY requested risk on the
    folder — the user's single approval covers the whole request."""
    from carrier.agent.runner import AgentRunner

    reg = PermissionRegistry(persistent=False)
    runner = AgentRunner.__new__(AgentRunner)      # skip __init__
    runner.perm = reg

    q = {"scope": "/home/io/code/other-project",
         "risk": "read", "risks": ["read", "write"],
         "options": ["Yes, allow", "No"]}
    runner._apply_answer(q, "Yes, allow", {"configurable": {"thread_id": "t"}})

    # both risks are granted on the folder
    assert reg.has_grant("/home/io/code/other-project", Risk.READ)
    assert reg.has_grant("/home/io/code/other-project", Risk.WRITE)
    # and both now pass the gate for files under the folder
    assert decide(Mode.AUTONOMOUS, Risk.READ,
                  target="/home/io/code/other-project/src/main.py",
                  project_dir="/proj", registry=reg) == Decision.ALLOW
    assert decide(Mode.AUTONOMOUS, Risk.WRITE,
                  target="/home/io/code/other-project/src/main.py",
                  project_dir="/proj", registry=reg) == Decision.ALLOW


def test_apply_answer_multi_risk_deny_blocks_all():
    """A 'no' on a multi-risk request denies the scope (blocks every risk)."""
    from carrier.agent.runner import AgentRunner

    reg = PermissionRegistry(persistent=False)
    runner = AgentRunner.__new__(AgentRunner)
    runner.perm = reg

    q = {"scope": "/home/io/code/other-project",
         "risk": "read", "risks": ["read", "write"],
         "options": ["Yes, allow", "No"]}
    runner._apply_answer(q, "No", {"configurable": {"thread_id": "t"}})
    assert reg.is_denied("/home/io/code/other-project")
    assert decide(Mode.DIRECTED, Risk.READ,
                  target="/home/io/code/other-project/src/main.py",
                  project_dir="/proj", registry=reg) == Decision.BLOCK


def test_request_allow_schema_exposes_risks():
    """The request_allow tool schema advertises the `risks` list and folder scopes."""
    from carrier.tools.meta_tools import tools

    ra = next(t for t in tools() if t.name == "request_allow")
    assert "risks" in ra.parameters["properties"]
    assert "FOLDER" in ra.description.upper()
    assert Mode("proactive") is Mode.PROACTIVE
