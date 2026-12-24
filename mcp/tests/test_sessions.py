"""Exchange sessions: slash-api supplies hours + holidays; the built-in regime is the fallback."""

from __future__ import annotations

import dataclasses
import json
import secrets
from datetime import datetime
from typing import Any

import httpx
import jwt
import pytest

from zap_kite_mcp.config import Settings, load_settings
from zap_kite_mcp.gateway import Gateway, RunTokens
from zap_kite_mcp.nse_gateway import JWT_AUDIENCE, JWT_ISSUER
from zap_kite_mcp.server import with_market_stamp
from zap_kite_mcp.sessions import MarketSessions
from zap_kite_mcp.watchers import infer_market
from zapkite import markets
from zapkite.config import IST

SECRET = "s" * 40
URL = "https://slash-api.test"


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    for key, value in {
        "DATABASE_URL": "postgresql://unused/db",
        "KITE_API_KEY": "key",
        "KITE_API_SECRET": "secret",
        "SESSION_SECRET": secrets.token_hex(32),
        "CREDS_ENCRYPTION_KEY": secrets.token_hex(32),
        "SLASH_API_URL": URL,
        "SLASH_API_JWT_SECRET": SECRET,
    }.items():
        monkeypatch.setenv(key, value)
    return load_settings()


def status_payload(nfo_open: bool = True, holiday: str | None = None) -> dict[str, Any]:
    def ex(open_: bool, opens: str, closes: str, idx: str | None = None) -> dict[str, Any]:
        phase = "holiday" if holiday else ("open" if open_ else "closed")
        return {
            "open": open_ and not holiday,
            "phase": phase,
            "opens": opens,
            "closes": closes,
            "index_expiry_close": idx,
            "next_change": "2026-12-18T15:45:00+05:30",
            "session_source": "NSE/FAOP/77356",
            "holiday": holiday,
        }

    return {
        "delayed": True,
        "data": {
            "now": "2026-12-18T15:35:00+05:30",
            "trading_day": holiday is None,
            "phase": "closed",
            "holiday": holiday,
            "sessions_source": "db",
            "exchanges": {
                "NSE": ex(False, "09:15", "15:30"),
                "BSE": ex(False, "09:15", "15:30"),
                "NFO": ex(nfo_open, "09:15", "15:45", "15:30"),
                "BFO": ex(nfo_open, "09:15", "15:45", "15:30"),
                "CDS": ex(True, "09:00", "17:00"),
                "BCD": ex(True, "09:00", "17:00"),
                "MCX": ex(True, "09:00", "23:55"),
            },
        },
    }


class Upstream:
    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.calls: list[httpx.Request] = []
        self.payload = payload or status_payload()
        self.fail = False
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.fail:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(self.status, json=self.payload)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_live_hours_from_slash_api_are_cached_and_signed(settings: Settings) -> None:
    up, clock = Upstream(), Clock()
    ms = MarketSessions(settings, transport=httpx.MockTransport(up), now=clock)
    snap = ms.snapshot()
    assert snap["source"] == "slash-api" and snap["holiday_aware"] is True
    assert ms.is_open("NFO") and not ms.is_open("NSE")  # 15:35: the window the old constant missed
    assert (
        ms.hours_for("NFO") == ("09:15", "15:45")
        and ms.hours_text("MCX") == "09:00-23:55 IST, Mon-Fri"
    )
    assert snap["exchanges"]["NFO"]["index_expiry_close"] == "15:30"
    assert len(up.calls) == 1 and up.calls[0].url.path == "/v1/market/status"
    claims = jwt.decode(
        up.calls[0].headers["Authorization"][7:],
        SECRET,
        algorithms=["HS256"],
        audience=JWT_AUDIENCE,
    )
    assert claims["iss"] == JWT_ISSUER and claims["sub"] == "zap-kite-mcp-server"
    ms.is_open("MCX")
    clock.t += 30
    ms.snapshot()
    assert len(up.calls) == 1, "answers are cached for a minute"
    clock.t += 31
    ms.snapshot()
    assert len(up.calls) == 2


def test_stale_answer_then_fallback_when_slash_api_is_down(settings: Settings) -> None:
    up, clock = Upstream(), Clock()
    ms = MarketSessions(settings, transport=httpx.MockTransport(up), now=clock)
    assert ms.is_open("NFO")
    up.fail = True
    clock.t += 120
    assert ms.snapshot()["source"] == "slash-api", "last good answer is kept while fresh enough"
    clock.t += 20 * 60
    snap = ms.snapshot()
    assert snap["source"] == "fallback" and snap["holiday_aware"] is False
    assert snap["exchanges"]["NFO"]["closes"] == "15:45", "the built-in regime is the current one"


def test_old_slash_api_without_exchanges_is_treated_as_fallback(settings: Settings) -> None:
    up = Upstream({"delayed": True, "data": {"phase": "closed"}})
    ms = MarketSessions(settings, transport=httpx.MockTransport(up))
    assert ms.snapshot()["source"] == "fallback"


def test_disabled_without_slash_api_uses_builtin_hours(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    plain = dataclasses.replace(settings, slash_api_url="", slash_api_jwt_secret="")
    ms = MarketSessions(plain)
    monkeypatch.setenv("ZAPKITE_NOW", "2026-12-18T15:35:00")
    snap = ms.snapshot()
    assert (
        snap["source"] == "fallback"
        and snap["exchanges"]["NFO"]["open"]
        and not snap["exchanges"]["NSE"]["open"]
    )
    assert ms.fetches == 0


def test_holiday_from_calendar_closes_exchange(settings: Settings) -> None:
    ms = MarketSessions(
        settings, transport=httpx.MockTransport(Upstream(status_payload(holiday="Christmas")))
    )
    assert not ms.is_open("NFO")
    stamp = ms.compact()
    assert stamp["NFO"] == "closed (Christmas)" and stamp["source"] == "slash-api"


def test_compact_stamp_and_market_section_placement(settings: Settings) -> None:
    ms = MarketSessions(settings, transport=httpx.MockTransport(Upstream()))
    stamp = ms.compact()
    assert stamp["NFO"] == "open until 15:45" and stamp["NSE"] == "closed (hours 09:15-15:30)"
    text = with_market_stamp(
        'exit_code=0 duration=12ms\n--- stdout ---\nhello\n@@source {"rows":1}', stamp
    )
    head, rest = text.split("\n--- market ---\n", 1)
    assert head == "exit_code=0 duration=12ms"
    line, stdout = rest.split("\n", 1)
    assert json.loads(line)["NFO"] == "open until 15:45"
    assert stdout.startswith("--- stdout ---\nhello"), (
        "stdout block is untouched, so @@source parsing still works"
    )
    assert with_market_stamp("no sections", stamp).endswith(json.dumps(stamp, ensure_ascii=False))


def test_sandbox_bridge_lets_market_status_through() -> None:
    # the bwrap bridge re-checks the allow-list before forwarding; live bug 2026-12-18: its 403
    # ("Only Kite read endpoints are allowed") made z.market_status() fall back to built-in hours
    from zap_kite_mcp.gateway import _allowed
    from zap_kite_mcp.sandbox import allowed_gateway_target, budget_exempt

    assert _allowed("market/status") and _allowed("/market/status/")
    assert allowed_gateway_target("/kite/market/status")
    assert budget_exempt("/kite/market/status") and not budget_exempt("/kite/quote/ltp")
    assert not allowed_gateway_target("/kite/market/status/../orders")
    assert not _allowed("market") and not _allowed("market/other")


def test_gateway_serves_market_status_without_a_kite_session(settings: Settings) -> None:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    class NoBroker:
        def creds(self, user_id: str) -> str:  # would refuse: no Kite session
            return "not_connected"

    tokens = RunTokens()
    snap = {"source": "slash-api", "exchanges": {"NFO": {"open": True}}}
    gw = Gateway(
        settings,
        NoBroker(),  # type: ignore[arg-type]
        tokens,
        lambda _u: None,
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
        sessions=lambda: snap,
    )
    app = Starlette(routes=[Route("/kite/{path:path}", gw.handle, methods=["GET", "POST"])])
    with TestClient(app) as c:
        token = tokens.issue("u1")
        r = c.get("/kite/market/status", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200 and r.json() == {"status": "success", "data": snap}
        assert c.get("/kite/market/status").status_code == 401, "still needs a run token"
        r = c.get("/kite/quote", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 403, "real Kite paths still need a Kite session"
    assert gw.calls == 0, "market status spends no Kite call"


# ---------------------------------------------------------------- zapkite fallback table


def at(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=IST)


def test_builtin_hours_are_the_current_regime() -> None:
    assert markets.hours_for("NFO")[1].strftime("%H:%M") == "15:45"
    assert markets.hours_for("BFO")[1].strftime("%H:%M") == "15:45"
    assert markets.hours_for("NSE")[1].strftime("%H:%M") == "15:30"
    assert markets.hours_for("MCX", at("2026-12-18T10:00").date())[1].strftime("%H:%M") == "23:55"
    assert markets.hours_for("MCX", at("2027-03-13T10:00").date())[1].strftime("%H:%M") == "23:30"
    assert markets.is_open("NFO", at("2026-12-18T15:35:00")) and not markets.is_open(
        "NSE", at("2026-12-18T15:35:00")
    )
    assert not markets.is_open("NFO", at("2026-12-18T15:45:00"))
    assert markets.is_open("MCX", at("2026-12-18T23:40:00")) and not markets.is_open(
        "MCX", at("2027-04-01T23:40:00")
    )
    s = markets.market_status("2026-12-18 15:35:00")
    assert s["markets"]["NFO"]["open"] and s["markets"]["NFO"]["closes"] == "15:45"
    assert (
        s["markets"]["NFO"]["index_expiry_close"] == "15:30"
        and "index_expiry_close" not in s["markets"]["NSE"]
    )
    assert (
        s["markets"]["NSE"]["phase"] == "closed"
        and s["source"] == "fallback"
        and s["holiday_aware"] is False
    )
    assert markets.market_status("2026-12-19 11:00:00")["markets"]["NFO"]["phase"] == "weekend"
    assert markets.market_status("2026-12-18 09:05:00")["markets"]["NSE"]["phase"] == "pre_open"


def test_infer_market_sends_derivative_scripts_to_nfo_hours() -> None:
    assert infer_market("c = z.option_chain('NIFTY', strikes_around=5)", None) == "NFO"
    assert infer_market("q = z.quote(['NFO:NIFTY25DEC24700CE'])", None) == "NFO"
    assert infer_market("z.ltp_of('NIFTY25DECFUT')", None) == "NFO"
    assert infer_market("z.find_option_contracts('BANKNIFTY')", None) == "NFO"
    assert infer_market("z.ltp_of('NSE:NIFTY 50')", None) == "NSE", "spot index stays on cash hours"
    assert infer_market("z.ltp_of('TCS')", None) == "NSE"
    assert infer_market("z.ltp_of('MCX:GOLD25DECFUT')", None) == "MCX", (
        "MCX wins over the FUT suffix"
    )
    assert infer_market("anything", "bfo") == "BFO"
