from __future__ import annotations

import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from .config import Settings
from .crypto import otp_hash
from .db import Database
from .emails import device_label, login_code
from .mail import Mailer

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
OTP_TTL_S = 600
OTP_COOLDOWN_S = 45
# The web app uses the same codes and the same limits (its lib/server/otp.ts).
OTP_MAX_ATTEMPTS = 5
OTP_MAX_PER_HOUR = 5
# The fixed code never expires, so wrong tries are counted per hour.
DEV_MAX_MISSES_PER_HOUR = 20


class IdentityError(RuntimeError):
    """A login failure whose message is safe to show on the page."""


class Identity:
    def __init__(
        self, settings: Settings, db: Database, mailer: Mailer, *, limited: bool = False
    ) -> None:
        """`limited`: refuse guessing and floods of codes (used on the extra addresses)."""
        self._settings = settings
        self._db = db
        self._mailer = mailer
        self._limited = limited
        self._dev_misses: list[float] = []
        self._dev_lock = threading.Lock()

    def _fixed_code(self, email: str) -> str:
        """The code of a test account, which is never emailed; empty for everybody else."""
        s = self._settings
        if s.dev_login_email and email == s.dev_login_email:
            return s.dev_login_code
        if self._limited and s.muse_test_email and email == s.muse_test_email:
            return s.muse_test_code
        return ""

    def request_otp(self, raw_email: str, user_agent: str = "") -> None:
        email = raw_email.strip().lower()
        if not EMAIL_RE.match(email):
            raise IdentityError("Enter a valid email address.")
        if self._fixed_code(email):
            return
        recent = self._db.one(
            "SELECT id FROM otps WHERE email = %s "
            "AND created_at > now() - make_interval(secs => %s)",
            (email, OTP_COOLDOWN_S),
        )
        if recent:
            raise IdentityError("A code was just sent. Wait a moment before requesting another.")
        sent = self._limited and self._db.one(
            "SELECT count(*) AS n FROM otps "
            "WHERE email = %s AND created_at > now() - interval '1 hour'",
            (email,),
        )
        if sent and sent["n"] >= OTP_MAX_PER_HOUR:
            raise IdentityError("Too many codes were requested. Try again in an hour.")
        code = f"{secrets.randbelow(900000) + 100000}"
        self._db.execute(
            "INSERT INTO otps (email, code_hash, expires_at) "
            "VALUES (%s, %s, now() + make_interval(secs => %s))",
            (email, otp_hash(self._settings.session_secret, code, email), OTP_TTL_S),
        )
        returning = self._db.one("SELECT id FROM users WHERE email = %s", (email,)) is not None
        at = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%H:%M") + " IST"
        mail = login_code(
            code, email=email, returning=returning, at=at, device=device_label(user_agent)
        )
        ok = self._mailer.send(email, mail)
        if not ok:
            raise IdentityError("Could not send the login code. Try again in a moment.")

    def verify_otp(self, raw_email: str, raw_code: str) -> tuple[str, str]:
        email, code = raw_email.strip().lower(), raw_code.strip()
        fixed = self._fixed_code(email)
        ok = self._check_fixed_code(code, fixed) if fixed else self._consume_code(email, code)
        if not ok:
            raise IdentityError("Invalid or expired code.")
        row = self._db.one(
            "INSERT INTO users (email) VALUES (%s) "
            "ON CONFLICT (email) DO UPDATE SET email = excluded.email RETURNING id, email",
            (email,),
        )
        assert row is not None
        return str(row["id"]), str(row["email"])

    def with_limits(self, settings: Settings | None = None) -> Identity:
        return Identity(settings or self._settings, self._db, self._mailer, limited=True)

    def _check_fixed_code(self, code: str, fixed: str) -> bool:
        with self._dev_lock:
            now = time.monotonic()
            self._dev_misses = [t for t in self._dev_misses if t > now - 3600]
            if self._limited and len(self._dev_misses) >= DEV_MAX_MISSES_PER_HOUR:
                return False
            if secrets.compare_digest(code.encode(), fixed.encode()):
                return True
            self._dev_misses.append(now)
            return False

    def _consume_code(self, email: str, code: str) -> bool:
        hashed = otp_hash(self._settings.session_secret, code, email)
        if self._limited:
            return self._consume_latest_code(email, hashed)
        return bool(
            self._db.query(
                "UPDATE otps SET consumed_at = now() WHERE email = %s AND code_hash = %s "
                "AND consumed_at IS NULL AND expires_at > now() RETURNING id",
                (email, hashed),
            )
        )

    def _consume_latest_code(self, email: str, hashed: str) -> bool:
        """Use up the latest code if it matches. A wrong try takes a share of its life instead,
        so it is dead after OTP_MAX_ATTEMPTS of them. One statement: the row lock makes
        simultaneous tries wait for each other, and each looks at `expires_at` again."""
        rows = self._db.query(
            "UPDATE otps SET "
            "consumed_at = CASE WHEN code_hash = %(hash)s THEN now() END, "
            "expires_at = CASE WHEN code_hash = %(hash)s THEN expires_at "
            "ELSE expires_at - make_interval(secs => %(penalty)s) END "
            "WHERE id = (SELECT id FROM otps WHERE email = %(email)s ORDER BY id DESC LIMIT 1) "
            "AND consumed_at IS NULL AND expires_at > now() "
            "RETURNING consumed_at IS NOT NULL AS ok",
            {
                "hash": hashed,
                "penalty": OTP_TTL_S / OTP_MAX_ATTEMPTS,
                "email": email,
            },
        )
        return bool(rows and rows[0]["ok"])

    def email_of(self, user_id: str) -> str | None:
        row = self._db.one("SELECT email FROM users WHERE id = %s", (user_id,))
        return str(row["email"]) if row else None
