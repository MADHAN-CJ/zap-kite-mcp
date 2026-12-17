"""Exchange session state for the server process (watcher sweeper, gateway, run_python).

The source of truth is slash-api's ``GET /v1/market/status`` — hours come from its effective-dated
``nse.sessions`` table (a new exchange circular is one row there, no deploy anywhere), holidays from
its merged GFDL + NSE holiday calendar. The answer is cached for a minute. When slash-api is not
configured or unreachable the built-in regime in :mod:`zapkite.markets` takes over, flagged
``source: "fallback"`` so a consumer can tell.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import httpx

from zapkite import markets

from .config import Settings
from .nse_gateway import sign

log = logging.getLogger(__name__)

EXCHANGES = tuple(markets.HOURS)
CACHE_TTL_S = 60.0
STALE_OK_S = 15 * 60.0  # keep serving the last good answer this long when slash-api is down
TIMEOUT_S = 5.0
SUBJECT = "zap-kite-mcp-server"


class MarketSessions:
    def __init__(
        self,
        settings: Settings,
        transport: httpx.BaseTransport | None = None,
        now: Any = time.monotonic,
    ) -> None:
        self._settings = settings
        self._client = httpx.Client(transport=transport, timeout=TIMEOUT_S, trust_env=False)
        self._now = now
        self._lock = threading.Lock()
        self._cached: tuple[float, dict[str, Any]] | None = None
        self._warned_at = 0.0
        self.fetches = 0

    @property
    def enabled(self) -> bool:
        return self._settings.nse_enabled

    # ---------------------------------------------------------------- snapshot
    def snapshot(self) -> dict[str, Any]:
        """{source, now_ist, holiday_aware, exchanges: {EX: {open, phase, opens, closes,
        index_expiry_close, next_change, holiday}}}"""
        if not self.enabled:
            return self._fallback()
        with self._lock:
            now = self._now()
            if self._cached and now - self._cached[0] < CACHE_TTL_S:
                return self._cached[1]
            try:
                snap = self._fetch()
                self._cached = (now, snap)
                return snap
            except Exception as e:  # network, auth, shape — all degrade the same way
                if now - self._warned_at > 600:
                    log.warning(
                        "market sessions: slash-api unavailable, using fallback hours: %s", e
                    )
                    self._warned_at = now
                if self._cached and now - self._cached[0] < STALE_OK_S:
                    return self._cached[1]
                return self._fallback()

    def _fetch(self) -> dict[str, Any]:
        s = self._settings
        self.fetches += 1
        r = self._client.get(
            f"{s.slash_api_url}/v1/market/status",
            headers={"Authorization": f"Bearer {sign(s.slash_api_jwt_secret, SUBJECT)}"},
        )
        r.raise_for_status()
        data = r.json()["data"]
        exchanges = data.get("exchanges")
        if not isinstance(exchanges, dict) or not all(x in exchanges for x in EXCHANGES):
            raise ValueError("market/status has no per-exchange hours (old slash-api?)")
        return {
            "source": "slash-api" if data.get("sessions_source") == "db" else "slash-api-fallback",
            "now_ist": data.get("now"),
            "holiday_aware": True,
            "exchanges": {
                x: {
                    "open": bool(e.get("open")),
                    "phase": e.get("phase", "closed"),
                    "opens": e.get("opens"),
                    "closes": e.get("closes"),
                    "index_expiry_close": e.get("index_expiry_close"),
                    "next_change": e.get("next_change"),
                    "holiday": e.get("holiday"),
                }
                for x, e in exchanges.items()
                if x in EXCHANGES
            },
        }

    def _fallback(self) -> dict[str, Any]:
        local = markets.local_status()
        return {
            "source": "fallback",
            "now_ist": local["now_ist"],
            "holiday_aware": False,
            "exchanges": {
                x: {
                    "open": m["open"],
                    "phase": m["phase"],
                    "opens": m["opens"],
                    "closes": m["closes"],
                    "index_expiry_close": m.get("index_expiry_close"),
                    "next_change": m.get("next_change"),
                    "holiday": None,
                }
                for x, m in local["markets"].items()
            },
        }

    # ---------------------------------------------------------------- helpers
    def is_open(self, exchange: str) -> bool:
        e = self.snapshot()["exchanges"].get(exchange.upper())
        return bool(e and e["open"])

    def hours_for(self, exchange: str) -> tuple[str, str]:
        e = self.snapshot()["exchanges"].get(exchange.upper())
        if e and e.get("opens") and e.get("closes"):
            return e["opens"], e["closes"]
        start, end = markets.hours_for(exchange)
        return start.strftime("%H:%M"), end.strftime("%H:%M")

    def hours_text(self, exchange: str) -> str:
        start, end = self.hours_for(exchange)
        return f"{start}-{end} IST, Mon-Fri"

    def compact(self) -> dict[str, Any]:
        """The one-line stamp appended to every run_python result (``@@market {…}``)."""
        snap = self.snapshot()
        out: dict[str, Any] = {"now_ist": snap["now_ist"], "source": snap["source"]}
        for x, e in snap["exchanges"].items():
            if e["phase"] == "open":
                out[x] = f"open until {e['closes']}"
            elif e["phase"] == "holiday":
                out[x] = f"closed ({e['holiday']})"
            elif e["phase"] == "weekend":
                out[x] = "closed (weekend)"
            elif e["phase"] == "pre_open":
                out[x] = f"pre-open, opens {e['opens']}"
            else:
                out[x] = f"closed (hours {e['opens']}-{e['closes']})"
        return out

    def close(self) -> None:
        self._client.close()
