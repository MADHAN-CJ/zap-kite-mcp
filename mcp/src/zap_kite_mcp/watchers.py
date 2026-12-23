from __future__ import annotations

import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import psycopg

from zapkite.config import IST
from zapkite.markets import HOURS, hours_for, is_open

from .broker import Broker, Creds
from .channels import Channel, Channels, UnknownChannel
from .config import MAIN_ORIGIN, MUSE_ORIGIN, Settings
from .db import Database, Row
from .emails import session_paused, watcher_alert
from .identity import Identity
from .mail import Mailer
from .notifications import app_delivery_enabled, delete_app_records, wake_app_delivery
from .pages import LOGOMARK_PATHS
from .runner import Runner
from .wording import MAIN, MUSE

log = logging.getLogger(__name__)

INTERVAL_MIN, INTERVAL_MAX = 1, 120
EXPIRY_MIN_D, EXPIRY_MAX_D = 1, 30
ERROR_ESCALATION = 5
ACTIVE = ("ARMED", "PAUSED", "ERROR")
FINAL = ("EXPIRED", "CANCELLED")
MARKETS = tuple(HOURS)

_CURRENCY_RE = re.compile(r"\b(CDS|BCD|USDINR|EURINR|GBPINR|JPYINR)\b")
_NFO_RE = re.compile(
    r"\bNFO\b|\boption_chain\(|\bnearest_expiry\(|\bfind_option_contracts\(|\bfutures_list\(|"
    r"\bcontinuous_futures\(|"
    r"\b[A-Z&-]+\d{2}[A-Z0-9]{1,5}\d*(CE|PE|FUT)\b"
)
_MCX_RE = re.compile(
    r"\bMCX\b|\b(GOLD|SILVER|CRUDEOIL|NATURALGAS|COPPER|ZINC|ALUMINIUM|NICKEL|LEAD)\b"
)

BROKER_REASONS = {
    "not_connected": (
        "Zerodha is not connected. Log in to Zerodha in the /markets app, then resume."
    ),
    "token_expired": (
        "The Zerodha session expired. Log in again in the /markets app; "
        "watchers resume automatically."
    ),
    "disconnected": "Zerodha is disconnected. Log in again in the /markets app, then resume.",
}


def keeps_files(origin: str) -> bool:
    return origin != MUSE_ORIGIN


class ChangeRefused(ValueError):
    """The user's change to a watcher was not made; the message says why."""


# What the user may do to a watcher, from which states, and the columns it sets. The website
# has the same rules (slash-kite-eve-agent, lib/server/watches.ts); keep the two equal.
CHANGES: dict[str, tuple[tuple[str, ...], dict[str, Any]]] = {
    "pause": (
        ("ARMED",),
        {"status": "PAUSED", "paused_by": "user", "status_reason": None},
    ),
    "resume": (
        ("PAUSED", "ERROR"),
        {
            "status": "ARMED",
            "paused_by": None,
            "status_reason": None,
            "error_count": 0,
            "last_error": None,
        },
    ),
    "cancel": (ACTIVE, {"status": "CANCELLED", "paused_by": None}),
}


KITE_EXCHANGES = frozenset({"NSE", "BSE", "NFO", "BFO", "CDS", "MCX"})


def trade_query(symbol: str, market: str) -> str:
    """Query string of the web app's "Trade on Kite" deep link, pre-filled for a watcher.

    Watcher symbols are often Kite quote keys (``NSE:GOLDBEES``); the prefix wins over market.
    """
    exchange = market.upper() if market.upper() in KITE_EXCHANGES else "NSE"
    tradingsymbol = symbol.strip().upper()
    head, sep, rest = tradingsymbol.partition(":")
    if sep and head in KITE_EXCHANGES:
        exchange, tradingsymbol = head, rest
    return urlencode({"trade": "1", "exchange": exchange, "tradingsymbol": tradingsymbol})


def infer_market(script: str, market: str | None) -> str:
    if market and market.strip().lower() != "auto":
        m = market.strip().upper()
        if m not in MARKETS:
            raise ValueError(f"market must be one of {', '.join(MARKETS)} or auto")
        return m
    if _MCX_RE.search(script):
        return "MCX"
    if _CURRENCY_RE.search(script):
        return "CDS"
    if _NFO_RE.search(script):
        return "NFO"  # option/future scripts follow derivatives hours (to 15:45), not cash hours
    return "NSE"


def hours_text(market: str) -> str:
    start, end = hours_for(market)
    return f"{start.strftime('%H:%M')}-{end.strftime('%H:%M')} IST, Mon-Fri"


def parse_result(output: str) -> dict[str, Any]:
    """The last non-empty printed line must be {"met": bool, "value"?: ..., "detail"?: ...}."""
    lines = [ln for ln in (output or "").strip().splitlines() if ln.strip()]
    if not lines:
        return {
            "ok": False,
            "error": "script printed nothing; it must end by printing the JSON result",
        }
    last = lines[-1].strip()
    try:
        data = json.loads(last)
    except ValueError:
        return {"ok": False, "error": f"last printed line is not JSON: {last[:200]}"}
    if not isinstance(data, dict) or not isinstance(data.get("met"), bool):
        return {
            "ok": False,
            "error": f'JSON result must be an object with a boolean "met": {last[:200]}',
        }
    value = data.get("value")
    if value is not None and not isinstance(value, int | float | str):
        value = str(value)
    detail = data.get("detail")
    return {
        "ok": True,
        "met": data["met"],
        "value": value,
        "detail": None if detail is None else str(detail),
    }


def apply_check(baseline_done: bool, latched: bool, met: bool) -> tuple[bool, bool]:
    """Edge semantics → (fired, latched). The first check only records a baseline."""
    if not baseline_done:
        return False, met
    if not met:
        return False, False
    if latched:
        return False, True
    return True, True


def _now() -> datetime:
    return datetime.now(UTC)


class Watchers:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        broker: Broker,
        runner: Runner,
        mailer: Mailer,
        identity: Identity,
        channels: Channels,
        sessions: Any | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._broker = broker
        self._channels = channels
        self._runner = runner
        self._mailer = mailer
        self._identity = identity
        self._sessions = sessions  # zap_kite_mcp.sessions.MarketSessions; None = built-in hours
        self._app_delivery = False

    def _is_open(self, market: str) -> bool:
        return self._sessions.is_open(market) if self._sessions is not None else is_open(market)

    def _hours_text(self, market: str) -> str:
        return (
            self._sessions.hours_text(market) if self._sessions is not None else hours_text(market)
        )

    @property
    def page_url(self) -> str:
        return self._settings.app_url

    def trade_url(self, symbol: str, market: str) -> str:
        return f"{self.page_url.rstrip('/')}/?{trade_query(symbol, market)}"

    def _update(self, wid: str, **fields: Any) -> None:
        cols = ", ".join(f"{k} = %s" for k in fields)
        self._db.execute(
            f"UPDATE watchers SET {cols}, updated_at = now() WHERE id = %s", (*fields.values(), wid)
        )

    def create(
        self,
        user_id: str,
        symbol: str,
        label: str,
        script: str,
        check_every_minutes: int = 1,
        expires_in_days: int = 30,
        market: str = "auto",
        channel: str = "kite",
        origin: str = MAIN_ORIGIN,
    ) -> dict[str, Any] | str:
        w = MUSE if origin == MUSE_ORIGIN else MAIN
        symbol = symbol.strip().upper()[:40]
        label = " ".join(label.split())[:140]
        if not symbol or not label or not script.strip():
            return "symbol, label and script are all required."
        if not INTERVAL_MIN <= check_every_minutes <= INTERVAL_MAX:
            return f"check_every_minutes must be between {INTERVAL_MIN} and {INTERVAL_MAX}."
        if not EXPIRY_MIN_D <= expires_in_days <= EXPIRY_MAX_D:
            return f"expires_in_days must be between {EXPIRY_MIN_D} and {EXPIRY_MAX_D}."
        try:
            source = self._channels.get(channel)
        except UnknownChannel:
            asked = f"Unknown channel {channel!r}." if channel.strip() else "`channel` is required."
            return f"{asked} {self._channels.summary(user_id)} Pass one of these ids as `channel`."
        try:
            mkt = infer_market(script, market)
        except ValueError as e:
            return str(e)
        if mkt not in source.markets:
            return (
                f'The "{source.id}" data source covers {", ".join(source.markets)} only, and this '
                f"watcher follows {mkt} hours. Pass market explicitly, or use a data source that "
                f"covers {mkt}. {self._channels.summary(user_id)}"
            )
        reason = self._channels.blocked(source, user_id)
        if reason is not None:
            return BROKER_REASONS[reason]
        armed = self._db.one(
            "SELECT count(*) AS n FROM watchers WHERE user_id = %s AND status = 'ARMED'", (user_id,)
        )
        limit = self._settings.watchers_max_armed
        if armed and int(armed["n"]) >= limit:
            return w.watcher_limit.replace("{limit}", str(limit)).replace("{page}", self.page_url)
        result = self._runner.run(
            user_id,
            script,
            w.script_limit_s,
            kind=source.id,
            keep_files=keeps_files(origin),
            max_timeout_s=w.script_limit_s,
        )
        res = parse_result(result.stdout)
        if not res["ok"]:
            return (
                f"{w.watcher_refused} "
                f"({res['error']}). Fix the script and call create_watcher again. Output:\n\n"
                f"{result.text()[:2000]}"
            )
        wid = secrets.token_hex(8)
        expires = _now() + timedelta(days=expires_in_days)
        self._db.execute(
            "INSERT INTO watchers (id, user_id, symbol, label, script, market, channel, origin, "
            "check_every_s, status, baseline_done, latched, last_met, last_value, last_detail, "
            "last_checked_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ARMED', true, %s, %s, %s, %s, now(), %s)",
            (
                wid,
                user_id,
                symbol,
                label,
                script,
                mkt,
                source.id,
                origin,
                check_every_minutes * 60,
                res["met"],
                res["met"],
                None if res["value"] is None else str(res["value"]),
                res["detail"],
                expires,
            ),
        )
        note = w.watcher_created
        if res["met"]:
            note += f" {w.watcher_already_met}"
        return {
            "id": wid,
            "status": "ARMED",
            "symbol": symbol,
            "label": label,
            "checkEveryMinutes": check_every_minutes,
            "channel": source.id,
            "dataTiming": source.timing,
            "market": mkt,
            "hours": f"{mkt} {self._hours_text(mkt)}",
            "expiresAt": expires.date().isoformat(),
            "dryRun": {"met": res["met"], "value": res["value"], "detail": res["detail"]},
            "alreadyMet": res["met"],
            "pageUrl": self.page_url,
            "note": note,
        }

    def rows_for(self, user_id: str) -> list[Row]:
        return self._db.query(
            "SELECT * FROM watchers WHERE user_id = %s ORDER BY created_at DESC", (user_id,)
        )

    def fires_for(self, wid: str, limit: int = 3) -> list[Row]:
        return self._db.query(
            "SELECT fired_at, value, detail FROM watcher_fires WHERE watcher_id = %s "
            "ORDER BY fired_at DESC LIMIT %s",
            (wid, limit),
        )

    def list_for(self, user_id: str) -> list[dict[str, Any]]:
        return [self._summary(r) for r in self.rows_for(user_id)]

    def _summary(self, r: Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "symbol": r["symbol"],
            "label": r["label"],
            "status": r["status"],
            "statusReason": r["status_reason"],
            "pausedBy": r["paused_by"],
            "channel": r["channel"],
            "market": r["market"],
            "checkEveryMinutes": r["check_every_s"] // 60,
            "lastCheckedAt": _iso(r["last_checked_at"]),
            "lastValue": r["last_value"],
            "lastDetail": r["last_detail"],
            "lastError": r["last_error"],
            "alertCount": r["fired_count"],
            "lastAlertAt": _iso(r["last_fired_at"]),
            "expiresAt": _iso(r["expires_at"]),
            "recentAlerts": [
                {"at": _iso(f["fired_at"]), "value": f["value"], "detail": f["detail"]}
                for f in self.fires_for(r["id"])
            ],
        }

    def change(self, user_id: str, wid: str, action: str) -> tuple[dict[str, Any], str | None]:
        """Pause, resume or cancel one of the user's watchers: its new state and a note."""
        allowed, fields = CHANGES[action]
        row = self._db.one(
            "SELECT status FROM watchers WHERE id = %s AND user_id = %s", (wid.strip(), user_id)
        )
        if row is None:
            raise ChangeRefused("No alert with this id. list_watchers shows the user's alerts.")
        status = str(row["status"])
        if status not in allowed:
            final = " It has ended for good; create a new alert instead." if status in FINAL else ""
            raise ChangeRefused(f"This alert is {status}, so it cannot be {_DONE[action]}.{final}")
        # Guarded on the status just read, so a change made elsewhere meanwhile is not overwritten.
        cols = ", ".join(f"{k} = %s" for k in fields)
        updated = self._db.one(
            f"UPDATE watchers SET {cols}, updated_at = now() "
            "WHERE id = %s AND user_id = %s AND status = %s RETURNING *",
            (*fields.values(), wid.strip(), user_id, status),
        )
        if updated is None:
            raise ChangeRefused(
                "The alert was changed somewhere else just now, so nothing was done. Look at "
                "list_watchers and ask the user again if needed."
            )
        note = None
        source = self._channel_of(updated)
        if action == "resume" and source is not None:
            reason = self._channels.blocked(source, user_id)
            if reason is not None:
                note = f"The alert cannot run yet. {BROKER_REASONS[reason]}"
        return self._summary(updated), note

    def delete_disconnected(self, user_id: str | None = None) -> int:
        """Delete what was made on the second address by users who have no login there any more:
        the watchers with their emails and history. A login ends when the user disconnects or
        does not renew it in time (oauth.REFRESH_TTL_S)."""
        gone = (
            "origin = %s AND (%s::uuid IS NULL OR user_id = %s::uuid) AND NOT EXISTS ("
            "SELECT 1 FROM oauth_tokens t WHERE t.kind = 'refresh' AND NOT t.revoked "
            "AND t.expires_at > now() AND t.data->>'origin' = %s "
            "AND t.data->>'subject' = watchers.user_id::text)"
        )
        params = (MUSE_ORIGIN, user_id, user_id, MUSE_ORIGIN)
        # On its own first: no more emails, even if deleting fails and has to be repeated.
        self._db.execute(
            "UPDATE watchers SET status = 'CANCELLED', paused_by = NULL, updated_at = now() "
            f"WHERE status = ANY(%s) AND {gone}",
            (list(ACTIVE), *params),
        )
        with self._db.connection() as conn, conn.transaction():
            rows = conn.execute(
                f"DELETE FROM watchers WHERE {gone} RETURNING id", params
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            if ids:
                delete_app_records(conn, ids)
        if ids:
            log.info("deleted %d watchers of disconnected users", len(ids))
        return len(ids)

    def pause_for_broker(self, user_id: str, reason: str) -> int:
        """Pause the watchers that need the broker session; other data sources keep running."""
        return self._db.execute(
            "UPDATE watchers SET status = 'PAUSED', paused_by = 'broker', status_reason = %s, "
            "updated_at = now() WHERE user_id = %s AND status = 'ARMED' AND channel = ANY(%s)",
            (reason, user_id, self._channels.broker_ids()),
        )

    def _channel_of(self, row: Row) -> Channel | None:
        try:
            return self._channels.get(str(row["channel"]))
        except UnknownChannel:
            return None

    def resume_after_reconnect(self, user_id: str) -> int:
        return self._db.execute(
            "UPDATE watchers SET status = 'ARMED', paused_by = NULL, status_reason = NULL, "
            "error_count = 0, updated_at = now() "
            "WHERE user_id = %s AND status = 'PAUSED' AND paused_by = 'broker' "
            "AND expires_at > now()",
            (user_id,),
        )

    def sweep(self, force: bool = False, min_gap_minutes: int | None = None) -> dict[str, Any]:
        """One sweeper tick: retry unsent emails, expire, run due checks per user, mail expiries."""
        try:
            self.delete_disconnected()
        except psycopg.Error as e:
            log.error("data of disconnected users not deleted, trying again: %s", e)
        self._app_delivery = app_delivery_enabled(self._db)
        open_markets = {m for m in MARKETS if self._is_open(m)}
        report: dict[str, Any] = {
            "ranAt": _now().isoformat(timespec="seconds"),
            "marketsOpen": sorted(open_markets),
            "expired": 0,
            "checked": 0,
            "fired": 0,
            "deferred": 0,
            "errored": 0,
            "pausedByBroker": 0,
            "expiryMails": 0,
            "emailRetries": 0,
            "notes": [],
        }
        if not self._app_delivery:
            self._notify_expired_sessions(report)
            self._retry_unsent(report)
        self._db.execute("DELETE FROM otps WHERE expires_at < now() - interval '7 days'")
        try:
            self._runner.prune_scripts()
        except OSError as e:
            log.warning("script retention sweep failed: %s", e)
        report["expired"] = self._db.execute(
            "UPDATE watchers SET status = 'EXPIRED', paused_by = NULL, updated_at = now() "
            "WHERE status IN ('ARMED', 'PAUSED') AND expires_at < now()"
        )
        due = self._db.query(
            "SELECT * FROM watchers WHERE status = 'ARMED' AND (last_checked_at IS NULL OR "
            "last_checked_at <= now() - make_interval(secs => check_every_s)) "
            "ORDER BY user_id, created_at"
        )
        by_user: dict[str, list[Row]] = {}
        for r in due:
            if not force and r["market"] not in open_markets:
                continue
            by_user.setdefault(str(r["user_id"]), []).append(r)
        gap = min_gap_minutes if force and min_gap_minutes is not None else None
        gap_s = (gap if gap is not None else self._settings.watchers_min_gap_minutes) * 60
        for user_id, rows in by_user.items():
            try:
                self._sweep_user(user_id, rows, gap_s, report)
            except Exception as e:
                log.exception("sweep failed for user %s", user_id)
                report["notes"].append(f"user {user_id}: {e}")
        if self._app_delivery:
            wake_app_delivery()
        return report

    def _notify_expired_sessions(self, report: dict[str, Any]) -> None:
        for user_id, email in self._broker.users_to_notify_of_expiry():
            if self._mailer.send(email, session_paused(self.page_url, LOGOMARK_PATHS)):
                self._broker.record_expiry_mail(user_id)
                report["expiryMails"] += 1

    def _retry_unsent(self, report: dict[str, Any]) -> None:
        unsent = self._db.query(
            "SELECT f.id, f.value, f.detail, w.id AS wid, w.user_id FROM watcher_fires f "
            "JOIN watchers w ON w.id = f.watcher_id WHERE NOT f.emailed "
            "ORDER BY f.fired_at LIMIT 20"
        )
        for f in unsent:
            row = self._db.one("SELECT * FROM watchers WHERE id = %s", (f["wid"],))
            if row and self._mail_fire(row, f["value"], f["detail"]):
                self._db.execute(
                    "UPDATE watcher_fires SET emailed = true WHERE id = %s", (f["id"],)
                )
                report["emailRetries"] += 1

    def _mail_fire(self, row: Row, value: Any, detail: str | None) -> bool:
        if self._app_delivery:
            # The fire insert queued this mail transactionally in eve.notification_jobs.
            # Only the app worker marks watcher_fires.emailed after provider acceptance.
            return False
        email = self._identity.email_of(str(row["user_id"]))
        if not email:
            return False
        checked_at = _now().astimezone(IST).strftime("%d %b %Y, %H:%M IST")
        source = self._channel_of(row)
        if source is not None and source.timing != "live":
            checked_at += f" (data {source.timing})"
        mail = watcher_alert(
            str(row["symbol"]),
            str(row["label"]),
            None if value is None else str(value),
            detail,
            checked_at,
            self.page_url,
            LOGOMARK_PATHS,
            trade_url=self.trade_url(str(row["symbol"]), str(row["market"])),
        )
        return self._mailer.send(email, mail)

    def _sweep_user(
        self, user_id: str, rows: list[Row], gap_s: int, report: dict[str, Any]
    ) -> None:
        sources = {str(row["id"]): self._channel_of(row) for row in rows}
        broker_down = False
        if any(source is not None and source.needs_broker for source in sources.values()):
            creds = self._broker.creds(user_id)
            if not isinstance(creds, Creds):
                report["pausedByBroker"] += self.pause_for_broker(user_id, BROKER_REASONS[creds])
                broker_down = True
        for row in rows:
            source = sources[str(row["id"])]
            if source is None:
                report["notes"].append(
                    f"watcher {row['id']}: data source {row['channel']!r} is off"
                )
                continue
            if source.needs_broker and broker_down:
                continue
            if row["last_fired_at"] and (_now() - row["last_fired_at"]).total_seconds() < gap_s:
                report["deferred"] += 1
                continue
            result = self._runner.run(
                user_id,
                str(row["script"]),
                kind=source.id,
                keep_files=keeps_files(str(row["origin"])),
            )
            if source.needs_broker and not isinstance(self._broker.creds(user_id), Creds):
                report["pausedByBroker"] += self.pause_for_broker(
                    user_id, BROKER_REASONS["token_expired"]
                )
                broker_down = True
                continue
            report["checked"] += 1
            now = self._db.one("SELECT status FROM watchers WHERE id = %s", (row["id"],))
            if now is None or now["status"] != "ARMED":
                continue  # the user paused or cancelled it while the check was running
            res = parse_result(result.stdout)
            if not res["ok"]:
                error = f"{res['error']}; {result.stderr.strip()[-300:]}".strip("; ")
                count = int(row["error_count"]) + 1
                if count >= ERROR_ESCALATION:
                    report["errored"] += self._db.execute(
                        "UPDATE watchers SET status = 'ERROR', status_reason = %s, "
                        "last_error = %s, error_count = %s, last_checked_at = now(), "
                        "updated_at = now() WHERE id = %s AND status = 'ARMED'",
                        (
                            f"Check failed {count} times in a row. Last error: {error}",
                            error,
                            count,
                            row["id"],
                        ),
                    )
                else:
                    self._update(
                        row["id"], last_error=error, error_count=count, last_checked_at=_now()
                    )
                continue
            fired, latched = apply_check(
                bool(row["baseline_done"]), bool(row["latched"]), res["met"]
            )
            fields: dict[str, Any] = {
                "baseline_done": True,
                "latched": latched,
                "last_met": res["met"],
                "last_value": None if res["value"] is None else str(res["value"]),
                "last_detail": res["detail"],
                "last_error": None,
                "error_count": 0,
                "last_checked_at": _now(),
            }
            if fired:
                fire_id = secrets.token_hex(12)
                self._db.execute(
                    "INSERT INTO watcher_fires (id, watcher_id, value, detail) "
                    "VALUES (%s, %s, %s, %s)",
                    (fire_id, row["id"], fields["last_value"], res["detail"]),
                )
                if self._mail_fire(row, res["value"], res["detail"]):
                    self._db.execute(
                        "UPDATE watcher_fires SET emailed = true WHERE id = %s", (fire_id,)
                    )
                fields["last_fired_at"] = _now()
                fields["fired_count"] = int(row["fired_count"]) + 1
                report["fired"] += 1
            self._update(row["id"], **fields)


_DONE = {"pause": "paused", "resume": "resumed", "cancel": "cancelled"}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None
