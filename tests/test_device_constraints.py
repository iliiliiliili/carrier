"""Device tags + project device-constraints (carrier.core.devices).

Covers:
- Device tag fields round-trip through to_dict/from_dict
- device_matches_constraints: each constraint key, combined, and empty
- pick_device_constrained: filters by constraints, falls back when none match
- webapp: /api/devices/vocab, /api/devices/check, PATCH project constraints
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from carrier.core import devices as dm
from carrier.core import busmod
from carrier.projects.manager import ProjectConfig, register
from carrier.webapp import create_web_app


# ── core: tag round-trip ─────────────────────────────────────────────────────
def test_device_tags_roundtrip(home):
    d = dm.Device(id="x", speed="fast", cost="low", privacy="safe",
                  region="eu", gpu="dedicated", tags=["gpu", "on-prem"])
    dd = d.to_dict()
    assert dd["speed"] == "fast" and dd["cost"] == "low"
    assert dd["privacy"] == "safe" and dd["region"] == "eu"
    assert dd["gpu"] == "dedicated" and dd["tags"] == ["gpu", "on-prem"]
    back = dm.Device.from_dict(dd)
    assert back.speed == "fast" and back.tags == ["gpu", "on-prem"]


def test_device_defaults(home):
    d = dm.Device(id="x")
    assert d.speed == "normal" and d.cost == "none"
    assert d.privacy == "normal" and d.gpu == "none" and d.tags == []


# ── core: constraint matching ────────────────────────────────────────────────
def _dev(**kw) -> dm.Device:
    return dm.Device(id=kw.pop("id", "d"), **kw)


def test_empty_constraint_matches_all(home):
    d = _dev(speed="slow", cost="high", privacy="public", tags=[])
    assert dm.device_matches_constraints(d, None) is True
    assert dm.device_matches_constraints(d, {}) is True


def test_min_speed(home):
    fast = _dev(speed="fast")
    normal = _dev(speed="normal")
    slow = _dev(speed="slow")
    c = {"min_speed": "normal"}
    assert dm.device_matches_constraints(fast, c)
    assert dm.device_matches_constraints(normal, c)
    assert not dm.device_matches_constraints(slow, c)


def test_max_cost(home):
    none = _dev(cost="none")
    low = _dev(cost="low")
    high = _dev(cost="high")
    c = {"max_cost": "low"}
    assert dm.device_matches_constraints(none, c)
    assert dm.device_matches_constraints(low, c)
    assert not dm.device_matches_constraints(high, c)


def test_privacy_band(home):
    safe = _dev(privacy="safe")
    normal = _dev(privacy="normal")
    risky = _dev(privacy="risky")
    public = _dev(privacy="public")
    # "must be safe or normal" -> max_privacy=normal
    c = {"max_privacy": "normal"}
    assert dm.device_matches_constraints(safe, c)
    assert dm.device_matches_constraints(normal, c)
    assert not dm.device_matches_constraints(risky, c)
    assert not dm.device_matches_constraints(public, c)
    # "must be at least normal" -> min_privacy=normal
    c2 = {"min_privacy": "normal"}
    assert dm.device_matches_constraints(normal, c2)
    assert dm.device_matches_constraints(risky, c2)
    assert not dm.device_matches_constraints(safe, c2)


def test_region_exact(home):
    eu = _dev(region="eu")
    us = _dev(region="us")
    c = {"region": "EU"}  # case-insensitive
    assert dm.device_matches_constraints(eu, c)
    assert not dm.device_matches_constraints(us, c)


def test_min_gpu(home):
    none = _dev(gpu="none")
    shared = _dev(gpu="shared")
    dedicated = _dev(gpu="dedicated")
    c = {"min_gpu": "shared"}
    assert not dm.device_matches_constraints(none, c)
    assert dm.device_matches_constraints(shared, c)
    assert dm.device_matches_constraints(dedicated, c)


def test_require_and_forbid_tags(home):
    d = _dev(tags=["gpu", "on-prem", "cloud"])
    assert dm.device_matches_constraints(d, {"require_tags": ["gpu", "on-prem"]})
    assert not dm.device_matches_constraints(d, {"require_tags": ["gpu", "tpu"]})
    assert dm.device_matches_constraints(d, {"forbid_tags": ["tpu"]})
    assert not dm.device_matches_constraints(d, {"forbid_tags": ["cloud"]})
    # case-insensitive
    assert dm.device_matches_constraints(d, {"require_tags": ["GPU"]})


def test_combined_constraints(home):
    good = _dev(speed="fast", cost="none", privacy="safe", region="eu",
                gpu="dedicated", tags=["gpu", "on-prem"])
    bad = _dev(speed="slow", cost="high", privacy="public", region="us",
               gpu="none", tags=["cloud"])
    c = {"min_speed": "normal", "max_cost": "low", "max_privacy": "normal",
         "region": "eu", "min_gpu": "shared",
         "require_tags": ["gpu"], "forbid_tags": ["cloud"]}
    assert dm.device_matches_constraints(good, c)
    assert not dm.device_matches_constraints(bad, c)


def test_unknown_value_ignored(home):
    d = _dev(speed="fast")
    # a constraint value not in the vocab is treated as "no constraint"
    assert dm.device_matches_constraints(d, {"min_speed": "ultra"})


# ── core: pick_device_constrained ────────────────────────────────────────────
def test_pick_device_constrained(home):
    dm.upsert_device(_dev(id="fast", models=["m"], speed="fast"))
    dm.upsert_device(_dev(id="slow", models=["m"], speed="slow"))
    # min_speed=normal -> only the fast device is eligible
    got = dm.pick_device_constrained("m", constraints={"min_speed": "normal"})
    assert got is not None and got.id == "fast"
    # no constraint -> either is fine (prefer first)
    got2 = dm.pick_device_constrained("m")
    assert got2 is not None


def test_pick_device_constrained_fallback(home):
    dm.upsert_device(_dev(id="slow", models=["m"], speed="slow"))
    # constraint excludes the only device -> falls back to unconstrained pick
    got = dm.pick_device_constrained("m", constraints={"min_speed": "fast"})
    assert got is not None and got.id == "slow"


# ── webapp endpoints ─────────────────────────────────────────────────────────
@pytest.fixture()
def client(home):
    busmod.reset_bus()
    a = create_web_app()
    register(ProjectConfig(
        id="webtest", name="webtest", workspace=str(home / "ws"),
        mode_default="semi-auto", allowed_apis=["pypi"], model="m"))
    with TestClient(a) as c:
        yield c


def test_device_vocab(client):
    r = client.get("/api/devices/vocab")
    assert r.status_code == 200
    v = r.json()
    assert v["speed"] == ["slow", "normal", "fast"]
    assert v["cost"] == ["none", "low", "medium", "high"]
    assert v["privacy"] == ["safe", "normal", "risky", "public"]
    assert "min_speed" in v["constraint_keys"]


def test_device_check(client):
    client.post("/api/devices", json={"id": "fast", "models": ["m"],
                                      "speed": "fast", "cost": "none",
                                      "privacy": "safe", "tags": ["gpu"]})
    client.post("/api/devices", json={"id": "slow", "models": ["m"],
                                      "speed": "slow", "cost": "high",
                                      "privacy": "public", "tags": ["cloud"]})
    r = client.post("/api/devices/check",
                    json={"constraints": {"min_speed": "normal"}})
    assert r.status_code == 200
    body = r.json()
    assert body["matching"] == ["fast"]
    by_id = {x["id"]: x["matches"] for x in body["devices"]}
    assert by_id["fast"] is True and by_id["slow"] is False


def test_device_tags_via_api(client):
    r = client.post("/api/devices", json={
        "id": "tagged", "models": ["m"], "speed": "fast", "cost": "low",
        "privacy": "safe", "region": "eu", "gpu": "dedicated",
        "tags": ["gpu", "on-prem"]})
    d = r.json()["device"]
    assert d["speed"] == "fast" and d["region"] == "eu"
    assert d["gpu"] == "dedicated" and d["tags"] == ["gpu", "on-prem"]
    # edit preserves tags when omitted, overrides when provided
    r2 = client.put("/api/devices/tagged", json={"id": "tagged", "speed": "slow"})
    assert r2.json()["device"]["speed"] == "slow"
    assert r2.json()["device"]["tags"] == ["gpu", "on-prem"]  # preserved


def test_project_device_constraints_patch(client):
    pid = client.get("/api/projects").json()[0]["id"]
    c = {"min_speed": "normal", "max_cost": "low", "require_tags": ["gpu"]}
    r = client.patch(f"/api/projects/{pid}", json={"device_constraints": c})
    assert r.status_code == 200
    assert r.json()["device_constraints"] == c
    # clear it
    r2 = client.patch(f"/api/projects/{pid}", json={"device_constraints": {}})
    assert r2.json()["device_constraints"] == {}
