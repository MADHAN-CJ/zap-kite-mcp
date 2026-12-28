"""The functions the model's scripts call. Signatures and first doc lines are the schema."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

from . import http as _http
from .dates import IST, days_ago, now, now_ist, to_ist, today, ymd
from .errors import (
    ApiError,
    CallBudgetExceeded,
    InstrumentNotFound,
    InvalidArgument,
    SlashNseError,
    Unavailable,
)
from .indicators import atr, bollinger, closes, ema, macd, pct_change, rsi, sma, vwap

Row = dict[str, Any]
Refs = str | Iterable[str]

INTERVALS = (1, 3, 5, 10, 15, 30, 60)
BATCH = 200  # instruments per prices call (API limit)
MAX_DAYS_1M = 30  # intraday window caps per call (API limits)
MAX_DAYS_INTRADAY = 100
MAX_DAYS_DAILY = 2000


def _refs(instruments: Refs) -> list[str]:
    items = [instruments] if isinstance(instruments, str) else list(instruments)
    out: list[str] = []
    for item in items:
        ref = str(item).strip()
        if ref and ref not in out:
            out.append(ref)
    if not out:
        raise ValueError("Pass at least one instrument")
    return out


def _data(path: str, **params: Any) -> Any:
    return _http.session().get(path, params).get("data")


def _interval(interval: str | int) -> int:
    raw = str(interval).strip().lower()
    for suffix in ("minutes", "minute", "min", "m"):
        if raw.endswith(suffix) and raw[: -len(suffix)].isdigit():
            raw = raw[: -len(suffix)]
            break
    if raw in ("day", "1d", "d", "daily"):
        raise ValueError("Use daily_candles() for the day interval")
    if raw in ("hour", "1h", "h"):
        raw = "60"
    if not raw.isdigit() or int(raw) not in INTERVALS:
        raise ValueError(f"Unknown interval {interval!r}. Use 1, 3, 5, 10, 15, 30 or 60 (minutes).")
    return int(raw)


def _windows(
    days_back: int, from_date: str | None, to_date: str | None, max_days: int
) -> list[tuple[str | None, str | None, int | None]]:
    """Split a candle window into API-sized calls: [(from, to, days_back)]. A window that fits
    one call keeps the API's own defaults (it knows 'today' in IST)."""
    if days_back < 0:
        raise ValueError("days_back must be ≥ 0")
    if from_date is None and days_back < max_days:
        return [(None, to_date, days_back)]
    end = date.fromisoformat(to_date) if to_date else now_ist().date()
    start = date.fromisoformat(from_date) if from_date else end - timedelta(days=days_back)
    if start > end:
        raise ValueError("from_date must not be after to_date")
    out: list[tuple[str | None, str | None, int | None]] = []
    cursor = start
    while cursor <= end:
        chunk_end = min(cursor + timedelta(days=max_days - 1), end)
        out.append((cursor.isoformat(), chunk_end.isoformat(), None))
        cursor = chunk_end + timedelta(days=1)
    return out


def _candles(
    path: str,
    key: str,
    max_days: int,
    window: tuple[int, str | None, str | None],
    **params: Any,
) -> list[Row]:
    rows: dict[str, Row] = {}
    notes: dict[str, str] = {}
    for start, end, back in _windows(*window, max_days):
        query = {**params, "from": start, "to": end, "days_back": back}
        body = _http.session().get(path, query)
        notes.update(body.get("notes") or {})
        for row in (body.get("data") or {}).get("candles", []):
            rows[str(row[key])] = row
    if notes:
        _http.session().last_meta["notes"] = notes
    return [rows[k] for k in sorted(rows)]


# ---------------------------------------------------------------- instruments


def instrument(ref: str) -> Row:
    """Instrument for a key, symbol, trade symbol, ISIN or index alias (raises InstrumentNotFound).

    Accepts "NSE:RELIANCE", "RELIANCE", "NSE_IDX:NIFTY 50", "NIFTY 50", "NIFTY"/"BANKNIFTY"/
    "FINNIFTY"/"MIDCPNIFTY"/"NIFTYNXT50", "NIFTY29DEC26FUT", "NFO:FUTIDX_NIFTY_29DEC2026_XX_0",
    an ISIN. Fields: key, exchange (NSE|NSE_IDX|NFO), symbol, trade_symbol, instrument_type
    (EQ|INDEX|FUTIDX|FUTSTK), underlying, series, isin, expiry, lot_size, token, description,
    is_active. Ties resolve active first, NSE cash before indices before futures, nearest expiry.
    """
    data: Row = _data("instruments/resolve", ref=ref)
    return data


def resolve_symbol(ref: str) -> Row:
    """Same as instrument(): the instrument a plain symbol or alias resolves to."""
    return instrument(ref)


def search_instruments(
    query: str,
    exchange: str | None = None,
    instrument_type: str | None = None,
    limit: int = 20,
    include_inactive: bool = False,
) -> list[Row]:
    """Instruments matching a name or symbol fragment: exact match first, then prefix matches.

    exchange: NSE, NSE_IDX or NFO. instrument_type: EQ, INDEX, FUTIDX or FUTSTK. limit 1-100.
    """
    data: list[Row] = _data(
        "instruments/search",
        q=query,
        exchange=exchange,
        instrument_type=instrument_type,
        limit=limit,
        include_inactive=include_inactive,
    )
    return data


def futures_list(underlying: str, include_expired: bool = False) -> list[Row]:
    """Futures of an underlying (NIFTY, BANKNIFTY, RELIANCE, …), nearest expiry first.

    Live = active and expiry ≥ today. Each row is an instrument (key, trade_symbol, expiry,
    lot_size, …); the first row is the front month.
    """
    data: list[Row] = _data("futures", underlying=underlying, include_expired=include_expired)
    return data


# ---------------------------------------------------------------- prices


def _prices(path: str, instruments: Refs) -> tuple[dict[str, Any], list[str]]:
    data: dict[str, Any] = {}
    missing: list[str] = []
    notes: dict[str, str] = {}
    refs = _refs(instruments)
    for i in range(0, len(refs), BATCH):
        body = _http.session().get(path, {"instruments": refs[i : i + BATCH]})
        data.update(body.get("data") or {})
        missing += body.get("missing") or []
        notes.update(body.get("notes") or {})
    _http.session().last_meta["missing"] = missing
    if notes:
        _http.session().last_meta["notes"] = notes
    return data, missing


def ltp(instruments: Refs) -> dict[str, float]:
    """Latest price per instrument → {"NSE:RELIANCE": 1520.5, …}, 15 minutes delayed.

    Accepts one ref or a list (keys, symbols, aliases, ISINs; 200 per API call). Unknown refs
    and instruments without any price are left out; see meta()["missing"]. The price is the
    newest stored 1-minute close within 10 days, else the latest daily close.
    """
    data, _ = _prices("prices/latest", instruments)
    return {k: float(v["price"]) for k, v in data.items() if v and v.get("price") is not None}


def ltp_of(instrument: str) -> float:
    """Latest price of one instrument (raises InstrumentNotFound if there is none)."""
    data, _ = _prices("prices/latest", instrument)
    for row in data.values():
        if row and row.get("price") is not None:
            return float(row["price"])
    raise InstrumentNotFound(f"No price for {instrument!r}", 404, "INSTRUMENT_NOT_FOUND")


def latest(instruments: Refs) -> dict[str, Row]:
    """Latest price with its bar time per instrument → {key: {price, time}} (time = IST bar open)."""
    data, _ = _prices("prices/latest", instruments)
    return {k: v for k, v in data.items() if v and v.get("price") is not None}


def ohlc(instruments: Refs) -> dict[str, Row]:
    """Today's session so far per instrument → {key: {date, open, high, low, close, volume, oi,

    last_time, official_close, prev_close, prev_close_source, change, change_pct}}.
    prev_close is NSE's OFFICIAL previous close (prev_close_source "official"; "computed" only
    if NSE's file is not loaded); change/change_pct are against it. official_close is filled
    once NSE publishes the session (~16:30 IST cash, ~19:20 F&O). corporate_action is present
    when a split, bonus, dividend… went ex since prev_close. Instruments with no session
    data are left out; unknown refs are in meta()["missing"].
    """
    data, _ = _prices("prices/day-ohlc", instruments)
    return {k: v for k, v in data.items() if v}


# ---------------------------------------------------------------- candles


def intraday_candles(
    instrument: str,
    interval: str | int = 15,
    days_back: int = 5,
    from_date: str | None = None,
    to_date: str | None = None,
    session: str = "regular",
) -> list[Row]:
    """Intraday candles [{time (IST ISO, bar OPEN), open, high, low, close, volume, oi}] oldest first.

    interval: 1, 3, 5, 10, 15, 30 or 60 minutes, aligned to the 09:15 open. Dates are IST
    'YYYY-MM-DD', both inclusive; without from_date the window is [to_date - days_back, to_date].
    session="regular" (default) = cash/index bars opening before 15:30, futures before 15:45
    (what charting apps show); "all" adds the closing-auction and post-close bars. oi is set for
    futures (None for cash/indices). Windows longer than one API call (30 days at 1-min, 100
    days otherwise) are fetched in chunks, each against the script's call budget.
    """
    iv = _interval(interval)
    cap = MAX_DAYS_1M if iv == 1 else MAX_DAYS_INTRADAY
    return _candles(
        "candles/intraday",
        "time",
        cap,
        (days_back, from_date, to_date),
        instrument=instrument,
        interval=iv,
        session=session,
    )


def daily_candles(
    instrument: str,
    days_back: int = 365,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[Row]:
    """Daily candles [{date, open, high, low, close, volume, oi, settlement_price, source, partial}] oldest first.

    source "official" = NSE's end-of-day file (official close, futures settlement price);
    "computed" = built from the 15-min-delayed minute feed for a day NSE has not published yet
    (normally today), with partial=True until the session's last bar is in. Prices and volumes
    are already corrected for splits and bonuses; a row with corporate_action names what happened.
    If comparable history starts later than asked, meta()["notes"] says why.
    """
    return _candles(
        "candles/daily",
        "date",
        MAX_DAYS_DAILY,
        (days_back, from_date, to_date),
        instrument=instrument,
    )


def continuous_futures(
    underlying: str,
    days_back: int = 365,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[Row]:
    """Daily candles of the rolling front-month future [{date, …, settlement_price, source, contract, expiry, partial}].

    Each date uses the nearest expiry on or after that date (held through expiry day), NOT
    back-adjusted: expect a price step at each roll. `contract` names the future used.
    """
    return _candles(
        "candles/continuous-futures",
        "date",
        MAX_DAYS_DAILY,
        (days_back, from_date, to_date),
        underlying=underlying,
    )


# ---------------------------------------------------------------- market


def market_status() -> Row:
    """Trading-day status: {now, trading_day, phase (pre_open|open|closed), holiday, feeds[{feed,

    data_as_of, failed_minutes_today}], official_eod[{kind, loaded_through}]}.
    """
    data: Row = _data("market/status")
    return data


def holidays(year: int | None = None) -> list[Row]:
    """NSE trading holidays of a year (default: this year) → [{date, description, exchanges}]."""
    data: list[Row] = _data("market/holidays", year=year)
    return data


# ---------------------------------------------------------------- helpers


def meta() -> Row:
    """Metadata of the last call: {delayed, delay_seconds, data_as_of (newest stored minute, IST), missing?, notes?}."""
    return dict(_http.session().last_meta)


def api_get(path: str, **params: Any) -> Row:
    """Escape hatch: GET one data endpoint (e.g. "market/status") → its full response envelope."""
    return _http.session().get(path, params)


def pp(value: Any, limit: int | None = 4000) -> None:
    """Print a value as compact JSON, truncated to `limit` characters (None = no limit)."""
    text = json.dumps(value, default=str, ensure_ascii=False)
    if limit is not None and len(text) > limit:
        text = text[:limit] + f"… [{len(text) - limit} more chars; print less]"
    print(text)


def help_api() -> str:
    """One line per function: the full slashnse reference."""
    from .schema import reference

    return reference(brief=True)


def is_nan(x: Any) -> bool:
    """True for None or NaN, handy when filtering indicator output."""
    return x is None or (isinstance(x, float) and math.isnan(x))


__all__ = [
    # instruments
    "instrument",
    "resolve_symbol",
    "search_instruments",
    "futures_list",
    # prices
    "ltp",
    "ltp_of",
    "latest",
    "ohlc",
    # candles
    "intraday_candles",
    "daily_candles",
    "continuous_futures",
    # market
    "market_status",
    "holidays",
    # indicators
    "closes",
    "sma",
    "ema",
    "rsi",
    "macd",
    "bollinger",
    "atr",
    "vwap",
    "pct_change",
    # time
    "now",
    "today",
    "days_ago",
    "ymd",
    "to_ist",
    "IST",
    # misc
    "meta",
    "api_get",
    "pp",
    "help_api",
    "is_nan",
    # errors
    "SlashNseError",
    "ApiError",
    "InstrumentNotFound",
    "InvalidArgument",
    "Unavailable",
    "CallBudgetExceeded",
]
