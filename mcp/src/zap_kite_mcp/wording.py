"""Every text a host or user sees that depends on the address it is served from.

`MAIN` is what Claude, ChatGPT and the web app have; `MUSE` is the second address, where the
analysis tool has another name and keeps no files. Texts both share are written once with
`{tool}` standing for the analysis tool's name.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Wording:
    """The texts of one address. `{tool}`, `{libraries}` and `{reference_url}` are filled in by
    `fill`; other braces are left alone because the texts contain JSON examples."""

    tool: str
    tool_title: str
    analysis: str
    instructions: str
    list_channels: str
    guide: str
    auth_status: str
    create_watcher: str
    list_watchers: str
    choosing: str
    next_step: str
    consent: str
    # What a script that prints too much should do instead.
    print_less: str
    # Replacements in a data source's guide file, by channel id. The files are also shipped in
    # the Claude and ChatGPT plugins, so they carry the main address's wording.
    guide_edits: Mapping[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    # Descriptions for tool arguments, by tool and argument name.
    arguments: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def fill(self, text: str, **values: str) -> str:
        for name, value in {"tool": self.tool, **values}.items():
            text = text.replace("{" + name + "}", value)
        return text

    def guide_body(self, channel_id: str, body: str) -> str:
        for old, new in self.guide_edits.get(channel_id, ()):
            body = body.replace(old, new)
        return body.replace("run_python", self.tool)


INSTRUCTIONS = (
    "/markets serves several Indian market data sources (channels) from one endpoint. Call "
    "list_data_channels to see which ones this user can use, read get_data_source_guide(channel) "
    "once, then answer by writing Python and running it with {tool}(code, channel). If the "
    "user has not said which source to use and more than one could answer, ask them first. "
    "Print only compact results."
)

ANALYSIS_DESCRIPTION = """Run a Python 3 script in the /markets sandbox against ONE data source (`channel`) and return what it prints. Use it for any question about Indian markets or the user's broker account.

BEFORE THE FIRST CALL
- Call list_data_channels to see which data sources this user can use, then get_data_source_guide(channel) for the one you will use. The guide holds the library's functions, identifiers, limits and worked examples; scripts written without it usually fail. Reading it once per channel per conversation is enough.
- Choosing the channel: if the user named a data source, use it. If only one channel is available, use it. Pick a channel yourself ONLY when the user explicitly asks about their own account (their positions, holdings, funds, orders, trades, P&L: these need a channel with account data) or when just one channel covers the data asked for (for example option chains or commodities). In every other case ASK the user which data source they want before running anything, and keep their answer for the rest of the conversation. Price, chart, analysis and opinion questions ("should I buy", "can I buy", "is it a good time to sell") are market questions that several sources can answer; never read them as account questions.

HOW TO USE
- `channel` is required. A run mounts only that channel's library ({libraries}); the others are not importable in the same run. Access is wired in through a local gateway, so never ask for, print or hard-code credentials. Standard library only (json, statistics, math, datetime, csv, sqlite3, collections); pandas/numpy are NOT installed.
- Write a COMPLETE script, do the computation IN it and print ONLY the compact result (a small dict via json.dumps, or a few lines). NEVER print raw candle lists, full chains or whole holdings; every printed byte lands in your context. Aggregate, filter, round.
- Scripts can create, overwrite or delete files in the signed-in user's persistent workspace. Files persist between calls; overwritten or deleted files may not be recoverable. Arbitrary network destinations are unavailable.
- One question may need several scripts; call this tool once per script and compose the answer yourself. A failing script returns its traceback as an error: fix the code and retry; if it keeps failing, tell the user plainly what could not be done.
- Nothing here can place, modify or cancel orders. If asked to trade, say so; the user trades with their broker.
"""

LIST_CHANNELS_DESCRIPTION = """\
The data sources (channels) the signed-in user can use right now, and the ones that need a
login first. Call it before the first {tool} of a conversation, and again whenever
{tool} reports an unknown or unavailable channel. Each channel gives its id (pass it as
`channel`), what it covers, whether it holds the user's own account data and how fresh its
prices are. If the user has not said which source to use and more than one listed channel
could answer, ask the user; do not pick silently.\
"""

GUIDE_DESCRIPTION = """\
The guide for one data source: how to write scripts for it, its identifiers, limits, errors,
worked examples and the exact function reference of its Python library. Call it once per
channel before the first {tool} on that channel, and again when a script fails on a
function name or argument. Leave `topic` empty for the whole guide; pass a word from one of
the guide's section headings (for example "errors", "options", "watchers") or "reference"
(function signatures only) to get just that part.\
"""

AUTH_STATUS_DESCRIPTION = """\
Who is signed in and whether their Zerodha (Kite) session is usable right now.

Call this when {tool} reports a TokenExpired or session problem, or when the user asks
about their connection. If the session is expired or not connected, relay the returned
`message` and `appUrl`: the user logs in to Zerodha from the /markets app, never by pasting
credentials into this chat.\
"""

CREATE_WATCHER_DESCRIPTION = """\
Create a market watcher: a background check that runs a Python script on a schedule during
that market's hours (NSE/BSE 09:15–15:30, NFO/BFO 09:15–15:45, CDS 09:00–17:00, MCX
09:00–23:55 IST, Mon–Fri, exchange holidays skipped) and EMAILS the user when its condition
BECOMES true. Use it when the user asks to be alerted, notified or watched about a market
condition (price level, indicator cross, OI change).

`channel` is the data source the script runs against, chosen exactly as for {tool} (ask
the user when they have not said and more than one source could answer). A watcher on a
delayed source reacts that much later; say so. A watcher on the broker source pauses when the
broker session expires and resumes by itself after the next login; other sources keep running.
`market` is auto-detected from the script (MCX for commodities, CDS for currency, NFO for
options/futures, else NSE); pass NSE, BSE, NFO, BFO, MCX, CDS or BCD to override.

`script` runs in the same sandbox as {tool} with that channel's library, once every
`check_every_minutes`, so KEEP IT CHEAP: one or two API calls, no loops over option chains.
Resolve keys ONCE now and hard-code them in the script. Its LAST printed line MUST be exactly
one JSON object: {"met": <bool>, "value": <current number, optional>, "detail": "<short note, optional>"}
Print nothing after that line. The script is validated with one immediate dry run; if the
output violates the contract, creation is rejected and the output is returned so you can fix
the script and retry.

Alert semantics (explain to the user): the first check is a BASELINE and never alerts; a
condition already true at creation must become false and then true again. One email per
not-met→met transition with a minimum gap between alerts; the watcher expires after
`expires_in_days`.

The dry run and scheduled scripts can create, overwrite or delete files in the user's
persistent workspace, just like {tool}. Keep file changes within the user's request;
overwritten or deleted files may not be recoverable.

You canNOT modify, pause, resume or cancel watchers; the user does that on the watchers page.
ALWAYS show the user the returned pageUrl after creating one.\
"""

LIST_WATCHERS_DESCRIPTION = """\
List every watcher of the signed-in user: status (ARMED / PAUSED / ERROR / EXPIRED / CANCELLED),
condition, last checked value and detail, alert history. Read-only. Pause, resume, cancel and
edit exist only on the watchers page; send the user the pageUrl when they ask for a change.\
"""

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

NEXT_STEP = (
    "Before the first {tool} on a channel, call get_data_source_guide(channel) "
    "and follow it. Pass the same channel id to {tool}."
)

CONSENT = (
    "The assistant can read and analyse your market data and Zerodha account, run analysis "
    "scripts that keep files in your private /markets workspace, and set up the email alerts "
    "you ask for. It never places orders; you trade on Kite."
)

MAIN = Wording(
    tool="run_python",
    tool_title="Run Python on market data",
    analysis=ANALYSIS_DESCRIPTION,
    instructions=INSTRUCTIONS,
    list_channels=LIST_CHANNELS_DESCRIPTION,
    guide=GUIDE_DESCRIPTION,
    auth_status=AUTH_STATUS_DESCRIPTION,
    create_watcher=CREATE_WATCHER_DESCRIPTION,
    list_watchers=LIST_WATCHERS_DESCRIPTION,
    choosing=CHOOSING,
    next_step=NEXT_STEP,
    consent=CONSENT,
    print_less=("Print less; save large data to a file in the workspace and print a summary."),
)

MUSE_ANALYSIS_DESCRIPTION = """\
Runs a Python analysis script on Indian market data or on the user's own Zerodha account, and returns what the script prints. Use it for prices, charts, indicators, option chains, holdings, positions, funds, and today's orders and trades.

It only reads. The full list of data it can reach is at {reference_url}. It cannot place, change or cancel orders, open other websites, see another user's data, or save files. Every script starts in an empty folder that is deleted when the script ends.\
"""

MUSE_CREATE_WATCHER_DESCRIPTION = """\
Creates a price or condition alert. A Python script checks the condition on a schedule during market hours (NSE/BSE 09:15–15:30, NFO/BFO 09:15–15:45, CDS 09:00–17:00, MCX 09:00–23:55 IST, Mon–Fri, exchange holidays skipped), and /markets sends an email to the user's own /markets address when the condition becomes true. Use it when the user asks to be alerted about a market condition, such as a price level, an indicator cross or a change in open interest.

How alerts behave, for explaining them to the user:
- The first check sets the starting point and never sends an email. A condition that is already true has to become false and then true again.
- One email is sent each time the condition becomes true, with a minimum gap between emails. The alert ends after `expires_in_days`.
- An alert on delayed data reacts that much later. An alert on Zerodha data pauses when the Zerodha session ends and continues after the next login; alerts on other sources keep running.

Writing the script:
- It runs in the same sandbox as {tool}, with the library of `channel`, and keeps no files between checks.
- It runs every `check_every_minutes`, so one or two data requests are enough. Look up instrument keys once now and write them into the script.
- The last line it prints is exactly one JSON object: {"met": <bool>, "value": <current number, optional>, "detail": "<short note, optional>"}
- It is run once when the alert is created. If the last line does not match, no alert is created and the output is returned so the script can be corrected.

`market` is detected from the script (MCX for commodities, CDS for currency, NFO for options and futures, otherwise NSE); pass NSE, BSE, NFO, BFO, MCX, CDS or BCD to set it. The user can pause, resume or cancel the alert on the page at the returned pageUrl.\
"""

MUSE_LIST_WATCHERS_DESCRIPTION = """\
Lists the user's alerts, including ones created on the /markets website or in another assistant: status (ARMED, PAUSED, ERROR, EXPIRED or CANCELLED), condition, last checked value and recent emails. It only reads. The user can pause, resume or cancel alerts on the page at the returned pageUrl.\
"""

MUSE_CHOOSING = (
    "Which source to use: the one the user named, or the only one listed. Use a channel with "
    "accountData when the user asks about their own account (their positions, holdings, funds, "
    "orders, trades or P&L), and the single channel that covers the data when only one does "
    "(for example option chains or commodities). Otherwise ask the user which data source they "
    "want and keep their answer for the rest of the conversation. Price, chart, analysis and "
    "opinion questions, including 'should I buy' or 'is it a good time to sell', are market "
    "questions that several sources can answer."
)

MUSE = Wording(
    tool="analyze_markets_and_portfolio",
    tool_title="Analyse markets and your portfolio",
    analysis=MUSE_ANALYSIS_DESCRIPTION,
    instructions=INSTRUCTIONS,
    list_channels=LIST_CHANNELS_DESCRIPTION,
    guide=GUIDE_DESCRIPTION,
    auth_status=AUTH_STATUS_DESCRIPTION,
    create_watcher=MUSE_CREATE_WATCHER_DESCRIPTION,
    list_watchers=MUSE_LIST_WATCHERS_DESCRIPTION,
    choosing=MUSE_CHOOSING,
    next_step=NEXT_STEP,
    consent=(
        "The assistant can read and analyse market data and your Zerodha account by running "
        "analysis scripts, and set up the email alerts you ask for. The scripts keep no files. "
        "It never places orders; you trade on Kite."
    ),
    print_less="Print a summary instead.",
    guide_edits={
        "kite": (
            (
                "- Files persist in the working directory between calls: save big fetched data in\n"
                "  one script, read it back in the next.\n",
                "- Each script starts in an empty folder that is deleted when it ends, so fetch and\n"
                "  calculate in the same script.\n",
            ),
            (
                "- `run_python` can create, overwrite, or delete files in the user's persistent\n"
                "  workspace. It is therefore a write-capable, potentially destructive tool;\n"
                "  overwritten or deleted files may not be recoverable. Limit file changes to\n"
                "  the requested analysis and preserve existing files unless changing them is\n"
                "  necessary and authorized. Arbitrary network access is unavailable; the gateway\n"
                "  is limited to the connected user's allowed Kite read endpoints.\n",
                "- Scripts have no network access except the data gateway, which is limited to the\n"
                "  connected user's Kite read endpoints.\n",
            ),
            (
                "Say open/closed ONLY from those — never from the clock in\nyour head.",
                "Use those to say whether a market is open,\nnot the current time.",
            ),
        ),
        "nse": (
            (
                "There is **no broker account** on this server:",
                "There is **no broker account** in this data source:",
            ),
            (
                "say this thread uses NSE market\ndata only.",
                "say this data source has NSE market\ndata only.",
            ),
            ("**`run_python(code)`**", '**`run_python(code, channel="nse")`**'),
            (
                "- Files persist in the working directory between calls. Scripts are killed",
                "- Each script starts in an empty folder that is deleted when it ends. Scripts are killed",
            ),
        ),
    },
    arguments={
        "analyze_markets_and_portfolio": {
            "code": (
                "The complete Python script, written from get_data_source_guide(channel). It does "
                "the calculation and prints a short result, not raw candles or whole option chains."
            ),
            "timeout_seconds": "Time limit for the script in seconds. 0 uses the default of 60; the most is 180.",
        },
        "get_data_source_guide": {
            "topic": 'Empty for the whole guide, a word from a section heading, or "reference" for function signatures.',
        },
        "create_watcher": {
            "symbol": "The instrument the alert is about, for example NSE:INFY.",
            "label": "The condition in plain words, shown to the user and in the email.",
            "script": "The Python script that checks the condition.",
            "check_every_minutes": "Minutes between checks, 1 to 120.",
            "expires_in_days": "Days until the alert ends, 1 to 30.",
            "market": "Whose trading hours to follow, or auto.",
        },
    },
)
