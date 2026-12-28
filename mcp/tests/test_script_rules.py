"""The limits on the Claude address: every market script passes unchanged, the rest is refused."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from zap_kite_mcp.script_rules import ALLOWED_MODULES, refusal
from zap_kite_mcp.wording import CLAUDE

ROOT = Path(__file__).resolve().parents[1]
LIBRARIES = {"zapkite", "slashnse"}
GUIDES = {"zapkite": "SKILL.md", "slashnse": "SKILL-NSE.md"}


def examples() -> list[tuple[str, str]]:
    """Every complete script in the two guides."""
    return [
        (library, code)
        for library, name in GUIDES.items()
        for code in re.findall(
            r"```python\n(.*?)```", (ROOT / name).read_text(encoding="utf-8"), re.S
        )
        if re.search(rf"^import .*{library}", code, re.M)
    ]


def test_the_guides_have_examples_for_both_sources() -> None:
    assert {library for library, _ in examples()} == LIBRARIES
    assert len(examples()) >= 9


@pytest.mark.parametrize(("library", "code"), examples())
def test_every_example_of_the_guides_passes(library: str, code: str) -> None:
    assert refusal(code, library, LIBRARIES) is None


Z = "import zapkite as z\n"
SIMULATION = """
import random, statistics
import zapkite as z
from dataclasses import dataclass
from collections import Counter, defaultdict

@dataclass
class Leg:
    strike: float
    quantity: int

    def pays(self, spot):
        return max(0, spot - self.strike) * self.quantity

class NoData(Exception):
    def __init__(self, message):
        super().__init__(message)

try:
    closes = z.closes(z.daily_candles("TCS"))
except z.ZapKiteError as e:
    print(type(e).__name__)
    raise SystemExit
returns = [b / a - 1 for a, b in zip(closes, closes[1:])]
print(statistics.pstdev(random.choices(returns, k=500)), Leg(100, 65).pays(closes[-1]))
"""


@pytest.mark.parametrize(
    "code",
    [
        "from zapkite import ltp\nprint(ltp(['NSE:INFY']))",
        "from zapkite import *\nprint(holdings())",
        "import json, statistics, math, datetime as dt, zapkite\nprint(zapkite.funds())",
        "from __future__ import annotations\n" + Z + "print(z.now())",
        SIMULATION,
        Z + "import csv, io, sqlite3\ndb = sqlite3.connect(':memory:')\nw = csv.writer(io.StringIO"
        "())\nw.writerow(z.positions())",
        Z + "from datetime import datetime, timedelta\nfrom zoneinfo import ZoneInfo\n"
        "print(z.ltp(['NIFTY']), datetime.now(ZoneInfo('Asia/Kolkata')))",
        Z + "p = z.funds()\nprint(getattr(z, 'IST'), f\"{p['equity']['net']:,.2f}\")",
        Z + "m = z.macd([1.0] * 40)\nprint(m['signal'][-1], m.get('histogram'))",
    ],
)
def test_ordinary_market_scripts_pass(code: str) -> None:
    assert refusal(code, "zapkite", LIBRARIES) is None


@pytest.mark.parametrize(
    "code",
    [
        "print(2 ** 100)",
        "import json\nprint(json.dumps([1]))",
        "import zapkite\nprint('hello')",
        "import zapkite as z\nprint('z')",
        "from zapkite import ltp\nprint(1)",
    ],
)
def test_a_script_without_market_data_is_refused(code: str) -> None:
    assert "market analysis" in (refusal(code, "zapkite", LIBRARIES) or "")


@pytest.mark.parametrize(
    "code",
    [
        *(
            f"import {m}\n"
            for m in ("os", "sys", "subprocess", "socket", "urllib.request", "ctypes", "http")
        ),
        *(f"import {m}\n" for m in ("numpy", "pandas", "requests", "importlib", "pathlib")),
        "from os import path\n",
        "from . import thing\n",
        "import json, os as j\n",
        "open('/etc/passwd')\n",
        "o = open\n",
        "eval('1')\n",
        "exec('x = 1')\n",
        "__import__('os')\n",
        "__builtins__\n",
        "import statistics\nstatistics.sys.exit()\n",
        "().__class__.__bases__[0].__subclasses__()\n",
        "(lambda: 0).__globals__\n",
        "if False:\n    import os\n",
    ],
)
def test_anything_else_is_refused(code: str) -> None:
    said = refusal(f"{Z}z.funds()\n{code}", "zapkite", LIBRARIES) or ""
    assert "not available here" in said and "statistics" in said


def test_a_typing_mistake_keeps_pythons_own_message() -> None:
    assert refusal(f"{Z}print(z.funds()", "zapkite", LIBRARIES) is None


def test_unreadable_scripts_do_not_crash_the_check() -> None:
    refusal("print(1)\x00", "zapkite", LIBRARIES)
    refusal(f"{Z}z.now()\nx = {'(' * 5000}", "zapkite", LIBRARIES)
    refusal(f"{Z}z.now()\nx = {'-' * 50000}1", "zapkite", LIBRARIES)


def test_the_other_sources_library_gets_its_own_explanation() -> None:
    assert refusal("import slashnse as n\nn.ltp(['TCS'])", "zapkite", LIBRARIES) is None


def test_the_texts_name_every_module() -> None:
    texts = [CLAUDE.analysis, *(edits[-1][1] for edits in CLAUDE.guide_edits.values())]
    for text in texts:
        for module in ALLOWED_MODULES:
            assert re.search(rf"\b{module}\b", text), module
