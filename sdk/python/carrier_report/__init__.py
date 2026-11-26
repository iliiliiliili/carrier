"""carrier_report: a tiny SDK for reporting events to carrier.

Install into your project and call ``carrier.report(...)`` to tell carrier
something happened (ledger: ``carrier_report``).

    from carrier_report import Carrier
    carrier = Carrier.from_env()          # reads CARRIER_URL + CARRIER_PROJECT + CARRIER_TOKEN
    carrier.report("build finished", level="info", context={"tests": 42})

Configuration can also come from a ``.carrier.json`` file:
    {"url": "http://host:8321", "project": "p-myp-abc", "token": "ct_..."}
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


class Carrier:
    def __init__(self, url: str, project: str, token: str) -> None:
        self.url = url.rstrip("/")
        self.project = project
        self.token = token

    @classmethod
    def from_env(cls, search_path: str | None = None) -> "Carrier":
        url = os.environ.get("CARRIER_URL", "")
        project = os.environ.get("CARRIER_PROJECT", "")
        token = os.environ.get("CARRIER_TOKEN", "")
        if not (url and project and token):
            cfg = _load_dot_carrier(search_path)
            url = url or cfg.get("url", "")
            project = project or cfg.get("project", "")
            token = token or cfg.get("token", "")
        if not (url and project and token):
            raise RuntimeError(
                "carrier_report not configured: set CARRIER_URL, CARRIER_PROJECT, "
                "CARRIER_TOKEN (or a .carrier.json file)")
        return cls(url, project, token)

    def report(self, event: str, level: str = "info", context: dict[str, Any] | None = None,
               timeout: float = 5.0) -> dict:
        import httpx
        with httpx.Client(timeout=timeout) as client:
            r = client.post(
                f"{self.url}/projects/{self.project}/events",
                headers={"authorization": f"Bearer {self.token}"},
                json={"level": level, "event": event, "context": context or {}},
            )
            r.raise_for_status()
            return r.json()


def _load_dot_carrier(search_path: str | None) -> dict:
    candidates = [Path(search_path) / ".carrier.json"] if search_path else []
    candidates += [Path.cwd() / ".carrier.json", Path.home() / ".carrier.json"]
    for p in candidates:
        if p.exists():
            try:
                return json.loads(p.read_text())
            except Exception:
                continue
    return {}
