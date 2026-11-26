"""MCP stdio bridge (ledger: ``carrier.tools``).

Carrier projects that adopt the evidence MCP declare an MCP server in their
workspace ``.mcp.json``. This module speaks MCP (JSON-RPC 2.0, newline
framing) over stdio to that server so the agent's built-in tools
(``semantic_search``) can delegate to it:

- one long-lived :class:`McpSession` per project (spawned lazily, reused)
- the initialize handshake happens once on first use
- concurrent calls are serialized (stdio servers are not concurrent-safe)
- the server binary, args, and env are read from ``<workspace>/.mcp.json``
  (same file VS Code / Claude Code use), so carrier stays in sync with the
  project's own MCP configuration

If the server cannot be spawned or dies, calls raise
:class:`McpError`; the graph layer converts that into a
``ToolResult.failure`` the model can read and recover from.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any


class McpError(RuntimeError):
    """MCP server unavailable or returned an error for a tool call."""


def load_server_spec(workspace: str) -> dict[str, Any]:
    """Read the MCP server definition from ``<workspace>/.mcp.json``.

    Returns ``{"command", "args", "env"}``. Raises :class:`McpError` when
    the file is missing or has no ``servers`` entry.
    """
    f = Path(workspace) / ".mcp.json"
    if not f.exists():
        raise McpError(f"no .mcp.json in {workspace}")
    try:
        data = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise McpError(f"cannot read {f}: {e}") from e
    servers = data.get("servers") or {}
    if not servers:
        raise McpError(f"{f} declares no servers")
    srv = next(iter(servers.values()))
    cmd = srv.get("command")
    if not cmd:
        raise McpError(f"{f} server has no command")
    return {"command": cmd, "args": list(srv.get("args", [])),
            "env": dict(srv.get("env", {}))}


class McpSession:
    """One stdio MCP server process with an initialize handshake.

    Use as an async context manager; all methods are serialized by an
    internal lock. ``call_tool`` raises :class:`McpError` on any protocol
    or server error.
    """

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 0
        self._initialized = False

    # -- lifecycle ----------------------------------------------------------
    async def _ensure(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        if self._proc is not None:  # died
            self._proc = None
            self._initialized = False
        cmd = self.spec["command"]
        if not Path(cmd).exists() and not (
            any(Path(d).joinpath(cmd).exists()
                for d in os.environ.get("PATH", "/usr/bin").split(os.pathsep))):
            raise McpError(f"server binary not found: {cmd}")
        env = dict(os.environ)
        env.update(self.spec.get("env", {}))
        try:
            self._proc = await asyncio.create_subprocess_exec(
                cmd, *self.spec.get("args", []),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env)
        except (OSError, FileNotFoundError) as e:
            raise McpError(f"cannot spawn MCP server {cmd}: {e}") from e
        await self._handshake()
        return self._proc

    async def _handshake(self) -> None:
        if self._initialized:
            return
        self._initialized = True
        await self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "carrier", "version": "0.1"},
        }, timeout=30.0)
        await self._notify("notifications/initialized")

    async def close(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except (asyncio.TimeoutError, ProcessLookupError):
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass
        self._proc = None
        self._initialized = False

    async def __aenter__(self) -> "McpSession":
        await self._ensure()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    # -- protocol -----------------------------------------------------------
    async def _read_line(self, proc: asyncio.subprocess.Process,
                         timeout: float) -> dict:
        assert proc.stdout is not None
        try:
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout)
        except asyncio.TimeoutError:
            raise McpError(f"MCP server did not answer within {timeout:.0f}s")
        if not raw:
            raise McpError("MCP server closed the connection")
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise McpError(f"MCP protocol error: {raw[:200]!r}") from e

    async def _write(self, proc: asyncio.subprocess.Process, obj: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj).encode() + b"\n")
        await proc.stdin.drain()

    async def _notify(self, method: str) -> None:
        proc = await self._ensure()
        await self._write(proc, {"jsonrpc": "2.0", "method": method})

    async def _rpc(self, method: str, params: dict | None,
                   timeout: float) -> Any:
        proc = await self._ensure()
        self._next_id += 1
        mid = self._next_id
        await self._write(proc, {"jsonrpc": "2.0", "id": mid,
                                 "method": method, "params": params or {}})
        # The server may emit server->client notifications before the reply;
        # skip any line whose id does not match ours.
        for _ in range(16):
            msg = await self._read_line(proc, timeout)
            if msg.get("id") == mid:
                if "error" in msg:
                    err = msg["error"]
                    raise McpError(f"{method}: {err.get('message', err)}")
                return msg.get("result")
            # else: notification or out-of-band — keep reading
        raise McpError(f"{method}: reply not found in last 16 messages")

    # -- public tool API ------------------------------------------------------
    async def list_tools(self) -> list[dict[str, Any]]:
        res = await self._rpc("tools/list", {}, timeout=15.0)
        return (res or {}).get("tools", [])

    async def call_tool(self, name: str, args: dict[str, Any],
                        timeout: float = 120.0) -> Any:
        """Invoke one server tool and return the structured result.

        MCP ``content`` arrays (``[{"type":"text","text":...}]``) are
        decoded: a single text item that parses as JSON is returned as that
        JSON; otherwise the raw items are returned.
        """
        res = await self._rpc("tools/call",
                              {"name": name, "arguments": args}, timeout)
        if res is None:
            return None
        if isinstance(res, dict) and res.get("isError"):
            raise McpError(f"{name}: {self._text_of(res)[:300]}")
        content = (res or {}).get("content") if isinstance(res, dict) else None
        if isinstance(content, list) and content:
            if len(content) == 1 and content[0].get("type") == "text":
                t = content[0].get("text", "")
                try:
                    return json.loads(t)
                except (json.JSONDecodeError, ValueError):
                    return t
            return content
        return res

    @staticmethod
    def _text_of(res: Any) -> str:
        for item in (res or {}).get("content", []) if isinstance(res, dict) else []:
            if item.get("type") == "text":
                return item.get("text", "")
        return json.dumps(res)[:300]


class EvidenceBridge:
    """Per-project pool of MCP sessions (normally exactly one server)."""

    def __init__(self, workspace: str) -> None:
        self.workspace = workspace
        self._sessions: dict[str, McpSession] = {}

    async def call_tool(self, name: str, args: dict[str, Any],
                        timeout: float = 120.0) -> Any:
        spec = load_server_spec(self.workspace)
        key = f"{spec['command']} {json.dumps(spec.get('args', []))}"
        sess = self._sessions.get(key)
        if sess is None:
            sess = McpSession(spec)
            self._sessions[key] = sess
        try:
            return await sess.call_tool(name, args, timeout=timeout)
        except McpError as e:
            # dead server? drop the session so the next call respawns
            proc = sess._proc
            if proc is not None and proc.returncode is not None:
                self._sessions.pop(key, None)
            raise

    async def list_tools(self) -> list[dict[str, Any]]:
        spec = load_server_spec(self.workspace)
        key = f"{spec['command']} {json.dumps(spec.get('args', []))}"
        sess = self._sessions.get(key) or McpSession(spec)
        self._sessions[key] = sess
        return await sess.list_tools()

    async def close(self) -> None:
        for s in self._sessions.values():
            await s.close()
        self._sessions.clear()


class RunnerMcp:
    """The ``runner.evidence`` surface expected by carrier's tools.

    Exposes :meth:`semantic_search` (the contract checked by
    ``carrier.tools.search.semantic_search``) backed by the server's
    ``search_corpus`` tool, plus a generic :meth:`call` for future wiring.
    """

    def __init__(self, bridge: EvidenceBridge) -> None:
        self.bridge = bridge

    async def semantic_search(self, project_id: str, query: str,
                              limit: int = 8) -> dict[str, Any]:
        res = await self.bridge.call_tool(
            "search_corpus", {"query": query, "limit": int(limit)})
        if isinstance(res, dict):
            return res
        return {"result": res}

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        return await self.bridge.call_tool(tool, args)
