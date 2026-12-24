"""Emails the team when the reviewers' test account (DEV_LOGIN_EMAIL) is not connected to Zerodha.

Zerodha ends every session at about 06:00 IST and only a person can log in again. A systemd timer
runs this a few times each morning, in its own process; it never writes to the database.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Literal

import httpx

from .broker import Broker
from .config import Settings, load_settings
from .db import Database
from .emails import test_account_reminder
from .mail import Mailer
from .pages import LOGOMARK_PATHS

log = logging.getLogger("zap_kite_mcp.test_account")

State = Literal["connected", "disconnected", "unknown"]


def recipients() -> list[str]:
    return [a.strip() for a in os.environ.get("TEST_ACCOUNT_ALERT_TO", "").split(",") if a.strip()]


def state(settings: Settings, db: Database, client: httpx.Client) -> State:
    """Asks Zerodha itself: a stored session can already have ended."""
    user = db.one("SELECT id FROM users WHERE email = %s", (settings.dev_login_email,))
    if user is None:
        return "disconnected"
    creds = Broker(settings, db).creds(str(user["id"]))
    if isinstance(creds, str):
        return "disconnected"
    try:
        r = client.get(
            f"{settings.kite_base_url}/user/profile",
            headers={
                "X-Kite-Version": "3",
                "Authorization": f"token {settings.kite_api_key}:{creds.access_token}",
            },
        )
    except httpx.HTTPError as e:
        log.warning("Zerodha did not answer: %s", type(e).__name__)
        return "unknown"
    if r.status_code == 200:
        return "connected"
    if r.status_code == 403:
        return "disconnected"
    log.warning("Zerodha answered with status %s", r.status_code)
    return "unknown"


def run(settings: Settings, db: Database, client: httpx.Client, mailer: Mailer) -> int:
    to = recipients()
    if not to or not settings.dev_login_email:
        log.info("off: TEST_ACCOUNT_ALERT_TO or DEV_LOGIN_EMAIL is empty")
        return 0
    current = state(settings, db, client)
    log.info("test account: %s", current)
    if current != "disconnected":
        return 0
    mail = test_account_reminder(settings.dev_login_email, settings.app_url, LOGOMARK_PATHS)
    sent = [mailer.send(address, mail) for address in to]
    log.info("reminders sent: %d of %d", sum(sent), len(sent))
    return 0 if all(sent) else 1


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_settings()
    db = Database(settings.database_url, max_size=1)
    try:
        with httpx.Client(timeout=15.0) as client:
            return run(settings, db, client, Mailer(settings))
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
