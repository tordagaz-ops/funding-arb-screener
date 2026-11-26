"""End-to-end tests: spawn the server and speak JSON-RPC to it over stdio.

These do not import the package at all. They start ``python -m mcp_funding_arb``
the way a real client would and check the bytes on the wire, so a packaging
mistake, a missing entry point or a stray log line on stdout fails here rather
than in someone's editor.

Tests that reach the five exchanges are marked ``live``.
"""

from __future__ import annotations

import json

import pytest

from .mcp_stdio import StdioServer

pytestmark = pytest.mark.e2e

TOOLS = [
    "get_funding_rates",
    "scan_funding_opportunities",
    "get_funding_history",
    "list_venues",
]


def unwrap(payload: dict) -> dict:
    """Tools return a dict, which FastMCP wraps as ``{"result": {...}}``."""
    if isinstance(payload, dict) and set(payload) == {"result"}:
        inner = payload["result"]
        if isinstance(inner, dict):
            return inner
    return payload


@pytest.fixture(scope="module")
def handshake():
    """One connection, kept open, whose ``initialize`` reply is inspected."""
    with StdioServer() as running:
        reply = running.initialize()
        yield running, reply


@pytest.fixture(scope="module")
def server():
    with StdioServer() as running:
        running.initialize()
        yield running


@pytest.fixture(scope="module")
def russian_server():
    with StdioServer(env={"MCP_LOCALE": "ru"}) as running:
        running.initialize()
        yield running


@pytest.fixture(scope="module")
def spanish_server():
    with StdioServer(env={"MCP_LOCALE": "es"}) as running:
        running.initialize()
        yield running


# --------------------------------------------------------------------------- #
# Protocol
# --------------------------------------------------------------------------- #


def test_the_handshake_names_the_server(handshake):
    _, reply = handshake
    result = reply["result"]
    assert result["serverInfo"]["name"] == "funding-arb-screener"
    assert result["protocolVersion"]


def test_the_handshake_advertises_tools(handshake):
    _, reply = handshake
    assert "tools" in reply["result"]["capabilities"]


def test_the_server_lists_its_four_tools(server):
    names = [tool["name"] for tool in server.list_tools()]
    assert names == TOOLS


def test_the_instructions_survive_the_handshake(handshake):
    _, reply = handshake
    instructions = reply["result"].get("instructions")
    assert instructions, "an agent only knows how to use this blind without them"
    assert "funding" in instructions.lower()


def test_every_tool_carries_its_schema_over_the_wire(server):
    for tool in server.list_tools():
        assert tool["title"], tool["name"]
        assert tool["description"], tool["name"]
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["properties"], tool["name"]


def test_every_tool_documents_its_parameters(server):
    for tool in server.list_tools():
        for name, spec in tool["inputSchema"]["properties"].items():
            assert spec.get("description"), f"{tool['name']}.{name}"


def test_every_tool_is_annotated_read_only(server):
    for tool in server.list_tools():
        annotations = tool.get("annotations") or {}
        assert annotations.get("readOnlyHint") is True, tool["name"]
        assert annotations.get("openWorldHint") is True, tool["name"]


def test_an_unknown_tool_is_a_protocol_error(server):
    response = server.request("tools/call", {"name": "nope", "arguments": {}})
    assert "error" in response or response.get("result", {}).get("isError") is True


def test_a_tool_error_is_returned_as_a_readable_payload(server):
    result = server.call_tool("get_funding_rates", {"symbol": "   "})
    payload = unwrap(
        result.get("structuredContent") or json.loads(result["content"][0]["text"])
    )
    assert payload["error"] == "empty_symbol"
    assert payload["message"]


def test_a_blank_symbol_never_reaches_the_network(server):
    # Five HTTP round trips would take seconds; a local decision takes none.
    payload = unwrap(server.payload("get_funding_history", {"symbol": ""}))
    assert payload["error"] == "empty_symbol"


def test_an_unknown_venue_is_refused_by_the_history_tool(server):
    payload = unwrap(
        server.payload("get_funding_history", {"symbol": "BTC/USDT", "venue": "kraken"})
    )
    assert payload["error"] == "unknown_venue"


def test_a_nonsense_point_count_is_refused(server):
    payload = unwrap(
        server.payload("get_funding_history", {"symbol": "BTC/USDT", "points": 0})
    )
    assert payload["error"] == "invalid_limit"


def test_a_nonsense_sort_key_is_refused(server):
    payload = unwrap(
        server.payload("scan_funding_opportunities", {"sort": "sideways"})
    )
    assert payload["error"] == "invalid_sort"


def test_an_empty_scan_filter_is_refused(server):
    payload = unwrap(server.payload("scan_funding_opportunities", {"limit": 0}))
    assert payload["error"] == "invalid_limit"


def test_the_venue_inventory_needs_no_network(server):
    payload = unwrap(server.payload("list_venues", {"probe": False}))
    assert payload["configured"] == ["bybit", "binance", "okx", "bitget", "gate"]
    assert payload["healthy_count"] == 0
    assert len(payload["venues"]) == 5
    assert payload["failed_venues"] == {}


def test_a_missing_required_argument_is_reported(server):
    response = server.request("tools/call", {"name": "get_funding_rates", "arguments": {}})
    assert "error" in response or response["result"].get("isError") is True


def test_a_wrongly_typed_argument_is_reported(server):
    response = server.request(
        "tools/call",
        {"name": "get_funding_rates", "arguments": {"symbol": "BTC/USDT", "venues": 5}},
    )
    assert "error" in response or response["result"].get("isError") is True


# --------------------------------------------------------------------------- #
# Localization
# --------------------------------------------------------------------------- #


def test_the_locale_env_var_changes_the_language(server, russian_server):
    titles = {tool["name"]: tool["title"] for tool in russian_server.list_tools()}
    english = {tool["name"]: tool["title"] for tool in server.list_tools()}
    assert titles["get_funding_rates"] != english["get_funding_rates"]


def test_the_locale_env_var_speaks_spanish_too(server, spanish_server):
    titles = {tool["name"]: tool["title"] for tool in spanish_server.list_tools()}
    english = {tool["name"]: tool["title"] for tool in server.list_tools()}
    assert titles["scan_funding_opportunities"] != english["scan_funding_opportunities"]


def test_the_server_answers_in_russian_when_asked(russian_server):
    payload = unwrap(russian_server.payload("get_funding_rates", {"symbol": "  "}))
    assert payload["error"] == "empty_symbol"
    assert any("\u0400" <= ch <= "\u04ff" for ch in payload["message"])


def test_the_schema_localizes_parameter_descriptions(russian_server):
    tool = next(
        item for item in russian_server.list_tools() if item["name"] == "get_funding_history"
    )
    description = tool["inputSchema"]["properties"]["venue"]["description"]
    assert any("\u0400" <= ch <= "\u04ff" for ch in description)


def test_spanish_parameter_descriptions_are_spanish(spanish_server):
    tool = next(
        item for item in spanish_server.list_tools() if item["name"] == "get_funding_rates"
    )
    description = tool["inputSchema"]["properties"]["fee_bps"]["description"]
    assert "comisi" in description.lower(), description


def test_the_server_closes_cleanly():
    with StdioServer() as running:
        running.initialize()
    # __exit__ closes stdin and waits; a hang here would fail the suite timeout.


# --------------------------------------------------------------------------- #
# Live: the five real exchanges
# --------------------------------------------------------------------------- #


@pytest.mark.live
def test_live_funding_rates_cover_several_venues(server):
    payload = unwrap(
        server.payload("get_funding_rates", {"symbol": "BTC/USDT"}, timeout=60)
    )
    assert "error" not in payload, payload
    assert payload["symbol"] == "BTC/USDT"
    assert payload["venue_count"] >= 3, payload["failed_venues"]
    for quote in payload["venues"]:
        assert quote["venue"] in {"bybit", "binance", "okx", "bitget", "gate"}
        assert quote["funding_rate"] is not None


@pytest.mark.live
def test_live_spread_matches_its_two_legs(server):
    payload = unwrap(
        server.payload("get_funding_rates", {"symbol": "BTC/USDT"}, timeout=60)
    )
    assert "error" not in payload, payload
    spread = payload["spread"]
    assert spread is not None, payload["venues"]
    assert spread["short_rate"] >= spread["long_rate"]
    assert spread["spread_annualized_pct"] >= 0
    assert spread["breakeven_days"] is None or spread["breakeven_days"] >= 0


@pytest.mark.live
def test_live_scan_returns_rows_sorted_by_annualized(server):
    payload = unwrap(
        server.payload(
            "scan_funding_opportunities",
            {"symbols": ["BTC/USDT", "ETH/USDT", "SOL/USDT"], "limit": 5},
            timeout=90,
        )
    )
    assert "error" not in payload, payload
    assert payload["returned"] == len(payload["rows"])
    annualized = [row["spread_annualized_pct"] for row in payload["rows"]]
    assert annualized == sorted(annualized, reverse=True)


@pytest.mark.live
def test_live_scan_finds_a_venue_pair_for_bitcoin(server):
    payload = unwrap(
        server.payload(
            "scan_funding_opportunities",
            {"symbols": ["BTC/USDT"], "min_annualized_pct": 0, "limit": 3},
            timeout=90,
        )
    )
    assert "error" not in payload, payload
    assert payload["symbols_scanned"] == 1
    row = payload["rows"][0]
    assert row["symbol"] == "BTC/USDT"
    assert row["short_venue"] != row["long_venue"]


@pytest.mark.live
def test_live_history_has_a_sane_interval_and_samples(server):
    payload = unwrap(
        server.payload(
            "get_funding_history",
            {"symbol": "BTC/USDT", "venue": "bybit", "points": 10},
            timeout=60,
        )
    )
    assert "error" not in payload, payload
    assert payload["samples"] > 0
    assert payload["funding_interval_hours"] in {1.0, 2.0, 4.0, 8.0}
    assert len(payload["points"]) == min(10, payload["samples"])
    for point in payload["points"]:
        assert point["timestamp"]
        assert point["rate"] is not None


@pytest.mark.live
def test_live_health_probe_finds_a_majority_of_venues_up(server):
    payload = unwrap(server.payload("list_venues", {"probe": True}, timeout=60))
    assert "error" not in payload, payload
    assert payload["healthy_count"] >= 3, payload["failed_venues"]
    healthy = [entry["name"] for entry in payload["venues"] if entry.get("healthy")]
    assert "bybit" in healthy
