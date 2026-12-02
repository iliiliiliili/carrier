"""Model backend adapter (ledger: ``carrier.models``).

Normalizes backends to the OpenAI-compatible chat-completions wire format —
this covers ollama (``/v1``), llama-server (``/v1``), OpenAI, and vLLM with
one client. A per-backend escape hook is available for native extras
(sampling params, KV-cache endpoints).
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from typing import Any

import httpx

from ..core.devices import all_devices


class BackendError(RuntimeError):
    pass


# The "stronger" local model carrier auto-escalates to when a run degenerates
# into a loop (see LoopGuard / loop strikes in runner.py). qwen3.8:27b loops
# on long terse conversations; codestral:22b recovers. Override with the
# CARRIER_FALLBACK_MODEL env var.
FALLBACK_MODEL = (
    os.environ.get("CARRIER_FALLBACK_MODEL", "") or "codestral:22b"
)


# Per-endpoint concurrency gate. A single model instance serves one request at
# a time; firing more concurrent requests than it can handle triggers 5xx /
# timeouts and the retry/backoff storm. We cap concurrent in-flight requests
# per endpoint at the device's ``parallel`` setting (default 1) so carrier
# queues cleanly instead of overloading a shared host.
import asyncio as _asyncio
_ENDPOINT_SEMS: dict[str, tuple["_asyncio.Semaphore", int]] = {}


def _endpoint_sem(base_url: str) -> "_asyncio.Semaphore":
    """Asyncio semaphore capping concurrent in-flight requests to ``base_url``.

    Sized by the device's ``parallel`` setting (default 1). A fresh semaphore
    is created when the limit changes so an edit to ``parallel`` takes effect
    immediately; the previous one is released by any in-flight holder and then
    garbage-collected.
    """
    import urllib.parse
    try:
        p = urllib.parse.urlsplit(base_url if "://" in base_url else "http://" + base_url)
        key = (p.hostname or "").lower() + ":" + str(p.port or 80)
    except Exception:
        key = base_url
    from ..core import devices as _dev
    n = max(1, int(_dev.parallel_for(base_url) or 1))
    entry = _ENDPOINT_SEMS.get(key)
    if entry is None or entry[1] != n:
        entry = (_asyncio.Semaphore(n), n)
        _ENDPOINT_SEMS[key] = entry
    return entry[0]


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
        # Set by the agent graph (via a stream delta callback) to cut a
        # degenerating stream early — see carrier.agent.graph.LoopGuard. When
        # _stream_once sees this it stops reading and returns the partial
        # message instead of letting the model spew infinite reasoning.
        self.stop_stream: bool = False

    @classmethod
    def resolve(cls, model: str, device_id: str | None = None,
                constraints: dict | None = None) -> "LLMBackend":
        """Pick a backend for ``model`` via the device registry, else env default.

        An empty ``model`` resolves to the first model the chosen device serves,
        so a project that doesn't pin a model still works once any device is
        registered. ``constraints`` (a project's ``device_constraints``) restrict
        which devices are eligible.
        """
        from ..core import devices
        dev = devices.pick_device_constrained(model, prefer_id=device_id,
                                              constraints=constraints)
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

    async def _post_async(self, body: dict[str, Any], attempts: int = 10) -> dict:
        """Async twin of :meth:`_post` (httpx.AsyncClient, asyncio.sleep).

        CRITICAL for the web server: calling the sync ``_post`` from the async
        event loop (as ``agent_node`` does) blocks the WHOLE loop — SSE
        heartbeats, reloads, and other projects' runs all freeze for the
duration of the LLM call (longest after big tool outputs like exec_code
results). The async path yields to the loop while waiting.
        """
        import asyncio, os
        dbg = os.environ.get("CARRIER_DEBUG")
        last: Exception | None = None
        for i in range(attempts):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    r = await client.post(self.base_url + "/chat/completions",
                                          headers=self._headers(), json=body)
                    if r.status_code >= 500:
                        if dbg:
                            print(f"[carrier.debug] attempt {i+1} -> {r.status_code} "
                                  f"body={r.text[:300]!r}", file=sys.stderr)
                        raise BackendError(f"LLM server {r.status_code}")
                    if r.status_code >= 400:
                        raise BackendError(
                            f"LLM client error {r.status_code}: {r.text[:200]}")
                    return r.json()
            except httpx.HTTPError as e:
                last = e
            except BackendError as e:
                last = e
                if "client error" in str(last):
                    raise
            if i < attempts - 1:
                await asyncio.sleep(min(15.0, 1.5 * (2 ** i)))
        raise BackendError(
            f"LLM request failed after {attempts} attempts ({self.base_url}): {last}") from last

    def _account_usage(self, data: dict[str, Any]) -> None:
        # Token usage (OpenAI/Ollama-compatible ``usage`` block). Some backends
        # omit it; treat as 0. ``total_tokens`` covers prompt + completion.
        usage = (data or {}).get("usage") or {}
        self.last_usage = int(usage.get("total_tokens")
                              or (int(usage.get("prompt_tokens", 0))
                                  + int(usage.get("completion_tokens", 0))) or 0)
        self.total_usage += self.last_usage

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
        self._account_usage(data)
        return msg

    async def chat_async(self, messages: list[dict[str, Any]],
                        tools: list[dict] | None = None,
                        temperature: float = 0.2,
                        max_tokens: int | None = None) -> dict[str, Any]:
        """Async :meth:`chat` — yields the event loop while waiting on the LLM.

        Same wire format and return shape as ``chat``; use from the agent
        graph so a slow model does not freeze the web server.
        """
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
        # Gate concurrency per endpoint (see _endpoint_sem) so a shared model
        # is not flooded by concurrent chats.
        async with _endpoint_sem(self.base_url):
            data = await self._post_async(body)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError) as e:
            raise BackendError(f"unexpected LLM response: {json.dumps(data)[:400]}") from e
        self._account_usage(data)
        return msg

    async def chat_stream(self, messages: list[dict[str, Any]],
                          tools: list[dict] | None = None,
                          temperature: float = 0.2,
                          max_tokens: int | None = None,
                          on_delta: Any | None = None,
                          attempts: int = 3) -> dict[str, Any]:
        """Streaming chat completion.

        Calls ``on_delta(msg: dict, usage: dict | None)`` for every delta as
        it arrives (reasoning + content + tool_calls), then returns the
        aggregated assistant message — same shape as :meth:`chat_async` — so
        the UI can render the model's thinking/text LIVE instead of a static
        \"thinking…\" line until the whole response lands.

        Falls back to the non-streaming :meth:`chat_async` if the server
        rejects the stream request (e.g. 400 on some OpenAI-compat servers).
        """
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
            # Ask the server to emit a ``usage`` block in the final stream
            # chunk so we can account tokens (last_usage / total_usage).
            # Servers that don't support this key ignore it; servers that do
            # (OpenAI-compat) then send usage on the last delta.
            "stream_options": {"include_usage": True},
        }
        if max_tokens:
            body["max_tokens"] = max_tokens
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        import asyncio
        last: Exception | None = None
        # Hold the per-endpoint gate for the WHOLE stream (the connection is
        # open for the entire generation), so a second chat can't start a
        # concurrent completion on a single-instance model.
        async with _endpoint_sem(self.base_url):
            for i in range(attempts):
                try:
                    return await self._stream_once(body, on_delta)
                except BackendError as e:
                    if "client error" in str(e):
                        # 4xx: streaming not supported by this server → fall
                        # back to the non-streaming call (on_delta won't fire).
                        # Call _post_async directly (already holding the gate)
                        # to avoid a double-acquire deadlock.
                        fbody = dict(body); fbody.pop("stream", None)
                        data = await self._post_async(fbody)
                        try:
                            msg = data["choices"][0]["message"]
                        except (KeyError, IndexError) as ee:
                            raise BackendError(
                                f"unexpected LLM response: {json.dumps(data)[:400]}") from ee
                        self._account_usage(data)
                        return msg
                    last = e
                except httpx.HTTPError as e:
                    last = e
                if i < attempts - 1:
                    await asyncio.sleep(min(15.0, 1.5 * (2 ** i)))
        raise BackendError(
            f"LLM stream failed after {attempts} attempts ({self.base_url}): {last}") from last

    async def _stream_once(self, body: dict[str, Any], on_delta: Any | None) -> dict[str, Any]:
        """One streaming attempt; yields the event loop while waiting."""
        content: list[str] = []
        reasoning: list[str] = []
        tool_calls: list[dict] = []
        usage = None
        got_any = False
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            async with client.stream(
                    "POST", self.base_url + "/chat/completions",
                    headers=self._headers(), json=body) as r:
                if r.status_code >= 500:
                    await r.aread()
                    raise BackendError(f"LLM server {r.status_code}")
                if r.status_code >= 400:
                    await r.aread()
                    raise BackendError(
                        f"LLM client error {r.status_code}: {(await r.aread()).decode()[:200]}")
                async for line in r.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        obj = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("usage"):   # some servers send it in the last chunk
                        usage = obj["usage"]
                    try:
                        delta = obj["choices"][0].get("delta") or {}
                    except (KeyError, IndexError):
                        continue
                    d_reason = delta.get("reasoning") or delta.get("reasoning_content") or ""
                    d_content = delta.get("content") or ""
                    d_tools = delta.get("tool_calls")
                    if not d_reason and not d_content and not d_tools:
                        continue
                    got_any = True
                    if d_reason:
                        reasoning.append(d_reason)
                    if d_content:
                        content.append(d_content)
                    for tc in (d_tools or []):
                        idx = tc.get("index", 0)
                        while len(tool_calls) <= idx:
                            tool_calls.append({"id": f"call_{idx}", "name": "", "args": ""})
                        cur = tool_calls[idx]
                        if tc.get("id"): cur["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"): cur["name"] += fn["name"]
                        if fn.get("arguments"): cur["args"] += fn["arguments"]
                    if on_delta is not None:
                        cb = on_delta({"content": d_content,
                                       "reasoning": d_reason,
                                       "tool_calls": [tc] if d_tools else []},
                                      usage)
                        if inspect.isawaitable(cb):
                            await cb
                        # Early stop: the agent graph detected a degenerating
                        # repeat loop and set stop_stream. Bail out and return
                        # the partial message (reasoning so far) instead of
                        # letting the model spew infinite "thinking".
                        if self.stop_stream:
                            break
        # normalize tool-call args (deltas are JSON fragments)
        norm_tools = []
        for tc in tool_calls:
            if not tc.get("name"):
                continue
            args = tc.get("args") or "{}"
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                pass
            norm_tools.append({"id": tc["id"], "name": tc["name"], "args": args})
        if not got_any:
            raise BackendError("LLM stream returned no content")
        if usage:
            self._account_usage({"usage": usage})
        msg: dict[str, Any] = {"role": "assistant", "content": "".join(content)}
        if reasoning:
            msg["reasoning"] = "".join(reasoning)
        if norm_tools:
            msg["tool_calls"] = norm_tools
        return msg

    def health(self) -> bool:
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(self.base_url + "/models", headers=self._headers())
                return r.status_code == 200
        except httpx.HTTPError:
            return False
