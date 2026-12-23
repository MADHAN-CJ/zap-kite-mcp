"""Scripts on the second address keep nothing; the main address keeps files as before."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from zap_kite_mcp.runner import RunResult
from zap_kite_mcp.sandbox import Sandbox
from zap_kite_mcp.stock_list import StockList

from .fake_kite import FakeKite
from .test_muse_address import TOOL, sign_in
from .test_server import Harness, Mcp, _db_available, connect_kite, sweep, user_id_of

needs_db = pytest.mark.skipif(not _db_available(), reason="no Postgres")
linux = pytest.mark.skipif(
    sys.platform != "linux", reason="Script execution requires Linux sandbox"
)


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    harness = Harness(tmp_path_factory.mktemp("nofiles"))
    yield harness
    harness.stop()


@pytest.fixture
def h(harness: Harness) -> Harness:
    harness.reset_db()
    connect_kite(harness)
    return harness


def _both(h: Harness) -> tuple[Mcp, Mcp]:
    return (
        Mcp(h.base, sign_in(h.base)["access_token"]),
        Mcp(h.muse, sign_in(h.muse)["access_token"]),
    )


def _left_on_disk(h: Harness, name: str) -> list[Path]:
    places = (h.settings.state_dir, Path("/tmp"))
    return sorted({p.resolve() for place in places for p in place.rglob(name) if p.is_file()})


# ---------------------------------------------------------------- scripts

LOOK = """
from pathlib import Path
print(sorted(str(p) for d in ('/workspace', '/tmp') for p in Path(d).rglob('*')))
"""


@needs_db
@linux
@pytest.mark.parametrize(
    ("ending", "failed"),
    [("", False), ("raise SystemExit(3)", True), ("os.abort()", True), ("time.sleep(30)", True)],
    ids=["normal", "error", "crash", "timeout"],
)
def test_the_next_script_finds_nothing(h: Harness, ending: str, failed: bool) -> None:
    muse = _both(h)[1]
    code = (
        "import os, time\nfrom pathlib import Path\n"
        "for d in ('.', '/tmp', os.environ['HOME']): (Path(d) / 'marker-7f3a').write_text('x')\n"
        f"print(Path('marker-7f3a').read_text(), flush=True)\n{ending}"
    )
    text, error = muse.tool(TOOL, code=code, channel="kite", timeout_seconds=2)
    assert error is failed and "--- stdout ---\nx" in text, text
    assert _left_on_disk(h, "marker-7f3a") == []
    for channel in ("kite", "nse"):
        text, error = muse.tool(TOOL, code=LOOK, channel=channel)
        assert not error and "--- stdout ---\n[]" in text, text


@needs_db
@linux
def test_main_address_still_keeps_files_and_they_stay_apart(h: Harness) -> None:
    main, muse = _both(h)
    write = "from pathlib import Path\nPath('{0}').write_text('{0}')"
    read = "from pathlib import Path\nprint(sorted(p.name for p in Path('.').glob('note-*')))"
    assert not main.tool("run_python", code=write.format("note-main"), channel="kite")[1]
    assert not muse.tool(TOOL, code=write.format("note-muse"), channel="kite")[1]
    assert "['note-main']" in main.tool("run_python", code=read, channel="kite")[0]
    assert "--- stdout ---\n[]" in muse.tool(TOOL, code=read, channel="kite")[0]
    assert "['note-main']" in main.tool("run_python", code=read, channel="kite")[0]


@linux
@needs_db
def test_two_users_at_once_do_not_see_each_other(h: Harness) -> None:
    code = (
        "import sys, time\nfrom pathlib import Path\n"
        "for d in ('/workspace', '/tmp'): (Path(d) / 'from-{0}').write_text('{0}')\n"
        "time.sleep(1.5)\n" + LOOK
    )
    results: dict[str, RunResult] = {}

    def run(user: str) -> None:
        results[user] = h.app.runner.run(user, code.format(user), kind="nse", keep_files=False)

    threads = [threading.Thread(target=run, args=(user,)) for user in ("anna", "ben")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for user, other in (("anna", "ben"), ("ben", "anna")):
        text = results[user].text()
        assert results[user].exit_code == 0, text
        assert f"from-{user}" in text and f"from-{other}" not in text


@needs_db
@linux
def test_a_script_cannot_fill_the_server(h: Harness) -> None:
    code = (
        "import errno\n"
        "for folder in ('/workspace', '/tmp'):\n"
        "    try:\n"
        "        for i in range(8):\n"
        "            with open(f'{folder}/{i}', 'wb') as f: f.write(b'x' * (40 << 20))\n"
        "        print(folder, 'unlimited')\n"
        "    except OSError as e: print(folder, errno.errorcode[e.errno])\n"
    )
    text, error = _both(h)[1].tool(TOOL, code=code, channel="nse")
    assert not error and "/workspace ENOSPC\n/tmp ENOSPC" in text, text


# ---------------------------------------------------------------- the shared stock list


def _list_calls(h: Harness) -> list[bool]:
    """Downloads of the stock list so far; True for those made with a user's session."""
    return ["authorization" in c.headers for c in h.fake.calls if c.url.path == "/instruments"]


def _forget_list(h: Harness) -> None:
    for f in h.app.stock_list.folder.glob("*"):
        f.unlink()
    h.app.stock_list._failed_at = float("-inf")


FIND = "import zapkite as z\nprint(z.resolve_symbol('INFY')['key'])"


@needs_db
@linux
def test_one_download_serves_every_script(h: Harness) -> None:
    _forget_list(h)
    main, muse = _both(h)
    for _ in range(2):
        text, error = muse.tool(TOOL, code=FIND, channel="kite")
        assert not error and "NSE:INFY" in text, text
    assert _list_calls(h) == [False]
    assert not muse.tool(TOOL, code="print(1)", channel="nse")[1]
    text, error = main.tool(
        "run_python", code="import os\nprint(os.path.exists('/shared'))", channel="kite"
    )
    assert not error and "False" in text


@needs_db
@linux
def test_a_script_cannot_change_the_shared_list(h: Harness) -> None:
    muse = _both(h)[1]
    assert not muse.tool(TOOL, code=FIND, channel="kite")[1]
    (file,) = h.app.stock_list.folder.iterdir()
    before = hashlib.sha256(file.read_bytes()).hexdigest()
    code = f"""
import os, sqlite3
path = '/shared/{file.name}'
def change():
    with sqlite3.connect(path) as c: c.execute('DELETE FROM instruments')
attempts = [
    change,
    lambda: open(path, 'ab'),
    lambda: os.remove(path),
    lambda: os.rename(path, '/shared/x'),
    lambda: os.chmod(path, 0o666),
    lambda: open('/shared/instruments-2099-01-01.sqlite3', 'w'),
]
refused = 0
for attempt in attempts:
    try: attempt()
    except (OSError, sqlite3.Error): refused += 1
print('refused', refused, 'of', len(attempts))
"""
    text, error = muse.tool(TOOL, code=code, channel="kite")
    assert not error and "refused 6 of 6" in text, text
    assert [p.name for p in h.app.stock_list.folder.iterdir()] == [file.name]
    assert hashlib.sha256(file.read_bytes()).hexdigest() == before


@needs_db
@linux
def test_without_the_shared_list_a_script_gets_its_own(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forget_list(h)
    monkeypatch.setattr(h.app.stock_list, "_url", "https://fake.kite.test/not-there")
    text, error = _both(h)[1].tool(TOOL, code=FIND, channel="kite")
    assert not error and "NSE:INFY" in text, text
    assert _list_calls(h) == [True]
    assert list(h.app.stock_list.folder.iterdir()) == []
    h.app.stock_list._failed_at = float("-inf")


DAY = "2026-10-15"


def _stock_list(
    folder: Path, answers: list[httpx.Response] | None = None
) -> tuple[StockList, list[str]]:
    fake, calls = FakeKite(), list[str]()

    def handler(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        calls.append(request.url.path)
        return answers.pop(0) if answers else fake.handler(request)

    return StockList(folder, "https://fake.kite.test", httpx.MockTransport(handler)), calls


def _count(folder: Path, day: str = DAY) -> int:
    with sqlite3.connect(folder / f"instruments-{day}.sqlite3") as c:
        return int(c.execute("SELECT count(*) FROM instruments").fetchone()[0])


def _finish(stock_list: StockList) -> None:
    job = stock_list.refresh()
    if job is not None:
        job.join(10)


def test_list_is_downloaded_only_when_kite_changed_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag, asked = "v1", list[str | None]()
    fake = FakeKite()

    def kite(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers.get("if-none-match"))
        if asked[-1] == tag:
            return httpx.Response(304)
        answer = fake.handler(request)
        return httpx.Response(200, content=answer.content, headers={"etag": tag})

    stock_list = StockList(tmp_path, "https://fake.kite.test", httpx.MockTransport(kite))
    clock = 0.0
    monkeypatch.setattr("zap_kite_mcp.stock_list.time.monotonic", lambda: clock)

    def after(minutes: int, day: str = DAY) -> list[str | None]:
        nonlocal clock
        clock += minutes * 60
        monkeypatch.setenv("ZAPKITE_NOW", f"{day}T10:00:00+05:30")
        asked.clear()
        _finish(stock_list)
        assert [p.name for p in tmp_path.iterdir()] == [f"instruments-{day}.sqlite3"]
        assert _count(tmp_path, day) > 0
        return list(asked)

    assert after(0) == [None]
    assert after(29) == []
    assert after(1) == ["v1"]
    assert after(29) == []
    made = (tmp_path / f"instruments-{DAY}.sqlite3").stat().st_ino
    tag = "v2"
    assert after(1) == ["v1"]
    assert (tmp_path / f"instruments-{DAY}.sqlite3").stat().st_ino != made
    assert after(30) == ["v2"]
    # A new day asks at once and keeps using the list while Kite has no newer one.
    assert after(1, "2026-10-16") == ["v2"]
    assert after(29, "2026-10-16") == []
    # Without the old file there is nothing to keep, so the whole list is needed.
    (tmp_path / "instruments-2026-10-16.sqlite3").unlink()
    assert after(1, "2026-10-16") == [None]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(503, text="busy"),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(200, text=""),
        httpx.Response(200, text="instrument_token,exchange_token,tradingsymbol\n"),
    ],
    ids=["error", "web page", "empty", "header only"],
)
def test_a_bad_answer_never_replaces_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    monkeypatch.setenv("ZAPKITE_NOW", f"{DAY}T10:00:00+05:30")
    stock_list, _ = _stock_list(tmp_path)
    stock_list.ready()
    good = _count(tmp_path)
    assert good > 0
    failing, tries = _stock_list(tmp_path, [answer])
    _finish(failing)
    assert _count(tmp_path) == good
    assert len(list(tmp_path.iterdir())) == 1
    _finish(failing)
    assert len(tries) == 1, "a failed download is not repeated at once"
    failing._failed_at = float("-inf")
    _finish(failing)
    assert len(tries) == 2 and _count(tmp_path) == good


def test_waiting_for_the_list_never_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZAPKITE_NOW", f"{DAY}T10:00:00+05:30")
    stock_list, _ = _stock_list(tmp_path / "a", [httpx.Response(500)])
    stock_list.ready()
    assert not list((tmp_path / "a").iterdir())
    # Many scripts starting at once share one download.
    stock_list, calls = _stock_list(tmp_path / "b")
    threads = [threading.Thread(target=stock_list.ready) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1 and _count(tmp_path / "b") > 0
    # A slow Kite holds a script up for a limited time only.
    monkeypatch.setattr("zap_kite_mcp.stock_list.WAIT_S", 0.2)
    slow, _ = _stock_list(tmp_path / "c")
    monkeypatch.setattr(slow, "_download", lambda: time.sleep(2))
    started = time.monotonic()
    slow.ready()
    assert time.monotonic() - started < 1


# ---------------------------------------------------------------- alerts and labels

COUNTING_ALERT = """
import json
from pathlib import Path
f = Path('runs-{0}')
n = int(f.read_text()) + 1 if f.exists() else 1
f.write_text(str(n))
print(json.dumps({{"met": False, "value": n}}))
"""


@needs_db
@linux
def test_alerts_made_on_the_second_address_keep_no_files(h: Harness) -> None:
    main, muse = _both(h)
    for mcp, name in ((main, "main"), (muse, "muse")):
        text, error = mcp.tool(
            "create_watcher",
            symbol="NSE:INFY",
            label=name,
            script=COUNTING_ALERT.format(name),
            channel="kite",
        )
        assert not error and json.loads(text)["created"], text
    # The first check, made while creating the alert, and the scheduled ones.
    assert [p.name for p in _left_on_disk(h, "runs-*")] == ["runs-main"]
    for _ in range(2):
        h.app.db.execute("UPDATE watchers SET last_checked_at = NULL")
        assert sweep(h)["checked"] == 2
    assert [p.name for p in _left_on_disk(h, "runs-*")] == ["runs-main"]
    rows = h.app.db.query("SELECT label, origin, last_value FROM watchers ORDER BY label")
    assert [(r["label"], r["origin"], r["last_value"]) for r in rows] == [
        ("main", "main", "3"),
        ("muse", "muse", "1"),
    ]


@needs_db
def test_alerts_from_before_belong_to_the_main_address(h: Harness) -> None:
    h.app.db.execute(
        "INSERT INTO watchers (id, user_id, symbol, label, script, market, check_every_s, status, "
        "expires_at) VALUES ('old', %s, 'X', 'x', 'x', 'NSE', 60, 'ARMED', now())",
        (user_id_of(h),),
    )
    row = h.app.db.one("SELECT origin FROM watchers WHERE id = 'old'")
    assert row and row["origin"] == "main"


@needs_db
def test_only_the_second_address_calls_the_tool_read_only(h: Harness) -> None:
    main, muse = _both(h)
    labels = {
        name: next(t for t in mcp.tool_specs() if t["name"] == name)["annotations"]
        for mcp, name in ((main, "run_python"), (muse, TOOL))
    }
    assert (labels[TOOL]["readOnlyHint"], labels[TOOL]["destructiveHint"]) == (True, False)
    assert (labels["run_python"]["readOnlyHint"], labels["run_python"]["destructiveHint"]) == (
        False,
        True,
    )


def test_a_run_without_files_mounts_no_user_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zap_kite_mcp.sandbox.shutil.which", lambda _: "/usr/bin/bwrap")
    monkeypatch.setattr("zap_kite_mcp.sandbox.sys.platform", "linux")
    command = Sandbox().command(None, tmp_path / "job", {}, shared=tmp_path / "list")
    assert "--bind" not in command
    i = command.index("/shared")
    assert command[i - 2 : i] == ["--ro-bind", str((tmp_path / "list").resolve())]
