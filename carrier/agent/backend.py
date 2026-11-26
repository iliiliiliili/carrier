"""Model backend adapter (ledger: ``carrier.models``).

Normalizes backends to the OpenAI-compatible chat-completions wire format —
this covers ollama (``/v1``), llama-server (``/v1``), OpenAI, and vLLM with
one client. A per-backend escape hook is available for native extras
(sampling params, KV-cache endpoints).
"""

from __future__ import annotations

import json
import sys
from typing import Any

import httpx

from ..core.devices import all_devices


class BackendError(RuntimeError):
    pass


class LLMBackend:
    def __init__(self, base_url: str, api_key: str = "", model: str = "default",
                 timeout: float = 600.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        # Token accounting for the run (populated from each response's
        # ``usage`` field). ``total_usage`` accumulates across calls.
        self.last_usage: int = 0
        self.total_usage: int = 0

    @classmethod
    def resolve(cls, model: str, device_id: str | None = None) -> "LLMBackend":
        """Pick a backend for ``model`` via the device registry, else env default.

        An empty ``model`` resolves to the first model the chosen device serves,
        so a project that doesn't pin a model still works once any device is
        registered.
        """
        from ..core import devices
        dev = devices.pick_device(model, prefer_id=device_id)
        if dev is not None:
            # concrete model: requested, else the first the device advertises
            m = model or (dev.models[0] if dev.models else None) or \
                (next(iter(dev.endpoints), None))
            if m:
                url = dev.endpoints.get(m)
                if not url and dev.address:
                    url = dev.address.rstrip("/") + "/v1"
                if not url and dev.endpoints:
                    url = next(iter(dev.endpoints.values()))
                if url:
                    return cls(base_url=url, model=m)
        # env fallback
        import os
        base = os.environ.get("CARRIER_LLM_BASE_URL")
        if base:
            return cls(base_url=base,
                       api_key=os.environ.get("CARRIER_LLM_API_KEY", ""),
                       model=model or os.environ.get("CARRIER_LLM_MODEL", "default"))
        raise BackendError(
            f"no backend found for model {model!r}; register a device "
            f"(carrier device register) or set CARRIER_LLM_BASE_URL")

    def _headers(self) -> dict[str, str]:
        h = {"content-type": "application/json"}
        if self.api_key:
            h["authorization"] = f"Bearer {self.api_key}"
        return h

    def _post(self, body: dict[str, Any], attempts: int = 10) -> dict:
        """POST /chat/completions with retry+backoff on transient failures.

        A shared LLM host can return 5xx or time out under load (e.g. while a
        model is loading or other requests are queued); retrying with backoff is
        more robust than failing the whole agent run on one bad request. Only
        5xx and network/timeout errors are retried — 4xx (bad request) is not.
        """
        import os, time
        dbg = os.environ.get("CARRIER_DEBUG")
        if dbg:
            print(f"[carrier.debug] POST {self.base_url}/chat/completions "
                  f"model={body.get('model')!r} tools={len(body.get('tools') or [])} "
                  f"msgs={len(body.get('messages') or [])}", file=sys.stderr)
        last: Exception | None = None
        for i in range(attempts):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    r = client.post(self.base_url + "/chat/completions",
                                    headers=self._headers(), json=body)
                    if r.status_code >= 500:
                        if dbg:
                            print(f"[carrier.debug] attempt {i+1} -> {r.status_code} "
                                  f"body={r.text[:300]!r}", file=sys.stderr)
                        raise BackendError(f"LLM server {r.status_code}")
                    if r.status_code >= 400:
                        # client error (bad request) — retrying won't help
                        raise BackendError(
                            f"LLM client error {r.status_code}: {r.text[:200]}")
                    return r.json()
            except httpx.HTTPError as e:      # 4xx/5xx raise_for_status or network
                last = e
            except BackendError as e:
                last = e
                if "client error" in str(last):
                    raise
            if i < attempts - 1:
                time.sleep(min(15.0, 1.5 * (2 ** i)))   # ~3.5 min total window
        raise BackendError(
            f"LLM request failed after {attempts} attempts ({self.base_url}): {last}") from last

    def chat(self, messages: list[dict[str, Any]], tools: list[dict] | None = None,
             temperature: float = 0.2, max_tokens: int | None = None) -> dict[str, Any]:
        """One non-streaming chat completion; returns the assistant message dict."""
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens:
            body["max_tokens"] = max_tokens
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        data = self._post(body)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError) as e:
            raise BackendError(f"unexpected LLM response: {json.dumps(data)[:400]}") from e
        # Token usage (OpenAI/Ollama-compatible ``usage`` block). Some backends
        # omit it; treat as 0. ``total_tokens`` covers prompt + completion.
        usage = (data or {}).get("usage") or {}
        self.last_usage = int(usage.get("total_tokens")
                              or (int(usage.get("prompt_tokens", 0))
                                  + int(usage.get("completion_tokens", 0))) or 0)
        self.total_usage += self.last_usage
        return msg

    def health(self) -> bool:
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(self.base_url + "/models", headers=self._headers())
                return r.status_code == 200
        except httpx.HTTPError:
            return False
