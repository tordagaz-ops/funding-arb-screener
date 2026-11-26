"""Unit tests: parsing, arithmetic, adapters, tools, i18n and server surface.

No network: every adapter is driven by the mock transport in ``tests.helpers``,
which speaks the five real wire formats. Live checks live in ``test_live.py``.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from mcp_funding_arb.funding import (
    DEFAULT_INTERVAL_HOURS,
    HOURS_PER_YEAR,
    FundingPoint,
    Quote,
    annualized_pct,
    history_stats,
    normalize_symbol,
    quote_symbol,
    split_symbol,
    spread_from,
)
from mcp_funding_arb.i18n import MESSAGES, SUPPORTED_LOCALES, Locale, detect_locale
from mcp_funding_arb.venues import (
    VENUE_NAMES,
    BinanceVenue,
    BitgetVenue,
    BybitVenue,
    GateVenue,
    MarketData,
    OkxVenue,
    build_venues,
)

from .helpers import (
    RATES,
    call,
    call_result,
    json_round,
    make_market,
    session,
    tool_specs,
)

BTC = "BTC/USDT"
ETH = "ETH/USDT"
SOL = "SOL/USDT"


# --------------------------------------------------------------------------- #
# Symbol handling
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("BTC/USDT", "BTC/USDT"),
        ("btc/usdt", "BTC/USDT"),
        ("BTCUSDT", "BTC/USDT"),
        ("BTC-USDT", "BTC/USDT"),
        ("BTC_USDT", "BTC/USDT"),
        ("BTC-USDT-SWAP", "BTC/USDT"),
        ("XBTUSD", "BTC/USD"),
        (" ethusdt ", "ETH/USDT"),
        ("1000PEPEUSDT", "1000PEPE/USDT"),
    ],
)
def test_symbol_spellings_normalize(raw: str, expected: str) -> None:
    assert normalize_symbol(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "USDT", "12345", "!!!", 42.5])
def test_unusable_symbols_are_rejected(raw: object) -> None:
    assert normalize_symbol(raw) is None


def test_symbol_helpers_round_trip() -> None:
    assert split_symbol("BTC/USDT") == ("BTC", "USDT")
    assert quote_symbol("BTC", "USDT") == "BTC/USDT"


# --------------------------------------------------------------------------- #
# Funding arithmetic
# --------------------------------------------------------------------------- #


def test_annualization_uses_the_interval() -> None:
    # 0.0001 per 8h = 3 periods a day = 1095 a year = 10.95%
    assert annualized_pct(0.0001, 8.0) == pytest.approx(10.95)
    # The same rate on a 4h interval is twice as frequent.
    assert annualized_pct(0.0001, 4.0) == pytest.approx(21.9)
    assert annualized_pct(0.0001, 1.0) == pytest.approx(87.6)


def test_annualization_of_nothing_is_none() -> None:
    assert annualized_pct(None, 8.0) is None


def test_annualization_survives_a_zero_interval() -> None:
    assert annualized_pct(0.0001, 0.0) == pytest.approx(
        0.0001 * (HOURS_PER_YEAR / DEFAULT_INTERVAL_HOURS) * 100
    )


def test_quote_derived_values() -> None:
    quote = Quote(
        venue="bybit",
        symbol=BTC,
        venue_symbol="BTCUSDT",
        rate=0.0001,
        interval_hours=8.0,
        mark_price=60_006.0,
        index_price=60_000.0,
    )
    assert quote.period_pct == pytest.approx(0.01)
    assert quote.annualized == pytest.approx(10.95)
    assert quote.basis_bps == pytest.approx(1.0)


def test_quote_without_prices_has_no_basis() -> None:
    quote = Quote(venue="okx", symbol=BTC, venue_symbol="BTC-USDT-SWAP", rate=None)
    assert quote.basis_bps is None
    assert quote.period_pct is None
    assert quote.annualized is None


# --------------------------------------------------------------------------- #
# Spread
# --------------------------------------------------------------------------- #


def _quote(venue: str, rate: float | None, interval: float = 8.0) -> Quote:
    return Quote(
        venue=venue,
        symbol=BTC,
        venue_symbol=venue.upper(),
        rate=rate,
        interval_hours=interval,
        mark_price=60_000.0,
        index_price=60_000.0,
    )


def test_spread_picks_highest_and_lowest() -> None:
    quotes = [_quote("bybit", 0.0001), _quote("binance", 0.00012), _quote("gate", 0.00005)]
    spread = spread_from(quotes)
    assert spread is not None
    assert spread.short_venue == "binance"
    assert spread.long_venue == "gate"
    assert spread.per_period_pct == pytest.approx(0.007)


def test_spread_needs_two_venues() -> None:
    assert spread_from([_quote("bybit", 0.0001)]) is None
    assert spread_from([]) is None


def test_spread_ignores_venues_without_a_rate() -> None:
    spread = spread_from([_quote("bybit", 0.0001), _quote("okx", None), _quote("gate", 0.0002)])
    assert spread is not None
    assert spread.short_venue == "gate"
    assert spread.long_venue == "bybit"


def test_spread_of_equal_rates_is_not_an_opportunity() -> None:
    assert spread_from([_quote("bybit", 0.0001), _quote("okx", 0.0001)]) is None


def test_spread_annualizes_each_leg_with_its_own_interval() -> None:
    # Short leg 0.0002 on a 4h interval annualizes to 43.8%, the long leg
    # 0.0001 on 8h to 10.95% — so the edge is 32.85%, not the naive 10.95%.
    spread = spread_from([_quote("bybit", 0.0002, 4.0), _quote("binance", 0.0001, 8.0)])
    assert spread is not None
    assert spread.annualized == pytest.approx(43.8 - 10.95)


def test_break_even_counts_four_fee_payments() -> None:
    spread = spread_from([_quote("bybit", 0.0002), _quote("gate", 0.0001)])
    assert spread is not None
    # 2 bp of edge per period, 5.5 bp per leg per side, four touches = 22 bp.
    assert spread.breakeven_periods(5.5) == pytest.approx(22.0)
    assert spread.breakeven_days(5.5) == pytest.approx(22.0 * 8 / 24)


def test_break_even_of_a_negative_spread_is_unknown() -> None:
    spread = spread_from([_quote("bybit", 0.0001), _quote("gate", 0.0001)])
    assert spread is None


def test_price_gap_between_legs() -> None:
    short = Quote(
        venue="bybit", symbol=BTC, venue_symbol="BTCUSDT", rate=0.0002, mark_price=60_060.0
    )
    long = Quote(
        venue="gate", symbol=BTC, venue_symbol="BTC_USDT", rate=0.0001, mark_price=60_000.0
    )
    spread = spread_from([short, long])
    assert spread is not None
    assert spread.price_gap_bps == pytest.approx(9.995, abs=0.01)


# --------------------------------------------------------------------------- #
# History statistics
# --------------------------------------------------------------------------- #


def test_history_stats_are_computed_from_rates() -> None:
    points = [FundingPoint(1, 0.0001), FundingPoint(2, 0.0002), FundingPoint(3, -0.0001)]
    stats = history_stats(points, 8.0)
    assert stats.count == 3
    assert stats.last_rate == pytest.approx(0.0001)
    assert stats.mean_rate == pytest.approx(0.0002 / 3)
    assert stats.median_rate == pytest.approx(0.0001)
    assert stats.min_rate == pytest.approx(-0.0001)
    assert stats.max_rate == pytest.approx(0.0002)
    assert stats.positive_share == pytest.approx(2 / 3)


def test_history_stats_of_an_empty_series() -> None:
    stats = history_stats([], 8.0)
    assert stats.count == 0
    assert stats.mean_rate is None
    assert stats.annualized_mean is None
    assert stats.cumulative_pct is None


def test_history_stats_cumulative_and_annualized() -> None:
    points = [FundingPoint(i, 0.0001) for i in range(10)]
    stats = history_stats(points, 8.0)
    assert stats.cumulative_pct == pytest.approx(0.1)
    assert stats.annualized_mean == pytest.approx(10.95)
    assert stats.stdev_rate == pytest.approx(0.0)


# --------------------------------------------------------------------------- #
# Adapters
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_each_adapter_parses_its_own_wire_format() -> None:
    market = make_market()
    quotes, failures = await market.snapshot(BTC)
    assert failures == {}
    assert set(quotes) == set(VENUE_NAMES)
    for venue, expected in RATES[BTC].items():
        assert quotes[venue].rate == pytest.approx(expected)
        assert quotes[venue].symbol == BTC
    assert quotes["bybit"].venue_symbol == "BTCUSDT"
    assert quotes["gate"].venue_symbol == "BTC_USDT"
    assert quotes["okx"].venue_symbol == "BTC-USDT-SWAP"


@pytest.mark.asyncio
async def test_okx_interval_is_derived_from_the_two_timestamps() -> None:
    quotes, _ = await make_market().snapshot(BTC)
    # The mock publishes fundingTime and nextFundingTime 8h apart.
    assert quotes["okx"].interval_hours == pytest.approx(8.0)


@pytest.mark.asyncio
async def test_bybit_interval_comes_from_instruments_info() -> None:
    quotes, _ = await make_market().snapshot(ETH)
    assert quotes["bybit"].interval_hours == pytest.approx(4.0)


@pytest.mark.asyncio
async def test_turnover_is_parsed_per_venue() -> None:
    quotes, _ = await make_market().snapshot(BTC)
    assert quotes["bybit"].turnover_24h == pytest.approx(5.0e9)
    assert quotes["binance"].turnover_24h == pytest.approx(1.2e10)
    # OKX publishes base volume, so turnover is volume * price.
    assert quotes["okx"].turnover_24h == pytest.approx(3.0e9, rel=1e-9)


@pytest.mark.asyncio
async def test_gate_uses_its_underscore_symbol() -> None:
    calls: list[tuple[str, str]] = []
    market = make_market(calls=calls)
    await market.snapshot(BTC, ["gate"])
    assert ("api.gateio.ws", "/api/v4/futures/usdt/tickers") in calls


@pytest.mark.asyncio
async def test_an_http_failure_becomes_a_venue_failure_not_an_exception() -> None:
    quotes, failures = await make_market(fail={"gate": 500}).snapshot(BTC)
    assert "gate" in failures
    assert set(quotes) == set(VENUE_NAMES) - {"gate"}


@pytest.mark.asyncio
async def test_a_hanging_venue_times_out_and_the_rest_survive() -> None:
    quotes, failures = await make_market(slow={"bitget"}).snapshot(BTC)
    assert failures["bitget"] == "timeout"
    assert len(quotes) == 4


@pytest.mark.asyncio
async def test_unknown_symbol_on_every_venue_returns_nothing() -> None:
    quotes, failures = await make_market().snapshot("NOPE/USDT")
    assert quotes == {}
    assert failures  # every venue reports something


@pytest.mark.asyncio
async def test_venue_filter_limits_the_fan_out() -> None:
    calls: list[tuple[str, str]] = []
    quotes, failures = await make_market(calls=calls).snapshot(BTC, ["bybit", "okx"])
    assert set(quotes) == {"bybit", "okx"}
    assert failures == {}
    assert {host for host, _ in calls} == {"api.bybit.com", "www.okx.com"}


@pytest.mark.asyncio
async def test_unknown_venue_is_reported() -> None:
    from mcp_funding_arb.core import UpstreamError

    with pytest.raises(UpstreamError) as caught:
        await make_market().snapshot(BTC, ["kraken"])
    assert caught.value.code == "unknown_venue"


@pytest.mark.asyncio
async def test_bybit_rejection_is_classified() -> None:
    import httpx

    from mcp_funding_arb.core import UpstreamError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"retCode": 10001, "retMsg": "params error"}
        )

    venue = BybitVenue(transport=httpx.MockTransport(handler))
    with pytest.raises(UpstreamError) as caught:
        await venue.quotes([BTC])
    assert caught.value.code == "upstream_rejected"
    assert "10001" in str(caught.value)


@pytest.mark.asyncio
async def test_okx_and_bitget_rejections_are_classified() -> None:
    import httpx

    from mcp_funding_arb.core import UpstreamError

    def okx_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "50011", "msg": "rate limit"})

    def bitget_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "40001", "msg": "bad symbol"})

    with pytest.raises(UpstreamError):
        await OkxVenue(transport=httpx.MockTransport(okx_handler)).quotes([BTC])
    with pytest.raises(UpstreamError):
        await BitgetVenue(transport=httpx.MockTransport(bitget_handler)).quotes([BTC])


@pytest.mark.asyncio
async def test_gate_dict_error_is_classified() -> None:
    import httpx

    from mcp_funding_arb.core import UpstreamError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"label": "INVALID_PARAM_VALUE"})

    venue = GateVenue(transport=httpx.MockTransport(handler))
    with pytest.raises(UpstreamError):
        await venue.history(BTC, 5)


@pytest.mark.asyncio
async def test_history_parsing_per_venue() -> None:
    market = make_market()
    for venue in ("bybit", "binance", "okx", "bitget", "gate"):
        points, interval = await market.history(BTC, venue, 5)
        assert len(points) == 5, venue
        assert interval > 0, venue
        assert points[0].timestamp_ms > points[-1].timestamp_ms, venue


@pytest.mark.asyncio
async def test_history_of_an_unknown_venue() -> None:
    from mcp_funding_arb.core import UpstreamError

    with pytest.raises(UpstreamError):
        await make_market().history(BTC, "kraken", 5)


# --------------------------------------------------------------------------- #
# Market-wide scan plumbing
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_market_groups_quotes_by_symbol() -> None:
    grouped, failures = await make_market().market(shortlist=10)
    assert failures == {}
    assert set(grouped) == {BTC, ETH, SOL}
    assert len(grouped[BTC]) == 5
    assert len(grouped[ETH]) == 4
    assert len(grouped[SOL]) == 2


@pytest.mark.asyncio
async def test_market_shortlist_bounds_the_second_phase() -> None:
    calls: list[tuple[str, str]] = []
    await make_market(calls=calls).market(shortlist=2)
    okx_funding_calls = [
        path for host, path in calls if path == "/api/v5/public/funding-rate"
    ]
    assert len(okx_funding_calls) <= 2


@pytest.mark.asyncio
async def test_market_with_explicit_symbols_skips_the_wide_phase() -> None:
    calls: list[tuple[str, str]] = []
    grouped, _ = await make_market(calls=calls).market(symbols=[SOL])
    assert set(grouped) == {SOL}


@pytest.mark.asyncio
async def test_quotes_are_cached_between_calls() -> None:
    calls: list[tuple[str, str]] = []
    market = make_market(calls=calls)
    await market.snapshot(BTC)
    first = len(calls)
    await market.snapshot(BTC)
    assert len(calls) == first, "the second snapshot should hit the cache"


# --------------------------------------------------------------------------- #
# Tool: get_funding_rates
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_get_funding_rates_returns_every_venue() -> None:
    async with session() as client:
        data = await call(client, "get_funding_rates", symbol="BTC/USDT")
    assert data["symbol"] == BTC
    assert data["venue_count"] == 5
    assert data["failed_venues"] == {}
    rates = [row["funding_rate"] for row in data["venues"]]
    assert rates == sorted(rates, reverse=True), "venues should be ordered by rate"


@pytest.mark.asyncio
async def test_get_funding_rates_computes_the_spread() -> None:
    async with session() as client:
        data = await call(client, "get_funding_rates", symbol="BTCUSDT")
    spread = data["spread"]
    assert spread["short_venue"] == "bitget"
    assert spread["long_venue"] == "gate"
    assert spread["spread_per_period_pct"] == pytest.approx(0.01)
    assert spread["spread_annualized_pct"] == pytest.approx(10.95)
    assert spread["breakeven_periods"] == pytest.approx(22.0)


@pytest.mark.asyncio
async def test_get_funding_rates_reports_next_funding_countdown() -> None:
    async with session() as client:
        data = await call(client, "get_funding_rates", symbol="BTC/USDT")
    for row in data["venues"]:
        if row["venue"] == "gate":
            # Gate publishes no next-funding timestamp on its ticker endpoint.
            assert row["next_funding_ms"] is None
            continue
        assert row["next_funding_ms"]
        assert row["next_funding_in_minutes"] is not None


@pytest.mark.asyncio
async def test_get_funding_rates_accepts_a_venue_filter() -> None:
    async with session() as client:
        data = await call(
            client, "get_funding_rates", symbol="BTC/USDT", venues=["bybit", "gate"]
        )
    assert data["venue_count"] == 2
    assert {row["venue"] for row in data["venues"]} == {"bybit", "gate"}


@pytest.mark.asyncio
async def test_get_funding_rates_survives_one_broken_venue() -> None:
    async with session(market=make_market(fail={"bitget": 503})) as client:
        data = await call(client, "get_funding_rates", symbol="BTC/USDT")
    assert "bitget" in data["failed_venues"]
    assert data["venue_count"] == 4
    assert any("bitget" in message for message in data["messages"])


@pytest.mark.asyncio
async def test_get_funding_rates_on_an_unknown_pair() -> None:
    async with session() as client:
        data = await call(client, "get_funding_rates", symbol="NOPE/USDT")
    assert data["error"] == "unknown_symbol"
    assert data["symbol"] == "NOPE/USDT"


@pytest.mark.parametrize(
    "arguments, code",
    [
        ({"symbol": ""}, "empty_symbol"),
        ({"symbol": "  "}, "empty_symbol"),
        ({"symbol": "uy"}, "invalid_symbol"),
        ({"symbol": "BTC/USDT", "venues": ["kraken"]}, "unknown_venue"),
        ({"symbol": "BTC/USDT", "venues": "bybit; kraken"}, "unknown_venue"),
        ({"symbol": "BTC/USDT", "fee_bps": "abc"}, "invalid_number"),
    ],
)
@pytest.mark.asyncio
async def test_get_funding_rates_rejects_bad_input(
    arguments: dict[str, object], code: str
) -> None:
    async with session() as client:
        data = await call(client, "get_funding_rates", **arguments)
    assert data["error"] == code
    assert data["message"]


@pytest.mark.asyncio
async def test_a_list_shaped_venue_argument_is_accepted_as_a_string() -> None:
    """Clients often send "bybit, okx"; it must not become one bogus venue."""
    async with session() as client:
        data = await call(
            client, "get_funding_rates", symbol=BTC, venues="bybit, okx"
        )
    assert "error" not in data, data
    assert {quote["venue"] for quote in data["venues"]} == {"bybit", "okx"}


@pytest.mark.asyncio
async def test_an_argument_the_schema_cannot_coerce_is_refused_before_the_tool() -> None:
    """A number where a list belongs never reaches the tool body: pydantic stops
    it and FastMCP reports an error result. Documented here so the contract is
    explicit: only ``isError`` results can carry a non-JSON message."""
    async with session() as client:
        result = await call_result(
            client, "get_funding_rates", symbol=BTC, venues=5
        )
    assert result.isError is True
    text = " ".join(
        getattr(item, "text", "") for item in (result.content or [])
    )
    assert "venues" in text.lower(), text


# --------------------------------------------------------------------------- #
# Tool: scan_funding_opportunities
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_scan_ranks_by_annualized_spread() -> None:
    async with session() as client:
        data = await call(client, "scan_funding_opportunities", min_annualized_pct=0)
    assert data["symbols_scanned"] >= 3
    rows = data["rows"]
    assert rows, data
    annualized = [row["spread_annualized_pct"] for row in rows]
    assert annualized == sorted(annualized, reverse=True)
    # ETH has the widest gap in the fixtures (Bybit 4h at 0.0002).
    assert rows[0]["symbol"] == ETH


@pytest.mark.asyncio
async def test_scan_row_carries_every_leg() -> None:
    async with session() as client:
        data = await call(client, "scan_funding_opportunities", min_annualized_pct=0)
    row = next(r for r in data["rows"] if r["symbol"] == BTC)
    assert row["short_venue"] == "bitget"
    assert row["long_venue"] == "gate"
    assert set(row["rates_by_venue"]) == set(VENUE_NAMES)
    assert row["venue_count"] == 5
    assert row["turnover_24h"] == pytest.approx(1.2e10)


@pytest.mark.asyncio
async def test_scan_threshold_filters_rows() -> None:
    async with session() as client:
        strict = await call(client, "scan_funding_opportunities", min_annualized_pct=50)
    assert strict["rows"] == []
    assert any("min_annualized_pct" in m for m in strict["messages"])


@pytest.mark.asyncio
async def test_scan_turnover_filter_removes_illiquid_pairs() -> None:
    async with session() as client:
        data = await call(
            client,
            "scan_funding_opportunities",
            min_annualized_pct=0,
            min_turnover_24h=3.0e9,
        )
    symbols = {row["symbol"] for row in data["rows"]}
    assert symbols == {BTC, ETH}


@pytest.mark.asyncio
async def test_scan_limit_and_sort_options() -> None:
    async with session() as client:
        one = await call(client, "scan_funding_opportunities", min_annualized_pct=0, limit=1)
        by_turnover = await call(
            client, "scan_funding_opportunities", min_annualized_pct=0, sort="turnover"
        )
    assert one["returned"] == 1
    turnovers = [row["turnover_24h"] for row in by_turnover["rows"]]
    assert turnovers == sorted(turnovers, reverse=True)


@pytest.mark.asyncio
async def test_scan_accepts_an_explicit_symbol_list() -> None:
    async with session() as client:
        data = await call(
            client, "scan_funding_opportunities", symbols=["SOL/USDT"], min_annualized_pct=0
        )
    assert {row["symbol"] for row in data["rows"]} == {SOL}
    assert data["filters"]["min_annualized_pct"] == 0


@pytest.mark.asyncio
async def test_scan_reports_failed_venues_and_still_answers() -> None:
    async with session(market=make_market(fail={"okx": 500})) as client:
        data = await call(client, "scan_funding_opportunities", min_annualized_pct=0)
    assert "okx" in data["failed_venues"]
    assert data["rows"]


@pytest.mark.parametrize(
    "arguments, code",
    [
        ({"limit": 0}, "invalid_limit"),
        ({"limit": 500}, "invalid_limit"),
        ({"shortlist": 1}, "invalid_limit"),
        ({"sort": "price"}, "invalid_sort"),
        ({"min_annualized_pct": "high"}, "invalid_number"),
        ({"min_turnover_24h": -1}, "invalid_number"),
        ({"symbols": ["!!!"]}, "invalid_symbol"),
    ],
)
@pytest.mark.asyncio
async def test_scan_rejects_bad_input(arguments: dict[str, object], code: str) -> None:
    async with session() as client:
        data = await call(client, "scan_funding_opportunities", **arguments)
    assert data["error"] == code


# --------------------------------------------------------------------------- #
# Tool: get_funding_history
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_history_returns_points_and_statistics() -> None:
    async with session() as client:
        data = await call(client, "get_funding_history", symbol="BTC/USDT", venue="bybit")
    assert data["venue"] == "bybit"
    assert data["samples"] == 5
    assert len(data["points"]) == 5
    assert data["stats"]["mean_rate"] == pytest.approx(0.0001)
    assert data["points"][0]["timestamp"].endswith("Z")


@pytest.mark.asyncio
async def test_history_respects_the_point_limit() -> None:
    async with session() as client:
        data = await call(
            client, "get_funding_history", symbol="BTC/USDT", venue="binance", points=2
        )
    assert len(data["points"]) == 2


@pytest.mark.asyncio
async def test_history_spells_the_symbol_like_the_venue_does() -> None:
    async with session() as client:
        okx = await call(client, "get_funding_history", symbol="BTC/USDT", venue="okx")
        gate = await call(client, "get_funding_history", symbol="BTC/USDT", venue="gate")
    assert okx["venue_symbol"] == "BTC-USDT-SWAP"
    assert gate["venue_symbol"] == "BTC_USDT"


@pytest.mark.asyncio
async def test_history_for_a_pair_the_venue_does_not_list() -> None:
    async with session() as client:
        data = await call(client, "get_funding_history", symbol="SOL/USDT", venue="okx")
    assert data["error"] in {"unknown_symbol", "upstream_rejected", "no_data"}


@pytest.mark.parametrize(
    "arguments, code",
    [
        ({"symbol": "BTC/USDT", "venue": "kraken"}, "unknown_venue"),
        ({"symbol": "BTC/USDT", "points": 0}, "invalid_limit"),
        ({"symbol": "BTC/USDT", "points": 9999}, "invalid_limit"),
    ],
)
@pytest.mark.asyncio
async def test_history_rejects_bad_input(arguments: dict[str, object], code: str) -> None:
    async with session() as client:
        data = await call(client, "get_funding_history", **arguments)
    assert data["error"] == code


# --------------------------------------------------------------------------- #
# Tool: list_venues
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_venues_probes_each_exchange() -> None:
    async with session() as client:
        data = await call(client, "list_venues")
    assert len(data["venues"]) == 5
    assert data["healthy_count"] == 5
    assert data["failed_venues"] == {}
    for entry in data["venues"]:
        assert entry["latency_ms"] >= 0
        assert entry["probe_symbol"] == BTC


@pytest.mark.asyncio
async def test_list_venues_without_probe_makes_no_requests() -> None:
    calls: list[tuple[str, str]] = []
    async with session(market=make_market(calls=calls)) as client:
        data = await call(client, "list_venues", probe=False)
    assert calls == []
    assert all("latency_ms" not in entry for entry in data["venues"])


@pytest.mark.asyncio
async def test_list_venues_marks_a_dead_exchange() -> None:
    async with session(market=make_market(fail={"gate": 500})) as client:
        data = await call(client, "list_venues")
    gate = next(entry for entry in data["venues"] if entry["name"] == "gate")
    assert gate["healthy"] is False
    assert data["healthy_count"] == 4


# --------------------------------------------------------------------------- #
# Server surface and schema
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_the_server_exposes_four_read_only_tools() -> None:
    async with session() as client:
        specs = await tool_specs(client)
    assert set(specs) == {
        "get_funding_rates",
        "scan_funding_opportunities",
        "get_funding_history",
        "list_venues",
    }
    for name, spec in specs.items():
        assert spec["title"], name
        assert spec["description"], name
        assert spec["annotations"].readOnlyHint is True, name
        assert spec["annotations"].openWorldHint is True, name


@pytest.mark.asyncio
async def test_every_parameter_is_documented_in_the_schema() -> None:
    async with session() as client:
        specs = await tool_specs(client)
    for name, spec in specs.items():
        properties = spec["schema"].get("properties", {})
        assert properties, name
        for parameter, definition in properties.items():
            assert definition.get("description"), f"{name}.{parameter}"


@pytest.mark.asyncio
async def test_tool_output_is_json_serialisable() -> None:
    async with session() as client:
        for name, arguments in (
            ("get_funding_rates", {"symbol": "BTC/USDT"}),
            ("scan_funding_opportunities", {"min_annualized_pct": 0, "limit": 3}),
            ("get_funding_history", {"symbol": "BTC/USDT"}),
            ("list_venues", {"probe": False}),
        ):
            payload = await call(client, name, **arguments)
            assert json_round(payload) == payload


# --------------------------------------------------------------------------- #
# Localization
# --------------------------------------------------------------------------- #


def test_every_locale_defines_the_same_keys() -> None:
    reference = set(MESSAGES["en"])
    for code in SUPPORTED_LOCALES:
        assert set(MESSAGES[code]) == reference, code


def test_translations_are_actually_translated() -> None:
    for code in ("es", "ru"):
        assert MESSAGES[code]["tool.get_funding_rates.title"] != MESSAGES["en"][
            "tool.get_funding_rates.title"
        ]


def test_placeholders_match_across_locales() -> None:
    import re

    pattern = re.compile(r"\{([a-z_]+)\}")
    for key, value in MESSAGES["en"].items():
        expected = set(pattern.findall(value))
        for code in ("es", "ru"):
            actual = set(pattern.findall(MESSAGES[code][key]))
            assert actual == expected, f"{code}:{key}"


def test_locale_detection_handles_the_usual_environment_values() -> None:
    assert detect_locale(("ru_RU.UTF-8",)) == "ru"
    assert detect_locale(("es-419",)) == "es"
    assert detect_locale(("EN",)) == "en"
    assert detect_locale(("de_DE",)) == "en"
    assert detect_locale((None, "")) == "en"


def test_locale_lookup_never_raises() -> None:
    locale = Locale("ru")
    assert locale.t("no.such.key") == "no.such.key"
    assert "x" in locale.t("err.invalid_symbol", value="x")
    assert Locale("de").code == "en"


def test_every_message_key_is_used() -> None:
    import pathlib

    source = pathlib.Path(__file__).resolve().parents[1] / "src" / "mcp_funding_arb"
    text = "\n".join(
        (source / name).read_text(encoding="utf-8")
        for name in ("server.py", "venues.py", "funding.py", "core.py")
    )
    missing: list[str] = []
    for key in MESSAGES["en"]:
        if key == "server.instructions":
            continue
        # Most keys are looked up as literals; error keys are built as
        # f"err.{code}", so only the code itself appears in the sources.
        if f'"{key}"' in text:
            continue
        if key.startswith("err.") and f'"{key[4:]}"' in text:
            continue
        missing.append(key)
    assert missing == []


@pytest.mark.asyncio
async def test_russian_locale_reaches_the_tool_surface() -> None:
    async with session(locale="ru") as client:
        specs = await tool_specs(client)
        data = await call(client, "get_funding_rates", symbol="")
    assert "ставк" in specs["get_funding_rates"]["title"].lower()
    assert data["error"] == "empty_symbol"
    assert "пар" in data["message"].lower()
