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


# ── tag vocabularies (ordered low→high) ──────────────────────────────────────
# speed:    how fast the device is (throughput / latency)
# cost:     what running on it costs you
# privacy:  how exposed your data is on it
SPEED_LEVELS = ["slow", "normal", "fast"]
COST_LEVELS = ["none", "low", "medium", "high"]
PRIVACY_LEVELS = ["safe", "normal", "risky", "public"]
GPU_LEVELS = ["none", "shared", "dedicated"]

SPEED_ORDER = {v: i for i, v in enumerate(SPEED_LEVELS)}
COST_ORDER = {v: i for i, v in enumerate(COST_LEVELS)}
PRIVACY_ORDER = {v: i for i, v in enumerate(PRIVACY_LEVELS)}
GPU_ORDER = {v: i for i, v in enumerate(GPU_LEVELS)}


@dataclass
class Device:
    id: str
    label: str = ""
    address: str = ""                     # host:port of the carrier-device sidecar
    models: list[str] = field(default_factory=list)
    endpoints: dict[str, str] = field(default_factory=dict)   # model -> base url
    vision: list[str] = field(default_factory=list)           # vision-capable models
    kv_backend: str = "none"                # "llama-server" | "context-snapshot" | "none"
    parallel: int = 1                       # max concurrent requests carrier may send to this endpoint
    last_seen: float = field(default_factory=time.time)
    status: str = "offline"                 # online | offline
    # ── tags (used by project device-constraints) ────────────────────────────
    speed: str = "normal"                   # slow | normal | fast
    cost: str = "none"                      # none | low | medium | high
    privacy: str = "normal"                 # safe | normal | risky | public
    region: str = ""                        # data residency, e.g. "eu", "us" ("" = unknown)
    gpu: str = "none"                       # none | shared | dedicated
    tags: list[str] = field(default_factory=list)   # free-form text tags

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "label": self.label, "address": self.address,
            "models": self.models, "endpoints": self.endpoints,
            "vision": self.vision, "kv_backend": self.kv_backend,
            "parallel": self.parallel,
            "last_seen": self.last_seen, "status": self.status,
            "speed": self.speed, "cost": self.cost, "privacy": self.privacy,
            "region": self.region, "gpu": self.gpu, "tags": self.tags,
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


def _base_url(dev: Device) -> str:
    """Best base URL to probe: first endpoint, else the sidecar address."""
    if dev.endpoints:
        return next(iter(dev.endpoints.values())).rstrip("/")
    if dev.address:
        return dev.address.rstrip("/")
    return ""


def probe_device(dev: Device, timeout: float = 4.0) -> bool:
    """Live reachability check: GET <base>/models (OpenAI/ollama/llama-server).

    Returns True if the host answers 200. Never raises — any error is "offline".
    """
    import httpx
    base = _base_url(dev)
    if not base:
        return False
    url = base if base.endswith("/v1") else base + "/v1"
    try:
        with httpx.Client(timeout=timeout) as client:
            r = client.get(url + "/models")
            return r.status_code == 200
    except Exception:
        return False


def refresh_status(dev: Device, timeout: float = 4.0) -> Device:
    """Probe ``dev`` and persist its online/offline status + last_seen."""
    dev.status = "online" if probe_device(dev, timeout) else "offline"
    if dev.status == "online":
        dev.last_seen = time.time()
    devices = _load()
    for i, d in enumerate(devices):
        if d.id == dev.id:
            devices[i] = dev
            break
    else:
        devices.append(dev)
    _save(devices)
    return dev


def all_devices() -> list[Device]:
    return _load()


def endpoint_key(dev: Device) -> str:
    """Canonical host:port of a device's inference endpoint (for dedup).

    Two devices pointing at the same physical server share one model instance,
    so they must be treated as one endpoint for concurrency purposes.
    """
    import urllib.parse
    base = _base_url(dev)
    if not base:
        return ""
    p = urllib.parse.urlsplit(base if "://" in base else "http://" + base)
    return (p.hostname or "").lower() + ":" + str(p.port or 80)


def shared_endpoints() -> dict[str, list[str]]:
    """Map endpoint host:port -> [device ids] for devices sharing one endpoint.

    Only endpoints with 2+ devices are returned.
    """
    groups: dict[str, list[str]] = {}
    for d in _load():
        key = endpoint_key(d)
        if key:
            groups.setdefault(key, []).append(d.id)
    return {k: v for k, v in groups.items() if len(v) > 1}


def parallel_for(base_url: str) -> int:
    """Concurrency limit for a base URL: the max ``parallel`` among devices
    whose endpoint matches it (default 1). Used to size the per-endpoint
    semaphore so carrier never floods a shared model with more concurrent
    requests than it can serve."""
    import urllib.parse
    try:
        p = urllib.parse.urlsplit(base_url if "://" in base_url else "http://" + base_url)
        key = (p.hostname or "").lower() + ":" + str(p.port or 80)
    except Exception:
        return 1
    best = 1
    for d in _load():
        if endpoint_key(d) == key:
            best = max(best, int(d.parallel or 1))
    return best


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


# ── project device-constraints ────────────────────────────────────────────────
# A project may declare a ``device_constraints`` dict that a device must satisfy
# before it is eligible to serve that project's model. Keys (all optional):
#
#   min_speed   "slow" | "normal" | "fast"   device.speed must be >= this
#   max_cost    "none" | "low" | "medium" | "high"   device.cost must be <= this
#   max_privacy "safe" | "normal" | "risky" | "public"   device.privacy must be <= this
#   min_privacy "safe" | "normal" | "risky" | "public"   device.privacy must be >= this
#   region      "eu" | "us" | ...            device.region must equal this
#   min_gpu     "none" | "shared" | "dedicated"   device.gpu must be >= this
#   require_tags  ["x", "y"]                 device must have ALL of these tags
#   forbid_tags   ["x", "y"]                 device must have NONE of these tags
#
# Unknown / empty values are ignored (treated as "no constraint").

def _rank(order: dict[str, int], value: str) -> int | None:
    """Rank of ``value`` in an ordered vocabulary, or None if not recognised."""
    if value is None:
        return None
    return order.get(str(value).strip().lower())


def device_matches_constraints(dev: Device, c: dict[str, Any] | None) -> bool:
    """True if ``dev`` satisfies the project's ``device_constraints`` ``c``.

    An empty / None constraint matches every device. Each present key is a
    hard requirement; a device that fails any one is rejected.
    """
    if not c:
        return True

    # speed: device must be at least min_speed
    ms = _rank(SPEED_ORDER, c.get("min_speed"))
    if ms is not None and _rank(SPEED_ORDER, dev.speed) is None:
        return False
    if ms is not None and (SPEED_ORDER.get(dev.speed, 0) < ms):
        return False

    # cost: device must be at most max_cost
    mc = _rank(COST_ORDER, c.get("max_cost"))
    if mc is not None and (COST_ORDER.get(dev.cost, 0) > mc):
        return False

    # privacy: device must be within [min_privacy, max_privacy]
    lo = _rank(PRIVACY_ORDER, c.get("min_privacy"))
    hi = _rank(PRIVACY_ORDER, c.get("max_privacy"))
    dp = PRIVACY_ORDER.get(dev.privacy, 0)
    if lo is not None and dp < lo:
        return False
    if hi is not None and dp > hi:
        return False

    # region: exact match (case-insensitive)
    region = c.get("region")
    if region:
        if str(dev.region or "").strip().lower() != str(region).strip().lower():
            return False

    # gpu: device must be at least min_gpu
    mg = _rank(GPU_ORDER, c.get("min_gpu"))
    if mg is not None and (GPU_ORDER.get(dev.gpu, 0) < mg):
        return False

    # require_tags: device must have ALL of these
    req = c.get("require_tags") or []
    if req:
        have = {str(t).strip().lower() for t in dev.tags}
        if not all(str(t).strip().lower() in have for t in req):
            return False

    # forbid_tags: device must have NONE of these
    forbid = c.get("forbid_tags") or []
    if forbid:
        have = {str(t).strip().lower() for t in dev.tags}
        if any(str(t).strip().lower() in have for t in forbid):
            return False

    return True


def pick_device_constrained(model: str, prefer_id: str | None = None,
                            constraints: dict[str, Any] | None = None) -> Device | None:
    """Like :func:`pick_device` but only considers devices that satisfy
    ``constraints``. Falls back to an unconstrained pick if no constrained
    device serves the model (so a project with an over-strict constraint still
    gets a backend rather than failing outright)."""
    all_devs = _load()
    if constraints:
        all_devs = [d for d in all_devs if device_matches_constraints(d, constraints)]
    online = [d for d in all_devs if model in d.models or d.endpoints]
    if prefer_id:
        for d in online:
            if d.id == prefer_id:
                return d
    for d in online:
        if model in d.models:
            return d
    if online:
        return online[0]
    # fallback: no constrained device serves the model — try unconstrained
    if constraints:
        return pick_device(model, prefer_id=prefer_id)
    return None
