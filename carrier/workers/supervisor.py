"""Worker protocol + supervisor (ledger: ``carrier.tools``).

Protocol (JSON over HTTP):
- ``GET  /healthz``  -> {"status":"ok","version":"...","capabilities":[...]}
- ``POST /rpc``      -> body {"id":1,"method":"open","params":{...}}
                        resp {"id":1,"result":{...}} or {"id":1,"error":"..."}

Supervisor responsibilities:
- register worker specs (kind, command or url, lifecycle, token)
- spawn local long-lived workers (whatsapp) and per-session workers (puppeteer)
- health-probe before use; lazily start on first call
- route ``call(kind, method, params)`` to the worker's RPC endpoint
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ..core.config import carrier_home

_id_counter = itertools.count(1)


@dataclass
class WorkerSpec:
    kind: str                          # "puppeteer" | "whatsapp" | "kv"
    command: list[str] | None = None   # how to spawn locally
    url: str | None = None             # or an existing endpoint
    lifecycle: str = "long-lived"      # "long-lived" | "per-session"
    port: int = 0
    env: dict[str, str] = field(default_factory=dict)
    token: str = ""


class WorkerError(RuntimeError):
    pass


class WorkerSupervisor:
    def __init__(self, base_port: int = 9100) -> None:
        self.base_port = base_port
        self._specs: dict[str, WorkerSpec] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._urls: dict[str, str] = {}
        self._session_workers: dict[str, tuple[str, str]] = {}  # session -> (kind, url)

    # -- registration -----------------------------------------------------------
    def register(self, spec: WorkerSpec) -> None:
        self._specs[spec.kind] = spec

    def registered(self) -> list[str]:
        return list(self._specs)

    # -- lifecycle ---------------------------------------------------------------
    # Deterministic per-kind ports. The old ``hash(spec.kind)`` was salted per
    # Python process (PYTHONHASHSEED), so the SAME worker kind got a DIFFERENT
    # port on every carrier-web restart — the webapp would probe one port while
    # a stray worker held another, and health checks never matched. Fixed,
    # well-known ports keep the supervisor and any manual worker in sync.
    _KIND_PORTS = {"whatsapp": 9700, "puppeteer": 9880, "kv": 9710}

    def _url_for(self, spec: WorkerSpec) -> str:
        if spec.url:
            return spec.url
        port = spec.port or self._KIND_PORTS.get(spec.kind) or (
            self.base_port + 10 * (hash(spec.kind) % 90 + 1)
        )
        return f"http://127.0.0.1:{port}"

    def _proc_alive(self, kind: str) -> bool:
        """True if a live Popen is cached for ``kind`` (not a dead zombie)."""
        proc = self._procs.get(kind)
        return proc is not None and proc.poll() is None

    def ensure(self, kind: str) -> str:
        """Return a live base URL for ``kind``, spawning if necessary."""
        spec = self._specs.get(kind)
        if spec is None:
            raise WorkerError(f"no worker registered for kind {kind!r}")
        url = self._url_for(spec)
        if self._healthy(url):
            self._urls[kind] = url
            return url
        # Re-spawn when there is NO live worker for this kind — i.e. it was
        # never started OR a previous Popen has died. The old check
        # (``kind not in self._procs``) kept a dead Popen cached forever, so a
        # worker that crashed once was never restarted and every subsequent
        # call just timed out waiting for a healthz that never came.
        if spec.command and not self._proc_alive(kind):
            self._spawn(spec, url)
        if not self._wait_healthy(url, timeout=30):
            raise WorkerError(f"worker {kind!r} did not become healthy at {url}")
        self._urls[kind] = url
        return url

    def _spawn(self, spec: WorkerSpec, url: str) -> None:
        if shutil.which(spec.command[0]) is None and not Path(spec.command[0]).exists():
            raise WorkerError(f"worker command not found: {spec.command[0]!r}")
        host = urlparse(url).hostname or "127.0.0.1"
        port = urlparse(url).port
        env = dict(__import__("os").environ)
        env.update(spec.env)
        env.update({"WORKER_HOST": host, "WORKER_PORT": str(port), "WORKER_TOKEN": spec.token})
        logdir = carrier_home() / "workers"
        logdir.mkdir(parents=True, exist_ok=True)
        logf = open(logdir / f"{spec.kind}.log", "ab")
        proc = subprocess.Popen(spec.command, env=env, stdout=logf, stderr=logf,
                                cwd=str(carrier_home()))
        self._procs[spec.kind] = proc
        time.sleep(0.2)
        if proc.poll() is not None:
            raise WorkerError(f"worker {spec.kind!r} exited during start (rc={proc.returncode}); "
                              f"see {logdir / (spec.kind + '.log')}")

    # -- health --------------------------------------------------------------------
    def _healthy(self, url: str) -> bool:
        try:
            with httpx.Client(timeout=2.0) as c:
                r = c.get(url + "/healthz")
                return r.status_code == 200
        except Exception:
            return False

    def _wait_healthy(self, url: str, timeout: float = 30.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._healthy(url):
                return True
            time.sleep(0.3)
        return False

    # -- RPC -------------------------------------------------------------------------
    def call(self, kind: str, method: str, params: dict[str, Any] | None = None,
             timeout: float = 60.0) -> Any:
        url = self.ensure(kind)
        body = {"id": next(_id_counter), "method": method, "params": params or {}}
        try:
            with httpx.Client(timeout=timeout) as c:
                r = c.post(url + "/rpc", json=body)
                r.raise_for_status()
                data = r.json()
                if "error" in data:
                    raise WorkerError(str(data["error"]))
                return data.get("result")
        except httpx.HTTPError as e:
            raise WorkerError(f"worker {kind!r} rpc {method!r} failed: {e}") from e

    # -- async RPC (does not block the event loop) -----------------------------------
    # The synchronous call() above uses a blocking httpx.Client. When awaited
    # from the async graph (dww_open / web_* / dww_capture), a slow worker
    # operation would freeze the ENTIRE uvicorn event loop — SSE, other
    # requests, and the "working…" UI all stall until the worker returns, then
    # every buffered event bursts out at once (the "UI looks stuck, then a flood
    # of responses on reload" symptom). These async variants use httpx.AsyncClient
    # and yield to the loop so everything else keeps streaming.
    async def ensure_async(self, kind: str) -> str:
        spec = self._specs.get(kind)
        if spec is None:
            raise WorkerError(f"no worker registered for kind {kind!r}")
        url = self._url_for(spec)
        if await self._healthy_async(url):
            self._urls[kind] = url
            return url
        if spec.command and not self._proc_alive(kind):
            self._spawn(spec, url)
        if not await self._wait_healthy_async(url, timeout=30):
            raise WorkerError(f"worker {kind!r} did not become healthy at {url}")
        self._urls[kind] = url
        return url

    async def _healthy_async(self, url: str) -> bool:
        try:
            async with httpx.AsyncClient(timeout=2.0) as c:
                r = await c.get(url + "/healthz")
                return r.status_code == 200
        except Exception:
            return False

    async def _wait_healthy_async(self, url: str, timeout: float = 30.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if await self._healthy_async(url):
                return True
            await asyncio.sleep(0.3)
        return False

    async def call_async(self, kind: str, method: str, params: dict[str, Any] | None = None,
                         timeout: float = 120.0) -> Any:
        url = await self.ensure_async(kind)
        body = {"id": next(_id_counter), "method": method, "params": params or {}}
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(url + "/rpc", json=body)
                r.raise_for_status()
                data = r.json()
                if "error" in data:
                    raise WorkerError(str(data["error"]))
                return data.get("result")
        except httpx.HTTPError as e:
            raise WorkerError(f"worker {kind!r} rpc {method!r} failed: {e}") from e

    # -- shutdown --------------------------------------------------------------------
    def shutdown(self) -> None:
        for proc in self._procs.values():
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        self._procs.clear()
