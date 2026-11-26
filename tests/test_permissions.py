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
    assert decide(Mode.DIRECTED, Risk.READ, target="/etc/secret") == Decision.ALLOW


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
    assert decide(Mode.DIRECTED, Risk.EXEC,
                  target="sandbox:web", allow_sandbox_exec=True) == Decision.ALLOW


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
    assert Mode("proactive") is Mode.PROACTIVE
