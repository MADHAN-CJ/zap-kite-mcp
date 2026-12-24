from __future__ import annotations

import threading
from datetime import date, datetime, time, timedelta
from typing import Any

from .config import IST, now_ist

DERIVATIVE_EXCHANGES = frozenset({"NFO", "BFO", "MCX", "CDS", "BCD"})
EQUITY_EXCHANGES = frozenset({"NSE", "BSE"})

# Built-in session hours = the regime in force since 2026-12-07 (NSE CAS 2.0: equity derivatives
# trade to 15:45; index contracts expiring that day stop at 15:30). This table is the FALLBACK:
# the live answer comes from slash-api's effective-dated nse.sessions table (+ holiday calendar)
# through the gateway (`market_status()` below) or, in the server process, zap_kite_mcp.sessions.
# When a circular moves a close, add a row there; update this copy with it.
HOURS: dict[str, tuple[time, time]] = {
    "NSE": (time(9, 15), time(15, 30)),
    "BSE": (time(9, 15), time(15, 30)),
    "NFO": (time(9, 15), time(15, 45)),
    "BFO": (time(9, 15), time(15, 45)),
    "CDS": (time(9, 0), time(17, 0)),
    "BCD": (time(9, 0), time(17, 0)),
    "MCX": (time(9, 0), time(23, 30)),
}
INDEX_EXPIRY_CLOSE: dict[str, time] = {"NFO": time(15, 30), "BFO": time(15, 30)}
# MCX closes 23:55 while US daylight-saving time is off (MCX/TRD/550/2026), else 23:30.
MCX_WINTER: tuple[date, date, time] = (date(2026, 11, 2), date(2027, 3, 12), time(23, 55))


def hours_for(exchange: str, on: date | None = None) -> tuple[time, time]:
    ex = exchange.upper()
    start, end = HOURS.get(ex, HOURS["NSE"])
    if ex == "MCX":
        d = on or now_ist().date()
        lo, hi, winter_close = MCX_WINTER
        if lo <= d <= hi:
            end = winter_close
    return start, end


def _local_open(exchange: str, now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    start, end = hours_for(exchange, now.date())
    return start <= now.time() < end


def _phase(exchange: str, now: datetime) -> str:
    if now.weekday() >= 5:
        return "weekend"
    start, end = hours_for(exchange, now.date())
    t = now.time()
    if t < start:
        pre = exchange.upper() in EQUITY_EXCHANGES and t >= time(start.hour, start.minute - 15)
        return "pre_open" if pre else "closed"
    return "open" if t < end else "closed"


def local_status(at: datetime | None = None) -> dict[str, Any]:
    """Open/closed per exchange from the built-in table only (weekday + clock; no holidays)."""
    now = (at or now_ist()).astimezone(IST)
    markets: dict[str, Any] = {}
    for ex in HOURS:
        s, e = hours_for(ex, now.date())
        phase = _phase(ex, now)
        boundary = datetime.combine(now.date(), e if phase == "open" else s, IST)
        row: dict[str, Any] = {
            "open": phase == "open",
            "phase": phase,
            "opens": s.strftime("%H:%M"),
            "closes": e.strftime("%H:%M"),
            "hours": f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')} IST Mon-Fri",
            "next_change": boundary.isoformat()
            if phase in ("open", "pre_open", "closed")
            and now.weekday() < 5
            and (phase == "open" or now.time() < s)
            else None,
        }
        if ex in INDEX_EXPIRY_CLOSE:
            row["index_expiry_close"] = INDEX_EXPIRY_CLOSE[ex].strftime("%H:%M")
        markets[ex] = row
    return {
        "now_ist": now.strftime("%Y-%m-%d %H:%M:%S"),
        "weekday": now.strftime("%A"),
        "markets": markets,
        "holiday_aware": False,
        "source": "fallback",
    }


_live_lock = threading.Lock()
_live: dict[str, Any] | None = None


def _live_status() -> dict[str, Any] | None:
    """The server's view (slash-api hours + holidays) via the gateway; None when unavailable.

    Fetched at most once per script (one process per run). Does not spend the call budget.
    """
    global _live
    with _live_lock:
        if _live is not None:
            return _live or None
        from .config import settings as _settings
        from .http import session

        cfg = _settings()
        if not cfg.uses_gateway:
            _live = {}
            return None
        try:
            r = session().transport.get("market/status", (), 5.0)
            payload = r.json()
            data = payload.get("data") if isinstance(payload, dict) else None
            if r.status != 200 or not isinstance(data, dict):
                raise ValueError(f"HTTP {r.status}")
            exchanges = data.get("exchanges")
            if not isinstance(exchanges, dict):
                raise ValueError("no exchanges in the answer")
            now = now_ist()
            markets = {
                ex: {
                    "open": bool(e.get("open")),
                    "phase": e.get("phase", "closed"),
                    "opens": e.get("opens"),
                    "closes": e.get("closes"),
                    "hours": f"{e.get('opens')}-{e.get('closes')} IST Mon-Fri",
                    "next_change": e.get("next_change"),
                    "holiday": e.get("holiday"),
                    **(
                        {"index_expiry_close": e["index_expiry_close"]}
                        if e.get("index_expiry_close")
                        else {}
                    ),
                }
                for ex, e in exchanges.items()
            }
            _live = {
                "now_ist": (data.get("now_ist") or now.strftime("%Y-%m-%d %H:%M:%S")),
                "weekday": now.strftime("%A"),
                "markets": markets,
                "holiday_aware": bool(data.get("holiday_aware", True)),
                "source": data.get("source", "slash-api"),
            }
            return _live
        except Exception:
            _live = {}
            return None


def is_open(exchange: str, at: datetime | None = None) -> bool:
    """Is the exchange in its continuous session? Live (holiday-aware) when asked about now."""
    if at is None:
        live = _live_status()
        if live is not None:
            m = live["markets"].get(exchange.upper())
            if m is not None:
                return bool(m["open"])
    return _local_open(exchange, (at or now_ist()).astimezone(IST))


def market_status(at: str | None = None) -> dict[str, Any]:
    """Open/closed per exchange (NSE, BSE, NFO, BFO, CDS, BCD, MCX) now or at an IST time.

    {now_ist, weekday, markets: {EX: {open, phase, opens, closes, hours, next_change, holiday?,
    index_expiry_close?}}, holiday_aware, source}. Asked about NOW, the answer is the exchange
    calendar (hours from the latest circulars + holidays); with `at`, the built-in hours only.
    """
    if at is None:
        live = _live_status()
        if live is not None:
            return live
        return local_status()
    return local_status(datetime.fromisoformat(at).replace(tzinfo=IST))


def reset_live() -> None:
    global _live
    with _live_lock:
        _live = None


def today() -> str:
    """Today's date in IST as YYYY-MM-DD."""
    return now_ist().date().isoformat()


def days_ago(n: int) -> str:
    """The date n days before today (IST) as YYYY-MM-DD."""
    return (now_ist().date() - timedelta(days=n)).isoformat()


def ymd(d: date | datetime) -> str:
    """Format a date or datetime as YYYY-MM-DD."""
    return d.strftime("%Y-%m-%d")


def to_ist(ts: str) -> datetime:
    """Parse a Kite timestamp ('2026-10-15T09:15:00+0530' or '+05:30') into an aware IST time."""
    s = ts.strip()
    if len(s) >= 5 and s[-5] in "+-" and s[-3] != ":":
        s = f"{s[:-2]}:{s[-2:]}"
    parsed = datetime.fromisoformat(s)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)).astimezone(IST)
