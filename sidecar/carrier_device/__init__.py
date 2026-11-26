"""carrier-device: sidecar on the machine hosting the LLM server.

Responsibilities (ledger: ``carrier_device``):
- register this device + its model endpoints with the carrier core
- on the core's request, save/load the KV cache for a (project, session):
    * llama-server: GET /save-cache-req / POST /load-cache-req (real KV)
    * otherwise: a context-snapshot fallback (serialized messages)
- own the local disk LRU under the storage cap (core holds global policy)

Runs as a long-lived HTTP service; the core reaches it over the wire, so the
KV bytes never have to traverse to the core host.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

DEFAULT_CACHE_DIR = Path(os.environ.get(
    "CARRIER_DEVICE_CACHE_DIR", str(Path.home() / ".carrier" / "kvcache")))


@dataclass
class KvHandle:
    key: str                     # f"{project}/{session}"
    path: Path
    kind: str                    # "kv" | "snapshot"
    size: int
    created_at: float


class KvStore:
    """Disk LRU for KV caches / context snapshots under a size cap."""

    def __init__(self, root: Path = DEFAULT_CACHE_DIR, cap_bytes: int = 8 * 1024 ** 3) -> None:
        self.root = root
        self.cap = cap_bytes
        self.root.mkdir(parents=True, exist_ok=True)

    def _meta(self) -> dict[str, dict]:
        p = self.root / "lru.json"
        if p.exists():
            return json.loads(p.read_text())
        return {}

    def _save_meta(self, meta: dict) -> None:
        (self.root / "lru.json").write_text(json.dumps(meta, indent=2))

    def _key_path(self, key: str) -> Path:
        safe = key.replace("/", "__").replace("..", "_")
        return self.root / f"{safe}.bin"

    def save(self, key: str, data: bytes, kind: str = "kv") -> KvHandle:
        path = self._key_path(key)
        path.write_bytes(data)
        size = path.stat().st_size
        self._evict(size)
        meta = self._meta()
        meta[key] = {"path": str(path), "kind": kind, "size": size,
                     "created_at": time.time()}
        self._save_meta(meta)
        return KvHandle(key, path, kind, size, time.time())

    def load(self, key: str) -> tuple[bytes, str] | None:
        meta = self._meta()
        entry = meta.get(key)
        if not entry:
            return None
        p = Path(entry["path"])
        if not p.exists():
            return None
        # touch LRU
        entry["created_at"] = time.time()
        self._save_meta(meta)
        return p.read_bytes(), entry["kind"]

    def has(self, key: str) -> bool:
        return (self.root / (key.replace("/", "__") + ".bin")).exists()

    def _evict(self, incoming: int) -> None:
        meta = self._meta()
        total = sum(e["size"] for e in meta.values()) + incoming
        while total > self.cap and meta:
            oldest = min(meta, key=lambda k: meta[k]["created_at"])
            p = Path(meta[oldest]["path"])
            if p.exists():
                p.unlink()
            total -= meta[oldest]["size"]
            del meta[oldest]
        self._save_meta(meta)

    def stats(self) -> dict[str, Any]:
        meta = self._meta()
        return {
            "entries": len(meta),
            "total_bytes": sum(e["size"] for e in meta.values()),
            "cap_bytes": self.cap,
            "root": str(self.root),
        }


class LlamaServerKv:
    """Real KV save/load against a llama-server's cache endpoints."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def available(self) -> bool:
        try:
            with httpx.Client(timeout=5) as c:
                return c.get(self.base_url + "/health").status_code == 200
        except httpx.HTTPError:
            return False

    def save_req(self, prompt: str, n_keep: int | None = None) -> str:
        """Return a cache-load request string (llama.cpp protocol)."""
        body: dict[str, Any] = {"prompt": prompt}
        if n_keep is not None:
            body["n_keep"] = n_keep
        with httpx.Client(timeout=120) as c:
            r = c.get(self.base_url + "/save-cache-req", params=body)
            r.raise_for_status()
            return r.json().get("cache_seed", "")

    def load_req(self, prompt: str, cache_seed: str, n_keep: int | None = None) -> None:
        body: dict[str, Any] = {"prompt": prompt, "cache_seed": cache_seed}
        if n_keep is not None:
            body["n_keep"] = n_keep
        with httpx.Client(timeout=120) as c:
            r = c.post(self.base_url + "/load-cache-req", json=body)
            r.raise_for_status()
