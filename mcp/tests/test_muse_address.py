"""The second address: same process and accounts, separate sign-in."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from psycopg.types.json import Jsonb

from zap_kite_mcp.config import ConfigError, load_settings
from zap_kite_mcp.crypto import token_hash
from zap_kite_mcp.server import muse_view
from zap_kite_mcp.wording import MUSE

from .test_server import (
    CIMD_CLIENT_ID,
    CIMD_REDIRECT,
    DEV_CODE,
    DEV_EMAIL,
    Harness,
    Mcp,
    _authorize,
    _db_available,
    _login,
    _pkce,
    connect_kite,
    oauth_login,
    user_id_of,
)

TOOL = "analyze_markets_and_portfolio"

pytestmark = pytest.mark.skipif(not _db_available(), reason="no Postgres")


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("muse"))
    yield harness
    harness.stop()


@pytest.fixture
def h(harness: Harness) -> Harness:
    harness.reset_db()
    return harness


def _web(base: str) -> httpx.Client:
    return httpx.Client(base_url=base, follow_redirects=False, timeout=10)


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


def _code(base: str, client_id: str, **extra: str) -> tuple[dict[str, list[str]], str]:
    verifier, challenge = _pkce()
    web = _web(base)
    return _login(web, _authorize(web, client_id, CIMD_REDIRECT, challenge, **extra)), verifier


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


def test_own_sign_in_metadata(h: Harness) -> None:
    web = _web(h.muse)
    meta = web.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == h.muse
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        assert meta[key].startswith(f"{h.muse}/"), key
    assert meta["scopes_supported"] == ["kite:read"]
    assert meta["client_id_metadata_document_supported"] is True
    assert meta["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert "userinfo_endpoint" not in meta
    resource = web.get("/.well-known/oauth-protected-resource").json()
    assert resource["resource"] == f"{h.muse}/"
    assert [a.rstrip("/") for a in resource["authorization_servers"]] == [h.muse]
    denied = web.post("/", json={})
    assert denied.status_code == 401
    assert f"{h.muse}/.well-known/oauth-protected-resource" in denied.headers["www-authenticate"]
    assert h.base not in json.dumps([meta, resource]) + denied.headers["www-authenticate"]


def test_sign_in_with_a_metadata_document(h: Harness) -> None:
    q, verifier = _code(h.muse, CIMD_CLIENT_ID, resource=f"{h.muse}/")
    assert q["iss"] == [h.muse]
    tokens = _exchange(h.muse, CIMD_CLIENT_ID, q["code"][0], verifier).json()
    assert json.loads(Mcp(h.muse, tokens["access_token"]).tool("auth_status")[0])["signedIn"]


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
    page = web.post("/login/email", data={"txn": txn, "email": DEV_EMAIL}).text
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
    assert web.get("/health").json()["mcp"] == f"{h.muse}/"


def test_host_header_picks_the_address(h: Harness) -> None:
    def issuer(host: str) -> str:
        r = httpx.get(f"{h.base}/.well-known/oauth-authorization-server", headers={"Host": host})
        assert r.status_code == 200, host
        return str(r.json()["issuer"]).rstrip("/")

    assert issuer("LOCALHOST") == h.muse
    for host in ("other.example", "localhost.evil.example", "xlocalhost", "[::1", ":", "a:b:c"):
        assert issuer(host) == h.base, host


def test_switched_off_the_address_is_gone(tmp_path_factory: pytest.TempPathFactory) -> None:
    on = Harness(tmp_path_factory.mktemp("on"))
    on.reset_db()
    token = sign_in(on.muse)["access_token"]
    on.stop()
    off = Harness(tmp_path_factory.mktemp("off"), muse=False)
    try:
        meta = httpx.get(f"{off.muse}/.well-known/oauth-authorization-server").json()
        assert meta["issuer"].rstrip("/") == off.base
        assert status_with(off.muse, token) == 401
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
    for part in ("db", "runner", "tokens", "gateway", "watchers", "broker", "identity"):
        assert getattr(view, part) is getattr(h.app, part), part
    assert view.provider is not h.app.provider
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
        "https://mcp-server.example?x=1",
        "https://127.0.0.1",
    ],
)
def test_bad_settings_are_refused(h: Harness, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("ZAP_KITE_MCP_MUSE_URL", url)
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
    r"\b(NEVER|ALWAYS|MUST|ONLY|ASK|(?<!Watcher )NOT|canNOT|ONCE|CHEAP|BEFORE|IMPORTANT|EMAILS)\b"
)


def shown_texts(h: Harness) -> dict[str, str]:
    """Every text of ours that the second address can show."""
    web = _web(h.muse)
    seen = {path: web.get(path).text for path in ("/reference", "/health")}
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
    if sys.platform == "linux":
        call("alert, wrong output", "create_watcher", channel="kite", **alert)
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
