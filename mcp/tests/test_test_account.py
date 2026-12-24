"""The reminder for the reviewers' test account."""

from __future__ import annotations

import dataclasses
import secrets
from typing import Any

import httpx
import pytest

from zap_kite_mcp import test_account
from zap_kite_mcp.config import Settings, load_settings
from zap_kite_mcp.crypto import encrypt
from zap_kite_mcp.mail import Mailer

ACCOUNT = "reviewer@example.com"
TOKEN = "kite-access-token-value"


class FakeDb:
    def __init__(self, user: bool, connection: dict[str, Any] | None) -> None:
        self.user, self.connection, self.asked_for = user, connection, ""

    def one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        assert sql.startswith("SELECT"), "the check must only read"
        if "FROM users" in sql:
            self.asked_for = params[0]
            return {"id": "u1"} if self.user else None
        return self.connection


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    for key, value in {
        "DATABASE_URL": "postgresql://unused/db",
        "KITE_API_KEY": "key",
        "KITE_API_SECRET": "secret",
        "SESSION_SECRET": secrets.token_hex(32),
        "CREDS_ENCRYPTION_KEY": secrets.token_hex(32),
        "DEV_LOGIN_EMAIL": ACCOUNT,
        "DEV_LOGIN_CODE": "987654",
        "RESEND_API_KEY": "",
        "TEST_ACCOUNT_ALERT_TO": "a@example.com, b@example.com",
    }.items():
        monkeypatch.setenv(key, value)
    return load_settings()


def check(
    settings: Settings,
    *,
    status: int = 200,
    user: bool = True,
    row: str = "active",
    down: bool = False,
) -> tuple[int, Mailer, list[httpx.Request], FakeDb]:
    calls: list[httpx.Request] = []

    def kite(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if down:
            raise httpx.ConnectError("down")
        return httpx.Response(status, json={})

    enc = encrypt(settings.creds_encryption_key, TOKEN) if row == "active" else None
    db = FakeDb(
        user,
        {"kite_user_id": "AB1234", "access_token_enc": enc, "status": row} if row else None,
    )
    mailer = Mailer(settings)
    with httpx.Client(transport=httpx.MockTransport(kite)) as client:
        code = test_account.run(settings, db, client, mailer)  # type: ignore[arg-type]
    return code, mailer, calls, db


def test_connected_account_sends_nothing(settings: Settings) -> None:
    code, mailer, calls, db = check(settings)
    assert (code, mailer.sent, db.asked_for) == (0, [], ACCOUNT)
    assert calls[0].url.path == "/user/profile"
    assert calls[0].headers["authorization"] == f"token key:{TOKEN}"


@pytest.mark.parametrize(
    "case", [{"status": 403}, {"row": "token_expired"}, {"row": ""}, {"user": False}]
)
def test_not_connected_reminds_everyone(settings: Settings, case: dict[str, Any]) -> None:
    code, mailer, _, _ = check(settings, **case)
    assert code == 0
    assert [m["to"] for m in mailer.sent] == ["a@example.com", "b@example.com"]
    for body in (mailer.sent[0]["text"], mailer.sent[0]["html"]):
        assert ACCOUNT in body
        assert "987654" not in body and TOKEN not in body


@pytest.mark.parametrize("case", [{"status": 500}, {"status": 429}, {"down": True}])
def test_zerodha_trouble_is_not_reported_as_disconnected(
    settings: Settings, case: dict[str, Any]
) -> None:
    code, mailer, _, _ = check(settings, **case)
    assert (code, mailer.sent) == (0, [])


def test_off_without_recipients(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_ACCOUNT_ALERT_TO", "")
    code, mailer, calls, _ = check(settings, status=403)
    assert (code, mailer.sent, calls) == (0, [], [])


def test_failed_email_fails_the_job(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Mailer, "send", lambda *_: False)
    assert check(dataclasses.replace(settings), status=403)[0] == 1
