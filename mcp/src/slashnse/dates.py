"""IST date helpers. The data API speaks IST dates (YYYY-MM-DD) and IST timestamps."""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), "IST")


def now_ist() -> datetime:
    fixed = os.environ.get("SLASHNSE_NOW", "").strip()
    if fixed:
        parsed = datetime.fromisoformat(fixed)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)
    return datetime.now(IST)


def now() -> str:
    """Current IST time as 'YYYY-MM-DD HH:MM:SS'."""
    return now_ist().strftime("%Y-%m-%d %H:%M:%S")


def today() -> str:
    """Today's IST date as 'YYYY-MM-DD'."""
    return now_ist().date().isoformat()


def days_ago(n: int) -> str:
    """The IST date n calendar days ago as 'YYYY-MM-DD'."""
    return (now_ist().date() - timedelta(days=int(n))).isoformat()


def ymd(d: date | datetime) -> str:
    """A date or datetime as 'YYYY-MM-DD'."""
    return d.date().isoformat() if isinstance(d, datetime) else d.isoformat()


def to_ist(ts: str) -> datetime:
    """Parse an ISO timestamp (as returned in candle rows) into an IST datetime."""
    parsed = datetime.fromisoformat(ts)
    return parsed.astimezone(IST) if parsed.tzinfo else parsed.replace(tzinfo=IST)
