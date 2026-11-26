"""MCP stdio bridge tests: protocol, content decoding, error surfacing.

A tiny fake MCP server (newline JSON-RPC over stdio) stands in for the
evidence server, so the tests exercise the real framing/handshake paths.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from carrier.agent.mcp_bridge import (McpError, McpSession, load_server_spec)

FAKE_SERVER = textwrap.dedent("""
    import json, sys
    for line in sys.stdin:
        msg = json.loads(line)
        m, i = msg.get("method"), msg.get("id")
        if m == "initialize":
            print(json.dumps({"jsonrpc": "2.0", "id": i, "result": {
                "protocolVersion": "2024-11-05", "serverInfo": {"name": "fake"}}}), flush=True)
        elif m == "tools/list":
            print(json.dumps({"jsonrpc": "2.0", "id": i, "result": {"tools": [
                {"name": "search_corpus", "description": "d", "inputSchema": {}}]}}), flush=True)
        elif m == "tools/call":
            name = msg["params"]["name"]
            if name == "ok_text":
                print(json.dumps({"jsonrpc": "2.0", "id": i, "result": {
                    "content": [{"type": "text", "text": "plain answer"}]}}), flush=True)
            elif name == "ok_json":
                print(json.dumps({"jsonrpc": "2.0", "id": i, "result": {
                    "content": [{"type": "text", "text": json.dumps([{"a": 1}])}]}}), flush=True)
            elif name == "fail":
                print(json.dumps({"jsonrpc": "2.0", "id": i, "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "boom"}]}}), flush=True)
            else:
                print(json.dumps({"jsonrpc": "2.0", "id": i, "result": {
                    "content": [{"type": "text", "text": "echo:" + name}]}}), flush=True)
    """)


@pytest.fixture()
def fake_server(tmp_path: Path):
    server = tmp_path / "fake_server.py"
    server.write_text(FAKE_SERVER)
    spec = {"command": sys.executable, "args": [str(server)], "env": {}}
    return spec


def test_handshake_and_call(fake_server):
    import asyncio
    async def go():
        async with McpSession(fake_server) as s:
            tools = await s.list_tools()
            assert [t["name"] for t in tools] == ["search_corpus"]
            assert await s.call_tool("ok_text", {}) == "plain answer"
            assert await s.call_tool("ok_json", {}) == [{"a": 1}]
            assert await s.call_tool("other", {"x": 1}) == "echo:other"
    asyncio.run(go())


def test_iserror_raises(fake_server):
    import asyncio
    async def go():
        async with McpSession(fake_server) as s:
            with pytest.raises(McpError, match="boom"):
                await s.call_tool("fail", {})
    asyncio.run(go())


def test_dead_binary_raises():
    import asyncio
    async def go():
        s = McpSession({"command": "/nonexistent/mcp-server", "args": [],
                        "env": {}})
        with pytest.raises(McpError, match="not found"):
            await s.list_tools()
        await s.close()
    asyncio.run(go())


def test_load_server_spec_missing(tmp_path: Path):
    with pytest.raises(McpError, match=".mcp.json"):
        load_server_spec(str(tmp_path))


def test_load_server_spec_parses(tmp_path: Path):
    (tmp_path / ".mcp.json").write_text(json.dumps(
        {"servers": {"x": {"command": "/bin/echo", "args": ["hi"],
                           "env": {"A": "1"}}}}))
    spec = load_server_spec(str(tmp_path))
    assert spec == {"command": "/bin/echo", "args": ["hi"], "env": {"A": "1"}}
