from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import sys
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NotRequired, TypedDict
from urllib.parse import parse_qs, urlencode, urlparse

import anyio
import httpx
import psycopg
import uvicorn
from dotenv import load_dotenv
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import (
    build_metadata,
    cors_middleware,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, InputRequiredResult, ToolAnnotations
from mcp.types import Tool as MCPTool
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from slashnse.schema import reference as nse_reference

from . import docs, pages
from .broker import Broker
from .channels import (
    Channel,
    ChannelList,
    Channels,
    UnknownChannel,
    UnknownTopic,
    broker_message,
    steering_hint,
)
from .config import (
    CLAUDE_ORIGIN,
    MAIN_ORIGIN,
    MAX_REQUEST_BYTES,
    MUSE_ALERTS_SCOPE,
    MUSE_ORIGIN,
    SCOPE,
    ConfigError,
    Settings,
    load_settings,
)
from .db import Database
from .gateway import MARKET_STATUS_PATH, Gateway, RunTokens
from .gateway import READ_PATHS as KITE_READ_PATHS
from .identity import Identity, IdentityError
from .limits import Busy, CallLimit, RunSlots
from .mail import Mailer
from .nse_gateway import READ_PATHS as NSE_READ_PATHS
from .nse_gateway import NseGateway
from .oauth import LoginExpired, OAuthProvider, Resolver
from .runner import Runner
from .sessions import MarketSessions
from .stock_list import StockList
from .watchers import BROKER_REASONS, ChangeRefused, Watchers, keeps_files
from .wording import (
    CANCEL_WATCHER_DESCRIPTION,
    MAIN,
    MANAGE_ALERTS,
    MUSE,
    PAUSE_WATCHER_DESCRIPTION,
    READ_ONLY,
    RESUME_WATCHER_DESCRIPTION,
    Wording,
)

log = logging.getLogger("zap_kite_mcp")

PROFILE_DESCRIPTION = """\
The signed-in /markets account: a stable opaque id plus the user's name and email. Hosts use
it to label which account is connected; prefer auth_status for anything about the Zerodha session.\
"""

NOT_SIGNED_IN = "Not signed in. Reconnect the /markets connector in your AI assistant."

NSE_RULES = """Run a Python 3 script in the /markets NSE data sandbox and return what it prints. Use it for ANY Indian market data question this server covers: NSE stocks (all series), NSE indices (NIFTY 50, NIFTY BANK, FINNIFTY, sectoral...) and NFO index/stock FUTURES: latest prices, today's OHLC and change vs NSE's official previous close, intraday candles (1-60 min), daily candles with NSE's official closes and futures settlement prices, continuous front-month futures, instrument lookup, market status and holidays. Data is 15 MINUTES DELAYED. There is NO broker account here (no positions, holdings, funds, orders) and NO options, depth, BSE or MCX.

HOW TO USE
- Write a COMPLETE script that does `import slashnse as n`. It is pre-installed and read-only; data access is wired in through a local gateway, so never ask for, print or hard-code credentials. Standard library only (json, statistics, math, datetime, csv, sqlite3, collections); pandas/numpy are NOT installed.
- Do the computation IN the script and print ONLY the compact result (a small dict via json.dumps, or a few lines). NEVER print raw candle lists; every printed byte lands in your context. Aggregate, filter, round.
- Scripts can create, overwrite, or delete files in the signed-in user's persistent workspace. Files persist between calls. Arbitrary network destinations are unavailable.
- One question may need several scripts; call this tool once per script and compose the answer yourself. A failing script returns its traceback as an error: fix the code and retry; if it keeps failing, tell the user plainly what could not be done.
- Each script has a budget of about 40 data requests (CallBudgetExceeded): pass many instruments to ONE n.ltp([...]) / n.ohlc([...]) call (200 per request) instead of looping.
- REFS: "NSE:RELIANCE", "RELIANCE", "NIFTY" / "BANKNIFTY" / "FINNIFTY" / "MIDCPNIFTY" / "NIFTYNXT50" (index aliases), "NSE_IDX:NIFTY 50", a futures trade symbol "NIFTY29DEC26FUT", an ISIN. Unknown refs raise InstrumentNotFound (single calls) or are listed in n.meta()["missing"] (batch calls); try n.search_instruments(q). Futures: n.futures_list("NIFTY")[0] is the front month; n.continuous_futures("NIFTY") for history across expiries.
- ACCURACY: daily rows carry source "official" (NSE's end-of-day file) or "computed" (from the minute feed, normally today, partial=True until the day's last bar). NSE's official close is NOT the last trade (closing auction / VWAP rules), so quote official closes from daily rows or ohlc()["official_close"]; ohlc() change/change_pct are against NSE's official previous close. Candle times are IST bar OPEN times.
- Hours: NSE cash and indices 09:15-15:30 IST (closing auction to 15:40, post-close to 16:00), NFO futures 09:15-15:45, Mon-Fri except holidays; check n.market_status(). Money is ₹. Always tell the user prices are 15 minutes delayed and give n.meta()["data_as_of"] when timing matters.
- Nothing here can place orders.

slashnse REFERENCE (exact signatures; n.<name>):
"""

NSE_AUTH_STATUS_DESCRIPTION = """\
Who is signed in to /markets. The NSE data tools need no broker login; call this when
run_python reports a sign-in problem or the user asks which account is connected.\
"""


@dataclass
class App:
    settings: Settings
    db: Database
    mailer: Mailer
    identity: Identity
    broker: Broker
    tokens: RunTokens
    gateway: Gateway
    nse_gateway: NseGateway
    runner: Runner
    watchers: Watchers
    provider: OAuthProvider
    sessions: MarketSessions
    channels: Channels
    stock_list: StockList
    wording: Wording = MAIN
    origin: str = MAIN_ORIGIN

    def close(self) -> None:
        self.sessions.close()
        self.db.close()


def build_app(
    settings: Settings,
    *,
    kite_transport: httpx.AsyncBaseTransport | None = None,
    mail_client: httpx.Client | None = None,
    cimd_transport: httpx.AsyncBaseTransport | None = None,
    cimd_resolver: Resolver | None = None,
    slash_api_transport: httpx.AsyncBaseTransport | None = None,
) -> App:
    db = Database(settings.database_url)
    db.migrate()
    mailer = Mailer(settings, mail_client)
    identity = Identity(settings, db, mailer)
    broker = Broker(settings, db)
    tokens = RunTokens()
    gateway_url = f"http://{settings.host}:{settings.port}"
    stock_list = StockList(
        settings.cache_dir / "stock-list",
        settings.kite_base_url,
        kite_transport if isinstance(kite_transport, httpx.BaseTransport) else None,
    )
    runner = Runner(settings, tokens, gateway_url, stock_list)
    watchers_ref: list[Watchers] = []

    def on_token_expired(user_id: str) -> None:
        if broker.mark_token_expired(user_id) and watchers_ref:
            watchers_ref[0].pause_for_broker(user_id, BROKER_REASONS["token_expired"])

    sessions = MarketSessions(
        settings,
        transport=slash_api_transport
        if isinstance(slash_api_transport, httpx.BaseTransport)
        else None,
    )
    gateway = Gateway(
        settings,
        broker,
        tokens,
        on_token_expired,
        transport=kite_transport,
        sessions=sessions.snapshot,
    )
    nse_gateway = NseGateway(settings, tokens, transport=slash_api_transport)
    channels = Channels(settings, broker)
    watchers = Watchers(settings, db, broker, runner, mailer, identity, channels, sessions=sessions)
    watchers_ref.append(watchers)
    cimd_http = httpx.AsyncClient(transport=cimd_transport) if cimd_transport else None
    provider = OAuthProvider(settings, db, cimd_http, cimd_resolver)
    return App(
        settings,
        db,
        mailer,
        identity,
        broker,
        tokens,
        gateway,
        nse_gateway,
        runner,
        watchers,
        provider,
        sessions,
        channels,
        stock_list,
    )


def muse_view(app: App) -> App:
    """The app as served on the second address: its own sign-in and run limit, everything else
    (accounts, sandbox, Kite limits, watchers) shared. The trusted-app grant and the OpenAI
    domain check belong to the main address only."""
    settings = replace(
        app.settings,
        public_url=app.settings.muse_url,
        # The address as users enter it: no slash after a path.
        mcp_path="" if urlparse(app.settings.muse_url).path else "/",
        muse_url="",
        max_concurrent_runs=app.settings.muse_max_concurrent_runs,
        trusted_client_id="",
        trusted_client_secret="",
        assertion_secret="",
        openai_apps_challenge="",
    )
    return replace(
        app,
        settings=settings,
        provider=app.provider.for_address(settings),
        identity=app.identity.with_limits(),
        channels=app.channels.worded(MUSE),
        wording=MUSE,
        origin=MUSE_ORIGIN,
    )


# Sign-in pages: never inside another site's frame, never cached, no address passed on.
PAGE_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

MARKET_SECTION = "--- market ---"


def with_market_stamp(text: str, stamp: dict[str, Any]) -> str:
    """Insert the exchange calendar ("NFO": "open until 15:45", …) between the head line and
    the stdout section of a run result, so the model (and the app) read open/closed from the
    exchange calendar instead of guessing from the clock. Before stdout so existing parsers that
    slice from "--- stdout ---" are unaffected."""
    marker = "--- stdout ---"
    block = f"{MARKET_SECTION}\n{json.dumps(stamp, ensure_ascii=False)}\n"
    i = text.find(marker)
    return text + "\n" + block.rstrip("\n") if i < 0 else text[:i] + block + text[i:]


class Sweeper(threading.Thread):
    """Checks watchers on a timer and, when given one, keeps the shared stock list fresh."""

    def __init__(
        self, watchers: Watchers, interval_s: int, stock_list: StockList | None = None
    ) -> None:
        super().__init__(name="watcher-sweeper", daemon=True)
        self._watchers = watchers
        self._stock_list = stock_list
        self._interval = max(5, interval_s)
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                if self._stock_list is not None:
                    self._stock_list.refresh()
                self._watchers.sweep()
            except Exception:
                log.exception("sweep crashed")

    def stop(self) -> None:
        self._stop.set()


class AuthStatus(TypedDict):
    signedIn: bool
    email: str | None
    broker: str | None
    kiteUserId: str | None
    sessionExpiresAt: str | None
    appUrl: str | None
    message: str | None


class WatcherCreated(TypedDict):
    created: bool
    error: str | None
    watcher: dict[str, Any] | None


class WatcherChanged(TypedDict):
    watcher: dict[str, Any]
    note: str | None
    pageUrl: str


class WatcherList(TypedDict):
    watchers: list[dict[str, Any]]
    pageUrl: str
    managing: str


class Profile(TypedDict):
    id: str
    name: NotRequired[str | None]
    email: NotRequired[str | None]


def oauth_scheme(*scopes: str) -> dict[str, Any]:
    return {"securitySchemes": [{"type": "oauth2", "scopes": list(scopes)}]}


OAUTH_SCHEME = oauth_scheme(SCOPE)
# How long a call on the second address waits for its script to start, and what it then says.
MUSE_MAX_WAIT_S = 20
MUSE_RETRY_S = 30
PROFILE_TOOL = "profile"
CHANNEL_TOOLS = ("get_data_source_guide", "create_watcher")
CHANNEL_ARGUMENT = (
    "Id of the data source to use, from list_data_channels. Required; if the user has not "
    "said which source to use and more than one could answer, ask them first."
)


class KiteServer(MCPServer[Any]):
    """MCPServer that publishes two schema details the SDK cannot express: the closed object
    schema ChatGPT requires on the profile tool, and `channel` as a required enum. The tool
    functions keep `channel` optional so a missing or unknown value is answered with the
    user's real data sources instead of a bare validation error."""

    channel_ids: tuple[str, ...] = ()
    wording: Wording = MAIN
    # Called with a tool before it runs; raises when this user may not call it now.
    guard: Callable[[MCPTool], None] | None = None

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        if self.guard is not None:
            tool = next((t for t in await super().list_tools() if t.name == name), None)
            if tool is not None:
                self.guard(tool)
        return await super().call_tool(name, arguments, context)

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        for tool in tools:
            if tool.name == PROFILE_TOOL and tool.output_schema is not None:
                tool.output_schema["additionalProperties"] = False
            if tool.name in (self.wording.tool, *CHANNEL_TOOLS):
                schema = tool.input_schema
                schema["properties"]["channel"] = {
                    "type": "string",
                    "enum": list(self.channel_ids),
                    "description": CHANNEL_ARGUMENT,
                }
                required = [r for r in schema.get("required", []) if r != "channel"]
                schema["required"] = [*required, "channel"]
            for name, text in self.wording.arguments.get(tool.name, {}).items():
                tool.input_schema["properties"][name]["description"] = text
            if tool.name == self.wording.tool:
                tool.input_schema["title"] = f"{tool.name}Arguments"
        access = get_access_token()
        if access is not None and (access.claims or {}).get("origin") == CLAUDE_ORIGIN:
            return [self._for_claude(tool) for tool in tools]
        return tools

    def _for_claude(self, tool: MCPTool) -> MCPTool:
        """The tool as Claude sees it. A copy: the schemas are shared with every other login."""
        texts = self.wording.for_claude.get(tool.name)
        if texts is None:
            return tool
        tool = tool.model_copy(deep=True)
        if texts.description is not None:
            tool.description = texts.description
        for name, text in texts.arguments.items():
            tool.input_schema["properties"][name]["description"] = text
        return tool


GATEWAY_PATHS: dict[str, tuple[str, ...]] = {
    "kite": (*KITE_READ_PATHS, MARKET_STATUS_PATH),
    "nse": tuple(sorted(NSE_READ_PATHS)),
}


def operations_reference(served: tuple[Channel, ...]) -> str:
    """Everything an analysis script can reach, per data source: the public review document."""
    parts = [
        "/markets: operations available to analysis scripts",
        "",
        "Scripts run in a sandbox without network access. The only way out is a read gateway "
        "that accepts GET requests on the paths listed here, for the signed-in user. No path "
        "places, modifies or cancels an order. Email alerts are created only by the separate "
        "create_watcher tool.",
    ]
    for c in served:
        paths = "\n".join(f"  GET {p}" for p in GATEWAY_PATHS.get(c.id, ()))
        parts += [
            "",
            f"== Data source `{c.id}`: {c.name} ({c.timing}) ==",
            "",
            "Gateway paths (GET only; sub-paths of a listed path are reads of the same kind):",
            paths,
            "",
            f"Library `{c.library}` (imported as `{c.alias}`):",
            "",
            c.reference(),
        ]
    return "\n".join(parts) + "\n"


def _is_openai_host(ctx: Context[Any, Any]) -> bool:
    meta = ctx.request_context.meta or {}
    return any(str(key).startswith("openai/") for key in meta)


def build_server(app: App, *, main_address: bool = True) -> KiteServer:
    s = app.settings
    w = app.wording
    keep_files = keeps_files(app.origin)
    served = app.channels.served()
    description = w.fill(
        w.analysis,
        libraries=", ".join(f'"{c.id}" → `import {c.library} as {c.alias}`' for c in served),
        reference_url=f"{s.public_url}/reference",
    )

    server = KiteServer(
        "slash-markets-kite",
        instructions=w.fill(w.instructions),
        auth_server_provider=app.provider,
        auth=AuthSettings(
            issuer_url=s.public_url,  # type: ignore[arg-type]
            resource_server_url=s.mcp_url,  # type: ignore[arg-type]
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=list(app.provider.scopes),
                default_scopes=list(app.provider.scopes),
            ),
            required_scopes=[app.provider.read_scope],
            validate_token_resource=False,
            identity_assertion_enabled=s.identity_assertion_enabled,
        ),
    )
    server.channel_ids = tuple(c.id for c in served)
    server.wording = w
    if main_address:
        read_scheme = write_scheme = OAUTH_SCHEME
        slots = RunSlots(s.max_concurrent_runs)
    else:
        read_scheme = oauth_scheme(app.provider.read_scope)
        write_scheme = oauth_scheme(app.provider.read_scope, MUSE_ALERTS_SCOPE)
        slots = RunSlots(s.max_concurrent_runs, per_user=1, max_wait_s=MUSE_MAX_WAIT_S)
        server.guard = _muse_guard(app)

    @asynccontextmanager
    async def run_slot(user_id: str) -> AsyncIterator[float]:
        try:
            async with slots.slot(user_id) as waited:
                yield waited
        except Busy:
            raise ToolError(w.busy.replace("{seconds}", str(MUSE_RETRY_S))) from None

    def subject() -> str | None:
        access = get_access_token()
        return access.subject if access and access.subject else None

    def origin() -> str:
        """Where an alert made by this call belongs."""
        access = get_access_token()
        if main_address or access is None:
            return app.origin
        return str((access.claims or {}).get("origin") or app.origin)

    @server.tool(
        name="list_data_channels",
        title="List data sources",
        description=w.fill(w.list_channels),
        annotations=ToolAnnotations(
            title="List data sources",
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=False,
        ),
        meta=read_scheme,
    )
    async def list_data_channels() -> ChannelList:
        user_id = subject()
        if user_id is None:
            raise ToolError(NOT_SIGNED_IN)
        return await anyio.to_thread.run_sync(app.channels.listing, user_id)

    @server.tool(
        name="get_data_source_guide",
        title="Guide for a data source",
        description=w.fill(w.guide),
        annotations=ToolAnnotations(
            title="Guide for a data source",
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=False,
        ),
        meta=read_scheme,
        structured_output=False,
    )
    async def get_data_source_guide(channel: str = "", topic: str = "") -> str:
        user_id = subject()
        if user_id is None:
            raise ToolError(NOT_SIGNED_IN)
        try:
            source = app.channels.get(channel)
        except UnknownChannel:
            raise ToolError(await unknown_channel(channel, user_id)) from None
        try:
            text = app.channels.guide(source, topic)
        except UnknownTopic:
            topics = ", ".join(f'"{t}"' for t in app.channels.topics(source))
            raise ToolError(
                f'No section of the "{source.id}" guide matches topic {topic!r}. Sections: '
                f"{topics}. Leave topic empty for the whole guide."
            ) from None
        reason = await anyio.to_thread.run_sync(app.channels.blocked, source, user_id)
        if reason is not None:
            text += f"\n[This source is not usable yet: {broker_message(reason, s.app_url)}]\n"
        return text

    async def unknown_channel(channel: str, user_id: str) -> str:
        summary = await anyio.to_thread.run_sync(app.channels.summary, user_id)
        asked = f"Unknown channel {channel!r}." if channel.strip() else "`channel` is required."
        return (
            f"{asked} {summary} Pass one of these ids as `channel`; if the user has not said "
            "which data source to use and more than one could answer, ask them first. "
            "Call get_data_source_guide(channel) before writing the script."
        )

    @server.tool(
        name=w.tool,
        title=w.tool_title,
        description=description,
        annotations=ToolAnnotations(
            title=w.tool_title,
            read_only_hint=not keep_files,
            destructive_hint=keep_files,
            idempotent_hint=not keep_files,
            open_world_hint=False,
        ),
        meta=read_scheme,
        structured_output=False,
    )
    async def run_python(
        code: str, ctx: Context[Any, Any], channel: str = "", timeout_seconds: int = 0
    ) -> str:
        """code: the complete Python script. channel: the data source id. timeout_seconds: wall-clock limit (default 60, max 180; hosts with a shorter tool timeout, such as ChatGPT, are capped at about 50 s, so keep scripts cheap)."""
        user_id = subject()
        if user_id is None:
            return NOT_SIGNED_IN
        if not code.strip():
            raise ToolError("Empty script. Pass the complete Python source in `code`.")
        try:
            source = app.channels.get(channel)
        except UnknownChannel:
            raise ToolError(await unknown_channel(channel, user_id)) from None
        reason = await anyio.to_thread.run_sync(app.channels.blocked, source, user_id)
        if reason is not None:
            listing = await anyio.to_thread.run_sync(app.channels.listing, user_id)
            others = ", ".join(
                f'"{c["id"]}" ({c["name"]}, {c["timing"]})' for c in listing["channels"]
            )
            text = broker_message(reason, s.app_url)
            return f"{text}\n\nData sources usable right now: {others}." if others else text
        timeout = timeout_seconds or s.script_timeout_s
        if _is_openai_host(ctx):
            timeout = min(timeout, s.script_timeout_openai_s)
        async with run_slot(user_id) as waited:
            # Hosts count from the call, so time spent waiting is time the script does not have.
            longest = w.script_limit_s and max(1, math.ceil(w.script_limit_s - waited))
            result = await anyio.to_thread.run_sync(
                lambda: app.runner.run(
                    user_id,
                    code,
                    timeout,
                    kind=source.id,
                    print_less=w.print_less,
                    keep_files=keep_files,
                    max_timeout_s=longest,
                )
            )
        text = with_market_stamp(
            result.text(), await anyio.to_thread.run_sync(app.sessions.compact)
        )
        after = await anyio.to_thread.run_sync(app.channels.blocked, source, user_id)
        if after is not None:
            text += f"\n\n[{broker_message(after, s.app_url)}]"
        if result.exit_code != 0:
            hint = steering_hint(result.stderr, source, served)
            raise ToolError(f"{text}\n\n[{hint}]" if hint else text)
        return text

    @server.tool(
        name="auth_status",
        title="Zerodha connection status",
        description=w.fill(w.auth_status),
        annotations=ToolAnnotations(
            title="Zerodha connection status",
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=False,
        ),
        meta=read_scheme,
    )
    async def auth_status() -> AuthStatus:
        user_id = subject()
        if user_id is None:
            return AuthStatus(
                signedIn=False,
                email=None,
                broker=None,
                kiteUserId=None,
                sessionExpiresAt=None,
                appUrl=s.app_url,
                message=NOT_SIGNED_IN,
            )
        email = await anyio.to_thread.run_sync(app.identity.email_of, user_id)
        conn = await anyio.to_thread.run_sync(app.broker.connection, user_id)
        return AuthStatus(
            signedIn=True,
            email=email,
            broker=conn.status,
            kiteUserId=conn.kite_user_id,
            sessionExpiresAt=conn.expires_at.isoformat() if conn.expires_at else None,
            appUrl=s.app_url,
            message=None if conn.status == "active" else broker_message(conn.status, s.app_url),
        )

    if main_address:

        @server.tool(
            name=PROFILE_TOOL,
            title="Signed-in /markets account",
            description=PROFILE_DESCRIPTION,
            annotations=ToolAnnotations(
                title="Signed-in /markets account",
                read_only_hint=True,
                destructive_hint=False,
                open_world_hint=False,
            ),
            meta={**read_scheme, "openai/profile": True},
        )
        async def profile() -> Profile:
            user_id = subject()
            if user_id is None:
                raise ToolError(NOT_SIGNED_IN)
            email = await anyio.to_thread.run_sync(app.identity.email_of, user_id)
            conn = await anyio.to_thread.run_sync(app.broker.connection, user_id)
            return Profile(id=user_id, name=conn.user_name, email=email)

    @server.tool(
        name="create_watcher",
        title="Create a market watcher",
        description=w.fill(w.create_watcher),
        annotations=ToolAnnotations(
            title="Create a market watcher",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        meta=write_scheme,
    )
    async def create_watcher(
        symbol: str,
        label: str,
        script: str,
        check_every_minutes: int = 1,
        expires_in_days: int = 30,
        market: str = "auto",
        channel: str = "",
    ) -> WatcherCreated:
        user_id = subject()
        if user_id is None:
            return WatcherCreated(created=False, error=NOT_SIGNED_IN, watcher=None)
        async with run_slot(user_id):
            result = await anyio.to_thread.run_sync(
                app.watchers.create,
                user_id,
                symbol,
                label,
                script,
                check_every_minutes,
                expires_in_days,
                market,
                channel,
                origin(),
            )
        if isinstance(result, str):
            return WatcherCreated(created=False, error=result, watcher=None)
        return WatcherCreated(created=True, error=None, watcher=result)

    @server.tool(
        name="list_watchers",
        title="List market watchers",
        description=w.fill(w.list_watchers),
        annotations=ToolAnnotations(
            title="List market watchers",
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=False,
        ),
        meta=read_scheme,
    )
    async def list_watchers() -> WatcherList:
        user_id = subject()
        if user_id is None:
            raise ToolError(NOT_SIGNED_IN)
        rows = await anyio.to_thread.run_sync(app.watchers.list_for, user_id)
        return WatcherList(watchers=rows, pageUrl=s.app_url, managing=w.watcher_managing)

    if not main_address:
        _change_tools(server, app, subject, write_scheme)
        _disconnect_route(server, app)

        @server.custom_route("/docs", methods=["GET"])
        async def documentation(_: Request) -> HTMLResponse:
            return HTMLResponse(docs.page(await server.list_tools(), served, s, w))

    def page(title: str, body: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(
            pages.shell(title, body, s.app_url),
            status_code=status,
            headers=None if main_address else PAGE_HEADERS,
        )

    expired_page: Callable[[], HTMLResponse] = lambda: page(  # noqa: E731
        "Sign in",
        pages.error_box("Login session expired. Go back to your AI assistant and connect again."),
        400,
    )

    def access_choice(t: dict[str, Any], picked: str) -> str:
        """What the user can allow, when this address has a choice and the client asked for it."""
        if not w.access:
            return ""
        options = w.access if app.provider.txn_offers_alerts(t) else w.access[:1]
        if len(options) == 1:
            picked = options[0][0]
        return pages.choices("access", "What may the assistant do?", options, picked)

    async def requested_by(t: dict[str, Any]) -> str:
        client = await app.provider.get_client(str(t.get("client_id") or ""))
        name = (client.client_name if client else None) or "An AI assistant"
        return pages.requested_by(name, urlparse(str(t.get("redirect_uri") or "")).hostname or "")

    @server.custom_route("/reference", methods=["GET"])
    async def reference(_: Request) -> PlainTextResponse:
        return PlainTextResponse(operations_reference(served))

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "service": "zap-kite-mcp", "mcp": s.mcp_url})

    @server.custom_route("/login", methods=["GET"])
    async def login(request: Request) -> HTMLResponse:
        txn_id = request.query_params.get("txn", "")
        t = app.provider.txn(txn_id)
        if t is None:
            return expired_page()
        hidden = pages.hidden("txn", txn_id)
        if t.get("email"):
            return page(
                "Sign in", pages.otp_form(f"{s.public_url}/login/otp", t["email"], hidden=hidden)
            )
        return page(
            "Sign in",
            pages.email_form(
                f"{s.public_url}/login/email",
                "Connect your AI assistant to your /markets account",
                w.consent,
                await requested_by(t),
                hidden,
                access_choice(t, ""),
            ),
        )

    @server.custom_route("/login/email", methods=["POST"])
    async def login_email(request: Request) -> HTMLResponse:
        form = await request.form()
        txn_id, email = str(form.get("txn") or ""), str(form.get("email") or "")
        t = app.provider.txn(txn_id)
        if t is None:
            return expired_page()
        hidden = pages.hidden("txn", txn_id)
        picked = str(form.get("access") or "")
        try:
            if w.access and picked not in (READ_ONLY, MANAGE_ALERTS):
                raise IdentityError("Choose what the assistant may do.")
            await anyio.to_thread.run_sync(
                app.identity.request_otp, email, request.headers.get("user-agent", "")
            )
        except IdentityError as e:
            body = pages.email_form(
                f"{s.public_url}/login/email",
                "Connect your AI assistant to your /markets account",
                w.consent,
                await requested_by(t) + pages.error_box(str(e)),
                hidden,
                access_choice(t, picked),
            )
            return page("Sign in", body, 400)
        norm = email.strip().lower()
        app.provider.txn_set_email(txn_id, norm)
        if w.access:
            app.provider.txn_set_access(txn_id, alerts=picked == MANAGE_ALERTS)
        return page("Sign in", pages.otp_form(f"{s.public_url}/login/otp", norm, hidden=hidden))

    @server.custom_route("/login/otp", methods=["POST"])
    async def login_otp(request: Request) -> Response:
        form = await request.form()
        txn_id, code = str(form.get("txn") or ""), str(form.get("code") or "")
        t = app.provider.txn(txn_id)
        if t is None or not t.get("email"):
            return expired_page()
        hidden = pages.hidden("txn", txn_id)
        try:
            verified = await anyio.to_thread.run_sync(app.identity.verify_otp, t["email"], code)
            redirect = app.provider.finish_login(txn_id, verified[0])
        except IdentityError as e:
            body = pages.otp_form(
                f"{s.public_url}/login/otp", t["email"], pages.error_box(str(e)), hidden
            )
            return page("Sign in", body, 400)
        except LoginExpired:
            return expired_page()
        return RedirectResponse(redirect, status_code=302)

    if main_address:
        _main_address_routes(server, app)
    return server


def _muse_guard(app: App) -> Callable[[MCPTool], None]:
    """What every tool call on the second address has to pass: tools that change something need
    the user's permission to manage alerts, and nobody may call more often than the limit."""
    w = app.wording
    calls = CallLimit(app.settings.muse_user_calls_per_minute)

    def guard(tool: MCPTool) -> None:
        access = get_access_token()
        if access is None or not access.subject:
            raise ToolError(NOT_SIGNED_IN)
        wait = calls.take(access.subject)
        if wait:
            raise ToolError(w.too_many_calls.replace("{seconds}", str(wait)))
        reads = tool.annotations is not None and tool.annotations.read_only_hint
        if not reads and MUSE_ALERTS_SCOPE not in access.scopes:
            raise ToolError(w.read_only.replace("{page}", app.watchers.page_url))

    return guard


def _disconnect_route(server: KiteServer, app: App) -> None:
    """RFC 7009, called when a user disconnects. The SDK's own version refuses public clients
    and does not know expired access tokens, which still say who is leaving."""
    clients = ClientAuthenticator(app.provider)

    def answer(status: int, error: str = "") -> Response:
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        if error:
            return JSONResponse({"error": error}, status_code=status, headers=headers)
        return Response(status_code=status, headers=headers)

    @server.custom_route(REVOKE_PATH, methods=["POST"])
    async def revoke(request: Request) -> Response:
        try:
            client = await clients.authenticate_request(request)
        except AuthenticationError:
            return answer(401, "invalid_client")
        token = str((await request.form()).get("token") or "")
        if not token:
            return answer(400, "invalid_request")
        user_id = await anyio.to_thread.run_sync(
            app.provider.disconnect, str(client.client_id), token
        )
        if user_id is not None:
            try:
                await anyio.to_thread.run_sync(app.watchers.delete_disconnected, user_id)
            except psycopg.Error as e:
                # The login has ended; the sweep deletes the rest.
                log.error("data of a disconnected user not deleted yet: %s", e)
        return answer(200)


def _change_tools(
    server: KiteServer,
    app: App,
    subject: Callable[[], str | None],
    scheme: dict[str, Any],
) -> None:
    """Pause, resume and cancel a watcher. On the main address this is done on the website."""

    async def change(action: str, watcher_id: str) -> WatcherChanged:
        user_id = subject()
        if user_id is None:
            raise ToolError(NOT_SIGNED_IN)
        try:
            watcher, note = await anyio.to_thread.run_sync(
                app.watchers.change, user_id, watcher_id, action
            )
        except ChangeRefused as e:
            raise ToolError(str(e)) from None
        return WatcherChanged(watcher=watcher, note=note, pageUrl=app.settings.app_url)

    def hints(title: str, *, final: bool = False) -> ToolAnnotations:
        return ToolAnnotations(
            title=title,
            read_only_hint=False,
            destructive_hint=final,
            idempotent_hint=True,
            open_world_hint=False,
        )

    @server.tool(
        name="pause_watcher",
        title="Pause an alert",
        description=PAUSE_WATCHER_DESCRIPTION,
        annotations=hints("Pause an alert"),
        meta=scheme,
    )
    async def pause_watcher(watcher_id: str) -> WatcherChanged:
        return await change("pause", watcher_id)

    @server.tool(
        name="resume_watcher",
        title="Resume an alert",
        description=RESUME_WATCHER_DESCRIPTION,
        annotations=hints("Resume an alert"),
        meta=scheme,
    )
    async def resume_watcher(watcher_id: str) -> WatcherChanged:
        return await change("resume", watcher_id)

    @server.tool(
        name="cancel_watcher",
        title="Cancel an alert",
        description=CANCEL_WATCHER_DESCRIPTION,
        annotations=hints("Cancel an alert", final=True),
        meta=scheme,
    )
    async def cancel_watcher(watcher_id: str) -> WatcherChanged:
        return await change("cancel", watcher_id)


def _main_address_routes(server: KiteServer, app: App) -> None:
    """Routes only the main address has: what ChatGPT asks for, the data gateways the sandbox
    calls on localhost, and the sweep trigger."""
    s = app.settings

    @server.custom_route("/userinfo", methods=["GET", "POST"])
    async def userinfo(request: Request) -> JSONResponse:
        header = request.headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        access = await app.provider.load_access_token(token) if token else None
        if access is None or not access.subject:
            return JSONResponse(
                {"error": "invalid_token"},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
        email = await anyio.to_thread.run_sync(app.identity.email_of, access.subject)
        return JSONResponse({"sub": access.subject, "email": email, "email_verified": True})

    @server.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
    async def openai_apps_challenge(_: Request) -> PlainTextResponse:
        if not s.openai_apps_challenge:
            return PlainTextResponse("not configured", status_code=404)
        return PlainTextResponse(s.openai_apps_challenge)

    @server.custom_route("/kite/{path:path}", methods=["GET"])
    async def kite_gateway(request: Request) -> Response:
        return await app.gateway.handle(request)

    @server.custom_route("/nse-data/{path:path}", methods=["GET"])
    async def nse_data_gateway(request: Request) -> Response:
        return await app.nse_gateway.handle(request)

    @server.custom_route("/internal/sweep", methods=["POST"])
    async def internal_sweep(request: Request) -> JSONResponse:
        import hmac

        secret = s.sweep_secret
        if not secret or not hmac.compare_digest(request.headers.get("x-sweep-secret", ""), secret):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            body = {}
        force = bool(body.get("force"))
        gap = body.get("min_gap_minutes")
        report = await anyio.to_thread.run_sync(
            app.watchers.sweep, force, int(gap) if force and gap is not None else None
        )
        return JSONResponse(report)


def transport_security(settings: Settings) -> TransportSecuritySettings:
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*"]
    netloc = urlparse(settings.public_url).netloc
    if netloc and not netloc.startswith(("127.0.0.1", "localhost")):
        hosts += [netloc, f"{netloc}:*"]
        origins += [f"https://{netloc}", f"http://{netloc}"]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
    )


REVOKE_PATH = "/revoke"
AUTH_SERVER_METADATA = "/.well-known/oauth-authorization-server"
RESOURCE_METADATA = "/.well-known/oauth-protected-resource"


class _IssOnRedirect:
    """Add RFC 9207 `iss` to the error redirects the SDK's /authorize sends back to a client."""

    def __init__(self, app: ASGIApp, issuer: str, own_prefix: str) -> None:
        self._app = app
        self._issuer = issuer
        self._own_prefix = own_prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_iss(message: Message) -> None:
            if message["type"] == "http.response.start" and 300 <= message["status"] < 400:
                headers = MutableHeaders(scope=message)
                location = headers.get("location")
                if (
                    location
                    and not location.startswith(self._own_prefix)
                    and "iss" not in parse_qs(urlparse(location).query)
                ):
                    joiner = "&" if "?" in location else "?"
                    headers["location"] = location + joiner + urlencode({"iss": self._issuer})
            await send(message)

        await self._app(scope, receive, send_with_iss)


class NseAuthStatus(TypedDict):
    signedIn: bool
    email: str | None
    appUrl: str | None
    message: str | None


def build_nse_server(app: App) -> MCPServer[Any]:
    """The /nse MCP server: same accounts and sandbox, but its run_python runs scripts against
    slashnse (the NSE data API) and needs no broker session. It is a resource server only;
    tokens come from the main server's OAuth endpoints."""
    s = app.settings
    server: MCPServer[Any] = MCPServer(
        "slash-markets-nse",
        instructions=(
            "/markets NSE data sandbox: answer Indian market data questions (NSE stocks, "
            "indices, futures; 15 min delayed) by writing Python against `slashnse` and running "
            "it with run_python. Print only compact results."
        ),
        token_verifier=ProviderTokenVerifier(app.provider),
        auth=AuthSettings(
            issuer_url=s.public_url,  # type: ignore[arg-type]
            resource_server_url=s.nse_mcp_url,  # type: ignore[arg-type]
            required_scopes=[SCOPE],
            validate_token_resource=False,
        ),
    )
    run_gate = anyio.Semaphore(s.max_concurrent_runs)

    def subject() -> str | None:
        access = get_access_token()
        return access.subject if access and access.subject else None

    @server.tool(
        name="run_python",
        title="Run Python against NSE market data",
        description=NSE_RULES + nse_reference(brief=True),
        annotations=ToolAnnotations(
            title="Run Python against NSE market data",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        meta=OAUTH_SCHEME,
        structured_output=False,
    )
    async def run_python(code: str, ctx: Context[Any, Any], timeout_seconds: int = 0) -> str:
        """code: the complete Python script. timeout_seconds: wall-clock limit (default 60, max 180; hosts with a shorter tool timeout, such as ChatGPT, are capped at about 50 s, so keep scripts cheap)."""
        user_id = subject()
        if user_id is None:
            return NOT_SIGNED_IN
        if not code.strip():
            raise ToolError("Empty script. Pass the complete Python source in `code`.")
        timeout = timeout_seconds or s.script_timeout_s
        if _is_openai_host(ctx):
            timeout = min(timeout, s.script_timeout_openai_s)
        async with run_gate:
            result = await anyio.to_thread.run_sync(
                lambda: app.runner.run(user_id, code, timeout, kind="nse")
            )
        text = result.text()
        if result.exit_code != 0:
            raise ToolError(text)
        return text

    @server.tool(
        name="auth_status",
        title="/markets sign-in status",
        description=NSE_AUTH_STATUS_DESCRIPTION,
        annotations=ToolAnnotations(
            title="/markets sign-in status",
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=False,
        ),
        meta=OAUTH_SCHEME,
    )
    async def auth_status() -> NseAuthStatus:
        user_id = subject()
        if user_id is None:
            return NseAuthStatus(
                signedIn=False, email=None, appUrl=s.app_url, message=NOT_SIGNED_IN
            )
        email = await anyio.to_thread.run_sync(app.identity.email_of, user_id)
        return NseAuthStatus(signedIn=True, email=email, appUrl=s.app_url, message=None)

    return server


def _add_lifespan(asgi: Starlette, extra: Callable[[], AbstractAsyncContextManager[Any]]) -> None:
    """Run `extra` for as long as `asgi` runs."""
    main_lifespan = asgi.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[Any]:
        async with main_lifespan(app) as state, extra():
            yield state

    asgi.router.lifespan_context = lifespan


def _mount_nse(asgi: Starlette, nse_server: MCPServer[Any], s: Settings) -> None:
    """Serve the /nse MCP endpoint and its protected-resource metadata from the main app.

    The main app's authentication middleware already verifies bearer tokens with the same
    provider, so only the routes and the session manager's lifespan are carried over.
    """
    nse_asgi = nse_server.streamable_http_app(
        streamable_http_path="/nse",
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_REQUEST_BYTES,
        transport_security=transport_security(s),
        host=s.host,
    )
    asgi.router.routes.extend(nse_asgi.router.routes)
    _add_lifespan(asgi, nse_server.session_manager.run)


def build_asgi(
    server: KiteServer,
    s: Settings,
    nse_server: MCPServer[Any] | None = None,
    scopes: tuple[str, ...] = (),
) -> Starlette:
    """The Starlette app: the SDK's streamable HTTP + OAuth routes, with the authorization
    server metadata extended for ChatGPT (CIMD, public clients, `iss`, UserInfo) and `iss`
    added to authorization error redirects. With `nse_server`, the /nse MCP endpoint too.
    `scopes` are what a client may ask for when that is more than every tool needs."""
    asgi = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_REQUEST_BYTES,
        transport_security=transport_security(s),
        host=s.host,
    )
    auth = server.settings.auth
    assert auth is not None
    base = build_metadata(
        auth.issuer_url,
        auth.service_documentation_url,
        auth.client_registration_options or ClientRegistrationOptions(),
        auth.revocation_options or RevocationOptions(),
        supports_identity_assertion=auth.identity_assertion_enabled,
    )
    metadata = base.model_dump(mode="json", by_alias=True, exclude_none=True)
    metadata.update(
        {
            "token_endpoint_auth_methods_supported": [
                "none",
                "client_secret_post",
                "client_secret_basic",
            ],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
        }
    )
    if any(getattr(route, "path", "") == REVOKE_PATH for route in asgi.router.routes):
        metadata["revocation_endpoint"] = f"{s.public_url}{REVOKE_PATH}"
        metadata["revocation_endpoint_auth_methods_supported"] = metadata[
            "token_endpoint_auth_methods_supported"
        ]
    if "openid" in metadata["scopes_supported"]:
        metadata["userinfo_endpoint"] = f"{s.public_url}/userinfo"

    async def serve_metadata(_: Request) -> JSONResponse:
        return JSONResponse(metadata, headers={"Cache-Control": "public, max-age=3600"})

    for route in asgi.router.routes:
        if not isinstance(route, Route):
            continue
        if route.path == AUTH_SERVER_METADATA:
            route.app = cors_middleware(serve_metadata, ["GET", "OPTIONS"])
        elif route.path == "/authorize":
            route.app = _IssOnRedirect(route.app, s.public_url, f"{s.public_url}/login")
    if scopes:
        # The SDK names only the scopes every tool needs, and clients ask for what is named here.
        assert auth.resource_server_url is not None
        routes = create_protected_resource_routes(
            auth.resource_server_url, [auth.issuer_url], list(scopes)
        )
        own = {route.path for route in routes}
        kept = [r for r in asgi.router.routes if getattr(r, "path", None) not in own]
        asgi.router.routes[:] = [*routes, *kept]
    if nse_server is not None:
        _mount_nse(asgi, nse_server, s)
    return asgi


class AddressRouter:
    """Serve the second address with its own app and everything else with the main app, the
    loopback calls of the sandbox included. The second address is a path on the main one or a
    host name of its own. Startup and shutdown go to the main app."""

    def __init__(self, main: ASGIApp, url: str, app: ASGIApp) -> None:
        self._main = main
        self._app = app
        p = urlparse(url)
        self._host = p.hostname or ""
        self._prefix = p.path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        own = self._own(scope) if scope["type"] == "http" else None
        if own is None:
            await self._main(scope, receive, send)
        else:
            await self._app(own, receive, send)

    def _own(self, scope: Scope) -> Scope | None:
        """The request as the second address's app sees it, or None if it is not for it."""
        prefix, path = self._prefix, scope["path"]
        if not prefix:
            host = Headers(scope=scope).get("host", "").split(":")[0].lower()
            return scope if host == self._host else None
        if path == prefix or path.startswith(f"{prefix}/"):
            # No redirect to the version with a slash: hosts post to the address as entered.
            path = f"{prefix}/" if path == prefix else path
            return {**scope, "root_path": prefix, "path": path}
        # Sign-in details of an address with a path are looked up at the host root, with the
        # path at the end (RFC 8414, RFC 9728). The app has the second one under that name.
        if path == f"{AUTH_SERVER_METADATA}{prefix}":
            return {**scope, "path": AUTH_SERVER_METADATA}
        return scope if path == f"{RESOURCE_METADATA}{prefix}" else None


def build_site(app: App) -> ASGIApp:
    """Everything this process serves: the main address and, when set, the second one."""
    s = app.settings
    nse_server = build_nse_server(app) if s.nse_enabled else None
    main = build_asgi(build_server(app), s, nse_server)
    if not s.muse_enabled:
        return main
    muse = muse_view(app)
    muse_asgi = build_asgi(
        build_server(muse, main_address=False), muse.settings, scopes=muse.provider.scopes
    )
    _add_lifespan(main, lambda: muse_asgi.router.lifespan_context(muse_asgi))
    prefix = urlparse(s.muse_url).path
    for route in main.router.routes:
        path = getattr(route, "path", "")
        if prefix and (path == prefix or path.startswith(f"{prefix}/")):
            raise ConfigError(
                f"ZAP_KITE_MCP_MUSE_URL: {prefix} is already used by the main address"
            )
    return AddressRouter(main, s.muse_url, muse_asgi)


def serve(app: App) -> None:
    s = app.settings
    site = build_site(app)
    sweeper = Sweeper(app.watchers, s.sweep_interval_s, app.stock_list if s.muse_enabled else None)
    sweeper.start()
    log.info("zap-kite-mcp on http://%s:%s/  public %s", s.host, s.port, s.mcp_url)
    if s.nse_enabled:
        log.info("NSE data MCP at %s -> %s", s.nse_mcp_url, s.slash_api_url)
    if s.muse_enabled:
        log.info("second address %s", s.muse_url)
    try:
        uvicorn.run(site, host=s.host, port=s.port, log_level="info")
    finally:
        sweeper.stop()


def _env_file(explicit: str | None) -> str:
    if explicit:
        return explicit
    for candidate in (Path(".env"), Path("..") / ".env"):
        if candidate.is_file():
            return str(candidate)
    return ".env"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zap-kite-mcp")
    parser.add_argument(
        "--env-file",
        default=None,
        help="KEY=VALUE file to load first (default: .env, then ../.env)",
    )
    parser.add_argument("--migrate", action="store_true", help="apply migrations and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    load_dotenv(_env_file(args.env_file), override=False)
    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"zap-kite-mcp: {e}", file=sys.stderr)
        return 2
    if args.migrate:
        db = Database(settings.database_url)
        applied = db.migrate()
        db.close()
        print("applied: " + (", ".join(applied) or "nothing"))
        return 0
    app = build_app(settings)
    try:
        serve(app)
    finally:
        app.close()
    return 0
