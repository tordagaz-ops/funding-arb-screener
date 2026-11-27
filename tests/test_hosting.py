"""Tests for the hosting layer: port handling and the HTTP surface.

The three things a host checks are covered here without opening a socket:
``$PORT`` is honoured, ``/health`` answers ``200``, and the MCP endpoint accepts
a real ``initialize`` + ``tools/list`` exchange over ASGI.
"""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from mcp_funding_arb.hosting import (
    DEFAULT_PORT,
    allowed_hosts,
    dns_protection_enabled,
    listen_address,
    register_pages,
    serve,
    transport_from_env,
)

# TestClient sends ``Host: testserver`` by default, which the SDK's DNS-rebinding
# guard correctly rejects with 421. Pointing the client at localhost exercises the
# same allowlist a real deployment uses (`localhost:*`).
LOCAL = "http://localhost:8000"


# --------------------------------------------------------------------------- port


def test_platform_port_wins_over_the_legacy_variable():
    host, port = listen_address({"PORT": "10000", "MCP_PORT": "8000"})
    assert (host, port) == ("0.0.0.0", 10000)


def test_mcp_port_is_used_when_the_platform_sets_nothing():
    assert listen_address({"MCP_PORT": "9001"}) == ("0.0.0.0", 9001)


def test_port_defaults_to_8000():
    assert listen_address({}) == ("0.0.0.0", DEFAULT_PORT)


def test_host_can_be_pinned_for_loopback_only():
    assert listen_address({"PORT": "10000", "MCP_HOST": "127.0.0.1"})[0] == "127.0.0.1"
    assert listen_address({"HOST": "0.0.0.0"})[0] == "0.0.0.0"


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_port_is_not_a_port(blank):
    assert listen_address({"PORT": blank, "MCP_PORT": "8123"})[1] == 8123


@pytest.mark.parametrize("bad", ["eighty", "80 80", "8.0"])
def test_a_malformed_port_fails_loudly(bad):
    with pytest.raises(ValueError, match="integer"):
        listen_address({"PORT": bad})


@pytest.mark.parametrize("out", ["0", "65536", "-1"])
def test_an_out_of_range_port_fails_loudly(out):
    with pytest.raises(ValueError, match="out of range"):
        listen_address({"PORT": out})


# ------------------------------------------------------------------- allowed hosts


def test_localhost_always_gets_in():
    allow = allowed_hosts({}, "0.0.0.0", 10000)
    assert "localhost" in allow
    assert "localhost:*" in allow
    assert "127.0.0.1:*" in allow


def test_render_publishes_its_own_hostname():
    allow = allowed_hosts({"RENDER_EXTERNAL_HOSTNAME": "funding-arb.onrender.com"}, "0.0.0.0", 10000)
    assert "funding-arb.onrender.com" in allow
    assert "funding-arb.onrender.com:10000" in allow


def test_hugging_face_publishes_its_own_hostname():
    # Spaces exports SPACE_HOST inside the container, so the Host check passes
    # without anyone configuring the space by hand.
    allow = allowed_hosts({"SPACE_HOST": "someone-funding-arb.hf.space"}, "0.0.0.0", 7860)
    assert "someone-funding-arb.hf.space" in allow
    assert "someone-funding-arb.hf.space:7860" in allow


def test_a_full_url_and_a_comma_list_both_work():
    allow = allowed_hosts(
        {"MCP_PUBLIC_HOST": "https://bot.example.com/mcp, second.example.com"}, "0.0.0.0", 8000
    )
    assert "bot.example.com" in allow
    assert "second.example.com" in allow
    assert not any("https://" in value for value in allow)
    assert not any("/mcp" in value for value in allow)


def test_a_concrete_host_is_accepted():
    assert "127.0.0.1" in allowed_hosts({"MCP_HOST": "127.0.0.1"}, "127.0.0.1", 8000)


def test_the_wildcard_suffix_is_only_ever_a_port():
    # The middleware understands ``name:*`` and nothing else; a bare ``*`` would
    # silently allow every Host header instead of failing closed.
    assert "*" not in allowed_hosts({}, "0.0.0.0", 8000)


@pytest.mark.parametrize("raw,expected", [(None, True), ("true", True), ("false", False), ("0", False), ("off", False)])
def test_protection_switch(raw, expected):
    env = {} if raw is None else {"MCP_DNS_PROTECTION": raw}
    assert dns_protection_enabled(env) is expected


# --------------------------------------------------------------------- transport

@pytest.mark.parametrize("raw", ["http", "HTTP", "streamable-http", "streamable_http", "streamablehttp"])
def test_http_spellings_normalise(raw):
    assert transport_from_env({"MCP_TRANSPORT": raw}) == "streamable-http"


def test_sse_is_kept():
    assert transport_from_env({"MCP_TRANSPORT": "sse"}) == "sse"


@pytest.mark.parametrize("raw", [None, "", "stdio", "carrier-pigeon"])
def test_everything_else_falls_back_to_stdio(raw):
    env = {} if raw is None else {"MCP_TRANSPORT": raw}
    assert transport_from_env(env) == "stdio"


# -------------------------------------------------------------------- the pages


def _mini_server():
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("mini")

    @server.tool()
    def ping(n: int) -> int:
        """Echo the number back."""
        return n

    return server


def test_health_reports_the_tool_count():
    server = _mini_server()
    register_pages(server, "mini")
    with TestClient(server.streamable_http_app(), base_url=LOCAL) as client:
        response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["server"] == "mini"
    assert body["tools"] == ["ping"]
    assert body["count"] == 1


def test_the_landing_page_is_readable_without_an_mcp_client():
    server = _mini_server()
    register_pages(server, "mini")
    with TestClient(server.streamable_http_app(), base_url=LOCAL) as client:
        page = client.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "mini" in page.text
    # The tool name and its one-line description are what make the page useful.
    assert "ping" in page.text
    assert "Echo the number back." in page.text


def test_a_broken_tool_list_does_not_take_the_page_down(monkeypatch):
    server = _mini_server()
    register_pages(server, "mini")

    async def boom():
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(server, "list_tools", boom)
    with TestClient(server.streamable_http_app(), base_url=LOCAL) as client:
        page = client.get("/")
        health = client.get("/health")
    assert page.status_code == 200
    assert "tool list unavailable" in page.text
    assert health.json()["status"] == "ok"


def test_the_mcp_endpoint_answers_an_initialize_and_a_tool_list():
    server = _mini_server()
    register_pages(server, "mini")
    headers = {"Accept": "application/json, text/event-stream"}
    with TestClient(server.streamable_http_app(), base_url=LOCAL) as client:
        init = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "0"}},
        })
        assert init.status_code == 200
        session = init.headers.get("mcp-session-id")
        listing_headers = dict(headers)
        if session:
            listing_headers["Mcp-Session-Id"] = session
        listed = client.post("/mcp", headers=listing_headers,
                             json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert listed.status_code == 200
    text = listed.text
    payload = json.loads(text.split("data:", 1)[1].strip()) if "data:" in text else json.loads(text)
    assert [tool["name"] for tool in payload["result"]["tools"]] == ["ping"]


# ------------------------------------------------------------------- serve wiring


class _Recorder:
    """Stand-in for a FastMCP instance: records instead of opening a socket."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.settings = type("S", (), {"host": None, "port": None, "stateless_http": None})()

    def run(self, transport: str) -> None:
        self.calls.append(transport)

    def custom_route(self, path, methods=None):  # noqa: ARG002 - registration only
        def decorator(func):
            self.calls.append(f"route:{path}")
            return func
        return decorator

    async def list_tools(self):  # noqa: D401 - protocol shape
        return []


def test_stdio_never_touches_the_http_settings():
    server = _Recorder()
    serve(server, "stdio", name="mini")
    assert server.calls == ["stdio"]
    assert server.settings.host is None


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
def test_http_binds_the_platform_port_and_adds_both_pages(transport, monkeypatch):
    monkeypatch.setenv("PORT", "10000")
    server = _Recorder()
    serve(server, transport, name="mini")
    assert server.settings.host == "0.0.0.0"
    assert server.settings.port == 10000
    assert server.settings.stateless_http is True
    assert server.calls == ["route:/health", "route:/", transport]


def test_stateless_mode_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("MCP_STATELESS", "false")
    server = _Recorder()
    serve(server, "streamable-http", name="mini")
    assert server.settings.stateless_http is False


# --------------------------------------------------------- the real server's pages

TOOLS = ('get_funding_rates', 'scan_funding_opportunities', 'get_funding_history', 'list_venues')


def test_the_real_server_publishes_every_tool_on_the_landing_page():
    from mcp_funding_arb.server import SERVER_NAME, build_server

    server = build_server()
    register_pages(server, SERVER_NAME)
    with TestClient(server.streamable_http_app(), base_url=LOCAL) as client:
        body = client.get("/health").json()
        page = client.get("/")
    assert body["count"] == len(TOOLS)
    assert tuple(body["tools"]) == TOOLS
    for tool in TOOLS:
        assert tool in page.text
