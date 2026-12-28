from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import psycopg
import pytest
import uvicorn

from zap_kite_mcp import server as srv
from zap_kite_mcp.config import load_settings

from .fake_kite import ACCESS_TOKEN, API_KEY, API_SECRET, TODAY, FakeKite

TEST_DB = os.environ.get(
    "ZAP_KITE_MCP_TEST_DATABASE_URL", "postgresql://localhost/zap_kite_mcp_test"
)
DEV_EMAIL, DEV_CODE = "dev@example.com", "123456"
MUSE_EMAIL, MUSE_CODE = "second@example.com", "654321"
CHALLENGE_TOKEN = "openai-apps-challenge-token"
CIMD_CLIENT_ID = "https://client.example/oauth/client.json"
CIMD_REDIRECT = "https://client.example/cb"


CIMD_PRIVATE_ID = "https://internal.example/oauth/client.json"


async def _cimd_resolver(host: str) -> list[str]:
    return {"internal.example": ["93.184.216.34", "10.0.0.5"]}.get(host, ["93.184.216.34"])


CIMD_NATIVE_ID = "https://client.example/oauth/desktop/client.json"


def _cimd_documents(request: httpx.Request) -> httpx.Response:
    if str(request.url) == CIMD_NATIVE_ID:
        return httpx.Response(
            200,
            json={
                "client_id": CIMD_NATIVE_ID,
                "client_name": "Desktop host",
                "application_type": "native",
                "redirect_uris": ["http://127.0.0.1/callback", "http://localhost/callback"],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
            },
        )
    if str(request.url) not in (CIMD_CLIENT_ID, CIMD_PRIVATE_ID):
        return httpx.Response(404)
    return httpx.Response(
        200,
        json={
            "client_id": str(request.url),
            "client_name": "Fake host",
            "redirect_uris": [CIMD_REDIRECT],
            "token_endpoint_auth_method": "private_key_jwt",
            "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )


TRUSTED_ID, TRUSTED_SECRET = "markets-app-test", secrets.token_hex(24)
ASSERTION_SECRET = secrets.token_hex(32)
TABLES = (
    "oauth_assertions",
    "watcher_fires",
    "watchers",
    "oauth_tokens",
    "oauth_codes",
    "oauth_txns",
    "oauth_clients",
    "broker_connections",
    "otps",
    "users",
)


def _db_available() -> bool:
    try:
        psycopg.connect(TEST_DB, connect_timeout=3).close()
        return True
    except psycopg.Error:
        return False


pytestmark = pytest.mark.skipif(not _db_available(), reason=f"no Postgres at {TEST_DB}")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


NSE_SECRET = "nse-jwt-secret-for-tests-0123456789abcdef"


class FakeSlashApi:
    """Stands in for slash-api: records forwarded requests, answers one canned envelope."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.path == "/v1/market/status":
            # the exchange calendar the server's MarketSessions reads: Wed 2026-12-09 15:35 IST,
            # cash closed, derivatives still open (CAS 2.0), MCX open
            def ex(open_: bool, opens: str, closes: str, idx: str | None = None) -> dict[str, Any]:
                return {
                    "open": open_,
                    "phase": "open" if open_ else "closed",
                    "opens": opens,
                    "closes": closes,
                    "index_expiry_close": idx,
                    "next_change": None,
                    "session_source": "test",
                    "holiday": None,
                }

            return httpx.Response(
                200,
                json={
                    "delayed": True,
                    "data": {
                        "path": request.url.path,
                        "now": "2026-12-09T15:35:00+05:30",
                        "sessions_source": "db",
                        "exchanges": {
                            "NSE": ex(False, "09:15", "15:30"),
                            "BSE": ex(False, "09:15", "15:30"),
                            "NFO": ex(True, "09:15", "15:45", "15:30"),
                            "BFO": ex(True, "09:15", "15:45", "15:30"),
                            "CDS": ex(True, "09:00", "17:00"),
                            "BCD": ex(True, "09:00", "17:00"),
                            "MCX": ex(True, "09:00", "23:55"),
                        },
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "delayed": True,
                "delay_seconds": 900,
                "data_as_of": "2026-12-09T15:44:00+05:30",
                "data": {"phase": "closed", "path": request.url.path},
            },
        )


class Harness:
    def __init__(
        self, tmp: Path, *, muse: str = "path", muse_calls: int = 1000, claude: bool = False
    ) -> None:
        """`muse`: the second address is a "path", a "host" of its own, or "off". `claude`: the
        third address is on, as a path."""
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.muse = f"http://localhost:{self.port}" if muse == "host" else f"{self.base}/muse"
        self.claude = f"{self.base}/claude"
        self.fake = FakeKite()
        self.slash_api = FakeSlashApi()
        env = {
            "DATABASE_URL": TEST_DB,
            "ZAP_KITE_MCP_PUBLIC_URL": self.base,
            "ZAP_KITE_MCP_APP_URL": "https://web.example",
            "ZAP_KITE_MCP_HOST": "127.0.0.1",
            "ZAP_KITE_MCP_PORT": str(self.port),
            "KITE_API_KEY": API_KEY,
            "KITE_API_SECRET": API_SECRET,
            "KITE_BASE_URL": "https://fake.kite.test",
            "SESSION_SECRET": secrets.token_hex(32),
            "CREDS_ENCRYPTION_KEY": secrets.token_hex(32),
            "SWEEP_SECRET": "sweep-secret-for-tests",
            "ZAP_KITE_MCP_STATE_DIR": str(tmp / "state"),
            "DEV_LOGIN_EMAIL": DEV_EMAIL,
            "DEV_LOGIN_CODE": DEV_CODE,
            "ZAP_KITE_MCP_TRUSTED_CLIENT_ID": TRUSTED_ID,
            "ZAP_KITE_MCP_TRUSTED_CLIENT_SECRET": TRUSTED_SECRET,
            "ZAP_KITE_MCP_ASSERTION_SECRET": ASSERTION_SECRET,
            "WATCHERS_MIN_GAP_MINUTES": "0",
            "ZAPKITE_TODAY": TODAY.isoformat(),
            "RESEND_API_KEY": "",
            "SCRIPT_TIMEOUT_OPENAI_SECONDS": "1",
            "OPENAI_APPS_CHALLENGE_TOKEN": CHALLENGE_TOKEN,
            "SLASH_API_URL": "https://slash-api.test",
            "SLASH_API_JWT_SECRET": NSE_SECRET,
            "MUSE_USER_CALLS_PER_MINUTE": str(muse_calls),
            "MUSE_TEST_EMAIL": MUSE_EMAIL,
            "MUSE_TEST_CODE": MUSE_CODE,
            "ZAP_KITE_MCP_MUSE_URL": "" if muse == "off" else self.muse,
            "ZAP_KITE_MCP_CLAUDE_URL": self.claude if claude else "",
        }
        self._old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.settings = load_settings()
        self.app = srv.build_app(
            self.settings,
            kite_transport=self.fake.transport(),
            cimd_transport=httpx.MockTransport(_cimd_documents),
            cimd_resolver=_cimd_resolver,
            slash_api_transport=httpx.MockTransport(self.slash_api),
        )
        asgi = srv.build_site(self.app)
        for name in ("mcp", "uvicorn", "zap_kite_mcp"):
            logging.getLogger(name).setLevel(logging.WARNING)
        self._server = uvicorn.Server(
            uvicorn.Config(asgi, host="127.0.0.1", port=self.port, log_level="warning")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if httpx.get(f"{self.base}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            raise RuntimeError("server did not boot")

    def reset_db(self) -> None:
        self.app.db.execute("TRUNCATE " + ", ".join(TABLES) + " CASCADE")
        self.app.mailer.sent.clear()
        self.fake.calls.clear()
        self.slash_api.calls.clear()
        self.fake.token_valid = True
        self.fake.data_plan = True

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)
        self.app.close()
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    h = Harness(tmp_path_factory.mktemp("zkm"))
    yield h
    h.stop()


@pytest.fixture
def h(harness: Harness) -> Harness:
    harness.reset_db()
    return harness


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def oauth_login(h: Harness, email: str = DEV_EMAIL) -> str:
    """Run DCR → authorize → email/OTP pages → code → token; return the access token."""
    return str(oauth_tokens(h, email)["access_token"])


def oauth_tokens(h: Harness, email: str = DEV_EMAIL) -> dict[str, Any]:
    web = httpx.Client(base_url=h.base, follow_redirects=False, timeout=10)
    reg = web.post(
        "/register",
        json={
            "client_name": "test",
            "redirect_uris": ["https://client.example/cb"],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier, challenge = _pkce()
    auth = web.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://client.example/cb",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "scope": "kite:read",
        },
    )
    assert auth.status_code == 302, auth.text
    login_url = auth.headers["location"]
    txn = parse_qs(urlparse(login_url).query)["txn"][0]
    assert "Connect your AI assistant" in web.get(login_url).text
    r = web.post("/login/email", data={"txn": txn, "email": email})
    assert r.status_code == 200 and "login code" in r.text
    r = web.post("/login/otp", data={"txn": txn, "code": DEV_CODE})
    assert r.status_code == 302, r.text
    cb = urlparse(r.headers["location"])
    assert cb.netloc == "client.example"
    q = parse_qs(cb.query)
    assert q["state"] == ["xyz"]
    tok = web.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": "https://client.example/cb",
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200, tok.text
    body: dict[str, Any] = tok.json()
    assert body["token_type"].lower() == "bearer" and body.get("refresh_token")
    body["client_id"] = client_id
    return body


class Mcp:
    def __init__(self, base: str, token: str, path: str = "/") -> None:
        self.url = f"{base}{path}"
        self.h = httpx.Client(timeout=120)
        self.token = token
        self.n = 0
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        )

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.n += 1
        r = self.h.post(
            self.url,
            json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params},
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        assert r.status_code == 200, f"{method}: {r.status_code} {r.text[:300]}"
        body: dict[str, Any] = r.json()
        return body

    def tool(self, name: str, **args: Any) -> tuple[str, bool]:
        res = self.call(name, args)
        text = "".join(c.get("text", "") for c in res.get("content", []))
        return text, bool(res.get("isError"))

    def call(
        self, name: str, args: dict[str, Any], meta: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name, "arguments": args}
        if meta is not None:
            params["_meta"] = meta
        result: dict[str, Any] = self.rpc("tools/call", params)["result"]
        return result

    def tools(self) -> list[str]:
        return [t["name"] for t in self.tool_specs()]

    def tool_specs(self) -> list[dict[str, Any]]:
        specs: list[dict[str, Any]] = self.rpc("tools/list", {})["result"]["tools"]
        return specs


def user_id_of(h: Harness, email: str = DEV_EMAIL) -> str:
    row = h.app.db.one(
        "INSERT INTO users (email) VALUES (%s) ON CONFLICT (email) DO UPDATE SET email = excluded.email "
        "RETURNING id",
        (email,),
    )
    assert row
    return str(row["id"])


def connect_kite(h: Harness, email: str = DEV_EMAIL) -> str:
    """What the web app's callback does after Zerodha redirects back: store the session."""
    user_id = user_id_of(h, email)
    h.app.broker.store_session(user_id, "AB1234", "Test User", ACCESS_TOKEN)
    h.app.watchers.resume_after_reconnect(user_id)
    return user_id


def sweep(h: Harness, **body: Any) -> dict[str, Any]:
    r = httpx.post(
        f"{h.base}/internal/sweep",
        headers={"x-sweep-secret": "sweep-secret-for-tests"},
        json={"force": True, **body},
        timeout=120,
    )
    assert r.status_code == 200, r.text
    data: dict[str, Any] = r.json()
    return data


# ---------------------------------------------------------------- tests


def test_health_and_oauth_metadata(h: Harness) -> None:
    assert httpx.get(f"{h.base}/health").json()["ok"] is True
    meta = httpx.get(f"{h.base}/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == h.base
    assert meta["registration_endpoint"] == f"{h.base}/register"
    prm = httpx.get(f"{h.base}/.well-known/oauth-protected-resource").json()
    assert prm["resource"] == f"{h.base}/"
    assert httpx.post(f"{h.base}/", json={}).status_code == 401
    assert httpx.post(f"{h.base}/mcp", json={}).status_code == 404


def test_oauth_login_and_tools_before_connecting(h: Harness) -> None:
    mcp = Mcp(h.base, oauth_login(h))
    assert mcp.tools() == [
        "list_data_channels",
        "get_data_source_guide",
        "run_python",
        "auth_status",
        "profile",
        "create_watcher",
        "list_watchers",
    ]
    for spec in mcp.tool_specs():
        hints = spec["annotations"]
        assert spec["title"] and len(spec["name"]) <= 64
        assert hints.get("title") == spec["title"]  # directory reads annotations.title
        assert hints.get("readOnlyHint") is True or hints.get("destructiveHint") is not None
    read_only = {s["name"] for s in mcp.tool_specs() if s["annotations"].get("readOnlyHint")}
    assert read_only == {
        "list_data_channels",
        "get_data_source_guide",
        "auth_status",
        "profile",
        "list_watchers",
    }
    status = json.loads(mcp.tool("auth_status")[0])
    assert (
        status["signedIn"] and status["email"] == DEV_EMAIL and status["broker"] == "not_connected"
    )
    assert status["appUrl"] == "https://web.example"
    text, is_error = mcp.tool("run_python", code="print(1)", channel="kite")
    assert not is_error and "not connected" in text and "https://web.example" in text
    assert 'usable right now: "nse"' in text
    text, _ = mcp.tool(
        "create_watcher",
        symbol="TCS",
        label="x",
        script="print('{\"met\": false}')",
        channel="kite",
    )
    assert "not connected" in text and json.loads(text)["created"] is False


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_kite_connect_and_run_python_through_gateway(h: Harness) -> None:
    connect_kite(h)
    mcp = Mcp(h.base, oauth_login(h))
    status = json.loads(mcp.tool("auth_status")[0])
    assert status["broker"] == "active" and status["kiteUserId"] == "AB1234"

    code = (
        "import os, json, zapkite as z\n"
        "print(json.dumps({'user': z.profile()['user_id'], 'tcs': z.ltp_of('TCS'),"
        " 'leak': [k for k in os.environ if k.startswith('KITE')], 'gw': 'ZAPKITE_GATEWAY_URL' in os.environ}))"
    )
    text, is_error = mcp.tool("run_python", code=code, channel="kite")
    assert not is_error, text
    out = json.loads(text.split("--- stdout ---\n")[1].strip())
    assert out == {"user": "AB1234", "tcs": 3500.0, "leak": [], "gw": True}
    # every run carries the exchange calendar, between the head line and stdout
    market = json.loads(text.split("--- market ---\n")[1].split("\n")[0])
    assert (
        market["NFO"] == "open until 15:45"
        and market["NSE"] == "closed (hours 09:15-15:30)"
        and market["source"] == "slash-api"
    )
    assert text.index("--- market ---") < text.index("--- stdout ---")
    # and the script itself can ask: z.market_status() goes through the gateway to the same calendar
    text, is_error = mcp.tool(
        "run_python",
        channel="kite",
        code="import json, zapkite as z\ns=z.market_status()\nprint(json.dumps({'src': s['source'], 'nfo': s['markets']['NFO']['open'], 'nse': s['markets']['NSE']['open'], 'ha': s['holiday_aware']}))",
    )
    assert not is_error and json.loads(text.split("--- stdout ---\n")[1].split("\n")[0]) == {
        "src": "slash-api",
        "nfo": True,
        "nse": False,
        "ha": True,
    }, text
    upstream = [r for r in h.fake.calls if r.url.path == "/quote/ltp"]
    assert upstream and upstream[-1].headers["Authorization"] == f"token {API_KEY}:{ACCESS_TOKEN}"

    text, is_error = mcp.tool("run_python", code="import zapkite as z\nz.nope()", channel="kite")
    assert is_error and "AttributeError" in text
    assert 'get_data_source_guide(channel="kite", topic="reference")' in text

    text, is_error = mcp.tool(
        "run_python",
        channel="kite",
        code="import zapkite as z\nc=z.option_chain('NIFTY', strikes_around=2)\nprint(len(c['strikes']), c['strikes'][2]['ce']['iv'] is not None)",
    )
    assert not is_error and "5 True" in text


def test_gateway_rejects_bad_tokens_and_writes(h: Harness) -> None:
    r = httpx.get(f"{h.base}/kite/user/profile")
    assert r.status_code == 401 and r.json()["error_type"] == "TokenException"
    token = h.app.tokens.issue("00000000-0000-0000-0000-000000000000")
    r = httpx.get(f"{h.base}/kite/orders/regular", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403 and "TokenException" in r.text
    r = httpx.post(f"{h.base}/kite/orders/regular", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 405
    r = httpx.get(f"{h.base}/kite/session/token", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403 and "not a read endpoint" in r.text


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_token_expiry_marks_connection_and_pauses_watchers(h: Harness) -> None:
    connect_kite(h)
    mcp = Mcp(h.base, oauth_login(h))
    text, _ = mcp.tool(
        "create_watcher",
        symbol="TCS",
        label="TCS above 3400",
        channel="kite",
        script="import zapkite as z, json\nltp=z.ltp_of('NSE:TCS')\nprint(json.dumps({'met': ltp > 3400, 'value': ltp}))",
    )
    created = json.loads(text)["watcher"]
    assert created["status"] == "ARMED" and created["alreadyMet"] is True

    h.fake.token_valid = False
    text, is_error = mcp.tool(
        "run_python", code="import zapkite as z\nprint(z.funds())", channel="kite"
    )
    assert is_error and "TokenExpired" in text and "log in to Zerodha again" in text
    assert json.loads(mcp.tool("auth_status")[0])["broker"] == "token_expired"
    listed = json.loads(mcp.tool("list_watchers")[0])["watchers"]
    assert listed[0]["status"] == "PAUSED" and listed[0]["pausedBy"] == "broker"

    h.app.db.execute(
        "INSERT INTO otps (email, code_hash, expires_at) VALUES ('old@example.com', 'x', now() - interval '8 days'), "
        "('new@example.com', 'y', now() + interval '5 minutes')"
    )
    report = sweep(h)
    assert report["expiryMails"] == 1
    assert [r["email"] for r in h.app.db.query("SELECT email FROM otps ORDER BY email")] == [
        "new@example.com"
    ]
    assert h.app.mailer.sent[-1]["subject"].startswith("/markets watchers paused")
    assert sweep(h)["expiryMails"] == 0

    h.fake.token_valid = True
    connect_kite(h)
    listed = json.loads(mcp.tool("list_watchers")[0])["watchers"]
    assert listed[0]["status"] == "ARMED" and listed[0]["pausedBy"] is None
    assert json.loads(mcp.tool("auth_status")[0])["broker"] == "active"


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_watcher_lifecycle(h: Harness) -> None:
    connect_kite(h)
    mcp = Mcp(h.base, oauth_login(h))
    script = (
        "import zapkite as z, json\n"
        "ltp = z.ltp_of('NSE:INFY')\n"
        "print(json.dumps({'met': ltp > 1600, 'value': ltp, 'detail': 'infy'}))"
    )
    bad, _ = mcp.tool(
        "create_watcher", symbol="INFY", label="bad", script="print('hello')", channel="kite"
    )
    assert json.loads(bad)["error"].startswith("Watcher NOT created")
    text, _ = mcp.tool(
        "create_watcher",
        symbol="INFY",
        label="INFY above 1600",
        script=script,
        channel="kite",
        check_every_minutes=1,
    )
    w = json.loads(text)["watcher"]
    assert w["status"] == "ARMED" and w["alreadyMet"] is False and w["market"] == "NSE"
    assert w["pageUrl"] == "https://web.example"
    wid = w["id"]

    gold, _ = mcp.tool(
        "create_watcher",
        symbol="GOLD",
        label="gold",
        channel="kite",
        script="import json, zapkite as z\nprint(json.dumps({'met': z.ltp_of('MCX:GOLD25DECFUT') > 1}))",
    )
    gold_w = json.loads(gold)["watcher"]
    assert gold_w["market"] == "MCX" and gold_w["alreadyMet"] is True

    h.app.db.execute("UPDATE watchers SET last_checked_at = now() - interval '1 hour'")
    report = sweep(h)
    assert report["checked"] == 2 and report["fired"] == 0

    h.fake.prices["NSE:INFY"] = 1650.0
    h.app.db.execute("UPDATE watchers SET last_checked_at = now() - interval '1 hour'")
    report = sweep(h)
    assert report["fired"] == 1
    mail = h.app.mailer.sent[-1]
    assert (
        mail["to"] == DEV_EMAIL and "INFY above 1600" in mail["subject"] and "1650" in mail["text"]
    )

    h.app.db.execute("UPDATE watchers SET last_checked_at = now() - interval '1 hour'")
    assert sweep(h)["fired"] == 0
    h.fake.prices["NSE:INFY"] = 1500.0
    h.app.db.execute("UPDATE watchers SET last_checked_at = now() - interval '1 hour'")
    sweep(h)
    h.fake.prices["NSE:INFY"] = 1700.0
    h.app.db.execute("UPDATE watchers SET last_checked_at = now() - interval '1 hour'")
    assert sweep(h)["fired"] == 1

    listed = {x["id"]: x for x in json.loads(mcp.tool("list_watchers")[0])["watchers"]}
    assert listed[wid]["alertCount"] == 2 and len(listed[wid]["recentAlerts"]) == 2

    h.app.db.execute("UPDATE watchers SET status = 'CANCELLED' WHERE id = %s", (wid,))
    h.app.db.execute("UPDATE watchers SET error_count = 0")
    h.app.db.execute("UPDATE watchers SET script = 'raise SystemExit(3)' WHERE status = 'ARMED'")
    for _ in range(5):
        h.app.db.execute("UPDATE watchers SET last_checked_at = now() - interval '1 hour'")
        sweep(h)
    errored = h.app.db.one("SELECT status, status_reason FROM watchers WHERE id != %s", (wid,))
    assert errored and errored["status"] == "ERROR" and "5 times" in errored["status_reason"]
    assert json.loads(mcp.tool("list_watchers")[0])["watchers"][0]["status"] in (
        "ERROR",
        "CANCELLED",
    )


def test_disconnected_connection_blocks_tools(h: Harness) -> None:
    user_id = connect_kite(h)
    h.app.db.execute(
        "UPDATE broker_connections SET status = 'disconnected', access_token_enc = NULL WHERE user_id = %s",
        (user_id,),
    )
    mcp = Mcp(h.base, oauth_login(h))
    assert json.loads(mcp.tool("auth_status")[0])["broker"] == "disconnected"
    text, is_error = mcp.tool("run_python", code="print(1)", channel="kite")
    assert not is_error and "disconnected" in text and "https://web.example" in text


def test_refresh_token_rotation(h: Harness) -> None:
    web = httpx.Client(base_url=h.base, follow_redirects=False, timeout=10)
    first = oauth_tokens(h)
    assert Mcp(h.base, first["access_token"]).tools()
    r = web.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
            "client_id": first["client_id"],
        },
    )
    assert r.status_code == 200, r.text
    second = r.json()
    assert second["access_token"] != first["access_token"]
    assert Mcp(h.base, second["access_token"]).tools()
    stale = httpx.post(
        f"{h.base}/",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={
            "Authorization": f"Bearer {first['access_token']}",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert stale.status_code == 401
    replay = web.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
            "client_id": first["client_id"],
        },
    )
    assert replay.status_code == 400


def test_consent_pages_carry_the_brand(h: Harness) -> None:
    web = httpx.Client(base_url=h.base, follow_redirects=False, timeout=10)
    reg = web.post(
        "/register",
        json={"client_name": "t", "redirect_uris": ["https://client.example/cb"]},
    )
    client_id = reg.json()["client_id"]
    auth = web.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://client.example/cb",
            "code_challenge": "x" * 43,
            "code_challenge_method": "S256",
            "scope": "kite:read",
        },
    )
    page = web.get(auth.headers["location"]).text
    assert "Libre Baskerville" in page and "#f6d64d" in page and "#171a17" in page
    assert '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 341 174"' in page
    assert 'class="slash"' in page and "markets" in page
    assert "Slash Markets" not in page and "Zap" not in page
    # The consent step names the requesting client and every kind of access it grants.
    assert "Requested by <strong>t</strong> (returns to client.example)" in page
    assert "analysis scripts" in page and "email alerts" in page and "never places orders" in page


# ---------------------------------------------------------------- ChatGPT host support


def _authorize(
    web: httpx.Client, client_id: str, redirect_uri: str, challenge: str, **extra: str
) -> httpx.Response:
    return web.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st",
            "scope": "kite:read",
            **extra,
        },
    )


def _login(web: httpx.Client, auth: httpx.Response, access: str = "manage") -> dict[str, list[str]]:
    assert auth.status_code == 302, auth.text
    txn = parse_qs(urlparse(auth.headers["location"]).query)["txn"][0]
    # Only the second address asks what the assistant may do; the main one ignores the field.
    asked = web.post("/login/email", data={"txn": txn, "email": DEV_EMAIL, "access": access})
    assert asked.status_code == 200, asked.text
    r = web.post("/login/otp", data={"txn": txn, "code": DEV_CODE})
    assert r.status_code == 302, r.text
    return parse_qs(urlparse(r.headers["location"]).query)


def test_metadata_advertises_chatgpt_requirements(h: Harness) -> None:
    meta = httpx.get(f"{h.base}/.well-known/oauth-authorization-server").json()
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["client_id_metadata_document_supported"] is True
    assert meta["authorization_response_iss_parameter_supported"] is True
    assert "none" in meta["token_endpoint_auth_methods_supported"]
    assert meta["userinfo_endpoint"] == f"{h.base}/userinfo"
    assert {"kite:read", "openid", "email"} <= set(meta["scopes_supported"])
    assert meta["registration_endpoint"] == f"{h.base}/register"
    r = httpx.get(f"{h.base}/.well-known/openai-apps-challenge")
    assert r.status_code == 200 and r.text == CHALLENGE_TOKEN
    assert r.headers["content-type"].startswith("text/plain")


def test_cimd_client_login_with_iss_and_resource_binding(h: Harness) -> None:
    web = httpx.Client(base_url=h.base, follow_redirects=False, timeout=10)
    verifier, challenge = _pkce()
    q = _login(
        web, _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, challenge, resource=f"{h.base}/")
    )
    assert q["state"] == ["st"] and q["iss"] == [h.base]
    tok = web.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": CIMD_REDIRECT,
            "client_id": CIMD_CLIENT_ID,
            "code_verifier": verifier,
            "resource": f"{h.base}/",
        },
    )
    assert tok.status_code == 200, tok.text
    mcp = Mcp(h.base, tok.json()["access_token"])
    assert json.loads(mcp.tool("auth_status")[0])["signedIn"] is True
    # Only the client's own redirect URI from the document is accepted.
    bad = _authorize(web, CIMD_CLIENT_ID, "https://evil.example/cb", challenge)
    assert bad.status_code == 400
    # Unknown CIMD hosts are rejected, and plain ids never trigger a fetch.
    assert (
        _authorize(web, "https://nowhere.example/c.json", CIMD_REDIRECT, challenge).status_code
        == 400
    )
    assert _authorize(web, "not-a-client", CIMD_REDIRECT, challenge).status_code == 400
    # A valid document on a name that also resolves to a private address is never fetched.
    assert _authorize(web, CIMD_PRIVATE_ID, CIMD_REDIRECT, challenge).status_code == 400
    assert (
        _authorize(web, "https://client.example:8443/c.json", CIMD_REDIRECT, challenge).status_code
        == 400
    )
    # Error redirects back to the client carry `iss` too (RFC 9207).
    err = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, challenge, scope="bogus")
    assert err.status_code == 302
    eq = parse_qs(urlparse(err.headers["location"]).query)
    assert eq["error"] == ["invalid_scope"] and eq["iss"] == [h.base] and eq["state"] == ["st"]
    # A token issued for another resource is not accepted here (RFC 8707 audience binding).
    verifier, challenge = _pkce()
    q = _login(
        web,
        _authorize(
            web, CIMD_CLIENT_ID, CIMD_REDIRECT, challenge, resource="https://other.example/mcp"
        ),
    )
    tok = web.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": CIMD_REDIRECT,
            "client_id": CIMD_CLIENT_ID,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200, tok.text
    r = httpx.post(
        f"{h.base}/",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={
            "Authorization": f"Bearer {tok.json()['access_token']}",
            "Accept": "application/json, text/event-stream",
        },
    )
    assert r.status_code == 401


def test_userinfo_endpoint(h: Harness) -> None:
    token = oauth_login(h)
    r = httpx.get(f"{h.base}/userinfo", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    body = r.json()
    assert body == {"sub": user_id_of(h), "email": DEV_EMAIL, "email_verified": True}
    r = httpx.post(f"{h.base}/userinfo")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")


def test_tool_specs_and_structured_results_for_chatgpt(h: Harness) -> None:
    connect_kite(h)
    mcp = Mcp(h.base, oauth_login(h))
    specs = {t["name"]: t for t in mcp.tool_specs()}
    for spec in specs.values():
        hints = spec["annotations"]
        for key in ("readOnlyHint", "destructiveHint", "openWorldHint"):
            assert isinstance(hints.get(key), bool), (spec["name"], key)
        assert spec["_meta"]["securitySchemes"] == [{"type": "oauth2", "scopes": ["kite:read"]}]
    for name in ("list_data_channels", "auth_status", "profile", "create_watcher", "list_watchers"):
        assert specs[name]["outputSchema"]["type"] == "object", name
    assert "outputSchema" not in specs["run_python"]
    assert "outputSchema" not in specs["get_data_source_guide"]
    # Inspect the actual tools/list response: clients use these hints for safeguards.
    run_hints = specs["run_python"]["annotations"]
    assert run_hints["readOnlyHint"] is False
    assert run_hints["destructiveHint"] is True
    assert run_hints["idempotentHint"] is False
    assert run_hints["openWorldHint"] is False
    watcher_hints = specs["create_watcher"]["annotations"]
    assert watcher_hints["readOnlyHint"] is False
    assert watcher_hints["destructiveHint"] is True
    assert watcher_hints["openWorldHint"] is True
    profile = specs["profile"]
    assert profile["_meta"]["openai/profile"] is True
    assert profile["outputSchema"]["additionalProperties"] is False
    assert profile["outputSchema"]["required"] == ["id"]
    assert profile["inputSchema"].get("properties", {}) == {}

    res = mcp.call("profile", {})
    assert res["structuredContent"] == {
        "id": user_id_of(h),
        "name": "Test User",
        "email": DEV_EMAIL,
    }
    assert json.loads(res["content"][0]["text"]) == res["structuredContent"]
    res = mcp.call("auth_status", {})
    assert (
        res["structuredContent"]["signedIn"] is True
        and res["structuredContent"]["broker"] == "active"
    )
    res = mcp.call("list_watchers", {})
    assert res["structuredContent"]["watchers"] == [] and res["structuredContent"]["pageUrl"]


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_openai_host_gets_a_shorter_script_timeout(h: Harness) -> None:
    connect_kite(h)
    mcp = Mcp(h.base, oauth_login(h))
    code = "import time\ntime.sleep(1.5)\nprint('done')"
    res = mcp.call(
        "run_python", {"code": code, "channel": "kite"}, meta={"openai/userAgent": "ChatGPT/1.0"}
    )
    text = res["content"][0]["text"]
    assert res.get("isError") and "timed out after 1s" in text, text
    res = mcp.call("run_python", {"code": code, "channel": "kite"}, meta={"progressToken": "p1"})
    assert not res.get("isError") and "done" in res["content"][0]["text"]


def test_existing_dcr_clients_may_request_new_scopes(h: Harness) -> None:
    """A Claude connector registered with only kite:read must keep working whatever scope set it
    requests now that openid/email are advertised, and a scope-less request still gets kite:read."""
    web = httpx.Client(base_url=h.base, follow_redirects=False, timeout=10)
    reg = web.post(
        "/register",
        json={"client_name": "old", "redirect_uris": [CIMD_REDIRECT], "scope": "kite:read"},
    )
    assert reg.status_code == 201 and reg.json()["scope"] == "kite:read"
    client_id, secret = reg.json()["client_id"], reg.json()["client_secret"]
    for requested in ("kite:read openid email", None):
        verifier, challenge = _pkce()
        extra = {"scope": requested} if requested else {}
        auth = _authorize(web, client_id, CIMD_REDIRECT, challenge, **extra)
        if requested is None:
            auth = web.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": CIMD_REDIRECT,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "st",
                },
            )
        q = _login(web, auth)
        tok = web.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": q["code"][0],
                "redirect_uri": CIMD_REDIRECT,
                "client_id": client_id,
                "client_secret": secret,
                "code_verifier": verifier,
            },
        )
        assert tok.status_code == 200, tok.text
        assert "kite:read" in tok.json()["scope"].split()
        assert "run_python" in Mcp(h.base, tok.json()["access_token"]).tools()


def test_desktop_client_document_with_loopback_redirect_on_any_port(h: Harness) -> None:
    web = httpx.Client(base_url=h.base, follow_redirects=False, timeout=10)
    redirect = "http://127.0.0.1:53124/callback"
    verifier, challenge = _pkce()
    auth = _authorize(web, CIMD_NATIVE_ID, redirect, challenge, resource=f"{h.base}/")
    txn = parse_qs(urlparse(auth.headers["location"]).query)["txn"][0]
    assert (
        "Requested by <strong>Desktop host</strong> (returns to 127.0.0.1)"
        in web.get("/login", params={"txn": txn}).text
    )
    q = _login(web, auth)
    tok = web.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": redirect,
            "client_id": CIMD_NATIVE_ID,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200, tok.text
    assert "run_python" in Mcp(h.base, tok.json()["access_token"]).tools()
    # Only the registered loopback hosts and path match; nothing else rides on the exception.
    for bad in (
        "http://127.0.0.1:53124/other",
        "http://evil.example:53124/callback",
        "http://127.0.0.1.evil.example/callback",
        "https://evil.example/callback",
        "http://[::1]:53124/callback",
    ):
        assert _authorize(web, CIMD_NATIVE_ID, bad, challenge).status_code == 400, bad
    # A web client's https redirect still has to match exactly.
    assert _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT + "x", challenge).status_code == 400
    assert _authorize(web, CIMD_CLIENT_ID, "http://127.0.0.1/cb", challenge).status_code == 400


def test_new_tokens_are_bound_to_this_server_and_unbound_ones_still_work(h: Harness) -> None:
    web = httpx.Client(base_url=h.base, follow_redirects=False, timeout=10)
    reg = web.post("/register", json={"client_name": "c", "redirect_uris": [CIMD_REDIRECT]})
    client_id, secret = reg.json()["client_id"], reg.json()["client_secret"]
    verifier, challenge = _pkce()
    q = _login(web, _authorize(web, client_id, CIMD_REDIRECT, challenge))
    tok = web.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": CIMD_REDIRECT,
            "client_id": client_id,
            "client_secret": secret,
            "code_verifier": verifier,
        },
    ).json()
    rows = h.app.db.query(
        "SELECT data FROM oauth_tokens WHERE data->>'client_id' = %s", (client_id,)
    )
    assert len(rows) == 2 and all(r["data"]["resource"] == f"{h.base}/" for r in rows)
    # Tokens issued before audiences were stored carry none; they keep working.
    h.app.db.execute(
        "UPDATE oauth_tokens SET data = data - 'resource' WHERE data->>'client_id' = %s",
        (client_id,),
    )
    assert "run_python" in Mcp(h.base, tok["access_token"]).tools()
    fresh = web.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": client_id,
            "client_secret": secret,
        },
    )
    assert fresh.status_code == 200, fresh.text
    assert "run_python" in Mcp(h.base, fresh.json()["access_token"]).tools()


def test_operations_reference_is_public_and_read_only(h: Harness) -> None:
    r = httpx.get(f"{h.base}/reference")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    text = r.text
    assert "GET portfolio/holdings" in text and "GET candles/daily" in text
    assert "import" not in text.split("==")[0] and "Library `zapkite`" in text
    for write in ("place_order", "modify_order", "cancel_order", "orders/regular"):
        assert write not in text


# --- Trusted-app grant (RFC 7523 jwt-bearer; plan: the /markets app mints user tokens silently) ---

JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"


def assertion(
    h: Harness,
    sub: str,
    *,
    secret: str = ASSERTION_SECRET,
    aud: str | None = None,
    iss: str = TRUSTED_ID,
    typ: str = "oauth-id-jag+jwt",
    ttl: int = 60,
    client_id: str | None = TRUSTED_ID,
    jti: str | None = None,
) -> str:
    import jwt as pyjwt

    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": iss,
        "sub": sub,
        "aud": aud or h.base,
        "iat": now,
        "exp": now + ttl,
        "jti": jti or secrets.token_urlsafe(16),
        "scope": "kite:read",
        "resource": f"{h.base}/",
    }
    if client_id is not None:
        claims["client_id"] = client_id
    return pyjwt.encode(claims, secret, algorithm="HS256", headers={"typ": typ})


def mint(h: Harness, token: str, **overrides: str) -> httpx.Response:
    data = {
        "grant_type": JWT_BEARER,
        "assertion": token,
        "client_id": TRUSTED_ID,
        "client_secret": TRUSTED_SECRET,
        "scope": "kite:read",
        **overrides,
    }
    return httpx.post(f"{h.base}/token", data=data, timeout=10)


def test_metadata_advertises_the_jwt_bearer_grant(h: Harness) -> None:
    meta = httpx.get(f"{h.base}/.well-known/oauth-authorization-server").json()
    assert JWT_BEARER in meta["grant_types_supported"]


def test_trusted_app_mints_a_user_token_without_login_pages(h: Harness) -> None:
    h.reset_db()
    user_id = user_id_of(h)
    r = mint(h, assertion(h, user_id))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"].lower() == "bearer" and body["expires_in"] == 3600
    assert "refresh_token" not in body, "trusted-app tokens are access-only; the app mints again"
    mcp = Mcp(h.base, body["access_token"])
    text, is_err = mcp.tool("auth_status")
    assert not is_err
    status = json.loads(text)
    assert status["signedIn"] is True and status["email"] == DEV_EMAIL
    assert status["broker"] == "not_connected"
    # Same user as the login-page flow would resolve: a Kite session stored for the
    # user is visible through the minted token.
    connect_kite(h)
    assert json.loads(mcp.tool("auth_status")[0])["broker"] == "active"


def test_assertion_rejections(h: Harness) -> None:
    h.reset_db()
    user_id = user_id_of(h)
    cases = {
        "wrong signature": assertion(h, user_id, secret="x" * 40),
        "wrong audience": assertion(h, user_id, aud="https://other.example"),
        "wrong issuer": assertion(h, user_id, iss="someone-else"),
        "wrong typ": assertion(h, user_id, typ="JWT"),
        "expired": assertion(h, user_id, ttl=-30),
        "lifetime too long": assertion(h, user_id, ttl=3600),
        "client_id claim mismatch": assertion(h, user_id, client_id="other"),
        "client_id claim missing": assertion(h, user_id, client_id=None),
        "sub not a uuid": assertion(h, "not-a-user"),
        "sub unknown user": assertion(h, str(uuid.uuid4())),
    }
    for label, token in cases.items():
        r = mint(h, token)
        assert r.status_code == 400, f"{label}: {r.status_code} {r.text}"
        assert r.json()["error"] == "invalid_grant", f"{label}: {r.text}"
    # scope policy
    r = mint(h, assertion(h, user_id), scope="kite:write")
    assert r.status_code == 400 and r.json()["error"] == "invalid_scope", r.text
    # replay: the same assertion is accepted once
    once = assertion(h, user_id)
    assert mint(h, once).status_code == 200
    replay = mint(h, once)
    assert replay.status_code == 400 and "already used" in replay.json()["error_description"]
    # bad client secret → client authentication fails
    r = mint(h, assertion(h, user_id), client_secret="wrong")
    assert r.status_code in (400, 401) and r.json()["error"] in (
        "invalid_client",
        "unauthorized_client",
    ), r.text


def test_dcr_clients_cannot_use_the_jwt_bearer_grant(h: Harness) -> None:
    h.reset_db()
    user_id = user_id_of(h)
    tokens = oauth_tokens(h)  # a normal public DCR client
    r = httpx.post(
        f"{h.base}/token",
        data={
            "grant_type": JWT_BEARER,
            "assertion": assertion(
                h, user_id, iss=tokens["client_id"], client_id=tokens["client_id"]
            ),
            "client_id": tokens["client_id"],
        },
        timeout=10,
    )
    assert r.status_code in (400, 401), r.text
    assert r.json()["error"] in (
        "unauthorized_client",
        "invalid_client",
        "unsupported_grant_type",
    ), r.text


# ---------------------------------------------------------------- NSE data server (/nse)


def test_nse_server_is_a_protected_resource(h: Harness) -> None:
    meta = httpx.get(f"{h.base}/.well-known/oauth-protected-resource/nse").json()
    assert meta["resource"] == f"{h.base}/nse"
    assert [a.rstrip("/") for a in meta["authorization_servers"]] == [h.base]
    r = httpx.post(f"{h.base}/nse", json={})
    assert r.status_code == 401
    assert "oauth-protected-resource/nse" in r.headers["www-authenticate"]


def test_one_login_serves_both_servers_with_their_own_tools(h: Harness) -> None:
    token = oauth_login(h)
    kite, nse = Mcp(h.base, token), Mcp(h.base, token, "/nse")
    assert "create_watcher" in kite.tools()
    assert nse.tools() == ["run_python", "auth_status"]
    spec = next(t for t in nse.tool_specs() if t["name"] == "run_python")
    assert "import slashnse as n" in spec["description"]
    assert "zapkite" not in spec["description"]
    status = json.loads(nse.tool("auth_status")[0])
    assert status == {
        "signedIn": True,
        "email": DEV_EMAIL,
        "appUrl": "https://web.example",
        "message": None,
    }
    # No Zerodha connection: the NSE tool never answers with the broker message.
    text, _ = nse.tool("run_python", code="print(1)")
    assert "not connected" not in text and "Zerodha" not in text


def test_nse_data_gateway_signs_for_the_run_user(h: Harness) -> None:
    import jwt

    user_id = user_id_of(h)
    kite_token = h.app.tokens.issue(user_id)
    r = httpx.get(
        f"{h.base}/nse-data/market/status", headers={"Authorization": f"Bearer {kite_token}"}
    )
    assert r.status_code == 401 and h.slash_api.calls == []
    nse_token = h.app.tokens.issue(user_id, scope="nse")
    r = httpx.get(
        f"{h.base}/nse-data/market/status", headers={"Authorization": f"Bearer {nse_token}"}
    )
    assert r.status_code == 200 and r.json()["data"]["path"] == "/v1/market/status"
    bearer = h.slash_api.calls[0].headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(bearer, NSE_SECRET, algorithms=["HS256"], audience="slash-api")
    assert claims["sub"] == user_id
    r = httpx.get(f"{h.base}/kite/user/profile", headers={"Authorization": f"Bearer {nse_token}"})
    assert r.status_code == 401


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_nse_run_python_reaches_slash_api_without_kite(h: Harness) -> None:
    nse = Mcp(h.base, oauth_login(h), "/nse")
    code = (
        "import json, os, slashnse as n\n"
        "body = n.api_get('market/status')\n"
        "try:\n"
        "    import zapkite\n"
        "    has_zapkite = True\n"
        "except ImportError:\n"
        "    has_zapkite = False\n"
        "print(json.dumps({'phase': body['data']['exchanges']['NSE']['phase'], 'zapkite': has_zapkite,"
        " 'env': sorted(k for k in os.environ if k.startswith(('KITE', 'ZAPKITE')))}))"
    )
    text, is_error = nse.tool("run_python", code=code)
    assert not is_error, text
    out = json.loads(text.split("--- stdout ---\n")[1].strip())
    assert out == {"phase": "closed", "zapkite": False, "env": []}
    assert [c.url.path for c in h.slash_api.calls] == ["/v1/market/status"]
    assert h.fake.calls == []


# ---------------------------------------------------------------- data channels on "/"


def test_channel_tools_publish_a_required_enum(h: Harness) -> None:
    specs = {t["name"]: t for t in Mcp(h.base, oauth_login(h)).tool_specs()}
    for name in ("run_python", "get_data_source_guide", "create_watcher"):
        schema = specs[name]["inputSchema"]
        assert schema["properties"]["channel"]["enum"] == ["kite", "nse"], name
        assert "channel" in schema["required"], name
        assert "default" not in schema["properties"]["channel"], name
    assert specs["run_python"]["inputSchema"]["required"] == ["code", "channel"]
    description = specs["run_python"]["description"]
    assert "`import zapkite as z`" in description and "`import slashnse as n`" in description
    # Short enough to survive hosts that cut long descriptions; the reference lives in the guide.
    assert len(description) < 4096 and "ltp_of" not in description
    for name in ("list_data_channels", "get_data_source_guide"):
        assert len(specs[name]["description"]) < 1024, name


def test_channels_follow_the_broker_connection(h: Harness) -> None:
    mcp = Mcp(h.base, oauth_login(h))
    listing = mcp.call("list_data_channels", {})["structuredContent"]
    assert [c["id"] for c in listing["channels"]] == ["nse"]
    nse = listing["channels"][0]
    assert nse["status"] == "active" and nse["accountData"] is False
    assert nse["timing"] == "15 minutes delayed" and nse["library"] == "slashnse"
    blocked = listing["unavailable"]
    assert [u["id"] for u in blocked] == ["kite"] and blocked[0]["reason"] == "not_connected"
    assert blocked[0]["connectUrl"] == "https://web.example"
    assert "ASK the user" in listing["choosing"] and "get_data_source_guide" in listing["next"]
    # An opinion such as "can I buy it" is a market question, not an account question.
    assert "explicitly asks" in listing["choosing"] and "can I buy" in listing["choosing"]

    user_id = connect_kite(h)
    listing = mcp.call("list_data_channels", {})["structuredContent"]
    assert [c["id"] for c in listing["channels"]] == ["kite", "nse"]
    assert listing["channels"][0]["accountData"] is True and listing["unavailable"] == []

    h.app.broker.mark_token_expired(user_id)
    listing = mcp.call("list_data_channels", {})["structuredContent"]
    assert [c["id"] for c in listing["channels"]] == ["nse"]
    assert listing["unavailable"][0]["reason"] == "token_expired"


def test_guide_returns_the_skill_and_the_reference(h: Harness) -> None:
    mcp = Mcp(h.base, oauth_login(h))
    text, is_error = mcp.tool("get_data_source_guide", channel="nse")
    assert not is_error and text.startswith("# Data source `nse`: NSE market data")
    assert 'run_python(code, channel="nse")' in text and "import slashnse as n" in text
    assert "## Function reference (slashnse" in text and "- ltp(" in text
    assert "name: slash-markets-nse-data" not in text  # skill frontmatter is stripped
    assert "zapkite" not in text and "not usable yet" not in text

    kite, is_error = mcp.tool("get_data_source_guide", channel="kite")
    assert not is_error and "## Function reference (zapkite" in kite and "- option_chain(" in kite
    assert "not usable yet" in kite and "https://web.example" in kite  # Zerodha not connected

    options, is_error = mcp.tool("get_data_source_guide", channel="kite", topic="options")
    assert not is_error and "## Options" in options and "## Account" not in options
    assert len(options) < len(kite) / 4
    reference, is_error = mcp.tool("get_data_source_guide", channel="kite", topic="reference")
    assert not is_error and "- option_chain(" in reference and "## Options" not in reference

    text, is_error = mcp.tool("get_data_source_guide", channel="kite", topic="astrology")
    assert is_error and '"Options"' in text and '"reference"' in text
    text, is_error = mcp.tool("get_data_source_guide", channel="dhan")
    assert is_error and "Unknown channel 'dhan'" in text and '"nse"' in text


def test_run_python_steers_when_the_channel_is_missing_or_unknown(h: Harness) -> None:
    mcp = Mcp(h.base, oauth_login(h))
    text, is_error = mcp.tool("run_python", code="print(1)")
    assert is_error and "`channel` is required." in text
    assert 'Available now: "nse" (NSE market data, 15 minutes delayed).' in text
    assert '"kite" needs a login' in text and "https://web.example" in text
    assert "ask them first" in text and "get_data_source_guide" in text
    text, is_error = mcp.tool("run_python", code="print(1)", channel="bloomberg")
    assert is_error and "Unknown channel 'bloomberg'." in text
    connect_kite(h)
    text, is_error = mcp.tool("run_python", code="print(1)", channel="")
    assert is_error and 'Available now: "kite" (Zerodha (Kite), live), "nse"' in text
    assert "needs a login" not in text


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_one_endpoint_runs_both_channels(h: Harness) -> None:
    mcp = Mcp(h.base, oauth_login(h))
    # No Zerodha connection: the NSE channel runs anyway, on the main endpoint.
    code = "import slashnse as n\nprint(n.api_get('market/holidays')['data']['path'])"
    text, is_error = mcp.tool("run_python", code=code, channel="nse")
    assert not is_error and "/v1/market/holidays" in text and "--- market ---" in text, text
    assert h.fake.calls == []

    connect_kite(h)
    text, is_error = mcp.tool(
        "run_python", code="import zapkite as z\nprint(z.ltp_of('TCS'))", channel="kite"
    )
    assert not is_error and "3500.0" in text, text
    # A script written for the other source says which channel it belongs to.
    text, is_error = mcp.tool("run_python", code=code, channel="kite")
    assert is_error and '`slashnse` belongs to channel "nse"' in text, text
    text, is_error = mcp.tool("run_python", code="import zapkite", channel="nse")
    assert is_error and '`zapkite` belongs to channel "kite"' in text, text
    # A guessed function name points at the reference instead of leaving the model to guess again.
    text, is_error = mcp.tool("run_python", code="import zapkite as z\nz.nope()", channel="kite")
    assert is_error and 'get_data_source_guide(channel="kite", topic="reference")' in text, text


def test_create_watcher_checks_the_channel_before_running_anything(h: Harness) -> None:
    mcp = Mcp(h.base, oauth_login(h))
    met = "print('{\"met\": false}')"

    def refused(**args: Any) -> str:
        body = json.loads(mcp.tool("create_watcher", symbol="X", label="x", **args)[0])
        assert body["created"] is False and body["watcher"] is None
        return str(body["error"])

    error = refused(script=met)
    assert "`channel` is required." in error and 'Available now: "nse"' in error
    assert "Unknown channel 'dhan'." in refused(script=met, channel="dhan")
    # Zerodha is not connected: only the broker source is refused for that.
    assert "not connected" in refused(script=met, channel="kite")
    error = refused(script="# MCX:GOLD25DECFUT\n" + met, channel="nse")
    assert 'The "nse" data source covers NSE, NFO only' in error and "MCX hours" in error
    assert "BSE hours" in refused(script=met, channel="nse", market="BSE")
    assert h.app.db.query("SELECT 1 FROM watchers") == []


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_nse_watchers_need_no_broker_and_survive_its_expiry(h: Harness) -> None:
    mcp = Mcp(h.base, oauth_login(h))
    user_id = user_id_of(h)
    # Met once a flag file exists in the user's workspace; reads NSE data on every check.
    script = (
        "import json, os, slashnse as n\n"
        "n.api_get('market/holidays')\n"
        "print(json.dumps({'met': os.path.exists('flag'), 'value': 24500}))"
    )
    text, _ = mcp.tool(
        "create_watcher", symbol="NIFTY", label="NIFTY above 24500", script=script, channel="nse"
    )
    created = json.loads(text)
    assert created["created"] is True, text
    nse_w = created["watcher"]
    assert nse_w["channel"] == "nse" and nse_w["dataTiming"] == "15 minutes delayed"
    assert nse_w["market"] == "NSE" and nse_w["alreadyMet"] is False
    assert h.fake.calls == []  # no Zerodha session was needed or touched

    connect_kite(h)
    text, _ = mcp.tool(
        "create_watcher",
        symbol="TCS",
        label="TCS above 9000",
        script="import zapkite as z, json\nprint(json.dumps({'met': z.ltp_of('NSE:TCS') > 9000}))",
        channel="kite",
    )
    kite_w = json.loads(text)["watcher"]
    assert kite_w["channel"] == "kite" and kite_w["dataTiming"] == "live"

    h.app.broker.mark_token_expired(user_id)
    (h.settings.workspace_dir / user_id / "flag").write_text("x")
    h.app.db.execute("UPDATE watchers SET last_checked_at = now() - interval '1 hour'")
    report = sweep(h)
    assert report["pausedByBroker"] == 1 and report["checked"] == 1 and report["fired"] == 1
    listed = {w["id"]: w for w in json.loads(mcp.tool("list_watchers")[0])["watchers"]}
    assert (
        listed[kite_w["id"]]["status"] == "PAUSED" and listed[kite_w["id"]]["pausedBy"] == "broker"
    )
    assert listed[nse_w["id"]]["status"] == "ARMED" and listed[nse_w["id"]]["alertCount"] == 1
    assert listed[nse_w["id"]]["channel"] == "nse"
    alert = next(m for m in h.app.mailer.sent if "NIFTY above 24500" in m["subject"])
    assert "data 15 minutes delayed" in alert["text"]

    # Logging in again resumes the broker watcher; the NSE one was never paused.
    connect_kite(h)
    listed = {w["id"]: w for w in json.loads(mcp.tool("list_watchers")[0])["watchers"]}
    assert listed[kite_w["id"]]["status"] == "ARMED"
