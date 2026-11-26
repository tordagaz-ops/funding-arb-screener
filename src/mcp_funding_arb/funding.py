"""Funding-rate domain model.

Everything here is pure: no network, no I/O, no clock reads except the ones the
caller passes in. That keeps the arithmetic testable and lets the venue layer
stay a thin, dumb transport.

Money conventions
-----------------
* A funding rate is stored as a **fraction per funding interval**
  (``0.0001`` means the longs pay 0.01% of notional every interval).
* Percentages are only produced for output, never stored.
* "Annualized" means ``rate * (8760 / interval_hours)`` assuming the current
  rate persisted for a year. It is a comparison metric, not a forecast, and the
  tool descriptions say so.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

__all__ = [
    "DEFAULT_INTERVAL_HOURS",
    "FundingPoint",
    "HOURS_PER_YEAR",
    "HistoryStats",
    "Quote",
    "ScanRow",
    "Spread",
    "annualized_pct",
    "history_stats",
    "normalize_symbol",
    "quote_symbol",
    "split_symbol",
    "spread_from",
]

HOURS_PER_YEAR = 24.0 * 365.0
DEFAULT_INTERVAL_HOURS = 8.0

# Quote assets a perpetual contract can settle in, longest first so that
# "BTCUSDT" never matches "USDC" before "USDT".
QUOTE_ASSETS: tuple[str, ...] = ("USDT", "USDC", "USD", "BUSD", "BTC", "ETH")

MAX_SYMBOL_LENGTH = 24


def split_symbol(canonical: str) -> tuple[str, str]:
    """Split ``"BTC/USDT"`` into ``("BTC", "USDT")``."""
    base, _, quote = canonical.partition("/")
    return base, quote


def quote_symbol(base: str, quote: str) -> str:
    return f"{base}/{quote}"


def normalize_symbol(raw: Any) -> str | None:
    """Turn any venue spelling into the canonical ``BASE/QUOTE`` form.

    Accepts ``BTCUSDT``, ``BTC-USDT``, ``BTC_USDT``, ``btc/usdt``,
    ``BTC-USDT-SWAP`` and ``XBTUSD`` (the Kraken spelling of BTC/USD).
    Returns ``None`` when the string cannot be a pair.
    """
    if raw is None:
        return None
    text = str(raw).strip().upper()
    if not text or len(text) > MAX_SYMBOL_LENGTH * 2:
        return None
    for separator in ("-", "_", "/", ":"):
        text = text.replace(separator, "")
    # Venue suffixes that are not part of the pair.
    for suffix in ("SWAP", "PERP", "PERPETUAL"):
        if text.endswith(suffix) and len(text) > len(suffix) + 5:
            text = text[: -len(suffix)]
    if not text.isalnum():
        return None
    for quote in QUOTE_ASSETS:
        if text.endswith(quote) and len(text) > len(quote) + 1:
            base = text[: -len(quote)]
            if base == "XBT":
                base = "BTC"
            return quote_symbol(base, quote)
    return None


def annualized_pct(rate: float | None, interval_hours: float) -> float | None:
    """Annualize a per-interval funding rate into percent per year."""
    if rate is None:
        return None
    span = interval_hours if interval_hours and interval_hours > 0 else DEFAULT_INTERVAL_HOURS
    return rate * (HOURS_PER_YEAR / span) * 100.0


@dataclass(frozen=True, slots=True)
class Quote:
    """One venue's funding state for one contract."""

    venue: str
    symbol: str
    venue_symbol: str
    rate: float | None
    interval_hours: float = DEFAULT_INTERVAL_HOURS
    next_funding_ms: int | None = None
    mark_price: float | None = None
    index_price: float | None = None
    turnover_24h: float | None = None
    fetched_at_ms: int = 0

    @property
    def period_pct(self) -> float | None:
        return None if self.rate is None else self.rate * 100.0

    @property
    def annualized(self) -> float | None:
        return annualized_pct(self.rate, self.interval_hours)

    @property
    def basis_bps(self) -> float | None:
        """Perpetual premium over spot index, in basis points."""
        if self.mark_price is None or not self.index_price:
            return None
        return (self.mark_price - self.index_price) / self.index_price * 10_000.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "venue_symbol": self.venue_symbol,
            "funding_rate": self.rate,
            "funding_interval_hours": self.interval_hours,
            "funding_rate_pct": self.period_pct,
            "annualized_pct": self.annualized,
            "next_funding_ms": self.next_funding_ms,
            "mark_price": self.mark_price,
            "index_price": self.index_price,
            "basis_bps": self.basis_bps,
            "turnover_24h": self.turnover_24h,
        }


@dataclass(frozen=True, slots=True)
class Spread:
    """The two legs of a funding-rate arbitrage on one symbol.

    ``short_venue`` pays the trader (positive funding: longs pay shorts), so it
    is the venue where the perpetual is **sold**; ``long_venue`` is where the
    perpetual is **bought**. Both legs are the same size, so the position is
    delta-neutral and only the funding difference is collected.
    """

    symbol: str
    short_venue: str
    short_rate: float
    short_interval: float
    long_venue: str
    long_rate: float
    long_interval: float
    short_mark: float | None = None
    long_mark: float | None = None

    @property
    def per_period_pct(self) -> float:
        return (self.short_rate - self.long_rate) * 100.0

    @property
    def annualized(self) -> float | None:
        """Annualized edge using each leg's own interval."""
        short_year = annualized_pct(self.short_rate, self.short_interval)
        long_year = annualized_pct(self.long_rate, self.long_interval)
        if short_year is None or long_year is None:
            return None
        return short_year - long_year

    @property
    def price_gap_bps(self) -> float | None:
        """How much higher the short leg's mark price is, in basis points.

        A positive value means the venue where you sell the perpetual is also
        the one quoting the higher price — the legs work in your favour.
        """
        if not self.short_mark or not self.long_mark:
            return None
        mid = (self.short_mark + self.long_mark) / 2.0
        return (self.short_mark - self.long_mark) / mid * 10_000.0

    def breakeven_periods(self, fee_bps_per_leg: float = 5.5) -> float | None:
        """How many funding periods are needed just to pay the trading fees.

        Opening and closing a delta-neutral position touches the order book four
        times (two legs, twice each), so the round-trip cost is
        ``4 * fee_bps_per_leg`` in basis points of one leg's notional.
        """
        edge_bps = (self.short_rate - self.long_rate) * 10_000.0
        if edge_bps <= 0:
            return None
        return (4.0 * fee_bps_per_leg) / edge_bps

    def breakeven_days(self, fee_bps_per_leg: float = 5.5) -> float | None:
        periods = self.breakeven_periods(fee_bps_per_leg)
        if periods is None:
            return None
        average_interval = (self.short_interval + self.long_interval) / 2.0
        return periods * average_interval / 24.0

    def as_dict(self, fee_bps_per_leg: float = 5.5) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "short_venue": self.short_venue,
            "short_rate": self.short_rate,
            "short_interval_hours": self.short_interval,
            "long_venue": self.long_venue,
            "long_rate": self.long_rate,
            "long_interval_hours": self.long_interval,
            "spread_per_period_pct": self.per_period_pct,
            "spread_annualized_pct": self.annualized,
            "price_gap_bps": self.price_gap_bps,
            "breakeven_periods": self.breakeven_periods(fee_bps_per_leg),
            "breakeven_days": self.breakeven_days(fee_bps_per_leg),
        }


def spread_from(quotes: Iterable[Quote], symbol: str | None = None) -> Spread | None:
    """Pick the best long/short pair from a set of quotes for one symbol.

    Venues without a rate are ignored, and a pair is only returned when the two
    legs sit on different venues and the difference is positive — otherwise
    there is nothing to trade.
    """
    priced = [q for q in quotes if q.rate is not None]
    if len(priced) < 2:
        return None
    priced.sort(key=lambda q: (q.rate or 0.0, q.venue))
    lowest, highest = priced[0], priced[-1]
    if lowest.venue == highest.venue:
        return None
    if (highest.rate or 0.0) <= (lowest.rate or 0.0):
        return None
    return Spread(
        symbol=symbol or lowest.symbol,
        short_venue=highest.venue,
        short_rate=float(highest.rate or 0.0),
        short_interval=highest.interval_hours,
        long_venue=lowest.venue,
        long_rate=float(lowest.rate or 0.0),
        long_interval=lowest.interval_hours,
        short_mark=highest.mark_price,
        long_mark=lowest.mark_price,
    )


@dataclass(frozen=True, slots=True)
class FundingPoint:
    """One historical funding observation."""

    timestamp_ms: int
    rate: float


@dataclass(frozen=True, slots=True)
class HistoryStats:
    """Summary of a funding-rate history."""

    count: int
    last_rate: float | None
    mean_rate: float | None
    median_rate: float | None
    stdev_rate: float | None
    min_rate: float | None
    max_rate: float | None
    positive_share: float | None
    interval_hours: float

    @property
    def annualized_mean(self) -> float | None:
        return annualized_pct(self.mean_rate, self.interval_hours)

    @property
    def cumulative_pct(self) -> float | None:
        """Total funding paid over the window, in percent of notional."""
        if self.mean_rate is None:
            return None
        return self.mean_rate * self.count * 100.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "samples": self.count,
            "last_rate": self.last_rate,
            "mean_rate": self.mean_rate,
            "median_rate": self.median_rate,
            "stdev_rate": self.stdev_rate,
            "min_rate": self.min_rate,
            "max_rate": self.max_rate,
            "positive_share": self.positive_share,
            "annualized_mean_pct": self.annualized_mean,
            "cumulative_pct": self.cumulative_pct,
        }


def history_stats(
    points: Sequence[Any], interval_hours: float = DEFAULT_INTERVAL_HOURS
) -> HistoryStats:
    """Summarize funding points (anything with a ``rate`` attribute)."""
    rates = [float(p.rate) for p in points if getattr(p, "rate", None) is not None]
    if not rates:
        return HistoryStats(0, None, None, None, None, None, None, None, interval_hours)
    return HistoryStats(
        count=len(rates),
        last_rate=rates[0],
        mean_rate=statistics.fmean(rates),
        median_rate=statistics.median(rates),
        stdev_rate=statistics.pstdev(rates) if len(rates) > 1 else 0.0,
        min_rate=min(rates),
        max_rate=max(rates),
        positive_share=sum(1 for r in rates if r > 0) / len(rates),
        interval_hours=interval_hours,
    )


@dataclass(frozen=True, slots=True)
class ScanRow:
    """One ranked opportunity produced by a market-wide scan."""

    symbol: str
    spread: Spread
    quotes: tuple[Quote, ...] = field(default_factory=tuple)

    @property
    def venues(self) -> tuple[str, ...]:
        return tuple(q.venue for q in self.quotes)

    @property
    def turnover_24h(self) -> float | None:
        """Largest 24h turnover among the legs — the tradability proxy."""
        values = [q.turnover_24h for q in self.quotes if q.turnover_24h]
        return max(values) if values else None
