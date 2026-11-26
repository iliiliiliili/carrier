"""carrier-device entrypoint."""

from __future__ import annotations

import json
import os

import typer

app = typer.Typer(help="carrier-device: KV cache + device sidecar")


@app.command()
def serve(port: int = 9500, host: str = "0.0.0.0",
          core_url: str = "", device_id: str = "",
          llama_base_url: str = "", models: str = "", cap_gib: float = 8.0):
    """Run the sidecar HTTP service."""
    import uvicorn
    from .server import build_app
    cfg = {
        "core_url": core_url or os.environ.get("CARRIER_CORE_URL", "http://127.0.0.1:8321"),
        "device_id": device_id or os.environ.get("CARRIER_DEVICE_ID", "device-local"),
        "llama_base_url": llama_base_url or os.environ.get("CARRIER_LLMAMA_BASE_URL", ""),
        "models": [m for m in models.split(",") if m] or json.loads(os.environ.get("CARRIER_MODELS", "[]")),
        "cap_gib": cap_gib,
    }
    uvicorn.run(build_app(cfg), host=host, port=port, log_level="info")


@app.command()
def register(core_url: str = "", device_id: str = ""):
    """One-shot: register this device with the core and print a token."""
    from .server import build_app  # noqa: F401  (ensures deps)
    import httpx
    core = core_url or os.environ.get("CARRIER_CORE_URL", "http://127.0.0.1:8321")
    did = device_id or os.environ.get("CARRIER_DEVICE_ID", "device-local")
    token = os.environ.get("CARRIER_DEVICE_TOKEN", "")
    r = httpx.post(core + "/device/register",
                   headers={"authorization": f"Bearer {token}"} if token else {},
                   json={"address": "", "models": [], "kv_backend": "none"}, timeout=10)
    r.raise_for_status()
    print(json.dumps(r.json(), indent=2))


if __name__ == "__main__":
    app()
