"""The public documentation page of the extra addresses (Muse, Claude).

Names, texts, inputs, labels, permissions and limits come from the running server. Written here
is only what the tool definitions do not say: the outputs, what a call changes, and the errors.
`tests/test_docs.py` compares that part with the real answers.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from mcp.types import Tool

from zapkite.ratelimit import LIMITS as KITE_LIMITS

from . import pages
from .channels import Channel, broker_message
from .config import MAX_REQUEST_BYTES, MUSE_ALERTS_SCOPE, MUSE_READ_SCOPE, Settings
from .oauth import ACCESS_TTL_S, REFRESH_TTL_S
from .runner import RUN_KEEP_S
from .sandbox import MEMORY_BYTES, TEMP_WORKSPACE_BYTES
from .watchers import (
    ERROR_ESCALATION,
    EXPIRY_MAX_D,
    EXPIRY_MIN_D,
    INTERVAL_MAX,
    INTERVAL_MIN,
)
from .wording import Wording

SUPPORT_EMAIL, PRIVACY_EMAIL = "support@slash.markets", "privacy@slash.markets"
SECURITY_NAME, SECURITY_EMAIL = "Madhan", "madhan@revise.network"
LEGAL_PAGES = {"terms": "Terms", "privacy": "Privacy policy", "support": "Support"}

READ, WRITE, SENSITIVE = "Read", "Write", "Sensitive write"
LABELS = {
    READ: "Looks something up. Changes nothing.",
    WRITE: "Changes one of the user's alerts in a way the user can undo.",
    SENSITIVE: "Starts sending emails, or ends an alert for good.",
}


def label(tool: Tool) -> str:
    hints = tool.annotations
    if hints is not None and hints.read_only_hint:
        return READ
    if hints is not None and hints.destructive_hint is False and hints.open_world_hint is False:
        return WRITE
    return SENSITIVE


@dataclass(frozen=True)
class ToolNotes:
    """What a tool gives back and what it changes. `fields` are the outputs by name; a tool
    without them answers with plain text."""

    returns: str
    effect: str
    fields: dict[str, str] = field(default_factory=dict)


NO_EFFECT = "None."
_ALERT = "The alert after the change, with the fields listed under “An alert”."
_PAGE = "Address of the page where the user can see and change the alerts."

NOTES: dict[str, ToolNotes] = {
    "list_data_channels": ToolNotes(
        returns="The data sources, in two lists.",
        effect=NO_EFFECT,
        fields={
            "channels": (
                "Sources this user can use now. Each has `id`, `name`, `status`, `timing` (live "
                "or how delayed), `accountData` (whether it holds the user's own account), "
                "`covers` and `library`."
            ),
            "unavailable": (
                "Sources that need a Zerodha login first. Each has `id`, `name`, `reason`, "
                "`message`, `connectUrl` and `covers`."
            ),
            "choosing": "How to pick a source.",
            "next": "What to call next.",
        },
    ),
    "get_data_source_guide": ToolNotes(
        returns=(
            "Text: how to write a script for this source, with examples and every function of "
            "its library."
        ),
        effect=NO_EFFECT,
    ),
    "analyze_markets": ToolNotes(
        returns=(
            "Text in up to four parts: the exit code and duration, whether each market is open "
            "(`--- market ---`), what the script printed (`--- stdout ---`) and its error output "
            "(`--- stderr ---`), if any."
        ),
        effect=(
            "None. The script reads through a gateway that accepts read requests only. Its "
            "folder is deleted when it ends."
        ),
    ),
    "auth_status": ToolNotes(
        returns="Who is signed in and the state of the Zerodha session.",
        effect=NO_EFFECT,
        fields={
            "signedIn": "Whether the user is signed in to /markets.",
            "email": "The user's /markets email address.",
            "broker": (
                "State of the Zerodha session: `active`, `token_expired`, `disconnected` or "
                "`not_connected`."
            ),
            "kiteUserId": "The user's Zerodha client id.",
            "sessionExpiresAt": "When the Zerodha session ends.",
            "appUrl": "Address of the /markets app, where the user logs in to Zerodha.",
            "message": "What the user has to do when the session is not active, otherwise empty.",
        },
    ),
    "create_watcher": ToolNotes(
        returns="The new alert, or the reason why none was created.",
        effect=(
            "Stores an alert, runs its script once straight away and then on its schedule, and "
            "sends emails to the user's own /markets address. It cannot send to any other "
            "address."
        ),
        fields={
            "created": "Whether the alert was created.",
            "error": "Why it was not created, otherwise empty.",
            "watcher": (
                "The new alert: `id`, `status`, `symbol`, `label`, `checkEveryMinutes`, "
                "`channel`, `dataTiming`, `market`, `hours`, `expiresAt`, `dryRun` (result of "
                "the first run), `alreadyMet`, `pageUrl` and `note`."
            ),
        },
    ),
    "list_watchers": ToolNotes(
        returns="Every alert of the user, newest first.",
        effect=NO_EFFECT,
        fields={
            "watchers": "The alerts, with the fields listed under “An alert”.",
            "pageUrl": _PAGE,
            "managing": "How the alerts can be changed.",
        },
    ),
    "pause_watcher": ToolNotes(
        returns="The changed alert.",
        effect="Stops the checks and emails of one alert until it is resumed.",
        fields={
            "watcher": _ALERT,
            "note": "Always empty for this tool.",
            "pageUrl": _PAGE,
        },
    ),
    "resume_watcher": ToolNotes(
        returns="The changed alert.",
        effect="Starts the checks and emails of one alert again.",
        fields={
            "watcher": _ALERT,
            "note": "Says so when the alert still needs a Zerodha login, otherwise empty.",
            "pageUrl": _PAGE,
        },
    ),
    "cancel_watcher": ToolNotes(
        returns="The changed alert.",
        effect="Ends one alert for good. It cannot be started again.",
        fields={
            "watcher": _ALERT,
            "note": "Always empty for this tool.",
            "pageUrl": _PAGE,
        },
    ),
}

ALERT_FIELDS = {
    "id": "Id of the alert, needed to pause, resume or cancel it.",
    "symbol": "The instrument it is about.",
    "label": "The condition in plain words.",
    "status": "See “Alert states”.",
    "statusReason": "Why it is paused or stopped, when we paused or stopped it.",
    "pausedBy": "`user`, or `broker` when the Zerodha session ended.",
    "channel": "The data source it uses.",
    "market": "The market whose trading hours it follows.",
    "checkEveryMinutes": "Minutes between checks.",
    "lastCheckedAt": "Time of the last check.",
    "lastValue": "Value at the last check.",
    "lastDetail": "Note from the last check.",
    "lastError": "Error of the last check, if it failed.",
    "alertCount": "How many times the condition has become true.",
    "lastAlertAt": "When that last happened.",
    "expiresAt": "When the alert ends.",
    "recentAlerts": "The last three times, each with `at`, `value` and `detail`.",
}

ALERT_STATES = {
    "ARMED": "Running. It is checked on its schedule.",
    "PAUSED": (
        "Not checked. Either the user paused it, or the Zerodha session ended; then it continues "
        "by itself after the next login."
    ),
    "ERROR": f"Stopped after {ERROR_ESCALATION} failed checks in a row. It can be resumed.",
    "EXPIRED": "Reached its end date. It cannot be started again.",
    "CANCELLED": "Cancelled by the user. It cannot be started again.",
}

SESSION_STATES = {
    "active": "Zerodha data can be read.",
    "token_expired": "Zerodha ends every session each morning. The user logs in again.",
    "disconnected": "The user disconnected Zerodha on the /markets website.",
    "not_connected": "The user has never connected Zerodha. NSE market data works without it.",
}

_STYLE = """<style>
  main { max-width: 52rem; margin: 6vh auto 10vh; }
  h2 { font-family: "Libre Baskerville", Georgia, serif; font-weight: 500; font-size: 1.35rem;
       letter-spacing: -.02em; margin: 3rem 0 .6rem; }
  h3 { font-size: 1.1rem; font-weight: 600; margin: 2.4rem 0 .2rem; padding-top: 1.4rem;
       border-top: 1px solid var(--border); }
  h4 { font-size: .95rem; font-weight: 600; margin: 1.2rem 0 .3rem; }
  a { color: var(--positive); }
  code { font: .88em/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; background: var(--surface);
         padding: .1em .35em; border-radius: 5px; overflow-wrap: anywhere; }
  .table { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: .93rem; line-height: 1.5; }
  th, td { text-align: left; vertical-align: top; padding: .55rem .9rem .55rem 0;
           border-bottom: 1px solid var(--border); }
  td:first-child code { white-space: nowrap; }
  th { font-weight: 600; color: var(--muted); }
  .tag { display: inline-block; font-size: .8rem; font-weight: 500; padding: .1rem .65rem;
         border-radius: 999px; white-space: nowrap; background: var(--positive-surface);
         color: var(--positive); }
  .tag.write { background: #fbf1c4; color: #5c4a00; }
  .tag.sensitive { background: var(--negative-surface); color: var(--negative); }
</style>"""
_URL = re.compile(r"(https?://[^\s<]*[^\s<.,)])")
_MARK = {READ: "", WRITE: " write", SENSITIVE: " sensitive"}


def _inline(text: str) -> str:
    """Escaped text with `code` and links; an address marked as code is not a link."""
    out = html.escape(text).split("`")
    for i, part in enumerate(out):
        out[i] = f"<code>{part}</code>" if i % 2 else _URL.sub(r'<a href="\1">\1</a>', part)
    return "".join(out)


def _prose(text: str) -> str:
    """Tool texts use blank lines between paragraphs and `- ` for lists."""
    out: list[str] = []
    for block in text.strip().split("\n\n"):
        lines = block.split("\n")
        items = [line[2:] for line in lines if line.startswith("- ")]
        rest = " ".join(line for line in lines if not line.startswith("- "))
        if rest:
            out.append(f"<p>{_inline(rest)}</p>")
        if items:
            out.append(_bullets(items))
    return "".join(out)


def _bullets(items: Iterable[str]) -> str:
    return "<ul>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + "</ul>"


def _table(head: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    """Cells are HTML already."""
    top = "".join(f"<th>{html.escape(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return f'<div class="table"><table><tr>{top}</tr>{body}</table></div>'


def _names(entries: dict[str, str]) -> list[tuple[str, str]]:
    return [(f"<code>{html.escape(k)}</code>", _inline(v)) for k, v in entries.items()]


def _tag(tool: Tool) -> str:
    text = label(tool)
    return f'<span class="tag{_MARK[text]}">{text}</span>'


def _scopes(tool: Tool) -> list[str]:
    schemes: list[dict[str, Any]] = (tool.meta or {}).get("securitySchemes", [])
    return [scope for scheme in schemes for scope in scheme.get("scopes", [])]


def _input_rows(tool: Tool) -> list[tuple[str, ...]]:
    required = tool.input_schema.get("required", [])
    rows: list[tuple[str, ...]] = []
    for name, spec in tool.input_schema.get("properties", {}).items():
        kind = html.escape(str(spec["type"]))
        if spec.get("enum"):
            kind += ": " + ", ".join(f"<code>{html.escape(v)}</code>" for v in spec["enum"])
        need = "Yes"
        if name not in required:
            default = json.dumps(spec.get("default"))
            need = f"No, default <code>{html.escape(default)}</code>"
        rows.append(
            (f"<code>{html.escape(name)}</code>", kind, need, _inline(spec.get("description", "")))
        )
    return rows


def _tool(tool: Tool) -> str:
    notes = NOTES[tool.name]
    inputs = _input_rows(tool)
    parts = [
        f'<h3 id="{tool.name}">{html.escape(tool.title or tool.name)} {_tag(tool)}</h3>',
        f"<p><code>{tool.name}</code> · needs {_codes(_scopes(tool))}</p>",
        _prose(tool.description or ""),
        "<h4>Inputs</h4>",
        _table(("Name", "Type", "Required", "Meaning"), inputs) if inputs else "<p>None.</p>",
        "<h4>Output</h4>",
        f"<p>{_inline(notes.returns)}</p>",
        _table(("Field", "Meaning"), _names(notes.fields)) if notes.fields else "",
        "<h4>What it changes</h4>",
        f"<p>{_inline(notes.effect)}</p>",
    ]
    return "".join(parts)


def _codes(names: Iterable[str]) -> str:
    return " and ".join(f"<code>{html.escape(n)}</code>" for n in names)


def _setup(s: Settings, w: Wording, address: str) -> str:
    steps = (
        f"Add the /markets connector in {w.assistant}. The server address is `{address}` (MCP over "
        "Streamable HTTP, OAuth 2.1 with PKCE).",
        "Sign in on the /markets page that opens. Enter your email address and the 6-digit code "
        "we send to it. If you have no /markets account yet, this creates one.",
        "On the same page, choose what the assistant may do: read only, or read and manage your "
        "alerts.",
        f"To use your own Zerodha account and live prices, open {s.app_url} and log in to "
        "Zerodha there. Zerodha ends every session each morning, so this is needed again on each "
        "day you want to use it.",
    )
    return "<ol>" + "".join(f"<li>{_inline(step)}</li>" for step in steps) + "</ol>"


def _errors(s: Settings, w: Wording) -> list[tuple[str, str, str]]:
    def said(text: str) -> str:
        return text.replace("{seconds}", "N").replace("{page}", s.app_url)

    return [
        (
            "The login is missing or has ended",
            "HTTP status 401 with a `WWW-Authenticate` header",
            "Renew the login or sign in again.",
        ),
        (
            "The user allowed reading only",
            said(w.read_only),
            "Connect again and allow alerts, or use the website.",
        ),
        ("Too many calls", said(w.too_many_calls), "Wait and call again."),
        ("No free place to run a script", said(w.busy), "Wait and call again."),
        (
            "The Zerodha session has ended",
            broker_message("token_expired", s.app_url),
            "The user logs in to Zerodha. NSE market data keeps working.",
        ),
        (
            "Zerodha was never connected",
            broker_message("not_connected", s.app_url),
            "The user logs in to Zerodha, or the assistant uses NSE market data.",
        ),
        (
            "The data source is missing or unknown",
            "The sources this user can use now",
            "Call again with one of them.",
        ),
        (
            "The script failed or took too long",
            "The exit code, what it printed and the Python error",
            "Correct the script and run it again.",
        ),
        (
            "The script printed too much",
            "The first part of the output and a note saying how much was left out",
            "Print a summary.",
        ),
        (
            "An alert was not created",
            "`created` is false and `error` says why",
            "Correct the input or the script and call again.",
        ),
        (
            "An alert cannot be paused, resumed or cancelled",
            "The state it is in, or that no alert has this id",
            "Look at `list_watchers`.",
        ),
    ]


def _limits(s: Settings, w: Wording) -> list[tuple[str, str]]:
    quote, history, other = (KITE_LIMITS[k][0] for k in ("quote", "historical", "general"))
    return [
        ("Tool calls", f"{s.muse_user_calls_per_minute} per user in any 60 seconds"),
        ("Scripts at the same time", "1 per user, and a shared limit for all users together"),
        ("Time for one script", f"{w.script_limit_s} seconds, waiting for a free place included"),
        ("Memory for one script", f"{MEMORY_BYTES // 2**20} MB"),
        ("Temporary folder of a script", f"{TEMP_WORKSPACE_BYTES // 2**20} MB, deleted at the end"),
        ("Printed output", f"{s.max_output_bytes // 1024} KB, the rest is left out"),
        ("Data requests in one script", str(s.call_budget)),
        (
            "Requests to Zerodha, for all users together",
            f"{quote} price, {history} candle and {other} other requests per second. Scripts wait "
            "for their turn.",
        ),
        ("Size of one request", f"{MAX_REQUEST_BYTES // 1024} KB"),
        ("Running alerts", f"{s.watchers_max_armed} per user"),
        ("Time between checks of an alert", f"{INTERVAL_MIN} to {INTERVAL_MAX} minutes"),
        ("Life of an alert", f"{EXPIRY_MIN_D} to {EXPIRY_MAX_D} days"),
        ("Time between two emails of an alert", f"At least {s.watchers_min_gap_minutes} minutes"),
        (
            "Login",
            f"Access tokens last {ACCESS_TTL_S // 3600} hour and are renewed. A login that is not "
            f"renewed for {REFRESH_TTL_S // 86400} days ends.",
        ),
    ]


def page(tools: Sequence[Tool], sources: Sequence[Channel], s: Settings, w: Wording) -> str:
    """The whole page. Fails for a tool that has no notes above."""
    address = s.mcp_url.rstrip("/")
    needs = {scope: [t.name for t in tools if scope in _scopes(t)] for scope in _all_scopes(tools)}
    legal = " · ".join(
        f'<a href="{html.escape(s.app_url)}/{path}">{name}</a>'
        for path, name in LEGAL_PAGES.items()
    )
    body = [
        _STYLE,
        "<h1>/markets connector: documentation</h1>",
        "<p class='meta'>Indian market data, a read-only view of your own Zerodha account, and "
        "email alerts, inside your AI assistant.</p>",
        "<p>The connector never places, changes or cancels orders and never moves money. No tool "
        "can do that, and the gateway that scripts use refuses it.</p>",
        '<h2 id="setup">Setup</h2>',
        _setup(s, w, address),
        "<h2 id='tools'>Tools</h2>",
        _table(
            ("Tool", "What it does", "Label"),
            [
                (
                    f'<a href="#{t.name}"><code>{t.name}</code></a>',
                    html.escape(t.title or ""),
                    _tag(t),
                )
                for t in tools
            ],
        ),
        "<h4>What the labels mean</h4>",
        _table(
            ("Label", "Meaning"),
            [(k, _inline(f"{v} {w.approval}" if k == SENSITIVE else v)) for k, v in LABELS.items()],
        ),
        "<p>The text under each tool name below is exactly what the assistant is given.</p>",
        *(_tool(t) for t in tools),
        '<h2 id="alert">An alert</h2>',
        _table(("Field", "Meaning"), _names(ALERT_FIELDS)),
        '<h2 id="states">States</h2>',
        "<h4>Alert states</h4>",
        _table(("State", "Meaning"), _names(ALERT_STATES)),
        "<h4>Zerodha session states</h4>",
        _table(("State", "Meaning"), _names(SESSION_STATES)),
        '<h2 id="permissions">Permissions</h2>',
        _table(
            ("Permission", "Allows", "Needed by"),
            [
                (
                    f"<code>{html.escape(scope)}</code>",
                    html.escape(PERMISSIONS[scope]),
                    ", ".join(f"<code>{n}</code>" for n in names),
                )
                for scope, names in needs.items()
            ],
        ),
        "<p>The user picks the permissions while signing in. To change them, disconnect and "
        "connect again.</p>",
        '<h2 id="data">Data</h2>',
        _table(
            ("Data source", "Covers", "Prices"),
            [
                (
                    f"{html.escape(c.name)} (<code>{c.id}</code>)",
                    html.escape(c.covers),
                    html.escape(c.timing),
                )
                for c in sources
            ],
        ),
        _prose(
            f"Every operation a script can reach is listed at {s.public_url}/reference. Scripts "
            "cannot open other websites, see another user's data or see the user's Zerodha login."
        ),
        _bullets(
            (
                "Scripts keep no files. We keep a copy of each script for up to "
                f"{RUN_KEEP_S // 3600} hours, to look into failures, and then delete it. The "
                "script of an alert is stored with the alert.",
                "What a script prints goes to the assistant. We do not store it.",
                "The last value and note of an alert are stored, so that we can tell when its "
                "condition becomes true.",
            )
        ),
        "<h4>When the user disconnects</h4>",
        _bullets(
            (
                "Access ends at once.",
                "Alerts created through this connection are deleted at once. If we are not told "
                "about the disconnection, this happens when the login ends, at the latest "
                f"{REFRESH_TTL_S // 86400} days after it was last renewed.",
                "The user's /markets account, Zerodha connection and alerts created elsewhere "
                "stay. Copies of alert emails and the history of checks are kept for the time "
                "stated in the privacy policy.",
                f"To delete everything, the user writes to {PRIVACY_EMAIL} from the email address "
                "of the account.",
            )
        ),
        '<h2 id="trading">Trading</h2>',
        _prose(
            "The connector cannot trade. When a user asks to trade, the assistant may offer a "
            "“Trade on Kite” link to the /markets website. The link fills in Zerodha's own order "
            "window. The user logs in to Zerodha there, checks the order and places it. We never "
            "send the order and do not see it. Nothing here is investment advice."
        ),
        '<h2 id="errors">Errors</h2>',
        "<p>Every failure comes with a text that says what to do next. The result is marked as an "
        "error, except when a Zerodha login is needed or <code>create_watcher</code> made no "
        "alert: those are normal answers.</p>",
        _table(
            ("What happened", "Answer", "What to do"),
            [tuple(_inline(c) for c in row) for row in _errors(s, w)],
        ),
        '<h2 id="limits">Limits</h2>',
        _table(("What", "Limit"), [(a, html.escape(b)) for a, b in _limits(s, w)]),
        '<h2 id="contact">Contact</h2>',
        f'<p>Support: <a href="mailto:{SUPPORT_EMAIL}">{SUPPORT_EMAIL}</a></p>',
        f"<p>Security problems: {SECURITY_NAME}, "
        f'<a href="mailto:{SECURITY_EMAIL}">{SECURITY_EMAIL}</a></p>',
        f"<p>{legal}</p>",
    ]
    return pages.shell("Connector documentation", "".join(body), s.app_url)


PERMISSIONS = {
    MUSE_READ_SCOPE: (
        "Read market data, the user's Zerodha account and the alerts the user already has."
    ),
    MUSE_ALERTS_SCOPE: "Create, pause, resume and cancel the user's email alerts.",
}


def _all_scopes(tools: Iterable[Tool]) -> list[str]:
    return list(dict.fromkeys(scope for t in tools for scope in _scopes(t)))
