"""systemd user service management for the carrier web UI (ledger: ``carrier_web``).

``carrier setup web`` installs a *user* systemd unit (``carrier-web.service``)
that keeps the web interface running at all times (survives logout via
``loginctl enable-linger io`` and reconnects after reboot). This module is
deliberately transport-agnostic: it renders the unit file to a string
(``build_unit``), writes it under ``~/.config/systemd/user/``, and drives
``systemctl --user`` via :mod:`subprocess` — so it is easy to unit-test by
monkeypatching :func:`_run` and :func:`unit_path`.

Unit layout (user scope, no root required):
- WorkingDirectory = the carrier repo (so relative worker paths resolve)
- ExecStart = ``<repo>/.venv/bin/carrier web --host <host> --port <port>``
  (falls back to the interpreter + ``-m carrier.cli`` when no venv bin is
  present, e.g. a bare source checkout)
- Restart=on-failure so a crash does not kill the UI
- JournalStdout so logs land in ``journalctl --user -u carrier-web``
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import typer

UNIT_NAME = "carrier-web.service"


def repo_root() -> Path:
    """The repo directory (parent of the ``carrier`` package)."""
    return Path(os.path.dirname(os.path.realpath(__file__))).parent


def venv_exec(repo: Path | None = None) -> Path:
    """The ``carrier`` console-script inside the project venv, if present.

    Falls back to the interpreter currently running us when there is no
    venv bin (e.g. a bare source checkout run with ``python -m carrier.cli``).
    """
    import sys
    repo = repo or repo_root()
    exe = repo / ".venv" / "bin" / "carrier"
    if exe.exists():
        return exe
    return Path(sys.executable) if sys.executable else Path("python3")


def unit_path() -> Path:
    """Where the user unit file is written."""
    d = Path.home() / ".config" / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    return d / UNIT_NAME


def build_unit(host: str = "127.0.0.1", port: int = 8321,
               repo: Path | None = None) -> str:
    """Render the ``carrier-web.service`` unit file body."""
    repo = repo or repo_root()
    exe = venv_exec(repo)
    # prefer the venv console script; otherwise drive the module directly
    if exe.name == "carrier":
        cmd = f"{exe} web --host {host} --port {port}"
    else:
        cmd = f"{exe} -m carrier.cli web --host {host} --port {port}"
    return f"""[Unit]
Description=carrier web UI
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={repo}
ExecStart={cmd}
Restart=on-failure
RestartSec=2
Environment=PYTHONUNBUFFERED=1
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
"""


def _run(args: list[str]) -> int:
    """Run a systemctl command, streaming output to the console."""
    proc = subprocess.run(args, text=True, capture_output=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    for line in out.splitlines():
        typer.echo("  " + line)
    return proc.returncode


def install(host: str, port: int, repo: Path | None = None) -> Path:
    """Write the unit, reload the user manager, and enable the service."""
    p = unit_path()
    p.write_text(build_unit(host, port, repo))
    _run(["systemctl", "--user", "daemon-reload"])
    _run(["systemctl", "--user", "enable", UNIT_NAME])
    return p


def start_now(host: str, port: int) -> None:
    """Start the service; restart if already active so new config applies."""
    running, _ = status()
    if running:
        typer.echo(f"  service already active on :{port} — restarting to apply config")
        _run(["systemctl", "--user", "restart", UNIT_NAME])
    else:
        _run(["systemctl", "--user", "start", UNIT_NAME])


def stop() -> None:
    _run(["systemctl", "--user", "stop", UNIT_NAME])


def uninstall() -> None:
    """Stop, disable, and remove the unit file."""
    _run(["systemctl", "--user", "stop", UNIT_NAME])
    _run(["systemctl", "--user", "disable", UNIT_NAME])
    _run(["systemctl", "--user", "daemon-reload"])
    p = unit_path()
    if p.exists():
        p.unlink()


def status() -> tuple[bool, str]:
    """Return ``(active, detail)`` for the user service."""
    if not unit_path().exists():
        return False, "not installed"
    try:
        proc = subprocess.run(["systemctl", "--user", "status", UNIT_NAME],
                             text=True, capture_output=True)
    except FileNotFoundError:
        return False, "systemctl not available"
    text = (proc.stdout or "") + (proc.stderr or "")
    active = "active (running)" in text
    # detail = the "Active: ..." line when present, else a simple label
    detail = next((ln.strip().lstrip("•").strip() for ln in text.splitlines()
                   if ln.strip().startswith("Active:")),
                  "active" if active else "inactive")
    detail = detail[len("Active:"):].strip() or detail
    return active, detail


def port_in_use(host: str, port: int) -> bool:
    """True if something is already listening on ``host:port``.

    Lets ``carrier setup web`` give a clear "port busy" message instead of
    letting the service crash-loop on a bind failure.
    """
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def print_hints(host: str, port: int) -> None:
    typer.secho(f"\n  web UI → http://{host}:{port}", fg=typer.colors.CYAN)
    typer.echo("  manage   → carrier setup web          (re-run to reinstall)")
    typer.echo(f"  logs     → journalctl --user -u {UNIT_NAME} -f")
    typer.echo("  status   → systemctl --user status carrier-web")
    typer.echo("  linger   → loginctl enable-linger      (keep it up after logout)")
