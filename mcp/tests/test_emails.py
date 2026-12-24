from __future__ import annotations

import html

from zap_kite_mcp.emails import device_label, login_code, session_paused, watcher_alert
from zap_kite_mcp.pages import LOGOMARK_PATHS

BRAND = ("#20251b", "#62675f", "#e4e7dc", "Libre Baskerville", "/markets")


def _assert_branded(html: str) -> None:
    for token in BRAND:
        assert token in html
    assert "<svg" in html and 'viewBox="0 0 341 174"' in html
    assert "Zap" not in html and "Slash Markets" not in html


def test_login_code_email() -> None:
    # Must match app.slash.markets' "otp" email (templates.json) — dark layout, same copy.
    m = login_code("482913", email="a@b.c", returning=True, at="18:42 IST", device="Chrome on Mac")
    assert m.subject == "482913 is your /markets code"
    assert "#0F1114" in m.html and '<span style="color:#3D6BFF;">/</span>markets' in m.html
    assert "Sign-in code" in m.html and "sign in" in m.html and "482913" in m.html
    assert "Asked for at 18:42 IST · Chrome on Mac" in m.html
    assert "Sent to a@b.c because someone entered it on /markets." in m.html
    assert "Zap" not in m.html and "Slash Markets" not in m.html
    assert "482913" in m.text and "10 minutes" in m.text and "<" not in m.text
    new = login_code(
        "111222", email="n@b.c", returning=False, at="09:00 IST", device="Safari on iPhone"
    )
    assert (
        "Sign-up code" in new.html and "finish signing up" in new.html and "short tour" in new.html
    )
    assert device_label("Mozilla/5.0 (Macintosh) Chrome/1 Safari/1") == "Chrome on Mac"
    assert device_label("Mozilla/5.0 (iPhone) Safari/1") == "Safari on iPhone"
    assert device_label("curl/8") == "Browser"


def test_watcher_alert_email() -> None:
    m = watcher_alert(
        "NIFTY",
        "RSI under 30",
        "28.9",
        "15m RSI14",
        "22 Oct 2026, 11:30 IST",
        "https://app",
        LOGOMARK_PATHS,
    )
    assert m.subject == "⚡ NIFTY: RSI under 30"
    _assert_branded(m.html)
    for piece in (
        "NIFTY",
        "RSI under 30",
        "28.9",
        "15m RSI14",
        "11:30 IST",
        'href="https://app"',
        "Manage watchers",
    ):
        assert piece in m.html
    assert "Value: 28.9" in m.text and "https://app" in m.text
    assert "Trade on Kite" not in m.html and "Trade on Kite" not in m.text
    m2 = watcher_alert("GOLD", "above 78500", None, None, "x", "https://app")
    assert "Value" not in m2.text and "Detail" not in m2.text
    link = "https://app/?trade=1&exchange=MCX&tradingsymbol=GOLD"
    m3 = watcher_alert("GOLD", "above 78500", None, None, "x", "https://app", trade_url=link)
    assert f'href="{html.escape(link)}"' in m3.html
    assert "Trade on Kite" in m3.html and "Safari" in m3.html
    assert link in m3.text


def test_session_paused_email() -> None:
    m = session_paused("https://app/login", LOGOMARK_PATHS)
    assert m.subject.startswith("/markets watchers paused")
    _assert_branded(m.html)
    assert (
        'href="https://app/login"' in m.html
        and "resume by themselves" in m.html
        and "#171a17" in m.html
    )
    assert "https://app/login" in m.text


def test_escapes_user_content() -> None:
    m = watcher_alert("<b>X</b>", "a & b", None, None, "t", "https://app")
    assert "&lt;b&gt;X&lt;/b&gt;" in m.html and "a &amp; b" in m.html and "<b>X</b>" not in m.html


def test_trade_query_splits_kite_quote_keys() -> None:
    from zap_kite_mcp.watchers import trade_query

    assert trade_query("NSE:GOLDBEES", "MCX") == "trade=1&exchange=NSE&tradingsymbol=GOLDBEES"
    assert trade_query("goldbees", "nse") == "trade=1&exchange=NSE&tradingsymbol=GOLDBEES"
    assert trade_query("GOLD", "BCD") == "trade=1&exchange=NSE&tradingsymbol=GOLD"
    assert trade_query("NFO:NIFTY25NOV24700CE", "NFO").endswith("tradingsymbol=NIFTY25NOV24700CE")
