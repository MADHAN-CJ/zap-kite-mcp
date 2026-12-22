from __future__ import annotations

import os
import time
from pathlib import Path
from typing import cast

import pytest

from zap_kite_mcp.config import Settings
from zap_kite_mcp.gateway import RunTokens
from zap_kite_mcp.oauth import is_cimd_client_id, public_address
from zap_kite_mcp.runner import Runner, _Capture


def _runner(tmp_path: Path) -> Runner:
    settings = type(
        "S",
        (),
        {
            "state_dir": tmp_path,
            "workspace_dir": tmp_path / "workspace",
            "cache_dir": tmp_path / "cache",
        },
    )()
    return Runner(cast(Settings, settings), RunTokens(), "http://127.0.0.1:1")


def test_capture_keeps_the_head_and_counts_the_rest() -> None:
    read_fd, write_fd = os.pipe()
    capture = _Capture(os.fdopen(read_fd, "rb"), limit=10)
    with os.fdopen(write_fd, "wb") as w:
        for _ in range(200):
            w.write(b"x" * 65536)
    capture.join(10)
    assert not capture.alive
    text, truncated = capture.text()
    assert truncated and text.startswith("x" * 10 + "\n[output truncated: 13107190 bytes")
    assert len(capture._kept) == 10


def test_capture_returns_short_output_untouched() -> None:
    read_fd, write_fd = os.pipe()
    capture = _Capture(os.fdopen(read_fd, "rb"), limit=100)
    with os.fdopen(write_fd, "wb") as w:
        w.write("₹ 42\n".encode())
    capture.join(10)
    assert capture.text() == ("₹ 42\n", False)


def test_prune_scripts_covers_users_who_never_run_again(tmp_path: Path) -> None:
    runner = _runner(tmp_path)
    old, new = time.time() - 25 * 3600, time.time() - 3600
    files = {}
    for user, age in (("idle-user", old), ("active-user", new)):
        d = tmp_path / "scripts" / user
        d.mkdir(parents=True)
        files[user] = d / "run_20260101_000000_abcdef.py"
        files[user].write_text("print(1)")
        os.utime(files[user], (age, age))
    keep = tmp_path / "scripts" / "idle-user" / "notes.txt"
    keep.write_text("not a run archive")
    os.utime(keep, (old, old))
    assert runner.prune_scripts() == 1
    assert not files["idle-user"].exists() and files["active-user"].exists() and keep.exists()
    assert runner.prune_scripts() == 0


@pytest.mark.parametrize(
    ("addresses", "ok"),
    [
        (["93.184.216.34"], True),
        (["2606:4700::6810:1"], True),
        ([], False),
        (["10.0.0.5"], False),
        (["127.0.0.1"], False),
        (["169.254.169.254"], False),
        (["192.168.1.1"], False),
        (["100.64.0.1"], False),
        (["::1"], False),
        (["fe80::1%eth0"], False),
        (["fd00::1"], False),
        (["::ffff:10.0.0.5"], False),
        (["93.184.216.34", "10.0.0.5"], False),
        (["not-an-ip"], False),
    ],
)
def test_public_address_refuses_anything_not_globally_routable(
    addresses: list[str], ok: bool
) -> None:
    assert (public_address(addresses) is not None) is ok


@pytest.mark.parametrize(
    ("client_id", "ok"),
    [
        ("https://chatgpt.com/oauth/client.json", True),
        ("https://chatgpt.com:443/oauth/client.json", True),
        ("https://chatgpt.com:8443/oauth/client.json", False),
        ("http://chatgpt.com/oauth/client.json", False),
        ("https://127.0.0.1/c.json", False),
        ("https://localhost/c.json", False),
        ("https://user@chatgpt.com/c.json", False),
        ("plain-client-id", False),
    ],
)
def test_cimd_client_ids(client_id: str, ok: bool) -> None:
    assert is_cimd_client_id(client_id) is ok
