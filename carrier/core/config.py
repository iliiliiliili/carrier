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
    default_mode: str = "directed"
    # Default model used when a project does not pin one (and no env override)
    default_model: str = "qwen3.8:27b"
    # Notification fan-out
    notify_channels: list[str] = field(default_factory=lambda: ["console"])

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
        return cfg

    def ensure_dirs(self) -> None:
        (self.home / "state").mkdir(parents=True, exist_ok=True)


def load_yaml(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    return yaml.safe_load(path.read_text()) or default


def save_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
