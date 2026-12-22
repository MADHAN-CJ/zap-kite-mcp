from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

import slashnse
from slashnse import http
from slashnse.config import Settings

CFG = Settings(
    gateway_url="http://gateway",
    gateway_socket="",
    run_token="run-token",
    call_budget=3,
    timeout_s=5.0,
)


class Api:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.reply: tuple[int, object] = (200, {"delayed": True, "data": {"ok": 1}})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        status, body = self.reply
        return httpx.Response(status, json=body)


@pytest.fixture
def api() -> Iterator[Api]:
    fake = Api()
    http.configure(CFG, httpx.Client(transport=httpx.MockTransport(fake)))
    yield fake
    http.reset()


def test_get_sends_run_token_and_encodes_params(api: Api) -> None:
    body = slashnse.api_get(
        "/prices/latest", instruments=["NSE:TCS", "NIFTY"], include_inactive=False, skip=None
    )
    assert body == {"delayed": True, "data": {"ok": 1}}
    sent = api.calls[0]
    assert sent.url.path == "/nse-data/prices/latest"
    assert sent.url.params["instruments"] == "NSE:TCS,NIFTY"
    assert sent.url.params["include_inactive"] == "false"
    assert "skip" not in sent.url.params
    assert sent.headers["authorization"] == "Bearer run-token"


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        (404, "INSTRUMENT_NOT_FOUND", slashnse.InstrumentNotFound),
        (400, "RANGE_TOO_LARGE", slashnse.InvalidArgument),
        (503, "QUERY_TIMEOUT", slashnse.Unavailable),
        (502, "UPSTREAM_UNAVAILABLE", slashnse.Unavailable),
        (401, "UNAUTHENTICATED", slashnse.ApiError),
    ],
)
def test_errors_are_classified(api: Api, status: int, code: str, error: type[Exception]) -> None:
    api.reply = (status, {"error": {"code": code, "message": "nope"}})
    with pytest.raises(error) as info:
        slashnse.api_get("instruments/resolve", ref="X")
    assert isinstance(info.value, slashnse.ApiError) and info.value.code == code


def test_call_budget_is_enforced(api: Api) -> None:
    for _ in range(3):
        slashnse.api_get("market/status")
    with pytest.raises(slashnse.CallBudgetExceeded):
        slashnse.api_get("market/status")
    assert len(api.calls) == 3


def test_outside_the_sandbox_it_explains_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLASHNSE_GATEWAY_URL", raising=False)
    monkeypatch.delenv("SLASHNSE_RUN_TOKEN", raising=False)
    http.reset()
    with pytest.raises(slashnse.SlashNseError, match="NSE sandbox"):
        slashnse.api_get("market/status")
