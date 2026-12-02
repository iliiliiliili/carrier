"""Runtime configuration for the carrier core.

Everything is file-based under ``~/.carrier`` (override with ``CARRIER_HOME``):

- ``config.yaml``   global settings (data dir, caps, defaults)
- ``projects.yaml`` project registry
- ``tokens.yaml``   device + project tokens
- ``state/<project>`` per-project SQLite (checkpoints, signal log, questions)
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


def carrier_home() -> Path:
    """Root of all carrier state. Defaults to ``~/.carrier``."""
    return Path(os.environ.get("CARRIER_HOME", str(Path.home() / ".carrier")))


@dataclass
class GlobalConfig:
    home: Path = field(default_factory=carrier_home)
    listen_host: str = "127.0.0.1"
    listen_port: int = 8321
    # KV cache policy (enforced on-device by carrier-device)
    kv_cache_cap_gib: float = 8.0
    # Default run mode when a task signal does not specify one
    default_mode: str = "semi-auto"
    # Default model used when a project does not pin one (and no env override)
    default_model: str = "qwen3.8:27b"
    # Notification fan-out
    notify_channels: list[str] = field(default_factory=lambda: ["console"])
    # WhatsApp channel (see carrier/channels/whatsapp.py). ``enabled`` gates
    # whether the channel is registered at all; ``target`` is the user's
    # (spare) number to send to; ``project_id`` is where inbound messages
    # become tasks.
    whatsapp_enabled: bool = False
    whatsapp_target: str = ""
    whatsapp_project_id: str | None = None
    whatsapp_password: str = ""

    @classmethod
    def load(cls) -> "GlobalConfig":
        home = carrier_home()
        path = home / "config.yaml"
        cfg = cls(home=home)
        if path.exists():
            data = yaml.safe_load(path.read_text()) or {}
            for key in (
                "listen_host",
                "listen_port",
                "kv_cache_cap_gib",
                "default_mode",
                "default_model",
                "notify_channels",
            ):
                if key in data:
                    setattr(cfg, key, data[key])
            wa = data.get("whatsapp") or {}
            if isinstance(wa, dict):
                cfg.whatsapp_enabled = bool(wa.get("enabled", False))
                cfg.whatsapp_target = str(wa.get("target", "") or "")
                cfg.whatsapp_project_id = wa.get("project_id") or None
                cfg.whatsapp_password = str(wa.get("password", "") or "")
        return cfg

    def ensure_dirs(self) -> None:
        (self.home / "state").mkdir(parents=True, exist_ok=True)


def load_yaml(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    return yaml.safe_load(path.read_text()) or default


def save_yaml(path: Path, data: dict) -> None:
    """Atomically persist ``data`` to ``path`` (write temp, then rename).

    A plain ``path.write_text`` tears the file if the process is killed
    mid-write — which is exactly what happens when the service is restarted
    (or SIGKILL'd) while ``mark_seen`` / a probe is writing devices.yaml.
    The reader would then hit a YAML parse error ("while scanning a simple
    key"). Writing to a sibling temp file and ``os.replace``-ing it over the
    target is atomic on POSIX: a crash leaves either the old complete file or
    the new complete file, never a torn one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    # Use a UNIQUE temp name per call: a fixed ``.tmp`` name is a race when
    # two threads save the same file concurrently (e.g. GET /api/devices
    # probes every device in parallel and each refresh_status() saves). With a
    # shared name, thread A's os.replace() removes the file thread B is about
    # to replace -> FileNotFoundError -> 500 -> the UI shows "0 devices".
    # mkstemp gives each writer its own file; os.replace is still atomic.
    import tempfile
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
