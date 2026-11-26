"""Device registry: which machines can run inference / KV caches (ledger: ``carrier.models``, ``carrier_device``).

A device registers with its id, capabilities, and reachable model endpoints.
The router prefers a device hosting a project's workspace, then any idle
backend serving the requested model.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .config import carrier_home, load_yaml, save_yaml


def _path():
    return carrier_home() / "devices.yaml"


@dataclass
class Device:
    id: str
    label: str = ""
    address: str = ""                     # host:port of the carrier-device sidecar
    models: list[str] = field(default_factory=list)
    endpoints: dict[str, str] = field(default_factory=dict)   # model -> base url
    vision: list[str] = field(default_factory=list)           # vision-capable models
    kv_backend: str = "none"                # "llama-server" | "context-snapshot" | "none"
    last_seen: float = field(default_factory=time.time)
    status: str = "offline"                 # online | offline

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "label": self.label, "address": self.address,
            "models": self.models, "endpoints": self.endpoints,
            "vision": self.vision, "kv_backend": self.kv_backend,
            "last_seen": self.last_seen, "status": self.status,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Device":
        return cls(**{k: d[k] for k in d if k in cls.__dataclass_fields__})


def _load() -> list[Device]:
    data = load_yaml(_path(), {"devices": []})
    return [Device.from_dict(d) for d in data.get("devices", [])]


def _save(devices: list[Device]) -> None:
    save_yaml(_path(), {"devices": [d.to_dict() for d in devices]})


def upsert_device(dev: Device) -> None:
    devices = _load()
    for i, d in enumerate(devices):
        if d.id == dev.id:
            devices[i] = dev
            break
    else:
        devices.append(dev)
    _save(devices)


def mark_seen(device_id: str) -> None:
    devices = _load()
    for d in devices:
        if d.id == device_id:
            d.last_seen = time.time()
            d.status = "online"
    _save(devices)


def all_devices() -> list[Device]:
    return _load()


def pick_device(model: str, prefer_id: str | None = None) -> Device | None:
    """Router: prefer ``prefer_id`` if it serves the model, else any online device."""
    online = [d for d in _load() if model in d.models or d.endpoints]
    if prefer_id:
        for d in online:
            if d.id == prefer_id:
                return d
    for d in online:
        if model in d.models:
            return d
    return online[0] if online else None
