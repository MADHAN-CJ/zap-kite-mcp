"""Data channels: the data sources one MCP endpoint serves.

A channel is a Python library the sandbox can mount plus the model-facing guide that teaches
it. Which channels a user can run depends on the server's configuration and on that user's
broker connection; the tool list never changes, so availability is reported as data.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict

from slashnse.schema import reference as nse_reference
from zapkite.markets import HOURS
from zapkite.schema import reference as kite_reference

from .broker import Broker, Creds
from .config import Settings

_PACKAGED = Path(__file__).resolve().parent / "guides"
_SOURCE = Path(__file__).resolve().parents[2]
_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
_HEADING = re.compile(r"^## +(.+?)\s*$", re.MULTILINE)
REFERENCE_TOPIC = "reference"


@dataclass(frozen=True)
class Channel:
    id: str
    name: str
    library: str
    alias: str
    covers: str
    timing: str
    account_data: bool
    needs_broker: bool
    markets: tuple[str, ...]
    guide_file: str
    reference: Callable[[], str]


KITE = Channel(
    id="kite",
    name="Zerodha (Kite)",
    library="zapkite",
    alias="z",
    covers=(
        "The user's own Zerodha account (positions, holdings, funds, orders, trades, mutual "
        "funds, GTTs) and live market data: NSE/BSE stocks and indices, NFO/BFO futures and "
        "options with derived chains and greeks, MCX commodities, CDS/BCD currency."
    ),
    timing="live",
    account_data=True,
    needs_broker=True,
    markets=tuple(HOURS),
    guide_file="SKILL.md",
    reference=kite_reference,
)
NSE = Channel(
    id="nse",
    name="NSE market data",
    library="slashnse",
    alias="n",
    covers=(
        "NSE stocks, NSE indices and NFO futures: prices, intraday and daily candles with "
        "NSE's official closes and settlement prices, continuous futures. No account data, "
        "no options, no BSE or MCX."
    ),
    timing="15 minutes delayed",
    account_data=False,
    needs_broker=False,
    markets=("NSE", "NFO"),
    guide_file="SKILL-NSE.md",
    reference=nse_reference,
)
ALL: tuple[Channel, ...] = (KITE, NSE)

CHOOSING = (
    "Which source to use: if the user named one, use it. If only one channel is listed, use "
    "it. Use a channel with accountData without asking ONLY when the user explicitly asks "
    "about their own account (their positions, holdings, funds, orders, trades or P&L), and "
    "use the single channel that covers the data when only one does (for example option "
    "chains or commodities). In every other case, ASK the user which data source they want "
    "before running anything, and keep their answer for the rest of the conversation. Price, "
    "chart, analysis and opinion questions, including 'should I buy', 'can I buy' or 'is it "
    "a good time to sell', are market questions that several sources can answer: never treat "
    "them as account questions."
)


class ChannelInfo(TypedDict):
    id: str
    name: str
    status: str
    timing: str
    accountData: bool
    covers: str
    library: str


class UnavailableChannel(TypedDict):
    id: str
    name: str
    reason: str
    message: str
    connectUrl: NotRequired[str]
    covers: str


class ChannelList(TypedDict):
    channels: list[ChannelInfo]
    unavailable: list[UnavailableChannel]
    choosing: str
    next: str


def broker_message(reason: str, app_url: str) -> str:
    return {
        "not_connected": f"Zerodha is not connected to this /markets account yet. Open {app_url} and log in to Zerodha, then try again.",
        "token_expired": f"The Zerodha session has expired (Kite sessions end every morning). Open {app_url} and log in to Zerodha again, then try again.",
        "disconnected": f"Zerodha was disconnected from this /markets account. Open {app_url} and log in to Zerodha again, then try again.",
    }[reason]


def steering_hint(stderr: str, channel: Channel, served: tuple[Channel, ...]) -> str:
    """What to tell the model after a failed run, when the traceback shows it guessed."""
    for other in served:
        if other is not channel and f"No module named '{other.library}'" in stderr:
            return (
                f'`{other.library}` belongs to channel "{other.id}". This run used channel '
                f'"{channel.id}", where only `{channel.library}` is importable. Run the script '
                f'with channel="{other.id}" or rewrite it for `{channel.library}`.'
            )
    guessed = ("AttributeError", "ModuleNotFoundError", "unexpected keyword argument", "NameError")
    if any(sign in stderr for sign in guessed):
        return (
            f'Exact function names and arguments: get_data_source_guide(channel="{channel.id}", '
            f'topic="{REFERENCE_TOPIC}"). pandas and numpy are not installed.'
        )
    return ""


class UnknownChannel(ValueError):
    pass


class UnknownTopic(ValueError):
    pass


class Channels:
    def __init__(self, settings: Settings, broker: Broker) -> None:
        self._settings = settings
        self._broker = broker
        self._guides: dict[str, str] = {}

    def served(self) -> tuple[Channel, ...]:
        """Channels this server is configured for, whoever the user is."""
        return tuple(c for c in ALL if c is not NSE or self._settings.nse_enabled)

    def ids(self) -> list[str]:
        return [c.id for c in self.served()]

    def get(self, channel_id: str) -> Channel:
        wanted = channel_id.strip().lower()
        for c in self.served():
            if c.id == wanted:
                return c
        raise UnknownChannel(channel_id)

    def broker_ids(self) -> list[str]:
        return [c.id for c in ALL if c.needs_broker]

    def blocked(self, channel: Channel, user_id: str) -> str | None:
        """Why this user cannot run `channel` right now (a broker reason), or None."""
        if not channel.needs_broker:
            return None
        creds = self._broker.creds(user_id)
        return None if isinstance(creds, Creds) else creds

    def listing(self, user_id: str) -> ChannelList:
        usable: list[ChannelInfo] = []
        unavailable: list[UnavailableChannel] = []
        app_url = self._settings.app_url
        for c in self.served():
            reason = self.blocked(c, user_id)
            if reason is None:
                usable.append(
                    ChannelInfo(
                        id=c.id,
                        name=c.name,
                        status="active",
                        timing=c.timing,
                        accountData=c.account_data,
                        covers=c.covers,
                        library=c.library,
                    )
                )
            else:
                unavailable.append(
                    UnavailableChannel(
                        id=c.id,
                        name=c.name,
                        reason=reason,
                        message=broker_message(reason, app_url),
                        connectUrl=app_url,
                        covers=c.covers,
                    )
                )
        return ChannelList(
            channels=usable,
            unavailable=unavailable,
            choosing=CHOOSING,
            next=(
                "Before the first run_python on a channel, call get_data_source_guide(channel) "
                "and follow it. Pass the same channel id to run_python."
            ),
        )

    def summary(self, user_id: str) -> str:
        """One line naming what this user can run now, for steering errors."""
        listing = self.listing(user_id)
        parts = [f'"{c["id"]}" ({c["name"]}, {c["timing"]})' for c in listing["channels"]]
        line = "Available now: " + (", ".join(parts) if parts else "none") + "."
        for u in listing["unavailable"]:
            line += f' "{u["id"]}" needs a login: {u["message"]}'
        return line

    def _body(self, channel: Channel) -> str:
        cached = self._guides.get(channel.id)
        if cached is not None:
            return cached
        for path in (_PACKAGED / f"{channel.id}.md", _SOURCE / channel.guide_file):
            if path.is_file():
                body = _FRONTMATTER.sub("", path.read_text(encoding="utf-8"), count=1).strip()
                self._guides[channel.id] = body
                return body
        raise FileNotFoundError(f"guide for channel {channel.id!r} is not installed")

    def topics(self, channel: Channel) -> list[str]:
        return [*_HEADING.findall(self._body(channel)), REFERENCE_TOPIC]

    def guide(self, channel: Channel, topic: str = "") -> str:
        """The channel's guide: all of it, or the one `## ` section whose heading matches."""
        body = self._body(channel)
        header = (
            f"# Data source `{channel.id}`: {channel.name} ({channel.timing})\n\n"
            f'Scripts for this source run with run_python(code, channel="{channel.id}") and '
            f"start with `import {channel.library} as {channel.alias}`. No other data library "
            'is importable in that run. Where this guide says what "this server" has or lacks, '
            "it means this data source; list_data_channels shows the user's other sources.\n"
        )
        reference = (
            f"## Function reference ({channel.library}; exact signatures, "
            f"{channel.alias}.<name>)\n\n{channel.reference()}"
        )
        wanted = topic.strip().lower()
        if not wanted:
            return f"{header}\n{body}\n\n{reference}\n"
        if wanted == REFERENCE_TOPIC:
            return f"{header}\n{reference}\n"
        matches = list(_HEADING.finditer(body))
        for i, m in enumerate(matches):
            if wanted in m.group(1).lower():
                end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
                return f"{header}\n{body[m.start() : end].rstrip()}\n"
        raise UnknownTopic(topic)
