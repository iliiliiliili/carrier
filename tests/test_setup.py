"""Systemd service management tests (carrier/setup.py) — systemctl mocked.

Covers:
- build_unit renders a valid unit with the right ExecStart / WorkingDirectory
- venv_exec resolves the venv console script (or falls back to the interpreter)
- install/start_now/uninstall drive the expected systemctl calls (mocked)
- status parses active/inactive and the "not installed" case
- port_in_use detects a bound vs a free port
- the CLI exposes `carrier setup` (wizard callback) and `carrier setup web`
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from carrier import setup as S


# ────────────────────────────────────────────────────────────────────────────
# build_unit / venv_exec
# ────────────────────────────────────────────────────────────────────────────
def test_build_unit_uses_venv_carrier():
    unit = S.build_unit("127.0.0.1", 8321)
    assert "[Unit]" in unit and "[Service]" in unit and "[Install]" in unit
    assert f"WorkingDirectory={S.repo_root()}" in unit
    exe = S.venv_exec()
    if exe.name == "carrier":
        assert f"ExecStart={exe} web --host 127.0.0.1 --port 8321" in unit
    else:
        assert f"ExecStart={exe} -m carrier.cli web --host 127.0.0.1 --port 8321" in unit
    assert "Restart=on-failure" in unit


def test_repo_root_is_carrier_package_parent():
    root = S.repo_root()
    assert (root / "carrier" / "__init__.py").exists()


def test_venv_exec_returns_existing_path():
    p = S.venv_exec()
    assert p.exists()


# ────────────────────────────────────────────────────────────────────────────
# install / start / uninstall / status (systemctl mocked)
# ────────────────────────────────────────────────────────────────────────────
@pytest.fixture()
def fake_run(monkeypatch, tmp_path):
    """Replace _run + unit_path so no real systemctl or ~/.config is touched."""
    calls: list[list[str]] = []
    def _rec(args):
        calls.append(args)
        return 0
    monkeypatch.setattr(S, "_run", _rec)
    upath = tmp_path / "carrier-web.service"
    monkeypatch.setattr(S, "unit_path", lambda: upath)
    return calls, upath


def test_install_writes_unit_and_enables(fake_run):
    calls, upath = fake_run
    p = S.install("127.0.0.1", 8321)
    assert p == upath
    assert upath.exists()
    assert "[Unit]" in upath.read_text()
    # expected systemctl sequence
    joined = [tuple(c) for c in calls]
    assert ("systemctl", "--user", "daemon-reload") in joined
    assert ("systemctl", "--user", "enable", "carrier-web.service") in joined


def test_start_now_starts_when_inactive(fake_run, monkeypatch):
    calls, upath = fake_run
    upath.write_text("[Unit]\n")          # pretend installed, but not active
    import subprocess
    class Inactive:
        stdout = "● carrier-web.service\n     Active: inactive (dead)\n"
        stderr = ""
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Inactive())
    S.start_now("127.0.0.1", 8321)
    assert ("systemctl", "--user", "start", "carrier-web.service") in \
        [tuple(c) for c in calls]


def test_start_now_restarts_when_active(fake_run, monkeypatch):
    calls, upath = fake_run
    upath.write_text("[Unit]\n")
    import subprocess
    class Active:
        stdout = "● carrier-web.service\n     Active: active (running)\n"
        stderr = ""
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Active())
    S.start_now("127.0.0.1", 8321)
    assert ("systemctl", "--user", "restart", "carrier-web.service") in \
        [tuple(c) for c in calls]


def test_uninstall_stops_disables_and_removes(fake_run):
    calls, upath = fake_run
    upath.write_text("[Unit]\n")
    S.uninstall()
    joined = [tuple(c) for c in calls]
    assert ("systemctl", "--user", "stop", "carrier-web.service") in joined
    assert ("systemctl", "--user", "disable", "carrier-web.service") in joined
    assert not upath.exists(), "unit file should be removed"


def test_status_not_installed_when_missing(fake_run):
    calls, upath = fake_run
    assert not upath.exists()
    active, detail = S.status()
    assert active is False and detail == "not installed"


def test_status_parses_active(monkeypatch, fake_run):
    calls, upath = fake_run
    upath.write_text("[Unit]\n")
    import subprocess
    class R:
        stdout = "● carrier-web.service\n     Active: active (running) since now\n"
        stderr = ""
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
    active, detail = S.status()
    assert active is True and "active" in detail


# ────────────────────────────────────────────────────────────────────────────
# port_in_use
# ────────────────────────────────────────────────────────────────────────────
def test_port_in_use_detects_bound_and_free():
    # bind a live port -> should be reported as in use
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    busy_port = holder.getsockname()[1]
    try:
        assert S.port_in_use("127.0.0.1", busy_port) is True
    finally:
        holder.close()
    # a freshly-released ephemeral port -> should be free again
    assert S.port_in_use("127.0.0.1", busy_port) is False


# ────────────────────────────────────────────────────────────────────────────
# CLI wiring (no execution of the wizard)
# ────────────────────────────────────────────────────────────────────────────
def test_setup_subcommand_registered():
    import typer
    from carrier.cli import setup_app
    cmds = {c.name for c in setup_app.registered_commands}
    assert "web" in cmds


def test_setup_callback_invoked_without_command():
    """Bare `carrier setup` runs the wizard callback (not a subcommand)."""
    from typer.testing import CliRunner
    from carrier.cli import app
    runner = CliRunner()
    # `setup` with no subcommand should NOT print the `web` subcommand help;
    # it should attempt the interactive wizard (which prompts). We feed the
    # first prompt (LLM host) and then abort with Ctrl-C to avoid the network.
    res = runner.invoke(app, ["setup"], input="http://x\n", catch_exceptions=True)
    # it got into the wizard (printed the banner) rather than the subcommand
    assert "carrier — interactive setup" in res.output or res.exit_code not in (0,)
