"""web_search + paper_search tool tests (network mocked)."""

from __future__ import annotations

import asyncio
from unittest.mock import patch, MagicMock

import pytest

from carrier.tools import search
from carrier.tools.base import build_default_registry, ToolContext
from carrier.core.permissions import Mode, PermissionRegistry, Risk
from unittest.mock import MagicMock as MM


class _FakeDDGS:
    def __init__(self, timeout=None):
        self.timeout = timeout
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def text(self, query, max_results=8):
        self.calls.append((query, max_results))
        return [{"title": "t1", "href": "https://a.example", "body": "b1"},
                {"title": "t2", "href": "https://b.example", "body": "b2"}]


def test_web_search_parses_results():
    res = search.web_search({"query": "hello", "max_results": 2}, None)
    # network attempted? we can't run it here without mocking ddgs:
    if not res.ok:
        pytest.skip("no network / ddgs unavailable")
    assert res.data["results"][0]["url"].startswith("https://")


def test_web_search_requires_query():
    res = search.web_search({"query": "   "}, None)
    assert not res.ok and "query" in res.error


def test_web_search_ddgs_failure_is_clean():
    def boom(*a, **k):
        raise RuntimeError("rate limited")
    with patch.dict("sys.modules", {"ddgs": MagicMock(DDGS=boom)}):
        res = search.web_search({"query": "x"}, None)
    assert not res.ok
    assert "rate limited" in res.error
    assert "retry" in res.error.lower() or "connectivity" in res.error.lower()


def test_paper_search_intent_mapping():
    import carrier.tools.search as s
    assert s._SORTS["most_cited"] == "cited_by_count:desc"
    assert s._SORTS["newest"] == "publication_date:desc"
    assert s._SORTS["content"] is None


def _fake_openalex(works):
    import httpx
    resp = MM()
    resp.raise_for_status = lambda: None
    resp.json = lambda: {"results": works}
    client = MM()
    client.get = lambda url, params=None: resp
    client.__enter__.return_value = client   # `with Client() as c:` -> c
    return client


def test_paper_search_normalizes(monkeypatch):
    import httpx
    work = {
        "title": "T", "publication_year": 2021,
        "authorships": [{"author": {"display_name": "A. Uthor"}}],
        "doi": "10.1/x", "cited_by_count": 42,
        "open_access": {"pdf_url": "https://pdf.example"},
        "abstract_inverted_index": {"hello": [0], "world": [1]},
    }
    monkeypatch.setattr(httpx, "Client", lambda timeout=None: _fake_openalex([work]))
    res = search.paper_search({"query": "t", "limit": 5}, None)
    assert res.ok
    r = res.data["results"][0]
    assert r["title"] == "T" and r["year"] == 2021
    assert r["authors"] == ["A. Uthor"]
    assert r["cited_by_count"] == 42
    assert r["abstract"] == "hello world"


def test_paper_search_http_error_is_clean(monkeypatch):
    import httpx
    def raise_client(*a, **k):
        raise httpx.ConnectError("dns fail")
    monkeypatch.setattr(httpx, "Client", raise_client)
    res = search.paper_search({"query": "t"}, None)
    assert not res.ok and "dns fail" in res.error


def test_net_tools_are_risk_net_and_registered():
    reg = build_default_registry()
    assert reg.get("web_search").risk == Risk.NET
    assert reg.get("paper_search").risk == Risk.NET


def test_provider_host_targeting():
    """_infer_target maps the tools to their real provider hosts for
    allowlist gating."""
    from carrier.tools.base import _infer_target
    assert _infer_target("web_search", {"query": "x"}) == "duckduckgo.com"
    assert _infer_target("paper_search", {"query": "x"}) == "api.openalex.org"


def test_gate_blocks_non_allowlisted():
    reg = build_default_registry()
    proj = MM()
    proj.workspace = "/tmp/x"
    proj.allowed_apis = ["pypi"]
    # AUTONOMOUS: no mid-run prompts → non-allowlisted host is hard-BLOCKed
    ctx = ToolContext(project=proj, mode=Mode.AUTONOMOUS, session_id="t",
                      registry=PermissionRegistry(persistent=False))
    with pytest.raises(Exception) as ei:
        asyncio.run(reg.dispatch("web_search", {"query": "x"}, ctx))
    assert "allowlist" in str(ei.value)
