from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

import slashnse as n
from slashnse import http
from slashnse.config import Settings
from slashnse.schema import reference

CFG = Settings(
    gateway_url="http://gateway",
    gateway_socket="",
    run_token="run-token",
    call_budget=40,
    timeout_s=5.0,
)
META = {"delayed": True, "delay_seconds": 900, "data_as_of": "2026-12-09T15:44:00+05:30"}
Handler = Callable[[httpx.Request], Any]


class FakeApi:
    """Answers like slash-api's v1 envelope; `routes` maps a v1 path to a data builder."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.routes: dict[str, Handler] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path.removeprefix("/nse-data/")
        if path not in self.routes:
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": path}})
        result = self.routes[path](request)
        if isinstance(result, httpx.Response):
            return result
        body = (
            {**META, **result}
            if isinstance(result, dict) and "data" in result
            else {
                **META,
                "data": result,
            }
        )
        return httpx.Response(200, json=body)

    def params(self, i: int = -1) -> dict[str, str]:
        return dict(self.calls[i].url.params)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeApi]:
    monkeypatch.setenv("SLASHNSE_NOW", "2026-12-09T12:00:00")
    fake = FakeApi()
    http.configure(CFG, httpx.Client(transport=httpx.MockTransport(fake)))
    yield fake
    http.reset()


def _prices(request: httpx.Request) -> dict[str, Any]:
    refs = request.url.params["instruments"].split(",")
    known = {
        r: {"price": 100.0 + i, "time": "2026-12-09T15:29:00+05:30"}
        for i, r in enumerate(refs)
        if not r.startswith("BAD")
    }
    if "NOPRICE" in known:
        known["NOPRICE"] = {"price": None, "time": None}
    return {"data": known, "missing": [r for r in refs if r.startswith("BAD")]}


def test_ltp_accepts_one_ref_or_many_and_batches_by_200(api: FakeApi) -> None:
    api.routes["prices/latest"] = _prices
    assert n.ltp("NSE:TCS") == {"NSE:TCS": 100.0}
    assert api.params()["instruments"] == "NSE:TCS"
    refs = [f"S{i}" for i in range(250)] + ["BAD1", "NOPRICE", "S0"]
    prices = n.ltp(refs)
    assert len(api.calls) == 3  # 1 + two batches (200 + 52; duplicate S0 dropped)
    assert [len(c.url.params["instruments"].split(",")) for c in api.calls[1:]] == [200, 52]
    assert "NOPRICE" not in prices and "BAD1" not in prices and len(prices) == 250
    assert n.meta()["missing"] == ["BAD1"]
    assert n.meta()["data_as_of"] == META["data_as_of"]


def test_ltp_of_and_latest(api: FakeApi) -> None:
    api.routes["prices/latest"] = _prices
    assert n.ltp_of("NIFTY") == 100.0
    assert n.latest(["NIFTY"])["NIFTY"]["time"].startswith("2026-12-09T15:29")
    with pytest.raises(n.InstrumentNotFound):
        n.ltp_of("BADREF")
    with pytest.raises(ValueError):
        n.ltp([])


def test_ohlc_drops_instruments_without_session_data(api: FakeApi) -> None:
    api.routes["prices/day-ohlc"] = lambda _: {
        "data": {"NSE:TCS": {"close": 1.0, "prev_close_source": "official"}, "NSE:OLD": None},
        "missing": [],
    }
    assert n.ohlc(["TCS", "OLD"]) == {"NSE:TCS": {"close": 1.0, "prev_close_source": "official"}}


@pytest.mark.parametrize(
    ("given", "sent"), [(15, "15"), ("5m", "5"), ("60minute", "60"), ("1h", "60"), ("1", "1")]
)
def test_intraday_interval_aliases(api: FakeApi, given: Any, sent: str) -> None:
    api.routes["candles/intraday"] = lambda _: {"candles": []}
    n.intraday_candles("NSE:TCS", given)
    p = api.params()
    assert p["interval"] == sent and p["session"] == "regular" and p["days_back"] == "5"
    assert "from" not in p and "to" not in p


@pytest.mark.parametrize("bad", ["day", "2", "7m", "weekly"])
def test_intraday_rejects_bad_intervals(api: FakeApi, bad: str) -> None:
    with pytest.raises(ValueError):
        n.intraday_candles("NSE:TCS", bad)
    assert api.calls == []


def _bars(key: str) -> Handler:
    def build(request: httpx.Request) -> dict[str, Any]:
        start = date.fromisoformat(request.url.params["from"])
        end = date.fromisoformat(request.url.params["to"])
        out, d = [], start
        while d <= end:
            out.append(
                {key: d.isoformat() if key == "date" else f"{d}T09:15:00+05:30", "close": 1.0}
            )
            d += timedelta(days=1)
        return {"candles": out}

    return build


def test_long_one_minute_window_is_chunked_and_merged(api: FakeApi) -> None:
    api.routes["candles/intraday"] = _bars("time")
    rows = n.intraday_candles("NSE:TCS", 1, days_back=45)
    windows = [(c.url.params["from"], c.url.params["to"]) for c in api.calls]
    assert windows == [("2026-10-25", "2026-11-23"), ("2026-11-24", "2026-12-09")]
    assert "days_back" not in api.params()
    assert len(rows) == 46 and rows == sorted(rows, key=lambda r: r["time"])


def test_daily_and_continuous_use_the_2000_day_cap(api: FakeApi) -> None:
    api.routes["candles/daily"] = _bars("date")
    api.routes["candles/continuous-futures"] = lambda _: {"candles": [{"date": "2026-12-08"}]}
    rows = n.daily_candles("NSE:TCS", from_date="2016-01-01", to_date="2026-12-09")
    assert len(api.calls) == 2 and len(rows) == (date(2026, 12, 9) - date(2016, 1, 1)).days + 1
    n.continuous_futures("NIFTY", days_back=30)
    assert api.params() == {"underlying": "NIFTY", "days_back": "30"}
    with pytest.raises(ValueError):
        n.daily_candles("NSE:TCS", from_date="2026-12-09", to_date="2026-12-01")


def test_left_out_history_is_explained_in_meta(api: FakeApi) -> None:
    note = {"NSE:X": "2026-10-19: History starts here: …"}

    def daily(request: httpx.Request) -> dict[str, Any]:
        old = request.url.params["from"] < "2020-01-01"
        return {"data": {"candles": []}, **({"notes": note} if old else {})}

    api.routes["candles/daily"] = daily
    assert n.daily_candles("X", from_date="2016-01-01", to_date="2026-12-09") == []
    assert n.meta()["notes"] == note  # said by the first of two requests, kept until the end
    n.daily_candles("X", from_date="2026-12-01", to_date="2026-12-09")
    assert "notes" not in n.meta()
    api.routes["prices/latest"] = lambda _: {
        "data": {"NSE:X": {"price": None, "time": None}},
        "missing": [],
        "notes": note,
    }
    assert n.ltp("X") == {} and n.meta()["notes"] == note


def test_instrument_lookups_and_market(api: FakeApi) -> None:
    api.routes["instruments/resolve"] = lambda r: {
        "key": "NSE_IDX:NIFTY 50",
        "ref": r.url.params["ref"],
    }
    api.routes["instruments/search"] = lambda _: [{"key": "NSE:TCS"}]
    api.routes["futures"] = lambda _: [{"key": "NFO:FUT1"}]
    api.routes["market/status"] = lambda _: {"phase": "closed"}
    api.routes["market/holidays"] = lambda _: [{"date": "2026-12-25"}]
    assert n.instrument("NIFTY")["ref"] == "NIFTY"
    assert n.resolve_symbol("NIFTY")["key"] == "NSE_IDX:NIFTY 50"
    assert n.search_instruments("tata", exchange="NSE") == [{"key": "NSE:TCS"}]
    assert api.params() == {
        "q": "tata",
        "exchange": "NSE",
        "limit": "20",
        "include_inactive": "false",
    }
    assert n.futures_list("NIFTY")[0]["key"] == "NFO:FUT1"
    assert api.params() == {"underlying": "NIFTY", "include_expired": "false"}
    assert n.market_status()["phase"] == "closed"
    assert n.holidays() == [{"date": "2026-12-25"}] and api.params() == {}
    n.holidays(2027)
    assert api.params() == {"year": "2027"}


def test_api_errors_surface_as_typed_exceptions(api: FakeApi) -> None:
    api.routes["instruments/resolve"] = lambda _: httpx.Response(
        404,
        json={"error": {"code": "INSTRUMENT_NOT_FOUND", "message": "No instrument matches 'X'"}},
    )
    with pytest.raises(n.InstrumentNotFound, match="No instrument matches"):
        n.instrument("X")


def test_reference_covers_every_public_function() -> None:
    ref = reference()
    for name in (
        "ltp",
        "ohlc",
        "intraday_candles",
        "daily_candles",
        "continuous_futures",
        "futures_list",
        "instrument",
        "search_instruments",
        "market_status",
        "holidays",
        "meta",
        "rsi",
    ):
        assert f"- {name}(" in ref, name
    assert "session: str = regular" in ref and "instruments: str | list[str]" in ref


def test_indicators_match_zapkite_byte_for_byte() -> None:
    src = Path(n.__file__).resolve().parent.parent
    assert (src / "slashnse" / "indicators.py").read_bytes() == (
        src / "zapkite" / "indicators.py"
    ).read_bytes()
    assert n.rsi(list(range(1, 30)), 14)[-1] == 100.0
