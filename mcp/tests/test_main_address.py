"""What hosts see on the main address, compared with a saved copy.

Claude, ChatGPT and the web app use this address and its listing reviews are based on it, so
work on the second address must not change it. After an INTENDED change to the main address,
rewrite the copy with `UPDATE_GOLDEN=1 uv run pytest tests/test_main_address.py`.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from .test_server import (
    CIMD_CLIENT_ID,
    CIMD_REDIRECT,
    Harness,
    Mcp,
    _authorize,
    _db_available,
    _pkce,
    oauth_login,
)

GOLDEN = Path(__file__).parent / "golden" / "main_address.json"
ABSENT = ("/revoke", "/docs", "/mcp")

pytestmark = pytest.mark.skipif(not _db_available(), reason="no Postgres")


@pytest.fixture(scope="module", params=[True, False], ids=["muse-on", "muse-off"])
def h(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("main"), muse=request.param)
    harness.reset_db()
    yield harness
    harness.stop()


def _lines(value: Any) -> Any:
    """Multi-line texts as lists of lines, so a difference is readable in a review."""
    if isinstance(value, str) and "\n" in value:
        return value.split("\n")
    if isinstance(value, dict):
        return {k: _lines(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_lines(v) for v in value]
    return value


def capture(h: Harness) -> Any:
    web = httpx.Client(base_url=h.base, follow_redirects=False, timeout=10)
    seen: dict[str, Any] = {}
    for path in (
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/nse",
        "/health",
    ):
        seen[path] = web.get(path).json()
    seen["/reference"] = web.get("/reference").text
    denied = web.post("/", json={})
    seen["signed out"] = [denied.status_code, denied.headers["www-authenticate"]]
    seen["absent"] = {path: web.get(path).status_code for path in ABSENT}
    login = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1]).headers["location"]
    seen["login page"] = re.sub(r'(name="txn" value=")[^"]+', r"\1TXN", web.get(login).text)
    token = oauth_login(h)
    for path in ("/", "/nse"):
        mcp = Mcp(h.base, token, path)
        hello = mcp.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        )["result"]
        hello["serverInfo"].pop("version", None)
        seen[f"{path} initialize"] = hello
        seen[f"{path} tools"] = mcp.tool_specs()
    mcp = Mcp(h.base, token)
    for channel in ("kite", "nse"):
        seen[f"guide {channel}"] = mcp.tool("get_data_source_guide", channel=channel)[0]
    text = json.dumps(seen, ensure_ascii=False).replace(h.base, "https://main.test")
    return _lines(json.loads(text))


def test_main_address_is_unchanged(h: Harness) -> None:
    seen = capture(h)
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(seen, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    saved = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert seen.keys() == saved.keys()
    for part, expected in saved.items():
        assert seen[part] == expected, f"{part} changed on the main address"
