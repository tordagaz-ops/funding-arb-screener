"""Localization: English (default), Spanish, Russian.

The active language is resolved at start-up from, in order:
``MCP_LOCALE``, ``LANGUAGE``, ``LANG``. Anything unsupported falls back to
English, so the server never fails because of a locale.

Every table must define the same keys; ``tests/test_unit.py`` asserts that, so
a missing translation surfaces as a test failure rather than as an English
sentence in the middle of a Russian reply.
"""

from __future__ import annotations

import os
import re
from typing import Iterable

__all__ = ["DEFAULT_LOCALE", "SUPPORTED_LOCALES", "Locale", "detect_locale"]

DEFAULT_LOCALE = "en"
SUPPORTED_LOCALES = ("en", "es", "ru")

MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "server.instructions": (
            "Cross-exchange perpetual funding rates. get_funding_rates compares "
            "one pair on Bybit, Binance, OKX, Bitget and Gate.io and shows the "
            "delta-neutral spread, scan_funding_opportunities ranks the whole "
            "market by that spread, get_funding_history summarises how "
            "persistent a rate has been, and list_venues reports which "
            "exchanges are answering. Public market data only: no API key, no "
            "account, and no order is ever placed."
        ),
        "tool.get_funding_rates.title": "Compare funding rates across exchanges",
        "tool.scan_funding_opportunities.title": "Rank pairs by funding-rate spread",
        "tool.get_funding_history.title": "Summarise a pair's funding history",
        "tool.list_venues.title": "List exchanges and check their health",
        "tool.get_funding_rates.description": (
            "Return the current perpetual funding rate for one pair on five "
            "exchanges at once, plus the arbitrage view: which venue to short "
            "and which to long, the spread per funding period, the annualized "
            "spread assuming the current rates persist, the mark-price gap "
            "between the legs and how many funding periods it takes just to "
            "repay round-trip taker fees. Also reports funding interval, next "
            "funding time, mark and index price and 24h turnover per venue. "
            "Examples: symbol='BTC/USDT'; symbol='ETHUSDT', fee_bps=4."
        ),
        "tool.scan_funding_opportunities.description": (
            "Scan the perpetual market across five exchanges and rank pairs by "
            "the funding-rate difference between venues — the classic "
            "delta-neutral funding arbitrage signal. One call replaces "
            "thousands of REST requests: the server pulls whole-market "
            "snapshots in one request per exchange, shortlists the most liquid "
            "pairs, then fills in the exchanges that publish rates per "
            "instrument. Filter by annualized edge and 24h turnover to drop "
            "illiquid contracts whose rates are noise. Example: "
            "min_annualized_pct=20, min_turnover_24h=5000000, limit=15."
        ),
        "tool.get_funding_history.description": (
            "Return the funding-rate history of one pair on one exchange with "
            "summary statistics: mean, median, standard deviation, share of "
            "positive periods, best and worst period, cumulative funding over "
            "the window and the annualized mean. Use it to check whether a "
            "funding edge is persistent or a single print before trusting a "
            "scan result. Example: symbol='ETH/USDT', venue='binance', "
            "points=50."
        ),
        "tool.list_venues.description": (
            "List the exchanges this server reads and, with probe=true, run a "
            "live health check that reports latency, the number of contracts "
            "seen and whether the venue supports a whole-market scan. Call it "
            "before a scan to know which venues to expect an answer from. "
            "Example: probe=true."
        ),
        "param.symbol": "Pair in any spelling: 'BTC/USDT', 'BTCUSDT' or 'btc-usdt'.",
        "param.venues": (
            "Restrict to these exchanges: any of bybit, binance, okx, bitget, "
            "gate. Omit to use all five."
        ),
        "param.fee_bps": (
            "Taker fee in basis points charged per leg per side, used to "
            "compute the break-even holding period. Default 5.5 (0.055%)."
        ),
        "param.symbols": (
            "Optional explicit list of pairs to scan. Omit to scan the whole "
            "perpetual market."
        ),
        "param.min_annualized_pct": (
            "Keep only spreads whose annualized edge is at least this percent. "
            "Default 5. Use 0 to see everything."
        ),
        "param.min_turnover_24h": (
            "Keep only pairs whose best 24h turnover is at least this many "
            "quote units (USDT). Default 1000000."
        ),
        "param.limit": "How many opportunities to return. Default 10, maximum 50.",
        "param.shortlist": (
            "How many of the most liquid pairs to price per exchange before "
            "ranking. Default 40, maximum 200."
        ),
        "param.sort": "Ordering: 'annualized' (default), 'spread' or 'turnover'.",
        "param.venue": (
            "Exchange to read the history from: bybit, binance, okx, bitget or "
            "gate. Default bybit."
        ),
        "param.points": (
            "How many historical funding periods to return. Default 20, "
            "maximum 200."
        ),
        "param.probe": (
            "When true (default), each exchange is queried once so the answer "
            "includes live latency and contract counts."
        ),
        "err.empty_symbol": "Pass a pair such as 'BTC/USDT'.",
        "err.invalid_symbol": (
            "'{value}' does not look like a trading pair. Use a form such as "
            "'BTC/USDT' or 'BTCUSDT'."
        ),
        "err.unknown_symbol": (
            "No exchange in the selected set lists {symbol}. Check the symbol "
            "spelling or the venues filter."
        ),
        "err.unknown_venue": (
            "Unknown exchange '{value}'. Supported: bybit, binance, okx, "
            "bitget, gate."
        ),
        "err.too_few_venues": (
            "A spread needs two exchanges, but only {count} could be queried."
        ),
        "err.invalid_limit": "limit must be an integer between 1 and {maximum}.",
        "err.invalid_number": "{name} must be a number, got '{value}'.",
        "err.invalid_sort": (
            "sort must be one of: annualized, spread, turnover."
        ),
        "err.no_data": "The exchange answered without funding data for this pair.",
        "err.timeout": "The exchange did not answer in time.",
        "err.network_error": "The exchange could not be reached.",
        "err.upstream_unavailable": "The exchange is temporarily unavailable.",
        "err.upstream_rejected": "The exchange rejected the request.",
        "err.bad_payload": "The exchange returned an unexpected response.",
        "err.invalid_venue_list": (
            "venues must be a list of exchange names, got '{value}'."
        ),
        "msg.no_opportunities": (
            "No pair passed the filters. Lower min_annualized_pct or "
            "min_turnover_24h, or widen the scan."
        ),
        "msg.partial_venues": (
            "{count} exchange(s) failed and were skipped: {venues}. The rest "
            "of the answer is complete."
        ),
        "msg.annualized_disclaimer": (
            "Annualized figures assume the current funding rate repeats for a "
            "year. They rank opportunities; they are not a forecast."
        ),
        "msg.history_empty": (
            "The exchange has no funding history for this pair."
        ),
    },
    "es": {
        "server.instructions": (
            "Tasas de financiación de perpetuos entre exchanges. "
            "get_funding_rates compara un par en Bybit, Binance, OKX, Bitget y "
            "Gate.io y muestra el diferencial neutral a delta, "
            "scan_funding_opportunities ordena todo el mercado por ese "
            "diferencial, get_funding_history resume su persistencia y "
            "list_venues indica qué exchanges responden. Solo datos públicos "
            "de mercado: sin clave de API, sin cuenta y sin enviar órdenes."
        ),
        "tool.get_funding_rates.title": "Comparar tasas de financiación entre exchanges",
        "tool.scan_funding_opportunities.title": "Ordenar pares por diferencial de financiación",
        "tool.get_funding_history.title": "Resumir el historial de financiación de un par",
        "tool.list_venues.title": "Listar exchanges y comprobar su estado",
        "tool.get_funding_rates.description": (
            "Devuelve la tasa de financiación actual de un par en cinco "
            "exchanges a la vez y la vista de arbitraje: en qué exchange vender "
            "y en cuál comprar, el diferencial por período, el diferencial "
            "anualizado suponiendo que las tasas actuales se mantengan, la "
            "brecha de precio de marca entre las dos patas y cuántos períodos "
            "hacen falta solo para pagar las comisiones de ida y vuelta. "
            "También informa el intervalo, la próxima liquidación, el precio de "
            "marca y de índice y el volumen de 24 h por exchange. Ejemplos: "
            "symbol='BTC/USDT'; symbol='ETHUSDT', fee_bps=4."
        ),
        "tool.scan_funding_opportunities.description": (
            "Recorre el mercado de perpetuos en cinco exchanges y ordena los "
            "pares por la diferencia de financiación entre exchanges: la señal "
            "clásica de arbitraje neutral a delta. Una llamada sustituye a "
            "miles de peticiones REST: el servidor baja una foto de todo el "
            "mercado con una petición por exchange, selecciona los pares más "
            "líquidos y luego completa los exchanges que publican tasas por "
            "instrumento. Filtra por rentabilidad anualizada y volumen de 24 h "
            "para descartar contratos ilíquidos cuyo diferencial es ruido. "
            "Ejemplo: min_annualized_pct=20, min_turnover_24h=5000000, "
            "limit=15."
        ),
        "tool.get_funding_history.description": (
            "Devuelve el historial de financiación de un par en un exchange con "
            "estadísticas: media, mediana, desviación típica, proporción de "
            "períodos positivos, mejor y peor período, financiación acumulada y "
            "media anualizada. Sirve para comprobar si una ventaja es "
            "persistente antes de fiarse de un escaneo. Ejemplo: "
            "symbol='ETH/USDT', venue='binance', points=50."
        ),
        "tool.list_venues.description": (
            "Lista los exchanges que lee este servidor y, con probe=true, "
            "ejecuta una comprobación real que informa la latencia, el número "
            "de contratos vistos y si el exchange admite un escaneo de todo el "
            "mercado. Llámalo antes de un escaneo para saber de qué exchanges "
            "esperar respuesta. Ejemplo: probe=true."
        ),
        "param.symbol": "Par en cualquier formato: 'BTC/USDT', 'BTCUSDT' o 'btc-usdt'.",
        "param.venues": (
            "Limitar a estos exchanges: bybit, binance, okx, bitget o gate. "
            "Omitir para usar los cinco."
        ),
        "param.fee_bps": (
            "Comisión taker en puntos básicos por pata y por lado, usada para "
            "calcular el período de equilibrio. Por defecto 5.5 (0.055%)."
        ),
        "param.symbols": (
            "Lista explícita opcional de pares a escanear. Omitir para escanear "
            "todo el mercado de perpetuos."
        ),
        "param.min_annualized_pct": (
            "Conservar solo diferenciales anualizados de al menos este "
            "porcentaje. Por defecto 5. Usa 0 para verlos todos."
        ),
        "param.min_turnover_24h": (
            "Conservar solo pares cuyo mejor volumen de 24 h sea al menos esta "
            "cantidad en la moneda de cotización (USDT). Por defecto 1000000."
        ),
        "param.limit": "Cuántas oportunidades devolver. Por defecto 10, máximo 50.",
        "param.shortlist": (
            "Cuántos de los pares más líquidos valorar por exchange antes de "
            "ordenar. Por defecto 40, máximo 200."
        ),
        "param.sort": "Orden: 'annualized' (por defecto), 'spread' o 'turnover'.",
        "param.venue": (
            "Exchange del que leer el historial: bybit, binance, okx, bitget o "
            "gate. Por defecto bybit."
        ),
        "param.points": (
            "Cuántos períodos históricos devolver. Por defecto 20, máximo 200."
        ),
        "param.probe": (
            "Si es true (por defecto), cada exchange se consulta una vez y la "
            "respuesta incluye latencia real y número de contratos."
        ),
        "err.empty_symbol": "Indica un par como 'BTC/USDT'.",
        "err.invalid_symbol": (
            "'{value}' no parece un par negociable. Usa un formato como "
            "'BTC/USDT' o 'BTCUSDT'."
        ),
        "err.unknown_symbol": (
            "Ningún exchange del conjunto seleccionado cotiza {symbol}. Revisa "
            "el símbolo o el filtro de exchanges."
        ),
        "err.unknown_venue": (
            "Exchange desconocido '{value}'. Compatibles: bybit, binance, okx, "
            "bitget, gate."
        ),
        "err.too_few_venues": (
            "Un diferencial necesita dos exchanges y solo se pudo consultar "
            "{count}."
        ),
        "err.invalid_limit": "limit debe ser un entero entre 1 y {maximum}.",
        "err.invalid_number": "{name} debe ser un número, se recibió '{value}'.",
        "err.invalid_sort": "sort debe ser uno de: annualized, spread, turnover.",
        "err.no_data": "El exchange respondió sin datos de financiación para este par.",
        "err.timeout": "El exchange no respondió a tiempo.",
        "err.network_error": "No se pudo contactar con el exchange.",
        "err.upstream_unavailable": "El exchange no está disponible temporalmente.",
        "err.upstream_rejected": "El exchange rechazó la petición.",
        "err.bad_payload": "El exchange devolvió una respuesta inesperada.",
        "err.invalid_venue_list": (
            "venues debe ser una lista de nombres de exchange, se recibió "
            "'{value}'."
        ),
        "msg.no_opportunities": (
            "Ningún par superó los filtros. Baja min_annualized_pct o "
            "min_turnover_24h, o amplía el escaneo."
        ),
        "msg.partial_venues": (
            "{count} exchange(s) fallaron y se omitieron: {venues}. El resto de "
            "la respuesta está completo."
        ),
        "msg.annualized_disclaimer": (
            "Las cifras anualizadas suponen que la tasa actual se repite todo "
            "el año. Sirven para ordenar oportunidades, no son una previsión."
        ),
        "msg.history_empty": "El exchange no tiene historial de financiación para este par.",
    },
    "ru": {
        "server.instructions": (
            "Ставки финансирования перпетуалов по разным биржам. "
            "get_funding_rates сравнивает пару на Bybit, Binance, OKX, Bitget "
            "и Gate.io и показывает дельта-нейтральный спред, "
            "scan_funding_opportunities ранжирует весь рынок по этому спреду, "
            "get_funding_history показывает, насколько ставка устойчива, а "
            "list_venues сообщает, какие биржи отвечают. Только публичные "
            "рыночные данные: без ключей, без аккаунта, заявки не выставляются."
        ),
        "tool.get_funding_rates.title": "Сравнить ставки финансирования по биржам",
        "tool.scan_funding_opportunities.title": "Ранжировать пары по спреду финансирования",
        "tool.get_funding_history.title": "Сводка по истории финансирования пары",
        "tool.list_venues.title": "Список бирж и проверка их доступности",
        "tool.get_funding_rates.description": (
            "Возвращает текущую ставку финансирования перпетуала по одной паре "
            "сразу на пяти биржах и арбитражный взгляд: на какой бирже продавать, "
            "на какой покупать, спред за период, спред в годовом выражении при "
            "сохранении текущих ставок, разницу цен между плечами и сколько "
            "периодов нужно, чтобы только окупить комиссии за вход и выход. "
            "Также интервал финансирования, время следующего расчёта, mark и "
            "index цену и оборот за 24 ч по каждой бирже. Примеры: "
            "symbol='BTC/USDT'; symbol='ETHUSDT', fee_bps=4."
        ),
        "tool.scan_funding_opportunities.description": (
            "Сканирует рынок перпетуалов на пяти биржах и ранжирует пары по "
            "разнице ставок между биржами — классический сигнал дельта-нейтрального "
            "арбитража. Один вызов заменяет тысячи REST-запросов: сервер снимает "
            "весь рынок одним запросом на биржу, отбирает самые ликвидные пары, "
            "затем добирает данные с бирж, которые публикуют ставки по "
            "инструментам. Фильтры по годовой доходности и обороту за 24 ч "
            "убирают неликвидные контракты, где ставка — шум. Пример: "
            "min_annualized_pct=20, min_turnover_24h=5000000, limit=15."
        ),
        "tool.get_funding_history.description": (
            "Возвращает историю ставки финансирования пары на одной бирже со "
            "статистикой: среднее, медиана, стандартное отклонение, доля "
            "положительных периодов, лучший и худший период, накопленное "
            "финансирование за окно и среднее в годовом выражении. Нужно, чтобы "
            "понять, устойчива ли ставка, прежде чем доверять результату скана. "
            "Пример: symbol='ETH/USDT', venue='binance', points=50."
        ),
        "tool.list_venues.description": (
            "Показывает биржи, которые читает сервер, и при probe=true выполняет "
            "реальную проверку: задержка, число увиденных контрактов и "
            "поддерживает ли биржа сканирование всего рынка. Вызывайте перед "
            "сканом, чтобы знать, от каких бирж ждать ответ. Пример: probe=true."
        ),
        "param.symbol": "Пара в любом написании: 'BTC/USDT', 'BTCUSDT' или 'btc-usdt'.",
        "param.venues": (
            "Ограничить список бирж: bybit, binance, okx, bitget, gate. "
            "Не указывать — использовать все пять."
        ),
        "param.fee_bps": (
            "Комиссия тейкера в базисных пунктах за плечо и за сторону; нужна "
            "для расчёта периода окупаемости. По умолчанию 5.5 (0.055%)."
        ),
        "param.symbols": (
            "Необязательный список пар для сканирования. Не указывать — "
            "сканировать весь рынок перпетуалов."
        ),
        "param.min_annualized_pct": (
            "Оставить только спреды с годовой доходностью не ниже этого "
            "процента. По умолчанию 5. Поставьте 0, чтобы увидеть всё."
        ),
        "param.min_turnover_24h": (
            "Оставить только пары, у которых лучший оборот за 24 ч не меньше "
            "этого значения в валюте котировки (USDT). По умолчанию 1000000."
        ),
        "param.limit": "Сколько возможностей вернуть. По умолчанию 10, максимум 50.",
        "param.shortlist": (
            "Сколько самых ликвидных пар оценивать по каждой бирже перед "
            "ранжированием. По умолчанию 40, максимум 200."
        ),
        "param.sort": "Порядок: 'annualized' (по умолчанию), 'spread' или 'turnover'.",
        "param.venue": (
            "Биржа для истории: bybit, binance, okx, bitget или gate. "
            "По умолчанию bybit."
        ),
        "param.points": (
            "Сколько исторических периодов вернуть. По умолчанию 20, максимум 200."
        ),
        "param.probe": (
            "Если true (по умолчанию), каждая биржа опрашивается один раз, и в "
            "ответе есть реальная задержка и число контрактов."
        ),
        "err.empty_symbol": "Укажите пару, например 'BTC/USDT'.",
        "err.invalid_symbol": (
            "«{value}» не похоже на торговую пару. Используйте формат "
            "'BTC/USDT' или 'BTCUSDT'."
        ),
        "err.unknown_symbol": (
            "Ни одна биржа из выбранного набора не торгует {symbol}. Проверьте "
            "написание символа или фильтр бирж."
        ),
        "err.unknown_venue": (
            "Неизвестная биржа «{value}». Поддерживаются: bybit, binance, okx, "
            "bitget, gate."
        ),
        "err.too_few_venues": (
            "Для спреда нужны две биржи, но опросить удалось только {count}."
        ),
        "err.invalid_limit": "limit должен быть целым числом от 1 до {maximum}.",
        "err.invalid_number": "{name} должен быть числом, получено «{value}».",
        "err.invalid_sort": "sort должен быть одним из: annualized, spread, turnover.",
        "err.no_data": "Биржа ответила, но данных о финансировании по этой паре нет.",
        "err.timeout": "Биржа не ответила вовремя.",
        "err.network_error": "Не удалось связаться с биржей.",
        "err.upstream_unavailable": "Биржа временно недоступна.",
        "err.upstream_rejected": "Биржа отклонила запрос.",
        "err.bad_payload": "Биржа вернула неожиданный ответ.",
        "err.invalid_venue_list": (
            "venues должен быть списком названий бирж, получено «{value}»."
        ),
        "msg.no_opportunities": (
            "Ни одна пара не прошла фильтры. Уменьшите min_annualized_pct или "
            "min_turnover_24h либо расширьте скан."
        ),
        "msg.partial_venues": (
            "Не ответили биржи ({count}): {venues}. Остальная часть ответа полная."
        ),
        "msg.annualized_disclaimer": (
            "Годовые значения предполагают, что текущая ставка повторится весь "
            "год. Это метрика для сравнения возможностей, а не прогноз."
        ),
        "msg.history_empty": "У биржи нет истории финансирования по этой паре.",
    },
}

_LOCALE_RE = re.compile(r"^([a-z]{2,3})")


def detect_locale(candidates: Iterable[str | None] | None = None) -> str:
    """Resolve the requested locale, defaulting to English.

    Accepts values such as ``ru_RU.UTF-8``, ``es-419`` or ``EN`` and reduces
    them to a supported two-letter code.
    """
    if candidates is None:
        candidates = (
            os.getenv("MCP_LOCALE"),
            os.getenv("LANGUAGE"),
            os.getenv("LANG"),
        )
    for raw in candidates:
        if not raw:
            continue
        match = _LOCALE_RE.match(raw.strip().lower())
        if match and match.group(1) in SUPPORTED_LOCALES:
            return match.group(1)
    return DEFAULT_LOCALE


class Locale:
    """Lookup helper that never raises: falls back to English, then to the key."""

    def __init__(self, code: str | None = None) -> None:
        if code in SUPPORTED_LOCALES:
            self.code = code
        elif code:
            # An explicit, unsupported code falls back to detection (then English).
            self.code = detect_locale((code,))
        else:
            # No explicit choice: honour MCP_LOCALE / LANGUAGE / LANG.
            self.code = detect_locale()
        self._table = MESSAGES[self.code]
        self._fallback = MESSAGES[DEFAULT_LOCALE]

    def t(self, key: str, **kwargs: object) -> str:
        template = self._table.get(key) or self._fallback.get(key) or key
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except (KeyError, IndexError):
            return template

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Locale({self.code!r})"
