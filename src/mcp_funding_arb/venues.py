"""Venue adapters: five perpetual-futures exchanges behind one interface.

The whole point of the package is that a caller asks a question about a *pair*
(``BTC/USDT``) and never about an exchange API. Each adapter therefore does the
same three things:

* translate ``BTC/USDT`` into the venue's own spelling,
* fetch funding rate, funding interval, next funding time, mark/index price and
  24h turnover,
* return :class:`~mcp_funding_arb.funding.Quote` objects keyed by the canonical
  symbol.

Two shapes of upstream exist and both are handled:

* **market-wide** — Bybit, Binance, Bitget and Gate return every contract in a
  single call, so one request covers the whole scanner.
* **per-instrument** — OKX publishes funding rates one instrument at a time, so
  the adapter fans out with a small concurrency limit and a shared deadline.

Nothing here raises into a tool: adapters raise :class:`~mcp.core.UpstreamError`
and :class:`MarketData` converts that into a per-venue failure entry, because a
single broken exchange must never destroy an otherwise useful answer.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Sequence

import httpx

from .core import HttpClient, TTLCache, UpstreamError
from .funding import (
    DEFAULT_INTERVAL_HOURS,
    FundingPoint,
    Quote,
    normalize_symbol,
    split_symbol,
)

__all__ = [
    "BybitVenue",
    "BinanceVenue",
    "BitgetVenue",
    "GateVenue",
    "MarketData",
    "OkxVenue",
    "VENUES",
    "VENUE_NAMES",
    "Venue",
    "build_venues",
]

# A single venue may not eat the whole tool budget: the model waits for the
# slowest exchange, not for the sum of them.
VENUE_TIMEOUT = 3.5
QUOTE_TTL = 5.0
INSTRUMENT_TTL = 3600.0
OKX_CONCURRENCY = 6

MAX_SYMBOL_LOOKUPS = 6


def _number(value: Any) -> float | None:
    """Parse a venue number that may arrive as a string, ``None`` or junk."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _millis(value: Any) -> int | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        result = int(float(value))
    except (TypeError, ValueError):
        return None
    return result or None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _is_usdt(canonical: str) -> bool:
    return split_symbol(canonical)[1] == "USDT"


class Venue:
    """Base adapter. Subclasses implement :meth:`quotes` and :meth:`history`."""

    name = "venue"
    label = "Venue"
    base_url = ""
    docs_url = ""
    # How the venue spells ``BTC/USDT``: Bybit/Binance/Bitget use BTCUSDT,
    # Gate.io uses BTC_USDT, OKX uses BTC-USDT-SWAP (handled separately).
    symbol_sep = ""
    # Whole-market request in one call? Gate.io only answers per contract
    # (its market-wide endpoint never returns), so it is second-phase only.
    market_scan = True

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.http = HttpClient(self.base_url, timeout=VENUE_TIMEOUT, attempts=2, transport=transport)
        self.cache = TTLCache(max_entries=64)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def quotes(self, symbols: Sequence[str] | None = None) -> dict[str, Quote]:
        """Return quotes keyed by canonical symbol.

        ``symbols=None`` asks for the whole market and may return quotes without
        a funding rate when the venue cannot supply one cheaply. A concrete list
        must come back complete or raise.
        """
        raise NotImplementedError

    async def history(self, symbol: str, limit: int = 100) -> tuple[list[Any], float]:
        """Return ``(points, interval_hours)`` newest first."""
        raise NotImplementedError

    # ------------------------------------------------------------------ utils
    def _symbol(self, canonical: str) -> str:
        """``BTC/USDT`` in this venue's own spelling."""
        base, quote = split_symbol(canonical)
        return f"{base}{self.symbol_sep}{quote}"

    def _missing_symbol(self, symbol: str) -> UpstreamError:
        return UpstreamError(
            "unknown_symbol", f"{symbol} is not listed on {self.label}"
        )


class _MarketVenue(Venue):
    """Adapter for venues that can return the whole market in one call."""

    async def _rows(self, symbols: Sequence[str] | None) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def _intervals(self) -> dict[str, float]:
        return {}

    def _parse(
        self, row: dict[str, Any], symbol: str, interval_hours: float
    ) -> Quote | None:
        raise NotImplementedError

    async def quotes(self, symbols: Sequence[str] | None = None) -> dict[str, Quote]:
        if symbols is None:
            # Whole-market answers are expensive (up to 1 MB) and change slowly
            # relative to a tool call, so they are reused for a few seconds.
            async def load() -> dict[str, Quote]:
                return await self._collect(None)

            return dict(await self.cache.get_or_set("market", QUOTE_TTL, load))
        wanted = {s for s in symbols}
        cached = self.cache.peek("market")
        if isinstance(cached, dict):
            return {s: q for s, q in cached.items() if s in wanted}
        key = "q:" + "|".join(sorted(wanted))
        narrow = self.cache.peek(key)
        if isinstance(narrow, dict):
            return dict(narrow)
        result = await self._collect(symbols)
        self.cache.store(key, dict(result), QUOTE_TTL)
        return result

    async def _collect(self, symbols: Sequence[str] | None) -> dict[str, Quote]:
        wanted = None if symbols is None else {s for s in symbols}
        rows = await self._rows(symbols)
        intervals = await self._intervals()
        result: dict[str, Quote] = {}
        for row in rows:
            symbol = normalize_symbol(row.get("symbol") or row.get("contract") or row.get("name"))
            if symbol is None or not _is_usdt(symbol):
                continue
            if wanted is not None and symbol not in wanted:
                continue
            quote = self._parse(row, symbol, intervals.get(symbol, DEFAULT_INTERVAL_HOURS))
            if quote is not None:
                result[symbol] = quote
        if wanted is not None:
            missing = wanted - set(result)
            if missing and len(wanted) == 1:
                raise self._missing_symbol(next(iter(missing)))
        return result


# --------------------------------------------------------------------- Bybit
class BybitVenue(_MarketVenue):
    name = "bybit"
    label = "Bybit"
    base_url = "https://api.bybit.com"
    docs_url = "https://bybit-exchange.github.io/docs/v5/market/tickers"

    async def _rows(self, symbols: Sequence[str] | None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"category": "linear"}
        if symbols and len(symbols) <= MAX_SYMBOL_LOOKUPS:
            params["symbol"] = self._symbol(symbols[0])
        payload = await self.http.get_json("/v5/market/tickers", params)
        _check_bybit(payload)
        return list(payload.get("result", {}).get("list") or [])

    async def _intervals(self) -> dict[str, float]:
        async def load() -> dict[str, float]:
            payload = await self.http.get_json(
                "/v5/market/instruments-info", {"category": "linear", "limit": 1000}
            )
            _check_bybit(payload)
            mapping: dict[str, float] = {}
            for row in payload.get("result", {}).get("list") or []:
                symbol = normalize_symbol(row.get("symbol"))
                minutes = _number(row.get("fundingInterval"))
                if symbol and minutes:
                    mapping[symbol] = minutes / 60.0
            return mapping

        return await self.cache.get_or_set("intervals", INSTRUMENT_TTL, load)

    def _parse(self, row: dict[str, Any], symbol: str, interval_hours: float) -> Quote | None:
        return Quote(
            venue=self.name,
            symbol=symbol,
            venue_symbol=str(row.get("symbol") or ""),
            rate=_number(row.get("fundingRate")),
            interval_hours=interval_hours,
            next_funding_ms=_millis(row.get("nextFundingTime")),
            mark_price=_number(row.get("markPrice")),
            index_price=_number(row.get("indexPrice")),
            turnover_24h=_number(row.get("turnover24h")),
            fetched_at_ms=_now_ms(),
        )

    async def history(self, symbol: str, limit: int = 100) -> tuple[list[Any], float]:
        payload = await self.http.get_json(
            "/v5/market/funding/history",
            {"category": "linear", "symbol": self._symbol(symbol), "limit": limit},
        )
        _check_bybit(payload)
        rows = payload.get("result", {}).get("list") or []
        interval = (await self._intervals()).get(symbol, DEFAULT_INTERVAL_HOURS)
        points = [
            FundingPoint(_millis(row.get("fundingRateTimestamp")) or 0, rate)
            for row in rows
            if (rate := _number(row.get("fundingRate"))) is not None
        ]
        points.sort(key=lambda p: p.timestamp_ms, reverse=True)
        return points, interval


# ------------------------------------------------------------------- Binance
class BinanceVenue(_MarketVenue):
    name = "binance"
    label = "Binance"
    base_url = "https://fapi.binance.com"
    docs_url = "https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data"

    async def _rows(self, symbols: Sequence[str] | None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        single = symbols is not None and len(symbols) <= MAX_SYMBOL_LOOKUPS
        if single:
            params["symbol"] = self._symbol(symbols[0])
        premium = await self.http.get_json("/fapi/v1/premiumIndex", params)
        rows = premium if isinstance(premium, list) else [premium]
        turnover = await self._turnover(params if single else None)
        for row in rows:
            symbol = normalize_symbol(row.get("symbol"))
            if symbol and symbol in turnover:
                row["_turnover"] = turnover[symbol]
        return [row for row in rows if isinstance(row, dict)]

    async def _turnover(self, params: dict[str, Any] | None) -> dict[str, float]:
        async def load() -> dict[str, float]:
            payload = await self.http.get_json("/fapi/v1/ticker/24hr", params)
            rows = payload if isinstance(payload, list) else [payload]
            result: dict[str, float] = {}
            for row in rows:
                symbol = normalize_symbol(row.get("symbol"))
                value = _number(row.get("quoteVolume"))
                if symbol and value is not None:
                    result[symbol] = value
            return result

        key = "turnover" + ("" if params else "-all")
        return await self.cache.get_or_set(key, QUOTE_TTL, load)

    async def _intervals(self) -> dict[str, float]:
        async def load() -> dict[str, float]:
            try:
                payload = await self.http.get_json("/fapi/v1/fundingInfo")
            except UpstreamError:
                # Endpoint is optional: the default 8h covers ~99% of contracts.
                return {}
            mapping: dict[str, float] = {}
            for row in payload if isinstance(payload, list) else []:
                symbol = normalize_symbol(row.get("symbol"))
                hours = _number(row.get("fundingIntervalHours"))
                if symbol and hours:
                    mapping[symbol] = hours
            return mapping

        return await self.cache.get_or_set("intervals", INSTRUMENT_TTL, load)

    def _parse(self, row: dict[str, Any], symbol: str, interval_hours: float) -> Quote | None:
        return Quote(
            venue=self.name,
            symbol=symbol,
            venue_symbol=str(row.get("symbol") or ""),
            rate=_number(row.get("lastFundingRate")),
            interval_hours=interval_hours,
            next_funding_ms=_millis(row.get("nextFundingTime")),
            mark_price=_number(row.get("markPrice")),
            index_price=_number(row.get("indexPrice")),
            turnover_24h=_number(row.get("_turnover")),
            fetched_at_ms=_now_ms(),
        )

    async def history(self, symbol: str, limit: int = 100) -> tuple[list[Any], float]:
        payload = await self.http.get_json(
            "/fapi/v1/fundingRate", {"symbol": self._symbol(symbol), "limit": limit}
        )
        rows = payload if isinstance(payload, list) else []
        interval = (await self._intervals()).get(symbol, DEFAULT_INTERVAL_HOURS)
        points = [
            FundingPoint(_millis(row.get("fundingTime")) or 0, rate)
            for row in rows
            if (rate := _number(row.get("fundingRate"))) is not None
        ]
        points.sort(key=lambda p: p.timestamp_ms, reverse=True)
        return points, interval


# ----------------------------------------------------------------------- OKX
class OkxVenue(Venue):
    name = "okx"
    label = "OKX"
    base_url = "https://www.okx.com"
    docs_url = "https://www.okx.com/docs-v5/en/#public-data-rest-api-get-funding-rate"

    async def _swaps(self) -> dict[str, str]:
        """canonical symbol -> instId for live USDT-margined swaps."""

        async def load() -> dict[str, str]:
            payload = await self.http.get_json(
                "/api/v5/public/instruments", {"instType": "SWAP"}
            )
            _check_okx(payload)
            mapping: dict[str, str] = {}
            for row in payload.get("data") or []:
                if (row.get("settleCcy") or "").upper() != "USDT":
                    continue
                if (row.get("state") or "live").lower() != "live":
                    continue
                symbol = normalize_symbol(row.get("instId"))
                inst_id = row.get("instId")
                if symbol and inst_id and _is_usdt(symbol):
                    mapping[symbol] = str(inst_id)
            return mapping

        return await self.cache.get_or_set("swaps", INSTRUMENT_TTL, load)

    async def _tickers(self) -> dict[str, dict[str, Any]]:
        async def load() -> dict[str, dict[str, Any]]:
            payload = await self.http.get_json("/api/v5/market/tickers", {"instType": "SWAP"})
            _check_okx(payload)
            result: dict[str, dict[str, Any]] = {}
            for row in payload.get("data") or []:
                symbol = normalize_symbol(row.get("instId"))
                if symbol and _is_usdt(symbol):
                    result[symbol] = row
            return result

        return await self.cache.get_or_set("tickers", QUOTE_TTL, load)

    async def _marks(self) -> dict[str, float]:
        """Mark prices for every swap, one call, cached with the tickers."""

        async def load() -> dict[str, float]:
            try:
                payload = await self.http.get_json(
                    "/api/v5/public/mark-price", {"instType": "SWAP"}
                )
            except UpstreamError:
                return {}
            _check_okx(payload)
            result: dict[str, float] = {}
            for row in payload.get("data") or []:
                symbol = normalize_symbol(row.get("instId"))
                price = _number(row.get("markPx"))
                if symbol and price is not None and _is_usdt(symbol):
                    result[symbol] = price
            return result

        return await self.cache.get_or_set("marks", QUOTE_TTL, load)

    async def _funding(self, inst_id: str) -> dict[str, Any] | None:
        payload = await self.http.get_json(
            "/api/v5/public/funding-rate", {"instId": inst_id}
        )
        _check_okx(payload)
        data = payload.get("data") or []
        return data[0] if data else None

    async def quotes(self, symbols: Sequence[str] | None = None) -> dict[str, Quote]:
        swaps = await self._swaps()
        tickers = await self._tickers()
        if symbols is None:
            # Discovery only: the tickers call already covers the whole market,
            # so defer the per-instrument funding lookups to the second phase
            # instead of firing hundreds of rate-limited requests.
            return {
                symbol: Quote(
                    venue=self.name,
                    symbol=symbol,
                    venue_symbol=inst_id,
                    rate=None,
                    interval_hours=DEFAULT_INTERVAL_HOURS,
                    turnover_24h=_okx_turnover(tickers.get(symbol, {})),
                    fetched_at_ms=_now_ms(),
                )
                for symbol, inst_id in swaps.items()
            }
        targets = {s: swaps[s] for s in symbols if s in swaps}
        if not targets:
            raise self._missing_symbol(next(iter(symbols), ""))
        key = "q:" + "|".join(sorted(targets))
        cached = self.cache.peek(key)
        if isinstance(cached, dict):
            return dict(cached)
        marks = await self._marks()
        semaphore = asyncio.Semaphore(OKX_CONCURRENCY)

        async def one(symbol: str, inst_id: str) -> Quote | None:
            async with semaphore:
                funding = await self._funding(inst_id)
            ticker = tickers.get(symbol, {})
            rate = _number((funding or {}).get("fundingRate"))
            interval = DEFAULT_INTERVAL_HOURS
            funding_time = _millis((funding or {}).get("fundingTime"))
            next_time = _millis((funding or {}).get("nextFundingTime"))
            if funding_time and next_time and next_time > funding_time:
                interval = (next_time - funding_time) / 3_600_000.0
            return Quote(
                venue=self.name,
                symbol=symbol,
                venue_symbol=inst_id,
                rate=rate,
                interval_hours=interval,
                next_funding_ms=next_time,
                mark_price=marks.get(symbol),
                index_price=None,
                turnover_24h=_okx_turnover(ticker),
                fetched_at_ms=_now_ms(),
            )

        results = await asyncio.gather(
            *(one(s, i) for s, i in targets.items()), return_exceptions=True
        )
        out: dict[str, Quote] = {}
        errors: list[UpstreamError] = []
        for item in results:
            if isinstance(item, Quote):
                if item.rate is not None:
                    out[item.symbol] = item
            elif isinstance(item, UpstreamError):
                errors.append(item)
        if not out and errors:
            raise errors[0]
        self.cache.store(key, dict(out), QUOTE_TTL)
        return out

    async def history(self, symbol: str, limit: int = 100) -> tuple[list[Any], float]:
        swaps = await self._swaps()
        inst_id = swaps.get(symbol)
        if inst_id is None:
            raise self._missing_symbol(symbol)
        payload = await self.http.get_json(
            "/api/v5/public/funding-rate-history", {"instId": inst_id, "limit": limit}
        )
        _check_okx(payload)
        points = [
            FundingPoint(_millis(row.get("fundingTime")) or 0, rate)
            for row in payload.get("data") or []
            if (rate := _number(row.get("fundingRate"))) is not None
        ]
        points.sort(key=lambda p: p.timestamp_ms, reverse=True)
        interval = DEFAULT_INTERVAL_HOURS
        if len(points) >= 2:
            delta = points[0].timestamp_ms - points[1].timestamp_ms
            if delta > 0:
                interval = delta / 3_600_000.0
        return points, interval


def _okx_turnover(ticker: dict[str, Any]) -> float | None:
    """OKX reports swap volume in base units, so turnover needs the price."""
    volume = _number(ticker.get("volCcy24h")) or _number(ticker.get("vol24h"))
    last = _number(ticker.get("last"))
    if volume is None or last is None:
        return volume
    return volume * last


# -------------------------------------------------------------------- Bitget
class BitgetVenue(_MarketVenue):
    name = "bitget"
    label = "Bitget"
    base_url = "https://api.bitget.com"
    docs_url = "https://www.bitget.com/api-doc/contract/market/Get-Tickers"

    async def _rows(self, symbols: Sequence[str] | None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"productType": "USDT-FUTURES"}
        if symbols and len(symbols) <= MAX_SYMBOL_LOOKUPS:
            params["symbol"] = self._symbol(symbols[0])
        payload = await self.http.get_json("/api/v2/mix/market/tickers", params)
        _check_bitget(payload)
        return list(payload.get("data") or [])

    def _parse(self, row: dict[str, Any], symbol: str, interval_hours: float) -> Quote | None:
        return Quote(
            venue=self.name,
            symbol=symbol,
            venue_symbol=str(row.get("symbol") or ""),
            rate=_number(row.get("fundingRate")),
            interval_hours=interval_hours,
            next_funding_ms=_millis(row.get("nextFundingTime")),
            mark_price=_number(row.get("markPrice")),
            index_price=_number(row.get("indexPrice")),
            turnover_24h=_number(row.get("usdtVolume")) or _number(row.get("quoteVolume")),
            fetched_at_ms=_now_ms(),
        )

    async def history(self, symbol: str, limit: int = 100) -> tuple[list[Any], float]:
        payload = await self.http.get_json(
            "/api/v2/mix/market/history-fund-rate",
            {
                "symbol": self._symbol(symbol),
                "productType": "USDT-FUTURES",
                "pageSize": min(limit, 100),
            },
        )
        _check_bitget(payload)
        rows = payload.get("data") or []
        points = [
            FundingPoint(_millis(row.get("fundingTime")) or 0, rate)
            for row in rows
            if (rate := _number(row.get("fundingRate"))) is not None
        ]
        points.sort(key=lambda p: p.timestamp_ms, reverse=True)
        interval = DEFAULT_INTERVAL_HOURS
        if len(points) >= 2:
            delta = points[0].timestamp_ms - points[1].timestamp_ms
            if delta > 0:
                interval = delta / 3_600_000.0
        return points, interval


# ---------------------------------------------------------------------- Gate
class GateVenue(_MarketVenue):
    name = "gate"
    label = "Gate.io"
    base_url = "https://api.gateio.ws"
    docs_url = "https://www.gate.io/docs/developers/apiv4/#futures"
    symbol_sep = "_"
    market_scan = False

    async def _rows(self, symbols: Sequence[str] | None) -> list[dict[str, Any]]:
        if not symbols:
            # The whole-market endpoint is documented but never answers, so this
            # venue only participates in the second phase, symbol by symbol.
            return []
        semaphore = asyncio.Semaphore(GATE_CONCURRENCY)

        async def one(symbol: str) -> list[dict[str, Any]]:
            async with semaphore:
                payload = await self.http.get_json(
                    "/api/v4/futures/usdt/tickers", {"contract": self._symbol(symbol)}
                )
            if isinstance(payload, dict):
                # One unknown or rate-limited contract must not sink the venue.
                return []
            return [row for row in payload if isinstance(row, dict)]

        results = await asyncio.gather(
            *(one(s) for s in symbols[:GATE_SYMBOL_CAP]), return_exceptions=True
        )
        rows: list[dict[str, Any]] = []
        for item in results:
            if isinstance(item, list):
                rows.extend(item)
        return rows

    def _parse(self, row: dict[str, Any], symbol: str, interval_hours: float) -> Quote | None:
        return Quote(
            venue=self.name,
            symbol=symbol,
            venue_symbol=str(row.get("contract") or ""),
            rate=_number(row.get("funding_rate")),
            interval_hours=interval_hours,
            next_funding_ms=None,
            mark_price=_number(row.get("mark_price")),
            index_price=_number(row.get("index_price")),
            turnover_24h=_number(row.get("volume_24h_quote"))
            or _number(row.get("volume_24h_settle"))
            or _number(row.get("volume_24h")),
            fetched_at_ms=_now_ms(),
        )

    async def history(self, symbol: str, limit: int = 100) -> tuple[list[Any], float]:
        payload = await self.http.get_json(
            "/api/v4/futures/usdt/funding_rate",
            {"contract": self._symbol(symbol), "limit": min(limit, 1000)},
        )
        if isinstance(payload, dict):
            raise UpstreamError("upstream_rejected", str(payload.get("message") or payload)[:200])
        points = [
            FundingPoint(int(float(row.get("t") or 0)) * 1000, rate)
            for row in payload
            if isinstance(row, dict) and (rate := _number(row.get("r"))) is not None
        ]
        points.sort(key=lambda p: p.timestamp_ms, reverse=True)
        return points, _interval_from_points(points)


# -------------------------------------------------------------------- shared
GATE_SYMBOL_CAP = 8
GATE_CONCURRENCY = 4
PER_SYMBOL_VENUE_CAP = 8


def _interval_from_points(points: Sequence[FundingPoint]) -> float:
    """Infer the funding interval from two consecutive history samples."""
    if len(points) >= 2:
        delta = points[0].timestamp_ms - points[1].timestamp_ms
        if delta > 0:
            return delta / 3_600_000.0
    return DEFAULT_INTERVAL_HOURS


def _check_bybit(payload: Any) -> None:
    if not isinstance(payload, dict):
        raise UpstreamError("bad_payload", "unexpected Bybit payload")
    code = payload.get("retCode")
    if code not in (0, "0", None):
        raise UpstreamError(
            "upstream_rejected", f"Bybit retCode {code}: {payload.get('retMsg')}"
        )


def _check_okx(payload: Any) -> None:
    if not isinstance(payload, dict):
        raise UpstreamError("bad_payload", "unexpected OKX payload")
    code = payload.get("code")
    if code not in ("0", 0, None):
        raise UpstreamError(
            "upstream_rejected", f"OKX code {code}: {payload.get('msg')}"
        )


def _check_bitget(payload: Any) -> None:
    if not isinstance(payload, dict):
        raise UpstreamError("bad_payload", "unexpected Bitget payload")
    code = payload.get("code")
    if code not in ("00000", 0, None):
        raise UpstreamError(
            "upstream_rejected", f"Bitget code {code}: {payload.get('msg')}"
        )


VENUES: tuple[type[Venue], ...] = (
    BybitVenue,
    BinanceVenue,
    OkxVenue,
    BitgetVenue,
    GateVenue,
)
VENUE_NAMES: tuple[str, ...] = tuple(cls.name for cls in VENUES)


def build_venues(
    transport: httpx.AsyncBaseTransport | None = None,
    names: Sequence[str] | None = None,
) -> dict[str, Venue]:
    """Instantiate the requested adapters (all of them by default)."""
    wanted = set(names) if names else set(VENUE_NAMES)
    return {
        cls.name: cls(transport=transport)
        for cls in VENUES
        if cls.name in wanted
    }


class MarketData:
    """Fan-out over venues with per-venue isolation and partial results."""

    def __init__(
        self,
        venues: dict[str, Venue] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.venues = venues if venues is not None else build_venues(transport)

    async def aclose(self) -> None:
        await asyncio.gather(*(v.aclose() for v in self.venues.values()), return_exceptions=True)

    async def snapshot(
        self, symbol: str, names: Sequence[str] | None = None
    ) -> tuple[dict[str, Quote], dict[str, str]]:
        """Quotes for one symbol across venues plus a ``{venue: error}`` map."""
        selected = self._select(names)
        quotes, failures = await self._gather(selected, [symbol])
        return quotes.get(symbol, {}), failures

    async def market(
        self,
        names: Sequence[str] | None = None,
        symbols: Sequence[str] | None = None,
        shortlist: int | None = None,
    ) -> tuple[dict[str, list[Quote]], dict[str, str]]:
        """Whole-market quotes grouped by canonical symbol.

        Phase one asks every venue for the market; phase two re-asks each venue
        only for the shortlisted symbols, which is how OKX fills its funding
        rates without thousands of requests.
        """
        selected = self._select(names)
        if symbols is not None and len(symbols) <= MAX_SYMBOL_LOOKUPS:
            # Narrow request: one phase is enough and it skips the big
            # whole-market payloads entirely.
            direct, failures = await self._gather(selected, list(symbols))
            grouped = {
                symbol: list(by_venue.values()) for symbol, by_venue in direct.items()
            }
            return grouped, failures
        scan_only = {n: v for n, v in selected.items() if v.market_scan}
        first, failures = await self._gather(scan_only, None)
        ranked = sorted(
            self._universe(first, symbols),
            key=lambda s: _turnover(first.get(s, {})) or 0.0,
            reverse=True,
        )
        if shortlist is not None:
            ranked = ranked[:shortlist]
        second: dict[str, Quote] = {}
        if ranked:
            second, extra = await self._gather(selected, ranked, require_all=False)
            # A venue that worked in phase one keeps its data; the note only
            # records that its rates may be missing for part of the shortlist.
            for venue, code in extra.items():
                if venue not in failures:
                    failures[venue] = code
        grouped: dict[str, list[Quote]] = {}
        for quotes in (first, second):
            for symbol, by_venue in quotes.items():
                for venue, quote in by_venue.items():
                    grouped.setdefault(symbol, [])
                    existing = {q.venue: i for i, q in enumerate(grouped[symbol])}
                    if venue in existing:
                        grouped[symbol][existing[venue]] = quote
                    else:
                        grouped[symbol].append(quote)
        return grouped, failures

    async def history(
        self, symbol: str, venue: str, limit: int = 100
    ) -> tuple[list[Any], float]:
        adapter = self.venues.get(venue)
        if adapter is None:
            raise UpstreamError("unknown_venue", f"unknown venue {venue!r}")
        return await asyncio.wait_for(adapter.history(symbol, limit), timeout=VENUE_TIMEOUT + 1.5)

    # ---------------------------------------------------------------- internals
    async def aclose(self) -> None:
        """Release every venue's connection pool."""
        for venue in self.venues.values():
            await venue.http.aclose()

    def _select(self, names: Sequence[str] | None) -> dict[str, Venue]:
        if not names:
            return dict(self.venues)
        wanted = {n.strip().lower() for n in names if n}
        unknown = wanted - set(self.venues)
        if unknown:
            raise UpstreamError("unknown_venue", ", ".join(sorted(unknown)))
        return {name: venue for name, venue in self.venues.items() if name in wanted}

    async def _gather(
        self,
        venues: dict[str, Venue],
        symbols: Sequence[str] | None,
        require_all: bool = True,
    ) -> tuple[dict[str, dict[str, Quote]], dict[str, str]]:
        async def one(name: str, venue: Venue) -> tuple[str, Any]:
            request_symbols = symbols
            if symbols is not None and not venue.market_scan:
                # A per-instrument venue must stay bounded: a 40-symbol scan on
                # Gate would mean 40 extra round trips.
                request_symbols = list(symbols)[:PER_SYMBOL_VENUE_CAP]
            try:
                return name, await asyncio.wait_for(
                    venue.quotes(request_symbols), timeout=VENUE_TIMEOUT
                )
            except asyncio.TimeoutError:
                return name, UpstreamError("timeout", "venue did not answer in time")
            except UpstreamError as exc:
                return name, exc
            except Exception as exc:  # noqa: BLE001 - never leak a traceback
                return name, UpstreamError("network_error", f"{type(exc).__name__}: {exc}")

        results = await asyncio.gather(*(one(n, v) for n, v in venues.items()))
        by_symbol: dict[str, dict[str, Quote]] = {}
        failures: dict[str, str] = {}
        expected = set(symbols or ())
        # Only a narrow request can be judged complete: venues legitimately list
        # different contracts, so a market-wide scan is never "partial".
        strict = require_all and bool(expected) and len(expected) <= MAX_SYMBOL_LOOKUPS
        for name, outcome in results:
            if isinstance(outcome, UpstreamError):
                failures[name] = outcome.code
                continue
            if not outcome:
                failures[name] = "no_data"
                continue
            if strict and expected - set(outcome):
                failures[name] = "partial"
            for symbol, quote in outcome.items():
                by_symbol.setdefault(symbol, {})[name] = quote
        return by_symbol, failures

    def _universe(
        self, quotes: dict[str, dict[str, Quote]], symbols: Sequence[str] | None
    ) -> set[str]:
        if symbols is not None:
            return {s for s in symbols}
        return {s for s, by_venue in quotes.items() if len(by_venue) >= 2}


def _turnover(by_venue: dict[str, Quote]) -> float | None:
    values = [q.turnover_24h for q in by_venue.values() if q.turnover_24h]
    return max(values) if values else None
