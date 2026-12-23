"""The second address: what a login may do, what ends with it, and the limits per user."""

from __future__ import annotations

import contextlib
import gc
import json
import re
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
import pytest

from zap_kite_mcp import wording
from zap_kite_mcp.crypto import token_hash
from zap_kite_mcp.limits import Busy, CallLimit, RunSlots
from zap_kite_mcp.oauth import OAuthProvider
from zap_kite_mcp.runner import RunResult

from .test_muse_address import (
    TOOL,
    _authorize,
    _code,
    _exchange,
    _refresh,
    _register,
    _web,
    shown_texts,
    sign_in,
    status_with,
)
from .test_server import (
    CIMD_CLIENT_ID,
    CIMD_REDIRECT,
    DEV_CODE,
    DEV_EMAIL,
    Harness,
    Mcp,
    _db_available,
    _pkce,
    connect_kite,
    sweep,
    user_id_of,
)

needs_db = pytest.mark.skipif(not _db_available(), reason="no Postgres")
OTHER = "other@example.com"
WRITES: dict[str, dict[str, Any]] = {
    "create_watcher": {
        "symbol": "NSE:INFY",
        "label": "x",
        "script": "print('{\"met\": false}')",
        "channel": "kite",
    },
    "pause_watcher": {"watcher_id": "w1"},
    "resume_watcher": {"watcher_id": "w1"},
    "cancel_watcher": {"watcher_id": "w1"},
}


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("permissions"), muse="host")
    yield harness
    harness.stop()


@pytest.fixture
def h(harness: Harness) -> Harness:
    harness.reset_db()
    connect_kite(harness)
    return harness


def _alert(h: Harness, wid: str, origin: str = "muse", user: str = DEV_EMAIL) -> None:
    h.app.db.execute(
        "INSERT INTO watchers (id, user_id, symbol, label, script, market, check_every_s, status, "
        "origin, expires_at) VALUES (%s, %s, 'NSE:INFY', 'x', 'x', 'NSE', 60, 'ARMED', %s, "
        "now() + interval '1 day')",
        (wid, user_id_of(h, user), origin),
    )
    h.app.db.execute("INSERT INTO watcher_fires (id, watcher_id) VALUES (%s, %s)", (wid, wid))


def _alerts(h: Harness) -> set[str]:
    return {r["id"] for r in h.app.db.query("SELECT id FROM watchers")}


def _revoke(h: Harness, token: str, client_id: str = CIMD_CLIENT_ID, **extra: str) -> int:
    data = {"token": token, "client_id": client_id, **extra}
    return _web(h.muse).post("/revoke", data=data).status_code


# ---------------------------------------------------------------- what a login may do


@needs_db
def test_a_read_only_login_cannot_touch_alerts(h: Harness) -> None:
    _alert(h, "w1")
    tokens = sign_in(h.muse, access="read")
    assert tokens["scope"] == "markets:read"
    mcp = Mcp(h.muse, tokens["access_token"])
    before = h.app.db.query("SELECT * FROM watchers")
    writes = {t["name"] for t in mcp.tool_specs() if not t["annotations"]["readOnlyHint"]}
    assert writes == set(WRITES)
    for name, args in WRITES.items():
        text, refused = mcp.tool(name, **args)
        assert refused and "connected /markets as read only" in text, name
    assert h.app.db.query("SELECT * FROM watchers") == before
    assert not mcp.tool("list_watchers")[1] and not mcp.tool("auth_status")[1]


@needs_db
def test_permission_labels_match_what_is_enforced(h: Harness) -> None:
    for spec in Mcp(h.muse, sign_in(h.muse)["access_token"]).tool_specs():
        extra = [] if spec["annotations"]["readOnlyHint"] else ["alerts:write"]
        scheme = {"type": "oauth2", "scopes": ["markets:read", *extra]}
        assert spec["_meta"]["securitySchemes"] == [scheme], spec["name"]


@needs_db
def test_a_login_that_manages_alerts(h: Harness) -> None:
    _alert(h, "w1")
    tokens = sign_in(h.muse)
    assert tokens["scope"] == "markets:read alerts:write"
    assert not Mcp(h.muse, tokens["access_token"]).tool("pause_watcher", watcher_id="w1")[1]


def _start(h: Harness, **extra: str) -> tuple[str, str]:
    started = _authorize(_web(h.muse), CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1], **extra)
    location = started.headers["location"]
    return parse_qs(urlparse(location).query)["txn"][0], httpx.get(location).text


@needs_db
def test_the_user_has_to_choose(h: Harness) -> None:
    txn, page = _start(h)
    assert re.findall(r'type="radio" name="access" value="(\w+)"', page) == ["read", "manage"]
    assert "checked" not in page.split("</style>")[-1]
    for picked in ({}, {"access": "everything"}):
        r = _web(h.muse).post("/login/email", data={"txn": txn, "email": DEV_EMAIL, **picked})
        assert r.status_code == 400 and "Choose what the assistant may do." in r.text
    # An error keeps the choice that was made.
    r = _web(h.muse).post("/login/email", data={"txn": txn, "email": "x", "access": "manage"})
    assert r.status_code == 400 and 'value="manage" required checked' in r.text


@needs_db
def test_nothing_is_granted_that_was_not_chosen(h: Harness) -> None:
    txn, _ = _start(h)
    h.app.db.execute("UPDATE oauth_txns SET email = %s", (DEV_EMAIL,))
    assert _web(h.muse).post("/login/otp", data={"txn": txn, "code": DEV_CODE}).status_code == 302
    (row,) = h.app.db.query("SELECT data FROM oauth_codes")
    assert row["data"]["scopes"] == ["markets:read"]


@needs_db
def test_nothing_is_granted_that_was_not_asked_for(h: Harness) -> None:
    _, page = _start(h, scope="markets:read")
    assert re.findall(r'name="access" value="(\w+)"', page) == ["read"]
    assert sign_in(h.muse, scope="markets:read")["scope"] == "markets:read"
    # The one permission without the other still includes reading.
    assert sign_in(h.muse, scope="alerts:write")["scope"] == "markets:read alerts:write"
    refused = _authorize(_web(h.muse), CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1], scope="kite:read")
    assert parse_qs(urlparse(refused.headers["location"]).query)["error"] == ["invalid_scope"]


@needs_db
def test_a_client_that_asks_for_nothing_leaves_the_choice_open(h: Harness) -> None:
    for access, scope in (("read", "markets:read"), ("manage", "markets:read alerts:write")):
        web, (verifier, challenge) = _web(h.muse), _pkce()
        started = web.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": CIMD_CLIENT_ID,
                "redirect_uri": CIMD_REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        txn = parse_qs(urlparse(started.headers["location"]).query)["txn"][0]
        web.post("/login/email", data={"txn": txn, "email": DEV_EMAIL, "access": access})
        done = web.post("/login/otp", data={"txn": txn, "code": DEV_CODE})
        code = parse_qs(urlparse(done.headers["location"]).query)["code"][0]
        assert _exchange(h.muse, CIMD_CLIENT_ID, code, verifier).json()["scope"] == scope


@needs_db
def test_renewing_keeps_the_permission(h: Harness) -> None:
    read = sign_in(h.muse, access="read")
    wider = _web(h.muse).post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": read["refresh_token"],
            "client_id": CIMD_CLIENT_ID,
            "scope": "markets:read alerts:write",
        },
    )
    assert (wider.status_code, wider.json()["error"]) == (400, "invalid_scope")
    renewed = _refresh(h.muse, CIMD_CLIENT_ID, read["refresh_token"]).json()
    assert renewed["scope"] == "markets:read"


# ---------------------------------------------------------------- disconnecting


@pytest.fixture
def app_tables(h: Harness) -> Iterator[None]:
    """The website's tables for alert emails and check history, with its history trigger."""
    h.app.db.execute(
        """
        CREATE SCHEMA eve;
        CREATE TABLE eve.notification_jobs (id text PRIMARY KEY, subject_id text);
        CREATE TABLE eve.watcher_observations (watcher_id text NOT NULL, status text);
        CREATE FUNCTION eve.capture() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
          INSERT INTO eve.watcher_observations VALUES (NEW.id, NEW.status); RETURN NEW;
        END $$;
        CREATE TRIGGER eve_capture AFTER INSERT OR UPDATE ON watchers
          FOR EACH ROW EXECUTE FUNCTION eve.capture();
        """
    )
    try:
        yield
    finally:
        h.app.db.execute("DROP SCHEMA eve CASCADE")


def _sign_in_other(h: Harness) -> str:
    """A login of another user (only the development account has a fixed code)."""
    token = str(sign_in(h.muse)["access_token"])
    h.app.db.execute(
        "UPDATE oauth_tokens SET data = data || jsonb_build_object('subject', %s::text) WHERE pair "
        "= (SELECT pair FROM oauth_tokens WHERE token_hash = %s)",
        (user_id_of(h, OTHER), token_hash(token)),
    )
    return token


def _three_alerts(h: Harness) -> None:
    """One alert that has to go with the login and two that have to stay."""
    _sign_in_other(h)
    for wid, origin, user in (
        ("mine", "muse", DEV_EMAIL),
        ("elsewhere", "main", DEV_EMAIL),
        ("not-mine", "muse", OTHER),
    ):
        _alert(h, wid, origin, user)


@needs_db
@pytest.mark.parametrize("sent", ["access_token", "refresh_token", "expired access_token"])
def test_disconnecting_ends_the_login_and_deletes_its_alerts(
    h: Harness, app_tables: None, sent: str
) -> None:
    tokens = sign_in(h.muse)
    main = sign_in(h.base)["access_token"]
    _three_alerts(h)
    h.app.db.execute("INSERT INTO eve.notification_jobs SELECT 'mail:' || id, id FROM watchers")
    assert status_with(h.muse, tokens["access_token"]) == 200
    if sent.startswith("expired"):
        h.app.db.execute("UPDATE oauth_tokens SET expires_at = now() WHERE kind = 'access'")
        main = sign_in(h.base)["access_token"]
    assert _revoke(h, tokens[sent.split()[-1]]) == 200
    assert status_with(h.muse, tokens["access_token"]) == 401
    assert _refresh(h.muse, CIMD_CLIENT_ID, tokens["refresh_token"]).status_code == 400
    left = {"elsewhere", "not-mine"}
    assert _alerts(h) == left
    for table, column in (
        ("watcher_fires", "watcher_id"),
        ("eve.notification_jobs", "subject_id"),
        ("eve.watcher_observations", "watcher_id"),
    ):
        rows = h.app.db.query(f"SELECT DISTINCT {column} AS wid FROM {table}")
        assert {r["wid"] for r in rows} == left, table
    assert h.app.db.query("SELECT 1 FROM watchers WHERE status <> 'ARMED'") == []
    assert status_with(h.base, main) == 200
    # The account and its Zerodha login are not part of the connection.
    again = Mcp(h.muse, sign_in(h.muse)["access_token"])
    assert json.loads(again.tool("auth_status")[0])["broker"] == "active"


@needs_db
def test_a_disconnect_that_is_not_one_changes_nothing(h: Harness) -> None:
    tokens, main = sign_in(h.muse), sign_in(h.base)
    _three_alerts(h)
    other = _register(h.muse)["client_id"]
    secret = _register(h.muse, "client_secret_post")["client_id"]
    assert _revoke(h, "unknown") == 200
    assert _revoke(h, main["refresh_token"]) == 200
    assert _revoke(h, tokens["refresh_token"], other) == 200
    assert _revoke(h, tokens["refresh_token"], "nobody") == 401
    assert _revoke(h, tokens["refresh_token"], secret, client_secret="wrong") == 401
    assert _web(h.muse).post("/revoke", data={"client_id": CIMD_CLIENT_ID}).status_code == 400
    assert _web(h.muse).get("/revoke").status_code == 405
    assert httpx.post(f"{h.base}/revoke", data={"token": "x"}).status_code == 404
    assert status_with(h.muse, tokens["access_token"]) == 200
    assert status_with(h.base, main["access_token"]) == 200
    assert len(_alerts(h)) == 3


@needs_db
def test_a_client_with_a_secret_can_disconnect(h: Harness) -> None:
    client = _register(h.muse, "client_secret_post")
    secret = {"client_secret": client["client_secret"]}
    q, verifier = _code(h.muse, client["client_id"])
    tokens = _exchange(h.muse, client["client_id"], q["code"][0], verifier, **secret).json()
    _alert(h, "mine")
    assert _revoke(h, tokens["access_token"], client["client_id"], **secret) == 200
    assert _alerts(h) == set()


@needs_db
def test_renewing_deletes_nothing(h: Harness) -> None:
    first = sign_in(h.muse)
    _alert(h, "mine")
    second = _refresh(h.muse, CIMD_CLIENT_ID, first["refresh_token"]).json()
    # Some clients hand back the tokens a renewal has replaced.
    for name in ("access_token", "refresh_token"):
        assert _revoke(h, first[name]) == 200
    sweep(h)
    assert _alerts(h) == {"mine"}
    assert status_with(h.muse, second["access_token"]) == 200


@needs_db
def test_renewing_while_the_cleanup_runs_deletes_nothing(h: Harness) -> None:
    tokens = sign_in(h.muse)
    _alert(h, "mine")
    stop, runs = threading.Event(), list[int]()

    def clean() -> None:
        while not stop.is_set():
            runs.append(h.app.watchers.delete_disconnected())

    cleaner = threading.Thread(target=clean)
    cleaner.start()
    try:
        for _ in range(60):
            tokens = _refresh(h.muse, CIMD_CLIENT_ID, tokens["refresh_token"]).json()
    finally:
        stop.set()
        cleaner.join()
    assert len(runs) > 20 and sum(runs) == 0
    assert _alerts(h) == {"mine"}


@needs_db
def test_a_renewal_cannot_outlive_a_disconnect(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """The disconnect arrives after the renewal was accepted and before it is carried out."""
    tokens = sign_in(h.muse)
    _alert(h, "mine")
    renew = OAuthProvider.exchange_refresh_token

    async def disconnected_first(self: OAuthProvider, *args: Any) -> Any:
        assert await anyio.to_thread.run_sync(_revoke, h, tokens["refresh_token"]) == 200
        return await renew(self, *args)

    issue = OAuthProvider._issue

    async def just_before_issuing(self: OAuthProvider, client: Any, token: Any, _: Any) -> Any:
        pair = h.app.db.one("SELECT pair FROM oauth_tokens LIMIT 1")
        assert pair
        assert await anyio.to_thread.run_sync(_revoke, h, tokens["refresh_token"]) == 200
        return issue(self, CIMD_CLIENT_ID, user_id_of(h), ["markets:read"], None, pair["pair"])

    for step in (disconnected_first, just_before_issuing):
        monkeypatch.setattr(OAuthProvider, "exchange_refresh_token", step)
        r = _refresh(h.muse, CIMD_CLIENT_ID, tokens["refresh_token"])
        assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")
        assert h.app.db.query("SELECT 1 FROM oauth_tokens") == [] and _alerts(h) == set()
        tokens = sign_in(h.muse)


@needs_db
def test_alerts_stay_until_the_last_login_ends(h: Harness) -> None:
    first, second = sign_in(h.muse), sign_in(h.muse)
    _alert(h, "mine")
    assert _revoke(h, first["refresh_token"]) == 200
    assert _alerts(h) == {"mine"}
    assert status_with(h.muse, second["access_token"]) == 200
    assert _revoke(h, second["refresh_token"]) == 200
    assert _alerts(h) == set()


@needs_db
def test_a_login_not_renewed_for_30_days_counts_as_disconnected(h: Harness) -> None:
    sign_in(h.muse)
    _three_alerts(h)
    left = h.app.db.one(
        "SELECT min(expires_at) - now() > interval '29 days 23 hours' AND "
        "max(expires_at) - now() < interval '30 days 1 hour' AS ok "
        "FROM oauth_tokens WHERE kind = 'refresh'"
    )
    assert left and left["ok"]
    sweep(h)
    assert len(_alerts(h)) == 3
    h.app.db.execute(
        "UPDATE oauth_tokens SET expires_at = now() WHERE data->>'subject' = %s",
        (user_id_of(h),),
    )
    sweep(h)
    assert _alerts(h) == {"elsewhere", "not-mine"}


@needs_db
def test_when_deleting_fails_the_alert_stops_and_is_deleted_later(
    h: Harness, app_tables: None
) -> None:
    tokens = sign_in(h.muse)
    _alert(h, "mine")
    h.app.db.execute(
        """
        CREATE FUNCTION eve.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
          RAISE EXCEPTION 'permission denied' USING ERRCODE = '42501';
        END $$;
        CREATE TRIGGER refuse BEFORE DELETE ON eve.watcher_observations
          FOR EACH ROW EXECUTE FUNCTION eve.refuse();
        """
    )
    assert _revoke(h, tokens["refresh_token"]) == 200
    assert status_with(h.muse, tokens["access_token"]) == 401
    sweep(h)
    (row,) = h.app.db.query("SELECT status FROM watchers")
    assert row["status"] == "CANCELLED"
    h.app.db.execute("DROP TRIGGER refuse ON eve.watcher_observations")
    sweep(h)
    assert _alerts(h) == set()
    assert h.app.db.query("SELECT 1 FROM eve.watcher_observations") == []


# ---------------------------------------------------------------- limits


def test_call_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    monkeypatch.setattr("zap_kite_mcp.limits.time.monotonic", lambda: now)
    limit = CallLimit(3)
    assert [limit.take("a") for _ in range(4)] == [0, 0, 0, 60]
    assert limit.take("b") == 0
    now += 45.5
    assert limit.take("a") == 15
    now += 14.6
    assert limit.take("a") == 0
    now += 60
    assert limit.take("b") == 0
    assert set(limit._calls) == {"b"}, "users who left are forgotten"


@needs_db
def test_one_user_at_the_limit_does_not_affect_others(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    h = Harness(tmp_path_factory.mktemp("limit"), muse="host", muse_calls=5)
    try:
        h.reset_db()
        mine = [Mcp(h.muse, sign_in(h.muse)["access_token"]) for _ in range(2)]
        for i in range(5):
            assert not mine[i % 2].tool("auth_status")[1]
        for mcp in mine:
            text, refused = mcp.tool("auth_status")
            assert refused and re.search(r"Try again in \d+ seconds\.", text), text
        other = Mcp(h.muse, _sign_in_other(h))
        assert not other.tool("auth_status")[1]
        main = Mcp(h.base, sign_in(h.base)["access_token"])
        assert not any(main.tool("auth_status")[1] for _ in range(10))
    finally:
        h.stop()


def test_a_user_never_takes_every_place() -> None:
    async def check() -> None:
        slots = RunSlots(2, per_user=1, max_wait_s=0.3)
        done: list[str] = []

        async def hold(user: str, seconds: float) -> None:
            try:
                async with slots.slot(user):
                    done.append(user)
                    await anyio.sleep(seconds)
            except Busy:
                done.append(f"{user} busy")

        async with anyio.create_task_group() as group:
            for _ in range(3):
                group.start_soon(hold, "a", 1)
            await anyio.sleep(0.05)
            with anyio.fail_after(0.1):
                async with slots.slot("b"):
                    pass
        assert done == ["a", "a busy", "a busy"]
        # Every place is free again, also after an error and after giving up.
        with pytest.raises(ValueError):
            async with slots.slot("a"):
                raise ValueError
        async with slots.slot("a") as waited, slots.slot("b"):
            assert waited < 0.1
            with pytest.raises(Busy):
                async with slots.slot("c"):
                    pass

    anyio.run(check)


@needs_db
def test_one_users_scripts_do_not_hold_up_others(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zap_kite_mcp.server.MUSE_MAX_WAIT_S", 0.5)
    h = Harness(tmp_path_factory.mktemp("slots"), muse="host")
    release, running = threading.Event(), list[str]()

    def run(user: str, *_: Any, **__: Any) -> RunResult:
        running.append(user)
        if user == mine:
            release.wait(10)
        return RunResult("", "", 0, 1, False, False)

    try:
        h.reset_db()
        mine = user_id_of(h)
        monkeypatch.setattr(h.app.runner, "run", run)
        mcps = [Mcp(h.muse, sign_in(h.muse)["access_token"]) for _ in range(3)]
        other = Mcp(h.muse, _sign_in_other(h))
        answers: list[tuple[str, bool]] = []
        with ThreadPoolExecutor(3) as pool:
            jobs = [pool.submit(m.tool, TOOL, code="x", channel="nse") for m in mcps]
            deadline = time.monotonic() + 5
            while sum(j.done() for j in jobs) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert running == [mine]
            assert not other.tool(TOOL, code="x", channel="nse")[1]
            release.set()
            answers = [j.result() for j in jobs]
        refused = [text for text, error in answers if error]
        assert len(refused) == 2
        assert all("did not start" in t and "Try again in 30 seconds." in t for t in refused)
    finally:
        release.set()
        h.stop()


def test_users_who_are_done_take_no_memory() -> None:
    async def check() -> int:
        slots = RunSlots(1, per_user=1, max_wait_s=0.01)

        async def use(user: str) -> None:
            with contextlib.suppress(Busy):
                async with slots.slot(user):
                    await anyio.sleep(0.02)

        async with anyio.create_task_group() as group:
            for i in range(100):
                group.start_soon(use, f"user-{i}")
        gc.collect()
        return len(slots._own)

    assert anyio.run(check) == 0


def test_waiting_is_measured() -> None:
    async def check() -> None:
        slots = RunSlots(1, per_user=1, max_wait_s=2)

        async def hold() -> None:
            async with slots.slot("a"):
                await anyio.sleep(0.3)

        async with anyio.create_task_group() as group:
            group.start_soon(hold)
            await anyio.sleep(0.05)
            async with slots.slot("b") as waited:
                assert 0.2 < waited < 0.6

    anyio.run(check)


@needs_db
def test_scripts_stop_after_50_seconds(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Any, Any]] = []

    def run(user: str, code: str, timeout_s: Any = None, **options: Any) -> RunResult:
        seen.append((timeout_s, options.get("max_timeout_s")))
        return RunResult('{"met": false}', "", 0, 1, False, False)

    monkeypatch.setattr(h.app.runner, "run", run)
    muse = Mcp(h.muse, sign_in(h.muse)["access_token"])
    main = Mcp(h.base, sign_in(h.base)["access_token"])
    muse.tool(TOOL, code="x", channel="kite")
    muse.tool(TOOL, code="x", channel="kite", timeout_seconds=170)
    muse.tool("create_watcher", **WRITES["create_watcher"])
    main.tool("run_python", code="x", channel="kite", timeout_seconds=170)
    main.tool("create_watcher", **WRITES["create_watcher"])
    assert seen == [(60, 50), (170, 50), (50, 50), (170, None), (None, None)]


@needs_db
@pytest.mark.skipif(sys.platform != "linux", reason="needs the Linux sandbox")
def test_the_lower_limit_is_kept(h: Harness) -> None:
    started = time.monotonic()
    code = "import time; time.sleep(20)"
    result = h.app.runner.run("u", code, 60, kind="nse", keep_files=False, max_timeout_s=1)
    assert result.timed_out and time.monotonic() - started < 10
    assert "timed out after 1s" in result.stderr and "timeout_seconds" not in result.stderr
    result = h.app.runner.run("u", code, 1, kind="nse")
    assert "pass a larger timeout_seconds (max 180)" in result.stderr


@needs_db
def test_texts_name_the_real_limit(h: Harness) -> None:
    texts = shown_texts(h)
    for where, text in texts.items():
        assert not re.search(r"\b(180|60 s)\b", text) or where == "guide reference", where
    assert f"stopped after {wording.MUSE_SCRIPT_LIMIT_S} s" in texts["guide kite, connected"]
    assert f"stopped after {wording.MUSE_SCRIPT_LIMIT_S} s" in texts["guide nse"]
