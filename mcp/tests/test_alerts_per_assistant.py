"""Muse and Claude on the second address: disconnecting one never touches the other's alerts."""

from __future__ import annotations

import copy
import re
import sys
from collections.abc import Iterator
from typing import Any

import pytest
from mcp.shared.auth import OAuthClientInformationFull

from zap_kite_mcp.crypto import token_hash
from zap_kite_mcp.oauth import _assistant

from .test_muse_address import _authorize, _refresh, _web, sign_in, status_with
from .test_permissions import _alert, _alerts, _revoke
from .test_server import CIMD_CLIENT_ID, Harness, Mcp, _db_available, _login, _pkce, connect_kite

needs_db = pytest.mark.skipif(not _db_available(), reason="no Postgres")
on_linux = pytest.mark.skipif(sys.platform != "linux", reason="needs the Linux sandbox")
CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
SCRIPT = "import json, zapkite as z\nprint(json.dumps({'met': z.ltp_of('NSE:INFY') < 0}))"


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("assistants"), muse="host")
    yield harness
    harness.stop()


@pytest.fixture
def h(harness: Harness) -> Harness:
    harness.reset_db()
    return harness


def _claude(h: Harness) -> tuple[str, dict[str, str]]:
    """Connect as Claude does: its client id and tokens."""
    web = _web(h.muse)
    client = web.post(
        "/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [CLAUDE_REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": "none",
        },
    ).json()["client_id"]
    verifier, challenge = _pkce()
    q = _login(web, _authorize(web, client, CLAUDE_REDIRECT, challenge), "manage")
    r = web.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": CLAUDE_REDIRECT,
            "client_id": client,
            "code_verifier": verifier,
        },
    )
    assert r.status_code == 200, r.text
    return client, r.json()


def _one_alert_each(h: Harness) -> None:
    for origin in ("main", "muse", "claude"):
        _alert(h, origin, origin)


@needs_db
def test_disconnecting_claude_leaves_muse_alone(h: Harness) -> None:
    muse = sign_in(h.muse)
    client, claude = _claude(h)
    _one_alert_each(h)
    assert _revoke(h, claude["refresh_token"], client) == 200
    assert _alerts(h) == {"main", "muse"}
    assert status_with(h.muse, claude["access_token"]) == 401
    assert status_with(h.muse, muse["access_token"]) == 200
    h.app.watchers.sweep()
    assert _alerts(h) == {"main", "muse"}


@needs_db
def test_disconnecting_muse_leaves_claude_alone(h: Harness) -> None:
    muse = sign_in(h.muse)
    _, claude = _claude(h)
    _one_alert_each(h)
    assert _revoke(h, muse["refresh_token"]) == 200
    assert _alerts(h) == {"main", "claude"}
    assert status_with(h.muse, claude["access_token"]) == 200
    h.app.watchers.sweep()
    assert _alerts(h) == {"main", "claude"}


@needs_db
def test_without_a_message_a_login_that_ends_takes_only_its_own_alerts(h: Harness) -> None:
    sign_in(h.muse)
    client, _ = _claude(h)
    _one_alert_each(h)
    h.app.db.execute(
        "UPDATE oauth_tokens SET expires_at = now() WHERE data->>'client_id' = %s", (client,)
    )
    h.app.watchers.sweep()
    assert _alerts(h) == {"main", "muse"}


@needs_db
def test_renewing_keeps_each_login_where_it_belongs(h: Harness) -> None:
    client, claude = _claude(h)
    muse = sign_in(h.muse)
    _one_alert_each(h)
    # A login made before Claude was told apart keeps its alerts when it is renewed.
    for client_id, tokens, origin in (
        (client, claude, "claude"),
        (CIMD_CLIENT_ID, muse, "muse"),
    ):
        renewed = _refresh(h.muse, client_id, tokens["refresh_token"]).json()
        row = h.app.db.one(
            "SELECT data->>'origin' AS origin FROM oauth_tokens WHERE token_hash = %s",
            (token_hash(renewed["refresh_token"]),),
        )
        assert row and row["origin"] == origin
    h.app.db.execute('UPDATE oauth_tokens SET data = data || \'{"origin": "muse"}\'')
    old = _claude(h)
    h.app.db.execute('UPDATE oauth_tokens SET data = data || \'{"origin": "muse"}\'')
    renewed = _refresh(h.muse, old[0], old[1]["refresh_token"]).json()
    row = h.app.db.one(
        "SELECT data->>'origin' AS origin FROM oauth_tokens WHERE token_hash = %s",
        (token_hash(renewed["refresh_token"]),),
    )
    assert row and row["origin"] == "muse"


@needs_db
@on_linux
def test_an_alert_belongs_to_the_assistant_that_made_it(h: Harness) -> None:
    connect_kite(h)
    tokens = {
        "claude": _claude(h)[1]["access_token"],
        "muse": sign_in(h.muse)["access_token"],
    }
    for name, token in tokens.items():
        text, error = Mcp(h.muse, token).tool(
            "create_watcher", symbol="NSE:INFY", label=name, script=SCRIPT, channel="kite"
        )
        assert not error and '"created": true' in text.replace('":true', '": true'), text
    rows = h.app.db.query("SELECT label, origin FROM watchers")
    assert {(r["label"], r["origin"]) for r in rows} == {("claude", "claude"), ("muse", "muse")}


@pytest.mark.parametrize(
    ("client_id", "redirect", "expected"),
    [
        ("abc", CLAUDE_REDIRECT, "claude"),
        ("abc", "https://claude.com/api/mcp/auth_callback", "claude"),
        (
            "https://claude.ai/oauth/claude-code-client-metadata",
            "http://localhost/callback",
            "claude",
        ),
        ("https://muse.example/client.json", "https://muse.example/cb", "muse"),
        ("abc", "https://claude.ai.evil.example/cb", "muse"),
        ("abc", "https://notclaude.ai/cb", "muse"),
        ("abc", "http://localhost/claude.ai", "muse"),
    ],
)
def test_who_counts_as_claude(client_id: str, redirect: str, expected: str) -> None:
    client = OAuthClientInformationFull(client_id=client_id, redirect_uris=[redirect])  # type: ignore[list-item]
    assert _assistant(client) == expected


def _tools(h: Harness, token: str) -> dict[str, dict[str, Any]]:
    tools = Mcp(h.muse, token).rpc("tools/list", {})["result"]["tools"]
    return {tool["name"]: tool for tool in tools}


def _texts(tool: dict[str, Any]) -> list[str]:
    arguments = tool["inputSchema"].get("properties", {}).values()
    return [tool["description"], *(a["description"] for a in arguments if "description" in a)]


@needs_db
def test_claude_reads_only_what_each_tool_does(h: Harness) -> None:
    claude = _claude(h)[1]["access_token"]
    muse = sign_in(h.muse, scope="markets:read alerts:write")["access_token"]
    before = _tools(h, muse)
    seen = _tools(h, claude)
    # Reading Claude's version must not change what Muse gets.
    assert _tools(h, muse) == before
    assert "Call it before the first analyze_markets" in before["list_data_channels"]["description"]

    assert list(seen) == list(before)
    orders = re.compile(
        r"\b(ask|call|relay|pass|you|your|yourself|always|never pick|do not|don't|must|before)\b",
        re.IGNORECASE,
    )
    for name, tool in seen.items():
        for text in _texts(tool):
            assert not orders.search(text), (name, text)
            assert not [other for other in seen if other != name and other in text], (name, text)
        # Everything but the texts is the same tool.
        assert _bare(tool) == _bare(before[name])


def _bare(tool: dict[str, Any]) -> dict[str, Any]:
    bare = copy.deepcopy(tool)
    bare.pop("description")
    for argument in bare["inputSchema"].get("properties", {}).values():
        argument.pop("description", None)
    return bare
