"""The documentation page says what the tools really are and answer."""

from __future__ import annotations

import html
import re
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import anyio
import httpx
import pytest

from zap_kite_mcp import docs
from zap_kite_mcp.channels import ChannelInfo, UnavailableChannel
from zap_kite_mcp.server import build_server, muse_view
from zap_kite_mcp.watchers import ACTIVE, FINAL

from .test_muse_address import TOOL, sign_in
from .test_server import Harness, Mcp, _db_available, connect_kite

pytestmark = pytest.mark.skipif(not _db_available(), reason="no Postgres")

# Decided with the owner of the product; the page must not change these by itself.
LABELS = {
    "list_data_channels": "Read",
    "get_data_source_guide": "Read",
    TOOL: "Read",
    "auth_status": "Read",
    "list_watchers": "Read",
    "pause_watcher": "Write",
    "resume_watcher": "Write",
    "create_watcher": "Sensitive write",
    "cancel_watcher": "Sensitive write",
}
ALERT = {
    "symbol": "NSE:INFY",
    "label": "x",
    "script": 'print(\'{"met": false, "value": 1}\')',
    "channel": "kite",
}


@pytest.fixture(scope="module")
def h(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("docs"), muse="host")
    harness.reset_db()
    connect_kite(harness)
    yield harness
    harness.stop()


@pytest.fixture(scope="module")
def mcp(h: Harness) -> Mcp:
    return Mcp(h.muse, sign_in(h.muse)["access_token"])


@pytest.fixture(scope="module")
def page(h: Harness) -> str:
    answer = httpx.get(f"{h.muse}/docs")
    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("text/html")
    return answer.text


def words(text: str) -> str:
    """Text without code marks and layout."""
    return re.sub(r"[\s-]+", " ", text.replace("`", "")).strip()


def plain(page: str) -> str:
    """The words of a piece of the page."""
    page = re.sub(r"<style>.*?</style>", " ", page, flags=re.DOTALL)
    page = re.sub(r"</?(a|code)\b[^>]*>", "", page)
    return words(html.unescape(re.sub(r"<[^>]+>", " ", page)))


def rows(section: str) -> list[list[str]]:
    return [
        [plain(cell) for cell in re.findall(r"<td>(.*?)</td>", row, re.DOTALL)]
        for row in re.findall(r"<tr>(.*?)</tr>", section, re.DOTALL)
    ]


def section(page: str, name: str) -> str:
    return re.split(r"<h[23]", page.split(f'<h3 id="{name}">')[1])[0]


def test_every_tool_is_described_as_it_is(page: str, mcp: Mcp) -> None:
    specs = mcp.tool_specs()
    assert re.findall(r'<h3 id="(\w+)">', page) == [s["name"] for s in specs]
    for spec in specs:
        part = section(page, spec["name"])
        inputs, _, output = part.partition("<h4>Output</h4>")
        assert part.startswith(f"{spec['title']} <span")
        assert re.findall(r'class="tag[^"]*">([^<]+)<', part) == [LABELS[spec["name"]]]
        assert words(spec["description"]) in plain(part)
        scopes = spec["_meta"]["securitySchemes"][0]["scopes"]
        assert f"needs {' and '.join(scopes)}" in plain(part)

        properties = spec["inputSchema"].get("properties", {})
        required = spec["inputSchema"].get("required", [])
        shown = {r[0]: r for r in rows(inputs) if len(r) == 4}
        assert set(shown) == set(properties)
        for name, argument in properties.items():
            _, kind, need, meaning = shown[name]
            assert kind.startswith(argument["type"])
            assert all(option in kind for option in argument.get("enum", ()))
            assert (need == "Yes") == (name in required)
            assert words(argument["description"]) == meaning
        fields = [r[0] for r in rows(output) if len(r) == 2]
        assert set(fields) == set(spec.get("outputSchema", {}).get("properties", {}))


def test_labels_and_overview(page: str) -> None:
    overview = page.split("<h2 id='tools'>")[1].split("<h4>")[0]
    assert {r[0]: r[2] for r in rows(overview) if r} == LABELS


def test_field_lists_match_real_answers(h: Harness, mcp: Mcp) -> None:
    h.app.db.execute(
        "INSERT INTO watchers (id, user_id, symbol, label, script, market, check_every_s, status, "
        "expires_at) SELECT 'doc', id, 'X', 'x', 'x', 'NSE', 60, 'ARMED', now() + interval '1 day' "
        "FROM users LIMIT 1"
    )
    alert = mcp.call("list_watchers", {})["structuredContent"]["watchers"][0]
    assert set(alert) == set(docs.ALERT_FIELDS)
    paused = mcp.call("pause_watcher", {"watcher_id": "doc"})["structuredContent"]
    assert set(paused["watcher"]) == set(alert)
    sources = docs.NOTES["list_data_channels"].fields
    for name, shape in (("channels", ChannelInfo), ("unavailable", UnavailableChannel)):
        assert set(re.findall(r"`(\w+)`", sources[name])) == set(shape.__annotations__)
    assert set(docs.ALERT_STATES) == {*ACTIVE, *FINAL}
    states = set(re.findall(r"`(\w+)`", docs.NOTES["auth_status"].fields["broker"]))
    assert states == set(docs.SESSION_STATES)


@pytest.mark.skipif(sys.platform != "linux", reason="Script execution requires Linux sandbox")
def test_scripts_and_new_alerts_answer_as_described(mcp: Mcp) -> None:
    created = mcp.call("create_watcher", ALERT)["structuredContent"]
    assert created["created"], created
    described = docs.NOTES["create_watcher"].fields["watcher"]
    assert set(re.findall(r"`(\w+)`", described)) == set(created["watcher"])
    text, failed = mcp.tool(TOOL, code="import sys\nprint(1)\nsys.exit('no')", channel="kite")
    assert failed
    for part in re.findall(r"`(---.*?---)`", docs.NOTES[TOOL].returns):
        assert part in text


def test_limits_follow_the_settings(h: Harness) -> None:
    app = muse_view(h.app)
    app.settings = replace(
        app.settings,
        muse_user_calls_per_minute=7,
        call_budget=11,
        watchers_max_armed=13,
        watchers_min_gap_minutes=17,
        max_output_bytes=19 * 1024,
    )
    server = build_server(app, main_address=False)
    text = plain(
        docs.page(anyio.run(server.list_tools), app.channels.served(), app.settings, app.wording)
    )
    for shown in (
        "7 per user in any 60 seconds",
        "Data requests in one script 11",
        "13 per user",
        "At least 17 minutes",
        "19 KB",
        "50 seconds",
    ):
        assert shown in text, shown


def test_errors_on_the_page_are_the_real_ones(h: Harness, page: str) -> None:
    reader = Mcp(h.muse, sign_in(h.muse, access="read")["access_token"])
    said = reader.tool("pause_watcher", watcher_id="none")[0]
    assert words(said) in plain(page)
    refused = httpx.post(f"{h.muse}/", json={})
    assert refused.status_code == 401 and "www-authenticate" in refused.headers


def test_security_contact_is_the_same_everywhere(page: str) -> None:
    policy = (Path(__file__).resolve().parents[2] / "SECURITY.md").read_text(encoding="utf-8")
    assert f"mailto:{docs.SECURITY_EMAIL}" in page
    assert docs.SECURITY_NAME in policy and docs.SECURITY_EMAIL in policy


def test_links_lead_somewhere(h: Harness, page: str) -> None:
    ids = set(re.findall(r"""id=["'](\w+)["']""", page))
    links = set(re.findall(r'href="([^"]+)"', page))
    assert {link[1:] for link in links if link.startswith("#")} <= ids
    assert f"{h.muse}/reference" in links
    for path in ("terms", "privacy", "support"):
        assert f"{h.app.settings.app_url}/{path}" in links
