"""Attacks on sign-in and on the script sandbox. Everything runs against this machine only."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from zap_kite_mcp.crypto import otp_hash
from zap_kite_mcp.identity import (
    DEV_MAX_MISSES_PER_HOUR,
    OTP_MAX_ATTEMPTS,
    OTP_MAX_PER_HOUR,
    Identity,
    IdentityError,
)

from .test_muse_address import TOOL, _authorize, _web, sign_in
from .test_server import (
    CIMD_CLIENT_ID,
    CIMD_REDIRECT,
    DEV_CODE,
    DEV_EMAIL,
    MUSE_CODE,
    MUSE_EMAIL,
    Harness,
    Mcp,
    _db_available,
    _pkce,
    connect_kite,
)

pytestmark = pytest.mark.skipif(not _db_available(), reason="no Postgres")
linux = pytest.mark.skipif(sys.platform != "linux", reason="scripts need Linux")
VICTIM = "victim@example.com"
CODE = "482913"


@pytest.fixture(scope="module")
def h(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("attacks"), muse="host")
    harness.reset_db()
    connect_kite(harness)
    yield harness
    harness.stop()


def send_code(h: Harness, code: str = CODE, email: str = VICTIM) -> None:
    h.app.db.execute(
        "INSERT INTO otps (email, code_hash, expires_at) "
        "VALUES (%s, %s, now() + interval '10 minutes')",
        (email, otp_hash(h.app.settings.session_secret, code, email)),
    )


def accepted(identity: Identity, email: str, code: str) -> bool:
    try:
        identity.verify_otp(email, code)
    except IdentityError:
        return False
    return True


def test_a_code_dies_after_a_few_wrong_tries(h: Harness) -> None:
    me = h.app.identity.with_limits()
    send_code(h)
    assert not any(accepted(me, VICTIM, "000000") for _ in range(OTP_MAX_ATTEMPTS - 1))
    assert accepted(me, VICTIM, CODE)
    assert not accepted(me, VICTIM, CODE)
    send_code(h)
    assert not any(accepted(me, VICTIM, "000000") for _ in range(OTP_MAX_ATTEMPTS))
    assert not accepted(me, VICTIM, CODE)


def test_simultaneous_tries_share_the_limit(h: Harness) -> None:
    me = h.app.identity.with_limits()
    send_code(h)
    before = h.app.db.one("SELECT max(id) AS id FROM otps")
    assert before is not None
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: accepted(me, VICTIM, f"{i:06d}"), range(40)))
    # Only the tries before the code died count, each with the same share of its 10 minutes.
    row = h.app.db.one(
        "SELECT extract(epoch FROM expires_at - created_at)::int AS life FROM otps WHERE id = %s",
        (before["id"],),
    )
    assert row is not None and row["life"] == 0


def test_only_the_latest_code_works(h: Harness) -> None:
    send_code(h, "111111")
    send_code(h, "222222")
    me = h.app.identity.with_limits()
    assert not accepted(me, VICTIM, "111111")
    assert accepted(me, VICTIM, "222222")


def test_codes_per_address_are_limited_per_hour(h: Harness) -> None:
    me = h.app.identity.with_limits()
    email = "flood@example.com"
    for _ in range(OTP_MAX_PER_HOUR):
        me.request_otp(email)
        h.app.db.execute(
            "UPDATE otps SET created_at = created_at - interval '1 minute' WHERE email = %s",
            (email,),
        )
    with pytest.raises(IdentityError, match="Too many codes"):
        me.request_otp(email)


def test_the_fixed_code_cannot_be_guessed_forever(h: Harness) -> None:
    me = h.app.identity.with_limits()
    assert accepted(me, DEV_EMAIL, DEV_CODE)
    assert not any(accepted(me, DEV_EMAIL, "0") for _ in range(DEV_MAX_MISSES_PER_HOUR - 1))
    assert accepted(me, DEV_EMAIL, DEV_CODE)
    assert not accepted(me, DEV_EMAIL, "é")
    assert not accepted(me, DEV_EMAIL, DEV_CODE)


def test_the_muse_address_uses_the_limits_and_the_main_one_does_not(h: Harness) -> None:
    def try_codes(base: str) -> int:
        web = _web(base)
        login = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1]).headers["location"]
        txn = parse_qs(urlparse(login).query)["txn"][0]
        h.app.db.execute("DELETE FROM otps WHERE email = %s", (VICTIM,))
        assert web.post("/login/email", data={"txn": txn, "email": VICTIM, "access": "read"})
        h.app.db.execute("DELETE FROM otps WHERE email = %s", (VICTIM,))
        send_code(h)
        for _ in range(OTP_MAX_ATTEMPTS):
            assert web.post("/login/otp", data={"txn": txn, "code": "000000"}).status_code == 400
        return web.post("/login/otp", data={"txn": txn, "code": CODE}).status_code

    assert (try_codes(h.muse), try_codes(h.base)) == (400, 302)


def test_the_second_test_account_signs_in_on_the_muse_address_only(h: Harness) -> None:
    def sign_in(base: str, email: str, code: str) -> tuple[int, int]:
        """The status after the code, and how many codes were emailed."""
        web = _web(base)
        login = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1]).headers["location"]
        txn = parse_qs(urlparse(login).query)["txn"][0]
        h.app.db.execute("DELETE FROM otps WHERE email = %s", (email,))
        h.app.mailer.sent.clear()
        web.post("/login/email", data={"txn": txn, "email": email, "access": "read"})
        status = web.post("/login/otp", data={"txn": txn, "code": code}).status_code
        return status, len(h.app.mailer.sent)

    assert sign_in(h.muse, MUSE_EMAIL, MUSE_CODE) == (302, 0)
    assert sign_in(h.muse, MUSE_EMAIL, DEV_CODE) == (400, 0)
    assert sign_in(h.muse, DEV_EMAIL, MUSE_CODE) == (400, 0)
    assert sign_in(h.muse, DEV_EMAIL, DEV_CODE) == (302, 0)
    # On the main address it is an ordinary address: a code is emailed, the fixed one is refused.
    assert sign_in(h.base, MUSE_EMAIL, MUSE_CODE) == (400, 1)


def test_sign_in_pages_cannot_be_framed(h: Harness) -> None:
    web = _web(h.muse)
    login = _authorize(web, CIMD_CLIENT_ID, CIMD_REDIRECT, _pkce()[1]).headers["location"]
    txn = parse_qs(urlparse(login).query)["txn"][0]
    wrong = web.post("/login/otp", data={"txn": txn, "code": "0"})
    for page in (web.get(login), wrong, web.get("/login?txn=gone")):
        assert page.headers["x-frame-options"] == "DENY"
        assert page.headers["content-security-policy"] == "frame-ancestors 'none'"
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["referrer-policy"] == "no-referrer"


def test_an_app_name_cannot_add_code_to_the_page(h: Harness) -> None:
    web = _web(h.muse)
    evil = '"><script>alert(1)</script>'
    body: dict[str, Any] = {
        "client_name": evil,
        "redirect_uris": ["https://evil.example/cb"],
        "token_endpoint_auth_method": "none",
    }
    client = web.post("/register", json=body).json()["client_id"]
    login = _authorize(web, client, "https://evil.example/cb", _pkce()[1]).headers["location"]
    page = web.get(login).text
    assert evil not in page and "&lt;script&gt;" in page


def test_bodies_that_are_too_big_or_too_deep_are_refused(h: Harness) -> None:
    headers = {
        "Authorization": f"Bearer {sign_in(h.muse)['access_token']}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    big = httpx.post(f"{h.muse}/", content=b"x" * 2_000_000, headers=headers)
    deep = httpx.post(f"{h.muse}/", content=b"[" * 200_000, headers=headers)
    assert (big.status_code, deep.status_code) == (413, 400)


SCRIPT = """
import http.client, os, socket, subprocess, sys
def size(path):
    s = os.statvfs(path)
    return s.f_blocks * s.f_frsize // 2**20
print('sizes', size('/tmp'), size('/dev/shm'), size('/workspace'))
try:
    open('/dev/extra', 'w')
except OSError:
    print('dev is read-only')
open('/dev/null', 'w').write('x')
print('killed first', open('/proc/self/oom_score_adj').read().strip())
children = []
try:
    for _ in range(200):
        children.append(subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE))
except OSError:
    pass
print('processes limited', len(children) < 70)
for child in children:
    child.kill()
class Gateway(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect('/job/gateway.sock')
def ask(method, path):
    c = Gateway('gateway')
    c.request(method, path)
    return c.getresponse().status
print('read', ask('GET', '/kite/user/profile'))
for m, p in (('POST', '/kite/orders/regular'), ('PUT', '/kite/orders/regular/1'),
             ('DELETE', '/kite/orders/regular/1'), ('GET', '/kite/session/token'),
             ('GET', '/kite/../internal/sweep'), ('GET', 'http://169.254.169.254/')):
    print('refused', ask(m, p) in (403, 501))
"""


@linux
def test_a_hostile_script_stays_inside_its_limits(h: Harness) -> None:
    muse = Mcp(h.muse, sign_in(h.muse)["access_token"])
    out, is_error = muse.tool(TOOL, code=SCRIPT, channel="kite")
    assert not is_error, out
    printed = out.split("--- stdout ---\n")[1].splitlines()
    assert printed[:5] == [
        "sizes 64 64 128",
        "dev is read-only",
        "killed first 1000",
        # The administrator is exempt; the service and the CI run as a normal user.
        f"processes limited {os.getuid() != 0}",
        "read 200",
    ]
    assert printed[5:11] == ["refused True"] * 6
