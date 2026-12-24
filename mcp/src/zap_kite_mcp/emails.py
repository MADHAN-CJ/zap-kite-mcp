"""Transactional emails in the /markets brand: HTML with a plain-text twin for every message."""

from __future__ import annotations

import html
from dataclasses import dataclass

INK = "#20251b"
MUTED = "#62675f"
SURFACE = "#f7f6f2"
BORDER = "#e4e7dc"
SELECT = "#f6d64d"
BUTTON = "#171a17"
SERIF = "'Libre Baskerville', Georgia, 'Times New Roman', serif"
SANS = "Onest, -apple-system, 'Segoe UI', Roboto, Arial, sans-serif"
MONO = "'Departure Mono', ui-monospace, Menlo, Consolas, monospace"

LOGOMARK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="62" height="32" viewBox="0 0 341 174" '
    'fill="#34432e" role="img" aria-label="/markets">{paths}</svg>'
)


@dataclass(frozen=True)
class Email:
    subject: str
    html: str
    text: str


def _wordmark() -> str:
    return (
        f'<span style="font-family:{SANS};font-size:18px;font-weight:600;color:{INK};'
        'letter-spacing:-.01em">/markets</span>'
    )


def _button(label: str, href: str) -> str:
    return (
        f'<a href="{html.escape(href)}" style="display:inline-block;min-height:48px;line-height:48px;'
        f"padding:0 24px;border-radius:999px;background:{BUTTON};color:#ffffff;font-family:{SANS};"
        f'font-size:16px;text-decoration:none">{html.escape(label)}</a>'
    )


def _shell(preheader: str, headline: str, body: str, footer: str, logomark_paths: str) -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta name="color-scheme" content="light"><title>{html.escape(headline)}</title></head>
<body style="margin:0;padding:0;background:#ffffff;color:{INK}">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{html.escape(preheader)}</div>
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#ffffff">
<tr><td align="center" style="padding:32px 16px">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px">
<tr><td style="padding:0 0 28px">
  <table role="presentation" cellspacing="0" cellpadding="0"><tr>
    <td style="padding-right:10px;vertical-align:middle">{LOGOMARK_SVG.format(paths=logomark_paths)}</td>
    <td style="vertical-align:middle">{_wordmark()}</td>
  </tr></table>
</td></tr>
<tr><td style="padding:0 0 12px;font-family:{SERIF};font-size:30px;line-height:1.2;font-weight:500;letter-spacing:-.02em;color:{INK}">{headline}</td></tr>
<tr><td style="font-family:{SANS};font-size:16px;line-height:1.65;color:{INK}">{body}</td></tr>
<tr><td style="padding:32px 0 0;border-top:1px solid {BORDER};margin-top:32px;font-family:{SANS};font-size:13px;line-height:1.6;color:{MUTED}">{footer}</td></tr>
</table></td></tr></table></body></html>"""


def _p(text: str) -> str:
    return f'<p style="margin:0 0 16px">{text}</p>'


def _muted(text: str) -> str:
    return f'<p style="margin:0 0 16px;color:{MUTED}">{text}</p>'


# --- login code: byte-for-byte the layout + "otp" message of app.slash.markets
# (slash-kite-eve-agent/lib/server/notifications/templates.json). Keep the two in sync.
_APP_FONT = "'Timeless Sans',-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
_APP_MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
_APP_SERIF = "'Source Serif 4',Georgia,'Times New Roman',serif"


# Sign in the user agent and the name to show; the first match wins.
_BROWSERS = (
    ("Edg/", "Edge"),
    ("Firefox/", "Firefox"),
    ("Chrome/", "Chrome"),
    ("Safari/", "Safari"),
)
_DEVICES = (
    ("iPhone", "iPhone"),
    ("iPad", "iPad"),
    ("Android", "Android"),
    ("Macintosh", "Mac"),
    ("Windows", "Windows"),
    ("Linux", "Linux"),
)


def device_label(agent: str) -> str:
    """Same wording as the app: 'Chrome on Mac', 'Safari on iPhone', … or just the browser."""
    browser = next((name for sign, name in _BROWSERS if sign in (agent or "")), "Browser")
    device = next((name for sign, name in _DEVICES if sign in (agent or "")), "")
    return f"{browser} on {device}" if device else browser


def _app_layout(subject: str, preheader: str, body: str, footer: str) -> str:
    e = html.escape
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<meta name="supported-color-schemes" content="dark">
<title>{e(subject)}</title>
<style>
body{{margin:0;padding:0;background:#0F1114}}
a{{color:#8CB8FF}}
@media (max-width:620px){{
  .px{{padding-left:20px!important;padding-right:20px!important}}
  .big{{font-size:34px!important}}
}}
</style>
</head>
<body style="margin:0;padding:0;background:#0F1114;">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;">{e(preheader)}&#8199;&#847;&#8199;&#847;&#8199;&#847;&#8199;&#847;&#8199;&#847;&#8199;&#847;&#8199;&#847;&#8199;&#847;</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#0F1114;">
<tr><td align="center" style="padding:28px 10px 40px;">
  <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;">
    <tr><td class="px" style="padding:0 32px 16px;font-family:{_APP_FONT};font-size:16px;font-weight:600;letter-spacing:-0.01em;color:#F5F7FA;"><span style="color:#3D6BFF;">/</span>markets</td></tr>
    <tr><td style="background:#16191E;border:1px solid #262A31;border-radius:12px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr><td class="px" style="padding:32px 32px 30px;font-family:{_APP_FONT};font-size:15px;line-height:1.55;color:#A9B1BD;">
{body}
        </td></tr>
      </table>
    </td></tr>
    <tr><td class="px" style="padding:20px 32px 0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:12px;line-height:1.6;color:#7D8591;">
      {e(footer)}
    </td></tr>
  </table>
</td></tr>
</table>
</body>
</html>"""


def login_code(
    code: str,
    logomark_paths: str = "",
    *,
    email: str = "",
    returning: bool = True,
    at: str = "",
    device: str = "Browser",
) -> Email:
    """The /markets login-code email, identical to the one app.slash.markets sends."""
    del logomark_paths  # the app layout uses the text wordmark, not the SVG logomark
    e = html.escape
    eyebrow = "Sign-in code" if returning else "Sign-up code"
    lead = f"Enter this code on /markets to {'sign in' if returning else 'finish signing up'}."
    tail = (
        "It signs you in to the account you already have."
        if returning
        else "Once you\u2019re in, a short tour shows you around."
    )
    footer = (
        f"Sent to {email} because someone entered it on /markets. "
        "We never ask for this code by phone or chat."
    )
    preheader = "It works for 10 minutes. If you didn\u2019t ask for it, ignore this email."
    body = (
        f'<p style="margin:0 0 10px;font-family:{_APP_MONO};font-size:11px;letter-spacing:0.12em;'
        f'text-transform:uppercase;color:#8CB8FF;">{e(eyebrow)}</p>\n'
        f'<h1 style="margin:0 0 18px;font-family:{_APP_SERIF};font-size:26px;line-height:1.2;font-weight:500;'
        f'letter-spacing:-0.02em;color:#F5F7FA;">{e(lead)}</h1>\n'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 18px;">\n'
        f'  <tr><td style="padding:14px 20px;border:1px solid #262A31;border-radius:8px;background:#0F1114;'
        f'font-family:{_APP_MONO};font-size:36px;line-height:1;letter-spacing:0.18em;color:#F5F7FA;" class="big">{e(code)}</td></tr>\n'
        "</table>\n"
        f'<p style="margin:0 0 14px;">It works for 10 minutes, and only once. {e(tail)}</p>\n'
        f'<p style="margin:0;font-size:13px;color:#7D8591;">Asked for at {e(at)} \u00b7 {e(device)}. '
        "If that wasn\u2019t you, ignore this email. Nobody can get in without the code.</p>"
    )
    subject = f"{code} is your /markets code"
    return Email(
        subject=subject,
        html=_app_layout(subject, preheader, body, footer),
        text=(
            f"{subject}\n\n{lead}\n\nIt works for 10 minutes, and only once.\n\n"
            f"Asked for at {at} \u00b7 {device}. If that wasn\u2019t you, ignore this email. "
            f"Nobody can get in without the code.\n\n--\n{footer}"
        ),
    )


def watcher_alert(
    symbol: str,
    label: str,
    value: str | None,
    detail: str | None,
    when: str,
    page_url: str,
    logomark_paths: str = "",
    *,
    trade_url: str | None = None,
) -> Email:
    rows = [("Condition", label)]
    if value is not None:
        rows.append(("Value", value))
    if detail:
        rows.append(("Detail", detail))
    rows.append(("Time", when))
    table = "".join(
        f'<tr><td style="padding:6px 12px 6px 0;color:{MUTED};white-space:nowrap;vertical-align:top">'
        f'{html.escape(k)}</td><td style="padding:6px 0;font-family:{MONO if k == "Value" else SANS}">'
        f"{html.escape(v)}</td></tr>"
        for k, v in rows
    )
    body = (
        _p(
            f'<span style="display:inline-block;padding:2px 8px;border-radius:6px;background:{SELECT}">'
            f"{html.escape(symbol)}</span> crossed the line you asked your AI to watch."
        )
        + f'<table role="presentation" cellspacing="0" cellpadding="0" style="margin:0 0 24px;font-size:16px">{table}</table>'
        + _p(_button("Manage watchers", page_url))
    )
    text_trade = ""
    if trade_url:
        body += _p(_button("Trade on Kite", trade_url)) + _muted(
            "Trade on Kite opens Zerodha's own order window pre-filled with this symbol; you log "
            "in there, review and place the order yourself. Open it in Safari or Chrome, not an "
            "in-app browser."
        )
        text_trade = f"Trade on Kite (opens Zerodha's own order window): {trade_url}\n\n"
    footer = (
        "/markets never places orders for you; you trade on Zerodha's Kite. "
        "This watcher alerts again only after the condition resets."
    )
    text_rows = "\n".join(f"{k}: {v}" for k, v in rows)
    return Email(
        subject=f"⚡ {symbol}: {label}",
        html=_shell(
            f"{symbol}: {label}",
            f"{html.escape(symbol)} just triggered.",
            body,
            footer,
            logomark_paths,
        ),
        text=(
            f"Your watcher on {symbol} just triggered.\n\n{text_rows}\n\n"
            f"Manage your watchers: {page_url}\n\n{text_trade}{footer}"
        ),
    )


def session_paused(page_url: str, logomark_paths: str = "") -> Email:
    body = (
        _p(
            "Zerodha ends every session during its overnight reset, so your /markets watchers "
            "are paused and your AI assistant can't read your account until you log in again."
        )
        + _p(_button("Log in to Zerodha", page_url))
        + _muted("Watchers resume by themselves after you log in. Nothing else to do.")
    )
    footer = "/markets never places orders for you; you trade on Zerodha's Kite."
    return Email(
        subject="/markets watchers paused: log in to Zerodha again",
        html=_shell(
            "Your Zerodha session ended; watchers are paused",
            "Log in to Zerodha again.",
            body,
            footer,
            logomark_paths,
        ),
        text=(
            "Your Zerodha session has ended (Kite sessions expire every morning), so your "
            "/markets watchers are paused.\n\nLog in to Zerodha again and they resume "
            f"automatically:\n{page_url}\n\n{footer}"
        ),
    )


def test_account_reminder(account: str, app_url: str, logomark_paths: str = "") -> Email:
    """To our own team, not to users."""
    lead = (
        "The test account that reviewers use is not connected to Zerodha right now, so they "
        "can't see any account data."
    )
    steps = [
        f"Open {app_url} and sign in as {account}.",
        "Connect Zerodha and finish the Zerodha login.",
    ]
    items = "".join(f'<li style="margin:0 0 8px">{html.escape(s)}</li>' for s in steps)
    footer = (
        "Zerodha ends every login at about 6 in the morning, so this is needed every day. "
        "The reminders stop for the day once the account is connected."
    )
    return Email(
        subject="Log the test account in to Zerodha",
        html=_shell(
            lead,
            "Log the test account in to Zerodha.",
            _p(lead)
            + f'<ol style="margin:0 0 24px;padding-left:20px">{items}</ol>'
            + _p(_button("Open /markets", app_url)),
            footer,
            logomark_paths,
        ),
        text=f"{lead}\n\n"
        + "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1))
        + f"\n\n{footer}",
    )
