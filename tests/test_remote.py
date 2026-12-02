"""Tests for the remote (SSH) project transport + tool wiring.

These tests do NOT open a real ssh connection. They exercise:
- RemoteConfig (target, base_args, from_dict round-trip)
- ssh_argv / remote_resolve / _dirname
- the permission gate (remote treated EXACTLY like local: workspace = project
  home for file ops; command exec gated like local-exec under ``ssh-local``)
- the tool dispatch path (a remote project routes fs/exec to the ssh branch)
- the webapp API (remote in create/patch, test-connection endpoint)
"""

from __future__ import annotations

import pytest

from carrier.core.remote import (RemoteConfig, RemoteError, RemoteTransport,
                                 _dirname, remote_resolve, ssh_argv)
from carrier.core.permissions import (Decision, Mode, PermissionRegistry, Risk,
                                      decide)
from carrier.projects.manager import ProjectConfig


# ── RemoteConfig ──────────────────────────────────────────────────────────────

def test_remote_config_target():
    rc = RemoteConfig(enabled=True, host="example.com", user="io")
    assert rc.target == "io@example.com"
    rc2 = RemoteConfig(enabled=True, host="example.com")
    assert rc2.target == "example.com"
    rc3 = RemoteConfig(enabled=True, host="example.com", ssh_config="myalias")
    assert rc3.target == "io@myalias" if rc3.user else "myalias"


def test_remote_config_base_args():
    rc = RemoteConfig(enabled=True, host="h", port=2222, identity_file="/k")
    args = rc._base_args()
    assert "-p" in args and "2222" in args
    assert "BatchMode=yes" in args
    assert "-i" in args and "/k" in args


def test_remote_config_from_dict_roundtrip():
    rc = RemoteConfig(enabled=True, host="h", user="u", port=2222,
                      remote_workspace="/ws", timeout=99)
    d = rc.to_dict()
    rc2 = RemoteConfig.from_dict(d)
    assert rc2 == rc
    assert RemoteConfig.from_dict(None) == RemoteConfig()
    assert RemoteConfig.from_dict({}) == RemoteConfig()


def test_ssh_argv():
    rc = RemoteConfig(enabled=True, host="h", user="u", remote_workspace="/ws")
    argv = ssh_argv(rc, "ls -la", "/ws")
    assert argv[0] == "ssh"
    assert "u@h" in argv
    assert argv[-1] == "cd /ws && ls -la"
    # no cwd
    argv2 = ssh_argv(rc, "echo hi")
    assert argv2[-1] == "echo hi"


def test_remote_resolve():
    rc = RemoteConfig(enabled=True, host="h", remote_workspace="/ws")
    assert remote_resolve(rc, "a/b.py") == "/ws/a/b.py"
    assert remote_resolve(rc, "/abs/path") == "/abs/path"
    assert remote_resolve(rc, "") == "/ws"


def test_dirname():
    assert _dirname("/a/b/c.txt") == "/a/b"
    assert _dirname("/c.txt") == "/"
    assert _dirname("c.txt") == "/"


def test_transport_requires_host():
    with pytest.raises(RemoteError):
        RemoteTransport(RemoteConfig(enabled=False, host=""))
    with pytest.raises(RemoteError):
        RemoteTransport(RemoteConfig(enabled=True, host=""))


# ── permission gate ───────────────────────────────────────────────────────────

def test_remote_write_inside_workspace_is_free():
    # Inside the remote workspace = project home → ALLOW (like local).
    assert decide(Mode.SEMI_AUTO, Risk.WRITE, target="/home/io/proj/a.py",
                  remote=True, remote_workspace="/home/io/proj") == Decision.ALLOW
    assert decide(Mode.SEMI_AUTO, Risk.DELETE, target="/home/io/proj/old.txt",
                  remote=True, remote_workspace="/home/io/proj") == Decision.ALLOW


def test_remote_write_outside_workspace_confirms():
    # Outside the remote workspace → CONFIRM (like a local outside-path write).
    assert decide(Mode.SEMI_AUTO, Risk.WRITE, target="/etc/passwd",
                  remote=True, remote_workspace="/home/io/proj") == Decision.CONFIRM
    assert decide(Mode.SEMI_AUTO, Risk.DELETE, target="/var/log/x",
                  remote=True, remote_workspace="/home/io/proj") == Decision.CONFIRM


def test_remote_exec_gated_like_local_exec():
    # Over SSH there is NO sandbox — every command runs directly on the remote
    # host. So remote exec is gated EXACTLY like local unsandboxed exec
    # (``local-exec``): CONFIRM in semi-auto, BLOCK in autonomous, until a
    # grant for the ``ssh-local`` scope exists.
    assert decide(Mode.SEMI_AUTO, Risk.EXEC, target="ssh-local",
                  remote=True, remote_workspace="/ws") == Decision.CONFIRM
    assert decide(Mode.AUTONOMOUS, Risk.EXEC, target="ssh-local",
                  remote=True, remote_workspace="/ws") == Decision.BLOCK
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("ssh-local", Risk.EXEC)
    assert decide(Mode.SEMI_AUTO, Risk.EXEC, target="ssh-local",
                  remote=True, remote_workspace="/ws", registry=reg) == Decision.ALLOW
    assert decide(Mode.AUTONOMOUS, Risk.EXEC, target="ssh-local",
                  remote=True, remote_workspace="/ws", registry=reg) == Decision.ALLOW


def test_remote_write_grant_allows():
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/etc", Risk.WRITE)
    assert decide(Mode.SEMI_AUTO, Risk.WRITE, target="/etc/passwd",
                  remote=True, remote_workspace="/home/io/proj", registry=reg) == Decision.ALLOW


def test_remote_denied_blocks():
    # A session denial of the ssh-local scope blocks remote exec.
    reg = PermissionRegistry(persistent=False)
    reg.deny("ssh-local")
    assert decide(Mode.SEMI_AUTO, Risk.EXEC, target="ssh-local",
                  remote=True, remote_workspace="/ws", registry=reg) == Decision.BLOCK


def test_remote_autonomous_blocks_outside_without_grant():
    # Autonomous: outside-workspace write is BLOCKED without a grant (like local).
    assert decide(Mode.AUTONOMOUS, Risk.WRITE, target="/etc/passwd",
                  remote=True, remote_workspace="/home/io/proj") == Decision.BLOCK
    reg = PermissionRegistry(persistent=False)
    reg.add_grant("/etc", Risk.WRITE)
    assert decide(Mode.AUTONOMOUS, Risk.WRITE, target="/etc/passwd",
                  remote=True, remote_workspace="/home/io/proj", registry=reg) == Decision.ALLOW


def test_local_ops_unaffected_by_remote_flag():
    # A non-remote project: write outside the project still confirms (unchanged).
    assert decide(Mode.SEMI_AUTO, Risk.WRITE, target="/outside", remote=False) == Decision.CONFIRM
    # Inside the project dir: allowed (unchanged).
    assert decide(Mode.SEMI_AUTO, Risk.WRITE, target="/proj/f.py",
                  project_dir="/proj", remote=False) == Decision.ALLOW


# ── tool dispatch (remote project routes to ssh branch) ───────────────────────

def _remote_project(tmp_path) -> ProjectConfig:
    return ProjectConfig(
        id="remote-test", name="remote-test",
        workspace=str(tmp_path),
        remote={"enabled": True, "host": "example.com", "user": "io",
                "remote_workspace": "/home/io/proj"},
    )


def _local_project(tmp_path) -> ProjectConfig:
    return ProjectConfig(id="local-test", name="local-test", workspace=str(tmp_path))


def test_project_remote_config_property(tmp_path):
    rp = _remote_project(tmp_path)
    assert rp.remote_config is not None
    assert rp.remote_config.target == "io@example.com"
    lp = _local_project(tmp_path)
    assert lp.remote_config is None


def test_fs_read_routes_remote(monkeypatch, tmp_path):
    """read_file on a remote project must call the remote transport, not local."""
    import carrier.tools.fs as fs
    rp = _remote_project(tmp_path)
    calls = {}

    class FakeT:
        def __init__(self, cfg):
            pass
        def is_file(self, p):
            return True
        def read(self, p):
            calls["read"] = p
            return b"line1\nline2\n"

    monkeypatch.setattr(fs, "RemoteTransport", FakeT)
    from carrier.tools.base import ToolContext
    from carrier.core.permissions import Mode
    ctx = ToolContext(project=rp, mode=Mode.SEMI_AUTO, session_id="s")
    res = fs.read_file({"path": "a.py"}, ctx)
    assert res.ok
    assert res.data["content"] == "line1\nline2\n"
    assert calls["read"] == "/home/io/proj/a.py"


def test_fs_write_routes_remote(monkeypatch, tmp_path):
    import carrier.tools.fs as fs
    rp = _remote_project(tmp_path)

    class FakeT:
        def __init__(self, cfg):
            pass
        def is_file(self, p):
            return False
        def write(self, p, data):
            pass
        def stat(self, p):
            return {"size": 5, "mtime": 0, "is_file": True, "is_dir": False}

    monkeypatch.setattr(fs, "RemoteTransport", FakeT)
    from carrier.tools.base import ToolContext
    from carrier.core.permissions import Mode
    ctx = ToolContext(project=rp, mode=Mode.SEMI_AUTO, session_id="s")
    res = fs.write_file({"path": "a.py", "content": "hello"}, ctx)
    assert res.ok
    assert res.data["bytes"] == 5


def test_local_project_uses_local_fs(tmp_path):
    """A non-remote project must still use the local filesystem path."""
    import carrier.tools.fs as fs
    lp = _local_project(tmp_path)
    from carrier.tools.base import ToolContext
    from carrier.core.permissions import Mode
    ctx = ToolContext(project=lp, mode=Mode.SEMI_AUTO, session_id="s")
    # write a real local file
    res = fs.write_file({"path": "hello.txt", "content": "local content"}, ctx)
    assert res.ok
    assert (tmp_path / "hello.txt").read_text() == "local content"
    # read it back
    res2 = fs.read_file({"path": "hello.txt"}, ctx)
    assert res2.ok and res2.data["content"] == "local content"


# ── webapp API ────────────────────────────────────────────────────────────────

def test_webapp_remote_patch_and_test(home):
    from fastapi.testclient import TestClient
    from carrier.webapp import create_web_app
    from carrier.projects.manager import register

    # register a project with a remote
    p = ProjectConfig(id="web-remote", name="web-remote",
                      workspace=str(home / "ws"),
                      remote={"enabled": True, "host": "example.com",
                              "user": "io", "remote_workspace": "/ws"})
    register(p)
    app = create_web_app()
    with TestClient(app) as client:
        # patch remote
        r = client.patch("/api/projects/web-remote",
                         json={"remote": {"enabled": True, "host": "newhost",
                                          "user": "u2", "remote_workspace": "/x"}})
        assert r.status_code == 200
        assert r.json()["remote"]["host"] == "newhost"

        # test-connection endpoint (will fail to connect, but returns ok:false)
        r2 = client.post("/api/projects/web-remote/remote/test")
        assert r2.status_code == 200
        body = r2.json()
        assert "ok" in body and "target" in body


def test_webapp_create_with_remote(home):
    from fastapi.testclient import TestClient
    from carrier.webapp import create_web_app
    app = create_web_app()
    with TestClient(app) as client:
        r = client.post("/api/projects", json={
            "name": "created-remote", "workspace": str(home / "cr"),
            "remote": {"enabled": True, "host": "h", "user": "u",
                       "remote_workspace": "/ws"},
        })
        assert r.status_code == 200, r.text
        assert r.json()["remote"]["host"] == "h"
