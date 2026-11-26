"""Live tests against the five real exchanges.

Marked ``live`` so the default run stays offline:

    pytest -m "not live"

Every test skips (rather than fails) when no exchange can be reached, because a
laptop without a connection is not a broken server. A venue that *answers and
says no* is not skipped: that is a real bug and must fail.

Each test builds its own :class:`MarketData`, because an ``httpx`` connection
pool is bound to the loop that created it and reusing one across ``asyncio.run``
calls fails on Windows with "Event loop is closed".
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

import pytest

from mcp_funding_arb.core import UpstreamError
from mcp_funding_arb.funding import annualized_pct, history_stats, spread_from
from mcp_funding_arb.venues import VENUE_NAMES, MarketData, build_venues

pytestmark = [pytest.mark.live]

BTC = "BTC/USDT"
ETH = "ETH/USDT"

Work = Callable[[MarketData], Awaitable[Any]]


def _run(work: Work) -> Any:
    """Run ``work`` with a fresh market and a fresh loop, skipping when offline."""

    async def run() -> Any:
        market = MarketData(build_venues())
        try:
            return await work(market)
        finally:
            await market.aclose()

    try:
        return asyncio.run(run())
    except UpstreamError as exc:  # pragma: no cover - depends on the network
        if exc.code not in {"timeout", "network_error", "upstream_unavailable"}:
            raise
        pytest.skip(f"exchanges unreachable: {exc}")


def _require_two(quotes: dict[str, Any]) -> None:
    if len(quotes) < 2:  # pragma: no cover - depends on the network
        pytest.skip(f"only {len(quotes)} venue answered: {sorted(quotes)}")


# --------------------------------------------------------------------------- #
# One symbol, every venue
# --------------------------------------------------------------------------- #


def test_every_configured_venue_has_an_adapter() -> None:
    market = MarketData(build_venues())
    assert tuple(market.venues) == VENUE_NAMES
    assert len(VENUE_NAMES) == 5


def test_bitcoin_is_quoted_by_at_least_three_exchanges() -> None:
    quotes, failures = _run(lambda m: m.snapshot(BTC))
    _require_two(quotes)
    assert len(quotes) >= 3, failures
    for venue, quote in quotes.items():
        assert quote.symbol == BTC, venue
        assert quote.rate is not None, venue
        assert -0.02 < quote.rate < 0.02, (venue, quote.rate)
        assert quote.interval_hours > 0, venue
        assert quote.mark_price and quote.mark_price > 0, venue


def test_the_live_spread_prefers_the_highest_rate_for_the_short_leg() -> None:
    quotes, _ = _run(lambda m: m.snapshot(BTC))
    _require_two(quotes)
    spread = spread_from(quotes.values())
    assert spread is not None, sorted(quotes)
    assert spread.short_rate >= spread.long_rate
    assert spread.short_venue != spread.long_venue
    assert spread.annualized is not None
    # The two marks are the same asset: a gap beyond 5% means one venue's
    # price went stale or a symbol mapped to the wrong contract.
    assert abs(spread.price_gap_bps) < 500, spread.price_gap_bps


def test_ethereum_is_quoted_too_and_annualizes_sanely() -> None:
    quotes, _ = _run(lambda m: m.snapshot(ETH))
    _require_two(quotes)
    for venue, quote in quotes.items():
        value = quote.annualized
        assert value is not None, venue
        assert -400 < value < 400, (venue, value)


def test_the_interval_each_venue_reports_is_a_real_one() -> None:
    quotes, _ = _run(lambda m: m.snapshot(BTC))
    _require_two(quotes)
    for venue, quote in quotes.items():
        assert quote.interval_hours in {1.0, 2.0, 4.0, 8.0}, (venue, quote.interval_hours)


def test_annualizing_twice_is_idempotent_through_the_quote() -> None:
    quotes, _ = _run(lambda m: m.snapshot(BTC))
    _require_two(quotes)
    quote = next(iter(quotes.values()))
    assert quote.annualized == pytest.approx(
        annualized_pct(quote.rate, quote.interval_hours), rel=1e-9
    )


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #


def test_bybit_funding_history_has_points_and_an_interval() -> None:
    points, interval = _run(lambda m: m.history(BTC, "bybit", 20))
    assert points, "Bybit returned no funding history"
    assert len(points) <= 20
    assert interval in {1.0, 2.0, 4.0, 8.0}, interval
    stats = history_stats(points, interval)
    assert stats.count == len(points)
    assert stats.mean_rate is not None
    assert 0.0 <= stats.positive_share <= 1.0


def test_binance_funding_history_is_ordered_newest_first() -> None:
    points, interval = _run(lambda m: m.history(BTC, "binance", 10))
    assert points, "Binance returned no funding history"
    stamps = [p.timestamp_ms for p in points]
    assert stamps == sorted(stamps, reverse=True)
    assert interval == 8.0


def test_an_unknown_venue_is_refused_without_a_request() -> None:
    with pytest.raises(UpstreamError):
        _run(lambda m: m.history(BTC, "kraken", 5))


# --------------------------------------------------------------------------- #
# Whole-market scan
# --------------------------------------------------------------------------- #


def test_the_market_scan_groups_symbols_by_at_least_two_venues() -> None:
    grouped, failures = _run(lambda m: m.market(shortlist=25))
    assert grouped, failures
    paired = {s: q for s, q in grouped.items() if len(q) >= 2}
    assert len(paired) >= 20, (len(grouped), failures)
    for symbol, quotes in paired.items():
        assert "/" in symbol, symbol
        venues = [q.venue for q in quotes]
        assert len(venues) == len(set(venues)), symbol


def test_the_market_scan_can_be_narrowed_to_one_venue() -> None:
    grouped, failures = _run(lambda m: m.market(names=["bybit"], symbols=[BTC]))
    assert BTC in grouped, failures
    assert [q.venue for q in grouped[BTC]] == ["bybit"]


def test_a_symbol_nobody_lists_is_not_an_error() -> None:
    grouped, failures = _run(lambda m: m.market(symbols=["NOPE/USDT"]))
    assert "NOPE/USDT" not in grouped
    assert failures, "a fully empty answer should still explain itself"


# --------------------------------------------------------------------------- #
# Turnover, which ranks the scan
# --------------------------------------------------------------------------- #


def test_turnover_is_reported_for_the_liquid_pairs() -> None:
    grouped, _ = _run(lambda m: m.market(symbols=[BTC]))
    quotes = grouped.get(BTC) or []
    _require_two({q.venue: q for q in quotes})
    with_turnover = [q for q in quotes if q.turnover_24h]
    assert len(with_turnover) >= 2
    assert max(q.turnover_24h for q in quotes) > 10_000_000
