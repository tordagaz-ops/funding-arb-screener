"""MCP server: cross-exchange perpetual funding rates.

Four read-only tools:

``get_funding_rates``            one pair, all venues, plus the arb spread
``scan_funding_opportunities``   the whole market ranked by cross-venue spread
``get_funding_history``          one pair on one venue, with statistics
``list_venues``                  which exchanges answer, and how fast

No API key is needed, no account is read and no order is ever placed.

Two implementation rules matter here:

* This module must **not** use ``from __future__ import annotations``. Tool
  functions are closures over ``loc`` and ``data``; with postponed annotations
  FastMCP would try to resolve them as strings at registration time and fail.
* Every tool answers with a dict. Validation problems and upstream refusals come
  back as ``{"error": code, "message": ...}`` rather than as exceptions, and a
  venue that is down is reported in ``failed_venues`` instead of failing the
  call: one broken exchange must not destroy the other four answers.
"""

import asyncio
import math
import os
import re
import time
from typing import Annotated, Any, Sequence

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .core import UpstreamError, err, ms_to_iso, round_or_none
from .funding import (
    Quote,
    ScanRow,
    Spread,
    annualized_pct,
    history_stats,
    normalize_symbol,
    spread_from,
)
from .i18n import Locale
from .venues import (
    VENUE_NAMES,
    VENUE_TIMEOUT,
    MarketData,
    build_venues,
)

__all__ = ["SERVER_NAME", "build_server", "main"]

SERVER_NAME = "funding-arb-screener"
SOURCE_NAME = "Bybit, Binance, OKX, Bitget and Gate.io"

DEFAULT_FEE_BPS = 5.5
DEFAULT_MIN_ANNUALIZED_PCT = 5.0
DEFAULT_MIN_TURNOVER = 1_000_000.0
DEFAULT_LIMIT = 10
MIN_LIMIT = 1
MAX_LIMIT = 50
DEFAULT_SHORTLIST = 40
MIN_SHORTLIST = 2
MAX_SHORTLIST = 200
DEFAULT_POINTS = 20
MIN_POINTS = 1
MAX_POINTS = 200
MAX_SYMBOLS = 100
SORTS = ("annualized", "spread", "turnover")
PROBE_SYMBOL = "BTC/USDT"

RATE_DIGITS = 10
PERCENT_DIGITS = 6
ANNUAL_DIGITS = 4
PRICE_DIGITS = 10
BPS_DIGITS = 4
TURNOVER_DIGITS = 2
PERIODS_DIGITS = 3


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #


def _rate(value: float | None) -> float | None:
    return round_or_none(value, RATE_DIGITS)


def _pct(value: float | None) -> float | None:
    return round_or_none(value, PERCENT_DIGITS)


def _annual(value: float | None) -> float | None:
    return round_or_none(value, ANNUAL_DIGITS)


def _price(value: float | None) -> float | None:
    return round_or_none(value, PRICE_DIGITS)


def _bps(value: float | None) -> float | None:
    return round_or_none(value, BPS_DIGITS)


def _turnover(value: float | None) -> float | None:
    return round_or_none(value, TURNOVER_DIGITS)


def _periods(value: float | None) -> float | None:
    return round_or_none(value, PERIODS_DIGITS)


def _minutes_until(ms: int | None, now_ms: int) -> int | None:
    if not ms:
        return None
    return int(round((ms - now_ms) / 60_000.0))


def _quote_payload(quote: Quote, now_ms: int) -> dict[str, Any]:
    return {
        "venue": quote.venue,
        "venue_symbol": quote.venue_symbol,
        "funding_rate": _rate(quote.rate),
        "funding_rate_pct": _pct(quote.period_pct),
        "funding_interval_hours": quote.interval_hours,
        "annualized_pct": _annual(quote.annualized),
        "next_funding_ms": quote.next_funding_ms,
        "next_funding_in_minutes": _minutes_until(quote.next_funding_ms, now_ms),
        "mark_price": _price(quote.mark_price),
        "index_price": _price(quote.index_price),
        "basis_bps": _bps(quote.basis_bps),
        "turnover_24h": _turnover(quote.turnover_24h),
    }


def _spread_payload(spread: Spread, fee_bps: float) -> dict[str, Any]:
    data = spread.as_dict(fee_bps_per_leg=fee_bps)
    return {
        "symbol": data["symbol"],
        "short_venue": data["short_venue"],
        "short_rate": _rate(data["short_rate"]),
        "short_interval_hours": data["short_interval_hours"],
        "long_venue": data["long_venue"],
        "long_rate": _rate(data["long_rate"]),
        "long_interval_hours": data["long_interval_hours"],
        "spread_per_period_pct": _pct(data["spread_per_period_pct"]),
        "spread_annualized_pct": _annual(data["spread_annualized_pct"]),
        "price_gap_bps": _bps(data["price_gap_bps"]),
        "breakeven_periods": _periods(data["breakeven_periods"]),
        "breakeven_days": _periods(data["breakeven_days"]),
        "fee_bps_per_leg": fee_bps,
    }


def _scan_row(row: ScanRow, fee_bps: float) -> dict[str, Any]:
    payload = _spread_payload(row.spread, fee_bps)
    payload["turnover_24h"] = _turnover(row.turnover_24h)
    payload["venue_count"] = len(row.quotes)
    payload["rates_by_venue"] = {
        quote.venue: _rate(quote.rate) for quote in row.quotes if quote.rate is not None
    }
    return payload


# --------------------------------------------------------------------------- #
# Argument validation
# --------------------------------------------------------------------------- #


class _BadInput(Exception):
    """A caller mistake that becomes an ``{"error": ...}`` payload."""

    def __init__(
        self,
        code: str,
        params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.params = params or {}
        self.context = context or {}

    def payload(self, locale: Locale) -> dict[str, Any]:
        # The parameters that broke are echoed back untouched, so a model can
        # correct the call without re-deriving them from the sentence.
        extra = {**self.params, **self.context}
        return err(self.code, locale.t(f"err.{self.code}", **self.params), **extra)


def _symbol_arg(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _BadInput("empty_symbol")
    symbol = normalize_symbol(raw)
    if not symbol:
        raise _BadInput("invalid_symbol", {"value": str(raw)})
    return symbol


def _venues_arg(raw: Any) -> list[str] | None:
    """Normalize the venue filter; ``None`` means "all venues"."""
    if raw is None:
        return None
    if isinstance(raw, str):
        # Clients sometimes pass "bybit, okx" instead of a JSON array.
        items = [part for part in re.split(r"[,;\s|]+", raw) if part]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        raise _BadInput("invalid_venue_list", {"value": str(raw)})
    cleaned: list[str] = []
    for item in items:
        text = str(item).strip().lower()
        if not text:
            continue
        if text in ("gateio", "gate.io"):
            text = "gate"
        if text not in VENUE_NAMES:
            raise _BadInput("unknown_venue", {"value": str(item)})
        if text not in cleaned:
            cleaned.append(text)
    return cleaned or None


def _venue_arg(raw: Any) -> str:
    venues = _venues_arg(raw)
    if not venues:
        raise _BadInput("unknown_venue", {"value": str(raw)})
    if len(venues) > 1:
        raise _BadInput("unknown_venue", {"value": str(raw)})
    return venues[0]


def _count_arg(raw: Any, code: str, low: int, high: int) -> int:
    if isinstance(raw, bool) or raw is None:
        raise _BadInput(code, {"value": str(raw), "maximum": high})
    if isinstance(raw, float) and not raw.is_integer():
        raise _BadInput(code, {"value": str(raw), "maximum": high})
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _BadInput(code, {"value": str(raw), "maximum": high}) from None
    if not low <= value <= high:
        raise _BadInput(code, {"value": str(raw), "maximum": high})
    return value


def _number_arg(raw: Any, name: str, *, minimum: float | None = None) -> float:
    if isinstance(raw, bool) or raw is None:
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)})
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)}) from None
    if not math.isfinite(value) or (minimum is not None and value < minimum):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)})
    return value


def _sort_arg(raw: Any) -> str:
    text = str(raw or "annualized").strip().lower()
    if text not in SORTS:
        raise _BadInput("invalid_sort", {"value": str(raw)})
    return text


def _symbols_arg(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, (str, bytes)):
        text = raw.decode() if isinstance(raw, bytes) else raw
        items = [part for part in re.split(r"[,;\s|]+", text) if part]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        raise _BadInput("invalid_symbol", {"value": str(raw)})
    result: list[str] = []
    for item in items:
        symbol = _symbol_arg(item)
        if symbol not in result:
            result.append(symbol)
    if len(result) > MAX_SYMBOLS:
        raise _BadInput("invalid_limit", {"value": str(len(result)), "maximum": MAX_SYMBOLS})
    return result or None


# --------------------------------------------------------------------------- #
# Failure translation
# --------------------------------------------------------------------------- #


def _failure(exc: Exception, locale: Locale, **extra: Any) -> dict[str, Any]:
    """Turn a classified upstream error into a payload in the active language."""
    code = getattr(exc, "code", "upstream_rejected")
    symbol = str(extra.get("symbol") or "")
    key = f"err.{code}"
    text = locale.t(key, symbol=symbol, value=symbol)
    if text == key:
        text = locale.t("err.upstream_unavailable")
    return err(code, text, **extra)


def _venue_messages(
    locale: Locale, failures: dict[str, str], venues_used: int
) -> list[str]:
    """Human-readable notes about degraded answers."""
    messages: list[str] = []
    if failures:
        names = ", ".join(sorted(failures))
        messages.append(
            locale.t("msg.partial_venues", count=len(failures), venues=names)
        )
    if venues_used < 2:
        messages.append(locale.t("err.too_few_venues", count=venues_used))
    return messages


# --------------------------------------------------------------------------- #
# Server
# --------------------------------------------------------------------------- #


def build_server(
    locale: Locale | None = None,
    market: MarketData | None = None,
) -> FastMCP:
    """Build the FastMCP application with the given locale and venue set."""
    loc = locale or Locale()
    data = market or MarketData(build_venues())

    server = FastMCP(
        SERVER_NAME,
        instructions=loc.t("server.instructions"),
        host=os.getenv("MCP_HOST", "0.0.0.0"),
        port=_port(),
    )

    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

    def described(key: str) -> Any:
        """A per-parameter description, resolved in the active language."""
        return Field(description=loc.t(key))

    # ------------------------------------------------------------------ #
    # 1. One pair across venues
    # ------------------------------------------------------------------ #
    @server.tool(
        name="get_funding_rates",
        title=loc.t("tool.get_funding_rates.title"),
        description=loc.t("tool.get_funding_rates.description"),
        annotations=read_only,
    )
    async def get_funding_rates(
        symbol: Annotated[str, described("param.symbol")],
        venues: Annotated[list[str] | str | None, described("param.venues")] = None,
        fee_bps: Annotated[float | str, described("param.fee_bps")] = DEFAULT_FEE_BPS,
    ) -> dict[str, Any]:
        """Current funding rate per venue plus the delta-neutral spread."""
        try:
            pair = _symbol_arg(symbol)
            selected = _venues_arg(venues)
            fee = _number_arg(fee_bps, "fee_bps", minimum=0.0)
        except _BadInput as bad:
            return bad.payload(loc)

        try:
            quotes, failures = await data.snapshot(pair, selected)
        except UpstreamError as exc:
            return _failure(exc, loc, symbol=pair)

        if not quotes:
            return err(
                "unknown_symbol",
                loc.t("err.unknown_symbol", symbol=pair),
                symbol=pair,
                failed_venues=failures,
            )

        now_ms = int(time.time() * 1000)
        ordered = sorted(
            quotes.values(),
            key=lambda q: (q.rate is None, -(q.rate or 0.0), q.venue),
        )
        spread = spread_from(ordered, pair)
        payload: dict[str, Any] = {
            "symbol": pair,
            "as_of": ms_to_iso(now_ms),
            "venue_count": len(ordered),
            "venues": [_quote_payload(quote, now_ms) for quote in ordered],
            "spread": _spread_payload(spread, fee) if spread else None,
            "failed_venues": failures,
            "messages": _venue_messages(loc, failures, len(ordered)),
        }
        payload["messages"].append(loc.t("msg.annualized_disclaimer"))
        return payload

    # ------------------------------------------------------------------ #
    # 2. Market-wide scan
    # ------------------------------------------------------------------ #
    @server.tool(
        name="scan_funding_opportunities",
        title=loc.t("tool.scan_funding_opportunities.title"),
        description=loc.t("tool.scan_funding_opportunities.description"),
        annotations=read_only,
    )
    async def scan_funding_opportunities(
        symbols: Annotated[list[str] | str | None, described("param.symbols")] = None,
        venues: Annotated[list[str] | str | None, described("param.venues")] = None,
        min_annualized_pct: Annotated[
            float | str, described("param.min_annualized_pct")
        ] = DEFAULT_MIN_ANNUALIZED_PCT,
        min_turnover_24h: Annotated[
            float | str, described("param.min_turnover_24h")
        ] = DEFAULT_MIN_TURNOVER,
        limit: Annotated[int | str, described("param.limit")] = DEFAULT_LIMIT,
        shortlist: Annotated[int | str, described("param.shortlist")] = DEFAULT_SHORTLIST,
        sort: Annotated[str, described("param.sort")] = "annualized",
    ) -> dict[str, Any]:
        """Rank pairs by the funding-rate difference between venues."""
        try:
            pair_list = _symbols_arg(symbols)
            selected = _venues_arg(venues)
            min_annual = _number_arg(
                min_annualized_pct, "min_annualized_pct", minimum=-1e9
            )
            min_turnover = _number_arg(min_turnover_24h, "min_turnover_24h", minimum=0.0)
            max_rows = _count_arg(limit, "invalid_limit", MIN_LIMIT, MAX_LIMIT)
            depth = _count_arg(shortlist, "invalid_limit", MIN_SHORTLIST, MAX_SHORTLIST)
            order = _sort_arg(sort)
            fee = DEFAULT_FEE_BPS
        except _BadInput as bad:
            return bad.payload(loc)

        try:
            grouped, failures = await data.market(
                selected, pair_list, shortlist=depth
            )
        except UpstreamError as exc:
            return _failure(exc, loc)

        if pair_list is not None:
            grouped = {s: q for s, q in grouped.items() if s in set(pair_list)}

        rows: list[ScanRow] = []
        for pair, quote_list in grouped.items():
            spread = spread_from(quote_list, pair)
            if spread is None or spread.annualized is None:
                continue
            if spread.annualized < min_annual:
                continue
            row = ScanRow(symbol=pair, spread=spread, quotes=tuple(quote_list))
            if (row.turnover_24h or 0.0) < min_turnover:
                continue
            rows.append(row)

        rows.sort(key=lambda r: _sort_key(r, order), reverse=True)
        selected_rows = rows[:max_rows]

        payload: dict[str, Any] = {
            "symbols_scanned": len(grouped),
            "opportunities_found": len(rows),
            "returned": len(selected_rows),
            "filters": {
                "min_annualized_pct": min_annual,
                "min_turnover_24h": min_turnover,
                "shortlist": depth,
                "sort": order,
                "venues": selected or list(data.venues),
            },
            "rows": [_scan_row(row, fee) for row in selected_rows],
            "failed_venues": failures,
            "messages": _venue_messages(loc, failures, len(data.venues)),
        }
        if not selected_rows:
            payload["messages"].append(loc.t("msg.no_opportunities"))
        payload["messages"].append(loc.t("msg.annualized_disclaimer"))
        return payload

    # ------------------------------------------------------------------ #
    # 3. Funding history
    # ------------------------------------------------------------------ #
    @server.tool(
        name="get_funding_history",
        title=loc.t("tool.get_funding_history.title"),
        description=loc.t("tool.get_funding_history.description"),
        annotations=read_only,
    )
    async def get_funding_history(
        symbol: Annotated[str, described("param.symbol")],
        venue: Annotated[str, described("param.venue")] = "bybit",
        points: Annotated[int | str, described("param.points")] = DEFAULT_POINTS,
    ) -> dict[str, Any]:
        """Funding history for one pair on one venue, with statistics."""
        try:
            pair = _symbol_arg(symbol)
            venue_name = _venue_arg(venue)
            limit_points = _count_arg(points, "invalid_limit", MIN_POINTS, MAX_POINTS)
        except _BadInput as bad:
            return bad.payload(loc)

        try:
            history, interval = await data.history(pair, venue_name, limit_points)
        except UpstreamError as exc:
            return _failure(exc, loc, symbol=pair)
        except asyncio.TimeoutError:
            return err(
                "timeout",
                loc.t("err.timeout"),
                symbol=pair,
                venue=venue_name,
            )

        stats = history_stats(history, interval)
        payload: dict[str, Any] = {
            "symbol": pair,
            "venue": venue_name,
            "venue_symbol": _venue_spelling(venue_name, pair),
            "funding_interval_hours": interval,
            "samples": stats.count,
            "stats": {
                "last_rate": _rate(stats.last_rate),
                "mean_rate": _rate(stats.mean_rate),
                "median_rate": _rate(stats.median_rate),
                "stdev_rate": _rate(stats.stdev_rate),
                "min_rate": _rate(stats.min_rate),
                "max_rate": _rate(stats.max_rate),
                "positive_share": round_or_none(stats.positive_share, 4),
                "annualized_mean_pct": _annual(stats.annualized_mean),
                "cumulative_pct": _pct(stats.cumulative_pct),
            },
            "points": [
                {
                    "timestamp": ms_to_iso(point.timestamp_ms),
                    "rate": _rate(point.rate),
                    "rate_pct": _pct(point.rate * 100.0),
                    "annualized_pct": _annual(annualized_pct(point.rate, interval)),
                }
                for point in history[:limit_points]
            ],
        }
        if not history:
            payload["messages"] = [loc.t("msg.history_empty")]
        else:
            payload["messages"] = [loc.t("msg.annualized_disclaimer")]
        return payload

    # ------------------------------------------------------------------ #
    # 4. Venue inventory and health
    # ------------------------------------------------------------------ #
    @server.tool(
        name="list_venues",
        title=loc.t("tool.list_venues.title"),
        description=loc.t("tool.list_venues.description"),
        annotations=read_only,
    )
    async def list_venues(
        probe: Annotated[bool, described("param.probe")] = True,
    ) -> dict[str, Any]:
        """Which exchanges are wired up, and whether they answer right now."""
        entries: list[dict[str, Any]] = []
        failures: dict[str, str] = {}

        async def one(name: str, venue: Any) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "name": name,
                "label": venue.label,
                "market_scan": venue.market_scan,
                "docs_url": venue.docs_url,
            }
            if not probe:
                return entry
            started = time.perf_counter()
            try:
                quotes = await asyncio.wait_for(
                    venue.quotes([PROBE_SYMBOL]), timeout=VENUE_TIMEOUT
                )
            except asyncio.TimeoutError:
                entry["healthy"] = False
                entry["error"] = "timeout"
                failures[name] = "timeout"
                return entry
            except UpstreamError as exc:
                entry["healthy"] = False
                entry["error"] = exc.code
                failures[name] = exc.code
                return entry
            except Exception as exc:  # noqa: BLE001 - never leak a traceback
                entry["healthy"] = False
                entry["error"] = "network_error"
                failures[name] = f"{type(exc).__name__}: {exc}"
                return entry
            quote = quotes.get(PROBE_SYMBOL)
            entry["latency_ms"] = int((time.perf_counter() - started) * 1000)
            entry["healthy"] = quote is not None
            entry["probe_symbol"] = PROBE_SYMBOL
            entry["funding_rate"] = _rate(quote.rate) if quote else None
            if quote is None:
                failures[name] = "no_data"
            return entry

        for entry in await asyncio.gather(
            *(one(name, venue) for name, venue in data.venues.items())
        ):
            entries.append(entry)

        entries.sort(key=lambda e: e["name"])
        return {
            "venues": entries,
            "configured": list(data.venues),
            "healthy_count": sum(1 for e in entries if e.get("healthy")),
            "failed_venues": {k: "error" for k in failures} if probe else {},
            "messages": [] if not probe else _venue_messages(loc, failures, len(entries)),
        }

    return server


def _sort_key(row: ScanRow, order: str) -> float:
    if order == "spread":
        return row.spread.per_period_pct
    if order == "turnover":
        return row.turnover_24h or 0.0
    return row.spread.annualized or -float("inf")


def _venue_spelling(venue: str, symbol: str) -> str:
    """The pair as the venue itself writes it (best effort, no network)."""
    base, _, quote = symbol.partition("/")
    if venue == "gate":
        return f"{base}_{quote}"
    if venue == "okx":
        return f"{base}-{quote}-SWAP"
    return f"{base}{quote}"


def _port() -> int:
    raw = os.getenv("MCP_PORT", "8000")
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return 8000
    return port if 0 < port < 65536 else 8000


def _transport() -> str:
    """``MCP_TRANSPORT`` selects stdio (default) or streamable HTTP."""
    raw = (os.getenv("MCP_TRANSPORT") or "stdio").strip().lower()
    if raw in ("http", "streamable-http", "streamable_http", "streamablehttp"):
        return "streamable-http"
    if raw == "sse":
        return "sse"
    return "stdio"


def main() -> None:
    """Entry point used by ``python -m mcp_funding_arb`` and the console script."""
    build_server().run(transport=_transport())


if __name__ == "__main__":  # pragma: no cover - convenience for ``python server.py``
    main()
