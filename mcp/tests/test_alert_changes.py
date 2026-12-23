"""Pausing, resuming and cancelling alerts from a chat on the second address."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from zap_kite_mcp import watchers
from zap_kite_mcp.watchers import ERROR_ESCALATION

from .test_muse_address import TOOL, sign_in
from .test_server import (
    DEV_EMAIL,
    Harness,
    Mcp,
    _db_available,
    connect_kite,
    sweep,
    user_id_of,
)

pytestmark = pytest.mark.skipif(not _db_available(), reason="no Postgres")
linux = pytest.mark.skipif(sys.platform != "linux", reason="needs the Linux sandbox")

ALLOWED = {
    "pause": {"ARMED"},
    "resume": {"PAUSED", "ERROR"},
    "cancel": {"ARMED", "PAUSED", "ERROR"},
}
STATUSES = ("ARMED", "PAUSED", "ERROR", "EXPIRED", "CANCELLED")


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("changes"), muse="host")
    yield harness
    harness.stop()


@pytest.fixture
def h(harness: Harness) -> Harness:
    harness.reset_db()
    connect_kite(harness)
    return harness


@pytest.fixture
def muse(h: Harness) -> Mcp:
    return Mcp(h.muse, sign_in(h.muse)["access_token"])


def _alert(
    h: Harness,
    status: str = "ARMED",
    *,
    wid: str = "w1",
    email: str = DEV_EMAIL,
    script: str = "print('{\"met\": false}')",
    errors: int = 0,
) -> dict[str, Any]:
    h.app.db.execute(
        "INSERT INTO watchers (id, user_id, symbol, label, script, market, check_every_s, status, "
        "status_reason, paused_by, last_error, error_count, baseline_done, expires_at) VALUES "
        "(%s, %s, 'NSE:INFY', 'INFY above 1', %s, 'NSE', 60, %s, 'why', %s, 'old', %s, true, "
        "now() + interval '1 day')",
        (
            wid,
            user_id_of(h, email),
            script,
            status,
            "broker" if status == "PAUSED" else None,
            errors,
        ),
    )
    return _row(h, wid)


def _row(h: Harness, wid: str = "w1") -> dict[str, Any]:
    row = h.app.db.one("SELECT * FROM watchers WHERE id = %s", (wid,))
    assert row
    return row


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("action", ALLOWED)
def test_the_rules_of_the_website(h: Harness, muse: Mcp, action: str, status: str) -> None:
    before = _alert(h, status, errors=2)
    text, refused = muse.tool(f"{action}_watcher", watcher_id="w1")
    after = _row(h)
    if status not in ALLOWED[action]:
        assert refused and status in text
        assert ("create a new alert" in text) is (status in ("EXPIRED", "CANCELLED"))
        assert after == before
        return
    changes: dict[str, dict[str, Any]] = {
        "pause": {"status": "PAUSED", "paused_by": "user", "status_reason": None},
        "resume": {
            "status": "ARMED",
            "paused_by": None,
            "status_reason": None,
            "error_count": 0,
            "last_error": None,
        },
        "cancel": {"status": "CANCELLED", "paused_by": None},
    }
    assert not refused, text
    assert after == {**before, **changes[action], "updated_at": after["updated_at"]}
    assert after["updated_at"] > before["updated_at"]
    (listed,) = json.loads(muse.tool("list_watchers")[0])["watchers"]
    assert json.loads(text)["watcher"] == listed and listed["status"] == after["status"]


@pytest.mark.parametrize("action", ALLOWED)
def test_nobody_can_touch_another_users_alert(h: Harness, muse: Mcp, action: str) -> None:
    status = "PAUSED" if action == "resume" else "ARMED"
    before = _alert(h, status, email="someone-else@example.com")
    theirs = muse.tool(f"{action}_watcher", watcher_id="w1")
    missing = muse.tool(f"{action}_watcher", watcher_id="no-such-alert")
    assert theirs == missing and theirs[1], "the answer must not reveal that the alert exists"
    assert _row(h) == before


def test_a_change_made_elsewhere_meanwhile_wins(
    h: Harness, muse: Mcp, monkeypatch: pytest.MonkeyPatch
) -> None:
    _alert(h)
    one = h.app.db.one

    def website_cancels_after_the_read(sql: str, params: Any = ()) -> Any:
        found = one(sql, params)
        if sql.startswith("SELECT status FROM watchers"):
            h.app.db.execute("UPDATE watchers SET status = 'CANCELLED'")
        return found

    monkeypatch.setattr(h.app.db, "one", website_cancels_after_the_read)
    text, refused = muse.tool("pause_watcher", watcher_id="w1")
    monkeypatch.undo()
    assert refused and "somewhere else just now" in text
    assert _row(h)["status"] == "CANCELLED"


def test_two_changes_at_once_leave_one_clear_result(h: Harness) -> None:
    mcps = [Mcp(h.muse, sign_in(h.muse)["access_token"]) for _ in range(6)]

    def pause(mcp: Mcp, wid: str) -> bool:
        return not mcp.tool("pause_watcher", watcher_id=wid)[1]

    with ThreadPoolExecutor(len(mcps)) as pool:
        for turn in range(5):
            wid = f"race-{turn}"
            _alert(h, wid=wid)
            done = list(pool.map(pause, mcps, [wid] * len(mcps)))
            assert done.count(True) == 1
            assert _row(h, wid)["status"] == "PAUSED"


def test_resuming_without_a_zerodha_login_says_so(h: Harness, muse: Mcp) -> None:
    _alert(h, "PAUSED")
    assert json.loads(muse.tool("resume_watcher", watcher_id="w1")[0])["note"] is None
    h.app.db.execute("UPDATE watchers SET status = 'PAUSED'")
    h.app.broker.mark_token_expired(user_id_of(h))
    text, refused = muse.tool("resume_watcher", watcher_id="w1")
    assert not refused and "Zerodha session expired" in json.loads(text)["note"]


def _check_all(h: Harness) -> dict[str, Any]:
    h.app.db.execute("UPDATE watchers SET last_checked_at = NULL")
    return sweep(h)


@linux
def test_a_paused_alert_is_not_checked_and_a_resumed_one_is(h: Harness, muse: Mcp) -> None:
    _alert(h, script='print(\'{"met": true, "value": 5}\')')
    assert not muse.tool("pause_watcher", watcher_id="w1")[1]
    assert _check_all(h)["checked"] == 0
    assert not muse.tool("resume_watcher", watcher_id="w1")[1]
    report = _check_all(h)
    assert (report["checked"], report["fired"]) == (1, 1)
    assert len(h.app.mailer.sent) == 1


@linux
@pytest.mark.parametrize(
    ("ending", "errors"),
    [('print(\'{"met": true, "value": 5}\')', 0), ("raise SystemExit(3)", ERROR_ESCALATION - 1)],
    ids=["condition true", "last failure"],
)
@pytest.mark.parametrize(("action", "status"), [("cancel", "CANCELLED"), ("pause", "PAUSED")])
def test_a_change_during_a_check_counts(
    h: Harness, muse: Mcp, ending: str, errors: int, action: str, status: str
) -> None:
    _alert(h, script=f"import time\ntime.sleep(2)\n{ending}", errors=errors)
    reports: list[dict[str, Any]] = []
    check = threading.Thread(target=lambda: reports.append(_check_all(h)))
    check.start()
    time.sleep(1)
    assert not muse.tool(f"{action}_watcher", watcher_id="w1")[1]
    assert not reports, "the check must still be running"
    check.join()
    assert reports[0]["checked"] == 1
    assert _row(h)["status"] == status
    assert h.app.mailer.sent == [] and h.app.db.query("SELECT 1 FROM watcher_fires") == []


@linux
def test_a_cancel_at_the_last_instant_is_not_overwritten(
    h: Harness, muse: Mcp, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = "raise SystemExit(3)"
    _alert(h, script=script, errors=ERROR_ESCALATION - 1)
    assert _check_all(h)["errored"] == 1
    assert _row(h)["status"] == "ERROR"

    _alert(h, wid="w2", script=script, errors=ERROR_ESCALATION - 1)
    parse = watchers.parse_result

    def cancel_first(stdout: str) -> dict[str, Any]:
        assert not muse.tool("cancel_watcher", watcher_id="w2")[1]
        return parse(stdout)

    monkeypatch.setattr(watchers, "parse_result", cancel_first)
    assert _check_all(h)["errored"] == 0
    assert _row(h, "w2")["status"] == "CANCELLED"


def test_every_tool_has_its_label(muse: Mcp) -> None:
    read, write, sensitive = (True, False), (False, False), (False, True)
    seen = {
        t["name"]: (t["annotations"]["readOnlyHint"], t["annotations"]["destructiveHint"])
        for t in muse.tool_specs()
    }
    assert seen == {
        "list_data_channels": read,
        "get_data_source_guide": read,
        TOOL: read,
        "auth_status": read,
        "list_watchers": read,
        "pause_watcher": write,
        "resume_watcher": write,
        "create_watcher": sensitive,
        "cancel_watcher": sensitive,
    }
