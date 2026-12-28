"""The third address, for Claude: like the second one, and only market analysis scripts run."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from zap_kite_mcp.config import ConfigError, load_settings
from zap_kite_mcp.crypto import token_hash
from zap_kite_mcp.server import AddressRouter
from zap_kite_mcp.wording import CLAUDE

from .test_muse_address import sign_in, status_with
from .test_permissions import _alert, _alerts, _revoke
from .test_server import (
    MUSE_CODE,
    MUSE_EMAIL,
    Harness,
    Mcp,
    _db_available,
    connect_kite,
    oauth_login,
)

pytestmark = pytest.mark.skipif(not _db_available(), reason="no Postgres")
on_linux = pytest.mark.skipif(sys.platform != "linux", reason="needs the Linux sandbox")
BOTH = "markets:read alerts:write"


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("claude"), claude=True)
    yield harness
    harness.stop()


@pytest.fixture
def h(harness: Harness) -> Harness:
    harness.reset_db()
    return harness


def _connect(base: str) -> Mcp:
    return Mcp(base, sign_in(base, scope=BOTH)["access_token"])


def _tools(base: str) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in _connect(base).rpc("tools/list", {})["result"]["tools"]}


def test_tools_are_the_second_address_ones_with_the_limits_named(h: Harness) -> None:
    claude, muse = _tools(h.claude), _tools(h.muse)
    assert list(claude) == list(muse)
    assert "run_python" not in json.dumps(claude) and "Muse" not in json.dumps(claude)
    tool = claude["analyze_markets"]
    assert tool["annotations"]["readOnlyHint"] is True
    assert tool["annotations"]["destructiveHint"] is False
    assert "refused" in tool["description"] and "statistics" in tool["description"]
    assert "{" not in tool["description"]
    assert (
        "same limits"
        in claude["create_watcher"]["inputSchema"]["properties"]["script"]["description"]
    )
    for name in claude:
        assert claude[name]["annotations"] == muse[name]["annotations"], name
        assert claude[name]["annotations"]["title"]
    assert "refused" not in muse["analyze_markets"]["description"]


def test_logins_belong_to_one_address(h: Harness) -> None:
    tokens = {base: sign_in(base, scope=BOTH)["access_token"] for base in (h.claude, h.muse)}
    tokens[h.base] = oauth_login(h)
    for made_on, token in tokens.items():
        for base in tokens:
            assert status_with(base, token) == (200 if base == made_on else 401), (made_on, base)


def test_disconnecting_claude_deletes_its_alerts_only(h: Harness) -> None:
    mine = sign_in(h.claude, scope=BOTH)
    sign_in(h.muse, scope=BOTH)
    for origin in ("main", "muse", "claude"):
        _alert(h, origin, origin=origin)
    # A login of one address cannot be ended on the other.
    assert _revoke(h, mine["refresh_token"]) == 200
    assert _alerts(h) == {"main", "muse", "claude"}
    client = h.app.db.one(
        "SELECT data->>'client_id' AS id FROM oauth_tokens WHERE token_hash = %s",
        (token_hash(mine["refresh_token"]),),
    )
    assert client is not None
    r = httpx.post(
        f"{h.claude}/revoke", data={"token": mine["refresh_token"], "client_id": client["id"]}
    )
    assert r.status_code == 200
    assert _alerts(h) == {"main", "muse"}


def test_the_muse_reviewers_account_is_not_for_claude(h: Harness) -> None:
    from zap_kite_mcp.identity import IdentityError
    from zap_kite_mcp.server import claude_view, muse_view

    muse_view(h.app).identity.verify_otp(MUSE_EMAIL, MUSE_CODE)
    with pytest.raises(IdentityError):
        claude_view(h.app).identity.verify_otp(MUSE_EMAIL, MUSE_CODE)


def test_documentation_names_claude(h: Harness) -> None:
    docs = httpx.get(f"{h.claude}/docs").text
    assert "Add the /markets connector in Claude." in docs and "Muse" not in docs
    muse = httpx.get(f"{h.muse}/docs").text
    assert "Add the /markets connector in Muse." in muse
    assert "The user has to approve every single use." in muse


def test_guide_edits_match_the_guide_files() -> None:
    root = Path(__file__).resolve().parents[1]
    for channel, name in (("kite", "SKILL.md"), ("nse", "SKILL-NSE.md")):
        body = (root / name).read_text(encoding="utf-8")
        for old, _ in CLAUDE.guide_edits[channel]:
            assert body.count(old) == 1, f"{name}: {old!r}"


def test_a_refused_script_never_starts(h: Harness) -> None:
    connect_kite(h)
    claude = _connect(h.claude)
    for code in ("print(1)", "import zapkite as z, os\nprint(z.funds(), os.environ)"):
        r = claude.call("analyze_markets", {"code": code, "channel": "kite"})
        assert r["isError"] and "The script was not run" in r["content"][0]["text"]
    r = claude.call(
        "create_watcher",
        {
            "symbol": "NSE:INFY",
            "label": "x",
            "channel": "kite",
            "script": "print('{\"met\": false}')",
        },
    )
    assert "The script was not run" in json.dumps(r)
    assert not h.app.db.query("SELECT id FROM watchers")
    assert not h.fake.calls


@pytest.mark.parametrize("url", ["https://mcp-claude.example", "{muse}", "http://plain.example"])
def test_settings(h: Harness, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("ZAP_KITE_MCP_CLAUDE_URL", url.replace("{muse}", h.muse))
    if url.startswith("https"):
        assert load_settings().claude_url == url
    else:
        with pytest.raises(ConfigError):
            load_settings()


def test_three_host_names_reach_three_apps() -> None:
    seen: list[str] = []

    def app(name: str) -> Any:
        async def run(*_: Any) -> None:
            seen.append(name)

        return run

    site = AddressRouter(app("main"), "https://mcp-server.example", app("muse"))
    site = AddressRouter(site, "https://mcp-claude.example", app("claude"))
    for host in ("mcp.example", "mcp-server.example", "mcp-claude.example", "127.0.0.1:8019"):
        scope = {"type": "http", "path": "/", "headers": [(b"host", host.encode())]}
        anyio.run(partial(site, scope, None, None))  # type: ignore[arg-type]
    assert seen == ["main", "muse", "claude", "main"]


SCRIPTS = [
    ("kite", "print(json.dumps(z.holdings()))"),
    ("kite", "print(json.dumps([z.positions(), z.funds(), z.orders(), z.trades()]))"),
    ("kite", "print(json.dumps(z.ltp(['NSE:INFY', 'NSE:TCS'])))"),
    ("kite", "print(json.dumps(z.option_chain('NIFTY', strikes_around=2), default=str))"),
    ("kite", "c = z.closes(z.daily_candles('TCS', days_back=60))\nprint(z.rsi(c), z.macd(c))"),
    ("kite", "z.nope()"),
    ("nse", "print(json.dumps(n.api_get('market/status')))"),
]


@on_linux
@pytest.mark.parametrize(("channel", "code"), SCRIPTS)
def test_same_script_same_answer_with_and_without_limits(
    h: Harness, channel: str, code: str
) -> None:
    connect_kite(h)
    library = "zapkite as z" if channel == "kite" else "slashnse as n"
    args = {"code": f"import json, {library}\n{code}", "channel": channel}
    answers = []
    for base in (h.muse, h.claude):
        r = _connect(base).call("analyze_markets", args)
        answers.append((bool(r.get("isError")), r["content"][0]["text"].split("\n", 1)[1]))
    assert answers[0] == answers[1]
    assert answers[0][0] is ("nope" in code)


@on_linux
def test_an_alert_is_created_and_checked_with_the_limits(h: Harness) -> None:
    connect_kite(h)
    script = (
        "import json, zapkite as z\np = z.ltp_of('NSE:INFY')\n"
        "print(json.dumps({'met': p > 1e9, 'value': p}))"
    )
    r = _connect(h.claude).call(
        "create_watcher",
        {"symbol": "NSE:INFY", "label": "INFY high", "script": script, "channel": "kite"},
    )
    assert r["structuredContent"]["created"], r
    h.app.db.execute("UPDATE watchers SET last_checked_at = now() - interval '1 day'")
    h.app.watchers.sweep(force=True)
    row = h.app.db.one("SELECT status, origin, status_reason, last_value FROM watchers")
    assert row and (row["status"], row["origin"]) == ("ARMED", "claude"), row
