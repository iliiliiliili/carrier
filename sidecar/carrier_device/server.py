"""carrier-device HTTP service: registers with core, serves KV save/load."""

from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from . import KvStore, LlamaServerKv


class SaveIn(BaseModel):
    project: str
    session: str
    prompt: str = ""          # for llama-server real KV
    snapshot: str | None = None  # context-snapshot fallback (JSON)


class LoadIn(BaseModel):
    project: str
    session: str


def build_app(cfg: dict[str, Any] | None = None) -> FastAPI:
    cfg = cfg or {}
    core_url = cfg.get("core_url", os.environ.get("CARRIER_CORE_URL", "http://127.0.0.1:8321"))
    device_id = cfg.get("device_id", os.environ.get("CARRIER_DEVICE_ID", "device-local"))
    llama_base = cfg.get("llama_base_url", os.environ.get("CARRIER_LLMAMA_BASE_URL", ""))
    cap_gib = float(cfg.get("cap_gib", os.environ.get("CARRIER_KV_CAP_GIB", "8")))
    models: list[str] = cfg.get("models", os.environ.get("CARRIER_MODELS", "").split(","))
    models = [m for m in models if m]

    store = KvStore(cap_bytes=int(cap_gib * 1024 ** 3))
    llama = LlamaServerKv(llama_base) if llama_base else None

    app = FastAPI(title="carrier-device")

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "device": device_id, "kv": store.stats(),
                "llama": bool(llama and llama.available())}

    @app.post("/register")
    async def register():
        """Register this device with the core and obtain a device token."""
        endpoints = {m: llama_base for m in models} if llama_base else {}
        kv_backend = "llama-server" if (llama and llama.available()) else "context-snapshot"
        payload = {
            "address": cfg.get("address", ""),
            "models": models,
            "endpoints": endpoints,
            "kv_backend": kv_backend,
            "cap_gib": cap_gib,
        }
        token = cfg.get("device_token", os.environ.get("CARRIER_DEVICE_TOKEN", ""))
        try:
            with httpx.Client(timeout=10) as c:
                r = c.post(core_url + "/device/register",
                           headers={"authorization": f"Bearer {token}"} if token else {},
                           json=payload)
                r.raise_for_status()
                data = r.json()
                if "device_token" in data:
                    os.environ["CARRIER_DEVICE_TOKEN"] = data["device_token"]
                return data
        except httpx.HTTPError as e:
            raise HTTPException(502, f"core unreachable: {e}") from e

    @app.post("/kv/save")
    async def kv_save(s: SaveIn):
        key = f"{s.project}/{s.session}"
        if llama and llama.available() and s.prompt:
            try:
                seed = llama.save_req(s.prompt)
                # Persist the seed + prompt so a later load can reconstruct.
                blob = (seed.encode() + b"\x00" + s.prompt.encode())
                handle = store.save(key, blob, kind="kv")
                return {"saved": True, "kind": "kv", "size": handle.size}
            except httpx.HTTPError as e:
                # fall through to snapshot
                pass
        snapshot = s.snapshot or (s.prompt if llama is None else "")
        if not snapshot:
            raise HTTPException(400, "no prompt/snapshot to save and no llama-server")
        handle = store.save(key, snapshot.encode(), kind="snapshot")
        return {"saved": True, "kind": "snapshot", "size": handle.size}

    @app.post("/kv/load")
    async def kv_load(l: LoadIn):
        key = f"{l.project}/{l.session}"
        result = store.load(key)
        if result is None:
            return {"loaded": False}
        blob, kind = result
        if kind == "kv" and llama and llama.available():
            seed, _, prompt = blob.partition(b"\x00")
            try:
                llama.load_req(prompt.decode(), seed.decode())
                return {"loaded": True, "kind": "kv"}
            except httpx.HTTPError:
                pass
        return {"loaded": True, "kind": kind, "prompt": blob.decode(errors="replace")}

    @app.get("/kv/stats")
    async def kv_stats():
        return store.stats()

    return app
