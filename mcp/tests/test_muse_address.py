"""The second address: same process and accounts, separate sign-in. Every test runs with the
address as a path on the main one and as a host name of its own."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
import httpx2
import pytest
from mcp import ClientSession
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from psycopg.types.json import Jsonb

from zap_kite_mcp.config import ConfigError, load_settings
from zap_kite_mcp.crypto import token_hash
from zap_kite_mcp.server import build_site, muse_view
from zap_kite_mcp.wording import MUSE

from .test_server import (
    CIMD_CLIENT_ID,
    CIMD_REDIRECT,
    DEV_CODE,
    DEV_EMAIL,
    Harness,
    Mcp,
    _db_available,
    _login,
    _pkce,
    connect_kite,
    oauth_login,
    user_id_of,
)
from .test_server import _authorize as _authorize_with

TOOL = "analyze_markets_and_portfolio"

pytestmark = pytest.mark.skipif(not _db_available(), reason="no Postgres")


@pytest.fixture(scope="module", params=["path", "host"])
def harness(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("muse"), muse=request.param)
    yield harness
    harness.stop()


@pytest.fixture
def h(harness: Harness) -> Harness:
    harness.reset_db()
    return harness


def _web(base: str) -> httpx.Client:
    return httpx.Client(base_url=base, follow_redirects=False, timeout=10)


def _authorize(web: httpx.Client, *args: str, **extra: str) -> httpx.Response:
    """Ask for everything the address offers, as a host does that follows its metadata."""
    if web.base_url.host == "localhost" or "/muse" in str(web.base_url):
        extra.setdefault("scope", "markets:read alerts:write")
    return _authorize_with(web, *args, **extra)


def _register(base: str, method: str = "none") -> dict[str, Any]:
    r = _web(base).post(
        "/register",
        json={
            "client_name": "Muse",
            "redirect_uris": [CIMD_REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": method,
        },
    )
    assert r.status_code == 201, r.text
    client: dict[str, Any] = r.json()
    return client


def _code(
    base: str, client_id: str, access: str = "manage", **extra: str
) -> tuple[dict[str, list[str]], str]:
    verifier, challenge = _pkce()
    web = _web(base)
    started = _authorize(web, client_id, CIMD_REDIRECT, challenge, **extra)
    return _login(web, started, access), verifier


def _exchange(base: str, client_id: str, code: str, verifier: str, **extra: str) -> httpx.Response:
    return _web(base).post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CIMD_REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            **extra,
        },
    )


def _refresh(base: str, client_id: str, token: str) -> httpx.Response:
    return _web(base).post(
        "/token",
        data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id},
    )


def sign_in(base: str, client_id: str = CIMD_CLIENT_ID, **extra: str) -> dict[str, Any]:
    q, verifier = _code(base, client_id, **extra)
    r = _exchange(base, client_id, q["code"][0], verifier)
    assert r.status_code == 200, r.text
    tokens: dict[str, Any] = r.json()
    return tokens


def status_with(base: str, token: str, path: str = "/") -> int:
    return httpx.post(
        f"{base}{path}",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
    ).status_code


def at_path(h: Harness) -> bool:
    return h.muse.startswith(h.base)


def test_own_sign_in_metadata(h: Harness) -> None:
    """Followed as a host does: refused call, resource details, sign-in details."""
    entered = h.muse if at_path(h) else f"{h.muse}/"
    denied = httpx.post(entered, json={})
    assert denied.status_code == 401
    found = re.search(r'resource_metadata="([^"]+)"', denied.headers["www-authenticate"])
    assert found
    resource = httpx.get(found[1]).json()
    assert resource["resource"] == entered
    issuer = resource["authorization_servers"][0]
    root, path = (h.base, "/muse") if at_path(h) else (h.muse, "")
    assert found[1] == f"{root}/.well-known/oauth-protected-resource{path}"
    meta = httpx.get(f"{root}/.well-known/oauth-authorization-server{path}").json()
    assert meta["issuer"] == issuer and issuer.rstrip("/") == h.muse
    assert _web(h.muse).get("/.well-known/oauth-authorization-server").json() == meta
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        assert meta[key].startswith(f"{h.muse}/"), key
    assert meta["scopes_supported"] == ["markets:read", "alerts:write"]
    assert resource["scopes_supported"] == ["markets:read", "alerts:write"]
    assert meta["revocation_endpoint"] == f"{h.muse}/revoke"
    assert "none" in meta["revocation_endpoint_auth_methods_supported"]
    assert meta["client_id_metadata_document_supported"] is True
    assert meta["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert "userinfo_endpoint" not in meta
    others = json.dumps([meta, resource]).replace(h.muse, "")
    assert "127.0.0.1" not in others and "localhost" not in others


def test_address_with_and_without_a_slash(h: Harness) -> None:
    token = sign_in(h.muse)["access_token"]
    assert status_with(h.muse, token, "") == status_with(h.muse, token, "/") == 200
    for resource in (h.muse, f"{h.muse}/"):
        q, verifier = _code(h.muse, CIMD_CLIENT_ID, resource=resource)
        got = _exchange(h.muse, CIMD_CLIENT_ID, q["code"][0], verifier, resource=resource)
        assert status_with(h.muse, got.json()["access_token"]) == 200, resource


def test_sign_in_with_a_metadata_document(h: Harness) -> None:
    q, verifier = _code(h.muse, CIMD_CLIENT_ID, resource=f"{h.muse}/")
    assert q["iss"] == [h.muse]
    tokens = _exchange(h.muse, CIMD_CLIENT_ID, q["code"][0], verifier).json()
    assert json.loads(Mcp(h.muse, tokens["access_token"]).tool("auth_status")[0])["signedIn"]


class _Memory(TokenStorage):
    def __init__(self) -> None:
        self.tokens: OAuthToken | None = None
        self.client: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client = client_info


def test_a_standard_client_needs_only_the_address(h: Harness) -> None:
    """The SDK's own client finds the sign-in, registers, signs in and lists the tools."""
    back: list[AuthorizationCodeResult] = []

    async def open_browser(url: str) -> None:
        assert url.startswith(f"{h.muse}/authorize?")
        web = _web(h.muse)
        q = {name: values[0] for name, values in _login(web, web.get(url)).items()}
        back.append(AuthorizationCodeResult(code=q["code"], state=q["state"], iss=q["iss"]))

    async def returned() -> AuthorizationCodeResult:
        return back.pop()

    async def tools() -> list[str]:
        auth = OAuthClientProvider(
            h.muse,
            OAuthClientMetadata.model_validate(
                {"client_name": "Standard", "redirect_uris": [CIMD_REDIRECT]}
            ),
            _Memory(),
            open_browser,
            returned,
        )
        async with (
            httpx2.AsyncClient(auth=auth, timeout=20) as http,
            streamable_http_client(h.muse, http_client=http) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            return [t.name for t in (await session.list_tools()).tools]

    assert TOOL in anyio.run(tools)


@pytest.mark.parametrize("method", ["none", "client_secret_post"])
def test_sign_in_with_registration_and_renewal(h: Harness, method: str) -> None:
    client = _register(h.muse, method)
    secret = {"client_secret": client["client_secret"]} if method != "none" else {}
    q, verifier = _code(h.muse, client["client_id"])
    r = _exchange(h.muse, client["client_id"], q["code"][0], verifier, **secret)
    assert r.status_code == 200, r.text
    first = r.json()
    assert status_with(h.muse, first["access_token"]) == 200
    renewed = _web(h.muse).post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
            "client_id": client["client_id"],
            **secret,
        },
    )
    assert renewed.status_code == 200, renewed.text
    assert status_with(h.muse, renewed.json()["access_token"]) == 200
    assert status_with(h.muse, first["access_token"]) == 401


def test_login_pages_stay_on_the_address(h: Harness) -> None:
    web = _web(h.muse)
    location = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1]).headers["location"]
    assert location.startswith(f"{h.muse}/login?")
    txn = parse_qs(urlparse(location).query)["txn"][0]
    assert f'action="{h.muse}/login/email"' in web.get(location).text
    asked = {"txn": txn, "email": DEV_EMAIL, "access": "read"}
    page = web.post("/login/email", data=asked).text
    assert f'action="{h.muse}/login/otp"' in page


def test_same_account_and_zerodha_session_on_both(h: Harness) -> None:
    connect_kite(h)
    main = Mcp(h.base, sign_in(h.base)["access_token"])
    muse = Mcp(h.muse, sign_in(h.muse)["access_token"])
    assert main.tool("auth_status") == muse.tool("auth_status")
    assert json.loads(muse.tool("auth_status")[0])["broker"] == "active"


def test_tokens_do_not_cross(h: Harness) -> None:
    main, muse = sign_in(h.base), sign_in(h.muse)
    assert status_with(h.base, main["access_token"]) == 200
    assert status_with(h.muse, muse["access_token"]) == 200
    assert status_with(h.muse, main["access_token"]) == 401
    assert status_with(h.base, muse["access_token"]) == 401
    assert status_with(h.base, muse["access_token"], "/nse") == 401
    for base, tokens in ((h.muse, main), (h.base, muse)):
        r = _refresh(base, CIMD_CLIENT_ID, tokens["refresh_token"])
        assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")
    # The refused attempts did not use the renewals up.
    assert _refresh(h.base, CIMD_CLIENT_ID, main["refresh_token"]).status_code == 200
    assert _refresh(h.muse, CIMD_CLIENT_ID, muse["refresh_token"]).status_code == 200


def test_codes_do_not_cross(h: Harness) -> None:
    for issued, used in ((h.base, h.muse), (h.muse, h.base)):
        q, verifier = _code(issued, CIMD_CLIENT_ID)
        r = _exchange(used, CIMD_CLIENT_ID, q["code"][0], verifier)
        assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")
        assert _exchange(issued, CIMD_CLIENT_ID, q["code"][0], verifier).status_code == 200


def test_a_started_sign_in_does_not_cross(h: Harness) -> None:
    for started, other in ((h.base, h.muse), (h.muse, h.base)):
        web = _web(started)
        location = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1]).headers["location"]
        txn = parse_qs(urlparse(location).query)["txn"][0]
        assert _web(other).get(f"/login?txn={txn}").status_code == 400
        h.app.db.execute("UPDATE oauth_txns SET email = %s", (DEV_EMAIL,))
        r = _web(other).post("/login/otp", data={"txn": txn, "code": DEV_CODE})
        assert r.status_code == 400 and "location" not in r.headers


def test_one_address_never_signs_in_for_the_other(h: Harness) -> None:
    for asked, resource in (
        (h.base, f"{h.muse}/"),
        (h.muse, f"{h.base}/"),
        (h.muse, f"{h.base}/nse"),
    ):
        r = _authorize(_web(asked), CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1], resource=resource)
        assert r.status_code == 302 and r.headers["location"].startswith(CIMD_REDIRECT)
        assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["invalid_target"]


def test_old_tokens_without_an_audience_work_on_the_main_address_only(h: Harness) -> None:
    data = {"client_id": "old", "subject": user_id_of(h), "scopes": ["kite:read"]}
    h.app.db.execute(
        "INSERT INTO oauth_tokens (token_hash, kind, data, pair, expires_at) "
        "VALUES (%s, 'access', %s, 'p', now() + interval '1 hour')",
        (token_hash("old-token"), Jsonb(data)),
    )
    assert status_with(h.base, "old-token") == 200
    assert status_with(h.muse, "old-token") == 401


def test_internal_routes_are_not_on_the_second_address(h: Harness) -> None:
    web = _web(h.muse)
    for path in (
        "/kite/user/profile",
        "/nse-data/instruments/search",
        "/userinfo",
        "/nse",
        "/.well-known/openai-apps-challenge",
        "/.well-known/oauth-protected-resource/nse",
    ):
        assert web.get(path).status_code == 404, path
    sweep = web.post("/internal/sweep", headers={"x-sweep-secret": "sweep-secret-for-tests"})
    assert sweep.status_code == 404
    assert web.get("/health").json()["mcp"].rstrip("/") == h.muse


def test_only_the_exact_path_picks_the_address(h: Harness) -> None:
    if not at_path(h):
        pytest.skip("the address is a host name")
    token = sign_in(h.muse)["access_token"]
    for path in ("/musex", "/MUSE", "/mus", "/x/muse", "//muse"):
        assert status_with(h.base, token, path) in (401, 404), path
        assert httpx.get(f"{h.base}{path}/health").status_code == 404, path
    for path in ("/muse/muse/health", "/muse/internal/sweep", "/muse/../kite/user/profile"):
        assert httpx.get(f"{h.base}{path}").status_code in (401, 404), path
    main = httpx.get(f"{h.base}/.well-known/oauth-authorization-server").json()
    assert main["issuer"].rstrip("/") == h.base


def test_a_path_the_main_address_uses_is_refused(h: Harness) -> None:
    for taken in ("nse", "kite", "login", "token"):
        settings = replace(h.settings, muse_url=f"{h.base}/{taken}")
        with pytest.raises(ConfigError, match="already used"):
            build_site(replace(h.app, settings=settings))


def test_host_header_picks_the_address(h: Harness) -> None:
    if at_path(h):
        pytest.skip("the address is a path")

    def issuer(host: str) -> str:
        r = httpx.get(f"{h.base}/.well-known/oauth-authorization-server", headers={"Host": host})
        assert r.status_code == 200, host
        return str(r.json()["issuer"]).rstrip("/")

    assert issuer("LOCALHOST") == h.muse
    for host in ("other.example", "localhost.evil.example", "xlocalhost", "[::1", ":", "a:b:c"):
        assert issuer(host) == h.base, host


@pytest.mark.parametrize("kind", ["path", "host"])
def test_switched_off_the_address_is_gone(
    kind: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    on = Harness(tmp_path_factory.mktemp("on"), muse=kind)
    on.reset_db()
    token = sign_in(on.muse)["access_token"]
    on.stop()
    off = Harness(tmp_path_factory.mktemp("off"), muse="off")
    try:
        assert status_with(off.muse, token) == 404
        for part in ("authorization-server", "protected-resource"):
            url = f"{off.base}/.well-known/oauth-{part}/muse"
            assert httpx.get(url).status_code == 404
        assert status_with(f"http://localhost:{off.port}", token) == 401
        assert status_with(off.base, token) == 401
        # Even a valid main token is refused on a host name this process does not serve.
        r = httpx.post(
            f"{off.base}/",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Authorization": f"Bearer {sign_in(off.base)['access_token']}",
                "Accept": "application/json, text/event-stream",
                "Host": "mcp-server.example",
            },
        )
        assert r.status_code == 421
    finally:
        off.stop()


def test_shared_program_separate_run_limit(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    view = muse_view(h.app)
    for part in ("db", "runner", "tokens", "gateway", "watchers", "broker"):
        assert getattr(view, part) is getattr(h.app, part), part
    assert view.provider is not h.app.provider and view.identity is not h.app.identity
    assert not view.settings.identity_assertion_enabled
    monkeypatch.setenv("MUSE_MAX_CONCURRENT_RUNS", "5")
    s = load_settings()
    assert (s.max_concurrent_runs, s.muse_max_concurrent_runs) == (2, 5)


@pytest.mark.parametrize(
    "url",
    [
        "mcp-server.example",
        "http://mcp-server.example",
        "https://mcp-server.example/muse",
        "BASE/muse/v1",
        "BASE/Muse",
        "BASE/muse?x=1",
        "BASE",
        "https://mcp-server.example?x=1",
        "https://127.0.0.1",
    ],
)
def test_bad_settings_are_refused(h: Harness, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("ZAP_KITE_MCP_MUSE_URL", url.replace("BASE", h.base))
    with pytest.raises(ConfigError):
        load_settings()


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_scripts_run_from_the_second_address(h: Harness) -> None:
    connect_kite(h)
    mcp = Mcp(h.muse, sign_in(h.muse)["access_token"])
    code = "import zapkite as z; print(len(z.holdings()) >= 0)"
    text, failed = mcp.tool(TOOL, code=code, channel="kite")
    assert not failed and "True" in text, text
    code = "import slashnse as n; print(n.api_get('market/status')['delayed'])"
    text, failed = mcp.tool(TOOL, code=code, channel="nse")
    assert not failed, text


# ---------------------------------------------------------------- wording

APPROVED_TEXT = (
    "Runs a Python analysis script on Indian market data or on the user's own Zerodha account, "
    "and returns what the script prints. Use it for prices, charts, indicators, option chains, "
    "holdings, positions, funds, and today's orders and trades.\n\n"
    "It only reads. The full list of data it can reach is at {base}/reference. It cannot place, "
    "change or cancel orders, open other websites, see another user's data, or save files. "
    "Every script starts in an empty folder that is deleted when the script ends."
)
OLD_WORDING = re.compile(r"run_python|workspace|files persist|this thread|/nse\b", re.IGNORECASE)
COMMANDS = re.compile(
    r"\b(NEVER|ALWAYS|MUST|ONLY|ASK|NOT|canNOT|ONCE|CHEAP|BEFORE|IMPORTANT|EMAILS)\b"
)


def shown_texts(h: Harness) -> dict[str, str]:
    """Every text of ours that the second address can show."""
    web = _web(h.muse)
    seen = {path: web.get(path).text for path in ("/docs", "/reference", "/health")}
    started = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1])
    seen["login page"] = web.get(started.headers["location"]).text
    seen["expired login"] = web.get("/login?txn=none").text
    mcp = Mcp(h.muse, sign_in(h.muse)["access_token"])
    hello = mcp.rpc(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    )
    seen["initialize"] = json.dumps(hello, ensure_ascii=False)
    for spec in mcp.tool_specs():
        seen[f"tool {spec['name']}"] = json.dumps(spec, ensure_ascii=False)

    def call(where: str, name: str, /, **args: Any) -> None:
        seen[where] = mcp.tool(name, **args)[0]

    alert = {"symbol": "NSE:INFY", "label": "x", "script": "print(1)"}
    for state in ("not connected", "connected"):
        call(f"sources, {state}", "list_data_channels")
        call(f"status, {state}", "auth_status")
        call(f"guide kite, {state}", "get_data_source_guide", channel="kite")
        if state == "not connected":
            call("run, not connected", TOOL, code="print(1)", channel="kite")
            call("alert, not connected", "create_watcher", channel="kite", **alert)
            connect_kite(h)
    call("guide nse", "get_data_source_guide", channel="nse")
    call("guide reference", "get_data_source_guide", channel="kite", topic="reference")
    call("unknown topic", "get_data_source_guide", channel="kite", topic="zzz")
    call("unknown source", TOOL, code="print(1)", channel="zzz")
    call("empty script", TOOL, code=" ", channel="kite")
    call("alert, unknown source", "create_watcher", channel="zzz", **alert)
    call("alerts", "list_watchers")
    reader = Mcp(h.muse, sign_in(h.muse, access="read")["access_token"])
    seen["read only"] = reader.tool("pause_watcher", watcher_id="none")[0]
    seen["too many calls"], seen["busy"] = MUSE.too_many_calls, MUSE.busy
    asked = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1]).headers["location"]
    txn = parse_qs(urlparse(asked).query)["txn"][0]
    seen["no choice made"] = web.post("/login/email", data={"txn": txn, "email": "x@y.z"}).text
    for action in ("pause", "resume", "cancel"):
        call(f"{action}, unknown alert", f"{action}_watcher", watcher_id="none")
    h.app.db.execute(
        "INSERT INTO watchers (id, user_id, symbol, label, script, market, check_every_s, status, "
        "expires_at) SELECT 'w' || n, %s, 'X', 'x', 'x', 'NSE', 60, 'ARMED', "
        "now() + interval '1 day' FROM generate_series(1, 10) n",
        (user_id_of(h),),
    )
    call("alert, too many", "create_watcher", channel="kite", **alert)
    call("pause", "pause_watcher", watcher_id="w1")
    call("pause again", "pause_watcher", watcher_id="w1")
    call("resume", "resume_watcher", watcher_id="w1")
    call("cancel", "cancel_watcher", watcher_id="w1")
    call("resume cancelled", "resume_watcher", watcher_id="w1")
    h.app.db.execute("DELETE FROM watchers")
    if sys.platform == "linux":
        call("alert, wrong output", "create_watcher", channel="kite", **alert)
        good = {**alert, "script": 'print(\'{"met": true, "value": 1}\')'}
        call("alert, created", "create_watcher", channel="kite", **good)
        assert "true right now" in seen["alert, created"]
        call("too much output", TOOL, code="print('x' * 5_000_000)", channel="kite")
        assert "output truncated" in seen["too much output"]
        call("failing script", TOOL, code="import zapkite as z\nz.nope()", channel="kite")
        call("wrong library", TOOL, code="import zapkite", channel="nse")
    return seen


def test_tools_and_approved_text(h: Harness) -> None:
    specs = {t["name"]: t for t in Mcp(h.muse, sign_in(h.muse)["access_token"]).tool_specs()}
    assert set(specs) == {
        "list_data_channels",
        "get_data_source_guide",
        TOOL,
        "auth_status",
        "create_watcher",
        "list_watchers",
        "pause_watcher",
        "resume_watcher",
        "cancel_watcher",
    }
    tool = specs[TOOL]
    assert tool["title"] == tool["annotations"]["title"] == "Analyse markets and your portfolio"
    assert tool["description"] == APPROVED_TEXT.format(base=h.muse)
    assert tool["inputSchema"]["required"] == ["code", "channel"]
    for spec in specs.values():
        for name, argument in spec["inputSchema"].get("properties", {}).items():
            assert argument.get("description"), f"{spec['name']}.{name} has no description"


def test_no_old_wording_anywhere(h: Harness) -> None:
    problems = [
        f"{where}: ...{text[max(0, m.start() - 60) : m.end() + 60]}..."
        for where, text in shown_texts(h).items()
        for pattern in (OLD_WORDING, COMMANDS)
        for m in pattern.finditer(text)
    ]
    assert not problems, "\n".join(problems)


def test_guide_edits_match_the_guide_files() -> None:
    root = Path(__file__).resolve().parents[1]
    for channel, name in (("kite", "SKILL.md"), ("nse", "SKILL-NSE.md")):
        body = (root / name).read_text(encoding="utf-8")
        for old, _ in MUSE.guide_edits[channel]:
            assert body.count(old) == 1, f"{name}: {old!r}"


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
@pytest.mark.parametrize(
    ("channel", "code"),
    [
        ("kite", "print(json.dumps(z.holdings()))"),
        ("kite", "print(json.dumps([z.positions(), z.funds(), z.orders(), z.trades()]))"),
        ("kite", "print(json.dumps(z.ltp(['NSE:INFY', 'NSE:TCS'])))"),
        ("kite", "print(json.dumps(z.option_chain('NIFTY', strikes_around=2), default=str))"),
        ("kite", "z.nope()"),
        ("nse", "print(json.dumps(n.api_get('market/status')))"),
    ],
)
def test_same_script_same_answer_on_both_addresses(h: Harness, channel: str, code: str) -> None:
    connect_kite(h)
    library = "zapkite as z" if channel == "kite" else "slashnse as n"
    code = f"import json\nimport {library}\n{code}"
    main = Mcp(h.base, oauth_login(h)).tool("run_python", code=code, channel=channel)
    muse = Mcp(h.muse, sign_in(h.muse)["access_token"]).tool(TOOL, code=code, channel=channel)
    assert main[1] == ("nope" in code), main[0]

    def plain(text: str) -> str:
        return re.sub(r"duration=\d+ms", "", text).replace(TOOL, "run_python")

    assert (plain(muse[0]), muse[1]) == (plain(main[0]), main[1])
