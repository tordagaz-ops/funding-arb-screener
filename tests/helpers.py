"""Test doubles: one mock transport that speaks all five venues.

The adapters are tested against payloads shaped exactly like the real APIs
(including the venue-specific quirks: strings instead of numbers, Bybit's
``retCode`` on HTTP 200, OKX's or Bitget's ``code`` envelope, Gate's dict-shaped
errors). Each handler is a function of the request, so a test can assert on the
parameters the adapter actually sent.

The fixture numbers are deliberately readable:

* ``BTC/USDT`` — five venues, rates 0.00005 … 0.00015, so the spread is exactly
  0.0001 per 8h period (1 bp, 10.95% annualized) and break-even is 22 periods.
* ``ETH/USDT`` — four venues, Bybit on a 4h interval, so annualization has to use
  each leg's own interval.
* ``SOL/USDT`` — two venues only, both negative: still a valid spread.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any, Callable, Iterable

import httpx

from mcp_funding_arb.venues import MarketData, build_venues

BYBIT = "https://api.bybit.com"
BINANCE = "https://fapi.binance.com"
OKX = "https://www.okx.com"
BITGET = "https://api.bitget.com"
GATE = "https://api.gateio.ws"

# canonical symbol -> {venue: rate}
RATES: dict[str, dict[str, float]] = {
    "BTC/USDT": {
        "bybit": 0.00010,
        "binance": 0.00012,
        "okx": 0.00008,
        "bitget": 0.00015,
        "gate": 0.00005,
    },
    "ETH/USDT": {
        "bybit": 0.00020,
        "binance": 0.00005,
        "okx": 0.00010,
        "bitget": 0.00010,
    },
    "SOL/USDT": {
        "bybit": -0.00005,
        "binance": -0.00020,
    },
}

INTERVALS: dict[str, dict[str, float]] = {
    "bybit": {"BTC/USDT": 8.0, "ETH/USDT": 4.0, "SOL/USDT": 8.0},
    "binance": {"BTC/USDT": 8.0, "ETH/USDT": 8.0, "SOL/USDT": 8.0},
    "okx": {"BTC/USDT": 8.0, "ETH/USDT": 8.0},
    "bitget": {"BTC/USDT": 8.0, "ETH/USDT": 8.0},
    "gate": {"BTC/USDT": 8.0},
}

TURNOVER: dict[str, dict[str, float]] = {
    "bybit": {"BTC/USDT": 5.0e9, "ETH/USDT": 2.0e9, "SOL/USDT": 4.0e8},
    "binance": {"BTC/USDT": 1.2e10, "ETH/USDT": 6.0e9, "SOL/USDT": 1.0e9},
    "okx": {"BTC/USDT": 3.0e9, "ETH/USDT": 1.5e9},
    "bitget": {"BTC/USDT": 8.0e8, "ETH/USDT": 5.0e8},
    "gate": {"BTC/USDT": 2.0e8},
}

PRICES = {"BTC/USDT": 60000.0, "ETH/USDT": 3000.0, "SOL/USDT": 150.0}

FUNDING_REJECT = f"{int(1_767_000_000_000)}"


# --------------------------------------------------------------------------- #
# Payload builders (wire formats)
# --------------------------------------------------------------------------- #


def _split(symbol: str) -> tuple[str, str]:
    base, _, quote = symbol.partition("/")
    return base, quote


def bybit_symbol(symbol: str) -> str:
    base, quote = _split(symbol)
    return f"{base}{quote}"


def gate_symbol(symbol: str) -> str:
    base, quote = _split(symbol)
    return f"{base}_{quote}"


def okx_inst(symbol: str) -> str:
    base, quote = _split(symbol)
    return f"{base}-{quote}-SWAP"


def _next_funding(symbol: str) -> int:
    return 1_767_038_400_000 + (hash(symbol) % 8) * 3_600_000


def bybit_tickers(symbols: Iterable[str] | None, rates: dict[str, dict[str, float]]) -> dict:
    rows = []
    for symbol, by_venue in rates.items():
        if "bybit" not in by_venue:
            continue
        if symbols is not None and symbol not in symbols:
            continue
        price = PRICES[symbol]
        rows.append(
            {
                "symbol": bybit_symbol(symbol),
                "lastPrice": f"{price}",
                "indexPrice": f"{price - 1}",
                "markPrice": f"{price + 1}",
                "turnover24h": f"{TURNOVER['bybit'].get(symbol, 0.0)}",
                "fundingRate": f"{by_venue['bybit']}",
                "nextFundingTime": str(_next_funding(symbol)),
                "openInterestValue": "10000",
            }
        )
    return {"retCode": 0, "retMsg": "OK", "result": {"category": "linear", "list": rows}}


def bybit_instruments(intervals: dict[str, dict[str, float]]) -> dict:
    rows = [
        {
            "symbol": bybit_symbol(symbol),
            "fundingInterval": int(hours * 60),
            "contractType": "LinearPerpetual",
        }
        for symbol, hours in intervals["bybit"].items()
    ]
    return {"retCode": 0, "retMsg": "OK", "result": {"list": rows, "nextPageCursor": ""}}


def bybit_history(symbol: str, rate: float, count: int = 5) -> dict:
    start = 1_766_000_000_000
    rows = [
        {
            "symbol": bybit_symbol(symbol),
            "fundingRate": f"{rate}",
            "fundingRateTimestamp": str(start + index * 8 * 3_600_000),
        }
        for index in range(count)
    ]
    return {"retCode": 0, "retMsg": "OK", "result": {"category": "linear", "list": rows}}


def binance_premium(symbols: Iterable[str] | None, rates: dict[str, dict[str, float]]) -> Any:
    rows = []
    for symbol, by_venue in rates.items():
        if "binance" not in by_venue:
            continue
        if symbols is not None and symbol not in symbols:
            continue
        price = PRICES[symbol]
        rows.append(
            {
                "symbol": bybit_symbol(symbol),
                "markPrice": f"{price + 0.5}",
                "indexPrice": f"{price}",
                "lastFundingRate": f"{by_venue['binance']}",
                "nextFundingTime": _next_funding(symbol),
                "time": 1_767_000_000_000,
            }
        )
    if symbols is not None and len(rows) == 1:
        return rows[0]
    return rows


def binance_turnover(symbols: Iterable[str] | None) -> Any:
    rows = [
        {
            "symbol": bybit_symbol(symbol),
            "quoteVolume": f"{TURNOVER['binance'].get(symbol, 0.0)}",
        }
        for symbol in TURNOVER["binance"]
        if symbols is None or symbol in symbols
    ]
    if symbols is not None and len(rows) == 1:
        return rows[0]
    return rows


def binance_history(symbol: str, rate: float, count: int = 5) -> list[dict]:
    start = 1_766_000_000_000
    return [
        {
            "symbol": bybit_symbol(symbol),
            "fundingRate": f"{rate}",
            "fundingTime": start + index * 8 * 3_600_000,
        }
        for index in range(count)
    ]


def okx_instruments(intervals: dict[str, dict[str, float]]) -> dict:
    data = [
        {
            "instId": okx_inst(symbol),
            "settleCcy": "USDT",
            "state": "live",
            "ctVal": "0.01",
        }
        for symbol in intervals["okx"]
    ]
    return {"code": "0", "msg": "", "data": data}


def okx_tickers(rates: dict[str, dict[str, float]]) -> dict:
    data = []
    for symbol, by_venue in rates.items():
        if "okx" not in by_venue:
            continue
        price = PRICES[symbol]
        base_volume = TURNOVER["okx"].get(symbol, 0.0) / price
        data.append(
            {
                "instId": okx_inst(symbol),
                "last": f"{price}",
                "volCcy24h": f"{base_volume}",
                "vol24h": f"{base_volume * 10}",
            }
        )
    return {"code": "0", "msg": "", "data": data}


def okx_marks() -> dict:
    data = [
        {"instId": okx_inst(symbol), "markPx": f"{PRICES[symbol] + 0.25}"}
        for symbol in PRICES
    ]
    return {"code": "0", "msg": "", "data": data}


def okx_funding(inst_id: str, rate: float, interval: float = 8.0) -> dict:
    funding_time = _next_funding(inst_id) - int(interval * 3_600_000)
    return {
        "code": "0",
        "msg": "",
        "data": [
            {
                "instId": inst_id,
                "fundingRate": f"{rate}",
                "fundingTime": str(funding_time),
                "nextFundingTime": str(_next_funding(inst_id)),
            }
        ],
    }


def okx_history(inst_id: str, rate: float, count: int = 5) -> dict:
    start = 1_766_000_000_000
    data = [
        {"instId": inst_id, "fundingRate": f"{rate}", "fundingTime": str(start + i * 8 * 3_600_000)}
        for i in range(count)
    ]
    return {"code": "0", "msg": "", "data": data}


def bitget_tickers(symbols: Iterable[str] | None, rates: dict[str, dict[str, float]]) -> dict:
    data = []
    for symbol, by_venue in rates.items():
        if "bitget" not in by_venue:
            continue
        if symbols is not None and symbol not in symbols:
            continue
        price = PRICES[symbol]
        data.append(
            {
                "symbol": bybit_symbol(symbol),
                "lastPr": f"{price}",
                "markPrice": f"{price + 0.75}",
                "indexPrice": f"{price}",
                "fundingRate": f"{by_venue['bitget']}",
                "nextFundingTime": str(_next_funding(symbol)),
                "usdtVolume": f"{TURNOVER['bitget'].get(symbol, 0.0)}",
            }
        )
    return {"code": "00000", "msg": "success", "data": data}


def bitget_history(symbol: str, rate: float, count: int = 5) -> dict:
    start = 1_766_000_000_000
    data = [
        {"symbol": bybit_symbol(symbol), "fundingRate": f"{rate}", "fundingTime": str(start + i * 8 * 3_600_000)}
        for i in range(count)
    ]
    return {"code": "00000", "msg": "success", "data": data}


def gate_tickers(symbols: Iterable[str] | None, rates: dict[str, dict[str, float]]) -> Any:
    rows = []
    for symbol, by_venue in rates.items():
        if "gate" not in by_venue:
            continue
        if symbols is not None and symbol not in symbols:
            continue
        price = PRICES[symbol]
        rows.append(
            {
                "contract": gate_symbol(symbol),
                "last": f"{price}",
                "mark_price": f"{price + 0.2}",
                "index_price": f"{price}",
                "funding_rate": f"{by_venue['gate']}",
                "volume_24h_quote": f"{TURNOVER['gate'].get(symbol, 0.0)}",
            }
        )
    return rows


def gate_history(symbol: str, rate: float, count: int = 5) -> list[dict]:
    start = 1_766_000_000
    return [
        {"t": start + index * 8 * 3_600, "r": f"{rate}"}
        for index in range(count)
    ]


# --------------------------------------------------------------------------- #
# The transport
# --------------------------------------------------------------------------- #


def handler_factory(
    rates: dict[str, dict[str, float]] | None = None,
    intervals: dict[str, dict[str, float]] | None = None,
    calls: list[tuple[str, str]] | None = None,
    fail: dict[str, int] | None = None,
    slow: set[str] | None = None,
) -> Callable[[httpx.Request], Any]:
    """Build a mock handler that routes by host and path."""
    table = rates if rates is not None else RATES
    spans = intervals if intervals is not None else INTERVALS
    broken = fail or {}
    sleepy = slow or set()
    log = calls if calls is not None else []

    async def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        params = dict(request.url.params)
        log.append((host, path))

        venue = {
            "api.bybit.com": "bybit",
            "fapi.binance.com": "binance",
            "www.okx.com": "okx",
            "api.bitget.com": "bitget",
            "api.gateio.ws": "gate",
        }.get(host, "unknown")

        if venue in broken:
            return httpx.Response(broken[venue], json={"error": "boom"})
        if venue in sleepy:
            await asyncio.sleep(30.0)

        requested = _symbol_from_params(venue, params)
        if requested:
            # Adapters send the venue's own spelling; the fixture tables are
            # keyed by the canonical pair, so translate before filtering.
            resolved = [c for c in (_canonical(s, table) for s in requested) if c]
            symbols = resolved or ["__unlisted__"]
        else:
            symbols = None
        raw_symbol = requested[0] if requested else None

        if host == "api.bybit.com":
            if path == "/v5/market/tickers":
                return httpx.Response(200, json=bybit_tickers(symbols, table))
            if path == "/v5/market/instruments-info":
                return httpx.Response(200, json=bybit_instruments(spans))
            if path == "/v5/market/funding/history":
                target = _canonical(raw_symbol, table)
                return httpx.Response(
                    200, json=bybit_history(target, table[target]["bybit"])
                )

        if host == "fapi.binance.com":
            if path == "/fapi/v1/premiumIndex":
                return httpx.Response(200, json=binance_premium(symbols, table))
            if path == "/fapi/v1/ticker/24hr":
                return httpx.Response(200, json=binance_turnover(symbols))
            if path == "/fapi/v1/fundingInfo":
                return httpx.Response(200, json=[])
            if path == "/fapi/v1/fundingRate":
                target = _canonical(raw_symbol, table)
                return httpx.Response(
                    200, json=binance_history(target, table[target]["binance"])
                )

        if host == "www.okx.com":
            if path == "/api/v5/public/instruments":
                return httpx.Response(200, json=okx_instruments(spans))
            if path == "/api/v5/market/tickers":
                return httpx.Response(200, json=okx_tickers(table))
            if path == "/api/v5/public/mark-price":
                return httpx.Response(200, json=okx_marks())
            if path == "/api/v5/public/funding-rate":
                inst = params.get("instId", "")
                target = _canonical(inst, table)
                if target is None:
                    return httpx.Response(200, json={"code": "51001", "msg": "no instrument", "data": []})
                return httpx.Response(
                    200,
                    json=okx_funding(
                        inst, table[target]["okx"], spans["okx"][target]
                    ),
                )
            if path == "/api/v5/public/funding-rate-history":
                inst = params.get("instId", "")
                target = _canonical(inst, table)
                return httpx.Response(200, json=okx_history(inst, table[target]["okx"]))

        if host == "api.bitget.com":
            if path == "/api/v2/mix/market/tickers":
                return httpx.Response(200, json=bitget_tickers(symbols, table))
            if path == "/api/v2/mix/market/history-fund-rate":
                target = _canonical(raw_symbol, table)
                return httpx.Response(
                    200, json=bitget_history(target, table[target]["bitget"])
                )

        if host == "api.gateio.ws":
            if path == "/api/v4/futures/usdt/tickers":
                return httpx.Response(200, json=gate_tickers(symbols, table))
            if path == "/api/v4/futures/usdt/funding_rate":
                target = _canonical(params.get("contract"), table)
                return httpx.Response(
                    200, json=gate_history(target, table[target]["gate"])
                )

        return httpx.Response(404, json={"error": f"unhandled {host}{path}"})

    return handler


def _symbol_from_params(venue: str, params: dict[str, str]) -> list[str] | None:
    """Extract a single requested symbol from the query, if the adapter sent one."""
    raw = (
        params.get("symbol")
        or params.get("instId")
        or params.get("contract")
    )
    return [raw] if raw else None


def _canonical(raw: str | None, table: dict[str, dict[str, float]]) -> str | None:
    """Map a venue spelling back to the canonical pair used as a table key."""
    if not raw:
        return None
    if raw in table:
        return raw
    for symbol in table:
        for candidate in (bybit_symbol(symbol), gate_symbol(symbol), okx_inst(symbol)):
            if raw == candidate:
                return symbol
    return None


def make_market(
    rates: dict[str, dict[str, float]] | None = None,
    intervals: dict[str, dict[str, float]] | None = None,
    calls: list[tuple[str, str]] | None = None,
    fail: dict[str, int] | None = None,
    slow: set[str] | None = None,
) -> MarketData:
    transport = httpx.MockTransport(
        handler_factory(rates, intervals, calls, fail, slow)
    )
    venues = build_venues(transport=transport)
    for venue in venues.values():
        # The cache would otherwise hide the second call in caching tests.
        venue.cache = venue.cache.__class__(max_entries=64)
    return MarketData(venues)


def patch_ttl(venue: Any, quote_ttl: float = 0.0, instrument_ttl: float = 0.0) -> None:
    """Reset a venue's cache so a test starts from a cold state."""
    venue.cache = venue.cache.__class__(max_entries=64)


def json_round(value: Any) -> Any:
    """Serialise and re-parse, to prove a payload is JSON-clean."""
    return json.loads(json.dumps(value))


# --------------------------------------------------------------------------- #
# In-process MCP session (tool-level tests)
# --------------------------------------------------------------------------- #


def payload_of(result: Any) -> dict[str, Any]:
    """Extract the dict a tool returned, whatever shape FastMCP chose."""
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        if set(structured) == {"result"}:
            return structured["result"]
        return structured
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"tool returned no readable payload: {result!r}")


@asynccontextmanager
async def session(locale: str = "en", market: MarketData | None = None):
    """Run the server in-process and yield a connected client session."""
    from mcp.shared.memory import create_connected_server_and_client_session

    from mcp_funding_arb.i18n import Locale
    from mcp_funding_arb.server import build_server

    server = build_server(locale=Locale(locale), market=market or make_market())
    async with create_connected_server_and_client_session(server) as client:
        yield client


async def call(client: Any, name: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(name, arguments)
    return payload_of(result)


async def call_result(client: Any, name: str, **arguments: Any) -> Any:
    """Call a tool and return the raw result, error or not."""
    return await client.call_tool(name, arguments)


async def tool_specs(client: Any) -> dict[str, dict[str, Any]]:
    listing = await client.list_tools()
    return {
        tool.name: {
            "title": tool.title,
            "description": tool.description,
            "schema": tool.inputSchema,
            "annotations": tool.annotations,
        }
        for tool in listing.tools
    }

