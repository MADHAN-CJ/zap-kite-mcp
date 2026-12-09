from __future__ import annotations

import dataclasses
import secrets
from collections.abc import Iterator

import httpx
import jwt
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from zap_kite_mcp.config import ConfigError, Settings, load_settings
from zap_kite_mcp.gateway import RunTokens
from zap_kite_mcp.nse_gateway import NseGateway, allowed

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
        "SLASH_API_URL": URL + "/",
        "SLASH_API_JWT_SECRET": SECRET,
    }.items():
        monkeypatch.setenv(key, value)
    return load_settings()


class Upstream:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.status = 200
        self.fail = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            raise httpx.ConnectError("down", request=request)
        self.calls.append(request)
        return httpx.Response(
            self.status,
            json={"delayed": True, "data": {"path": request.url.path}},
            headers={"x-request-id": request.headers["x-request-id"]},
        )


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


def _client(settings: Settings, tokens: RunTokens, upstream: Upstream) -> Iterator[TestClient]:
    gateway = NseGateway(settings, tokens, transport=httpx.MockTransport(upstream))
    app = Starlette(routes=[Route("/nse-data/{path:path}", gateway.handle, methods=["GET"])])
    with TestClient(app) as client:
        yield client


@pytest.fixture
def tokens() -> RunTokens:
    return RunTokens()


@pytest.fixture
def client(settings: Settings, tokens: RunTokens, upstream: Upstream) -> Iterator[TestClient]:
    yield from _client(settings, tokens, upstream)


def test_settings_trim_url_and_enable(settings: Settings) -> None:
    assert settings.slash_api_url == URL and settings.nse_enabled
    assert settings.nse_mcp_url == "http://127.0.0.1:8019/nse"


@pytest.mark.parametrize(
    ("url", "secret", "message"),
    [
        (URL, "", "both"),
        ("", SECRET, "both"),
        (URL, "short", "at least"),
    ],
)
def test_settings_reject_half_or_weak_config(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, url: str, secret: str, message: str
) -> None:
    monkeypatch.setenv("SLASH_API_URL", url)
    monkeypatch.setenv("SLASH_API_JWT_SECRET", secret)
    with pytest.raises(ConfigError, match=message):
        load_settings()


def test_settings_default_to_disabled(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLASH_API_URL")
    monkeypatch.delenv("SLASH_API_JWT_SECRET")
    assert not load_settings().nse_enabled


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("prices/latest", True),
        ("/candles/continuous-futures/", True),
        ("market/holidays", True),
        ("prices", False),
        ("prices/latest/extra", False),
        ("../v1/prices/latest", False),
        ("healthz", False),
        ("orders", False),
    ],
)
def test_allow_list_is_exact(path: str, ok: bool) -> None:
    assert allowed(path) is ok


def test_rejects_missing_wrong_scope_and_revoked_tokens(
    client: TestClient, tokens: RunTokens, upstream: Upstream
) -> None:
    assert client.get("/nse-data/market/status").status_code == 401
    kite = tokens.issue("u1")
    r = client.get("/nse-data/market/status", headers={"Authorization": f"Bearer {kite}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED"
    nse = tokens.issue("u1", scope="nse")
    tokens.revoke(nse)
    r = client.get("/nse-data/market/status", headers={"Authorization": f"Bearer {nse}"})
    assert r.status_code == 401
    assert upstream.calls == []


def test_kite_gateway_tokens_do_not_accept_nse_scope(tokens: RunTokens) -> None:
    token = tokens.issue("u1", scope="nse")
    assert tokens.resolve(token) is None
    assert tokens.resolve(token, "nse") == "u1"


def test_rejects_paths_outside_the_allow_list(
    client: TestClient, tokens: RunTokens, upstream: Upstream
) -> None:
    auth = {"Authorization": f"Bearer {tokens.issue('u1', scope='nse')}"}
    for path in ("/nse-data/healthz", "/nse-data/v1/prices/latest", "/nse-data/orders"):
        r = client.get(path, headers=auth)
        assert r.status_code == 403 and r.json()["error"]["code"] == "PERMISSION_DENIED", path
    assert client.post("/nse-data/market/status", headers=auth).status_code == 405
    assert upstream.calls == []


def test_forwards_with_a_signed_short_lived_jwt(
    client: TestClient, tokens: RunTokens, upstream: Upstream
) -> None:
    auth = {"Authorization": f"Bearer {tokens.issue('user-42', scope='nse')}"}
    r = client.get(
        "/nse-data/candles/daily?instrument=NSE:TCS&days_back=5&instrument=x", headers=auth
    )
    assert r.status_code == 200 and r.json()["data"]["path"] == "/v1/candles/daily"
    sent = upstream.calls[0]
    assert str(sent.url).startswith(f"{URL}/v1/candles/daily?")
    assert sent.url.params.get_list("instrument") == ["NSE:TCS", "x"]
    assert sent.url.params["days_back"] == "5"
    assert r.headers["x-request-id"] == sent.headers["x-request-id"]
    bearer = sent.headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(bearer, SECRET, algorithms=["HS256"], audience="slash-api")
    assert claims["iss"] == "zap-kite-mcp" and claims["sub"] == "user-42"
    assert claims["exp"] - claims["iat"] == 60
    assert "user-42" not in str(sent.url)


def test_passes_upstream_errors_through(
    client: TestClient, tokens: RunTokens, upstream: Upstream
) -> None:
    auth = {"Authorization": f"Bearer {tokens.issue('u1', scope='nse')}"}
    upstream.status = 404
    r = client.get("/nse-data/instruments/resolve?ref=NOPE", headers=auth)
    assert r.status_code == 404
    upstream.fail = True
    r = client.get("/nse-data/market/status", headers=auth)
    assert r.status_code == 502 and r.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE"


def test_disabled_server_answers_503(
    settings: Settings, tokens: RunTokens, upstream: Upstream
) -> None:
    off = dataclasses.replace(settings, slash_api_url="", slash_api_jwt_secret="")
    for client in _client(off, tokens, upstream):
        auth = {"Authorization": f"Bearer {tokens.issue('u1', scope='nse')}"}
        r = client.get("/nse-data/market/status", headers=auth)
        assert r.status_code == 503 and r.json()["error"]["code"] == "UNAVAILABLE"
    assert upstream.calls == []
