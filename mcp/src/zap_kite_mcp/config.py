from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_PORT = 8019
DEFAULT_PUBLIC_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
MIN_SECRET_LEN = 32
SCOPE = "kite:read"
# What a sign-in on an extra address (Muse, Claude) can allow.
MUSE_READ_SCOPE = "markets:read"
MUSE_ALERTS_SCOPE = "alerts:write"

# The address a watcher or a login was made on. Only the main address keeps files.
MAIN_ORIGIN = "main"
MUSE_ORIGIN = "muse"
CLAUDE_ORIGIN = "claude"
MAX_REQUEST_BYTES = 512 * 1024


class ConfigError(RuntimeError):
    """A required setting is missing or malformed."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = _env(name)
    try:
        return int(raw) if raw else default
    except ValueError as e:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from e


def _secret(name: str) -> str:
    value = _env(name)
    if len(value) < MIN_SECRET_LEN:
        raise ConfigError(f"{name} must be set to at least {MIN_SECRET_LEN} characters")
    return value


@dataclass(frozen=True)
class Settings:
    database_url: str
    public_url: str
    app_url: str
    host: str
    port: int
    kite_api_key: str
    kite_api_secret: str
    kite_base_url: str
    kite_login_url: str
    session_secret: str
    creds_encryption_key: str
    resend_api_key: str
    email_from: str
    sweep_secret: str
    sweep_interval_s: int
    state_dir: Path
    script_timeout_s: int
    script_max_timeout_s: int
    script_timeout_openai_s: int
    max_output_bytes: int
    max_concurrent_runs: int
    call_budget: int
    watchers_max_armed: int
    watchers_min_gap_minutes: int
    dev_login_email: str
    dev_login_code: str
    risk_free_rate: str
    openai_apps_challenge: str
    # Trusted first-party app (the /markets web app on eve): it mints per-user access
    # tokens with the RFC 7523 jwt-bearer grant instead of sending users through the
    # login pages. All three must be set to enable the grant; empty = disabled.
    trusted_client_id: str
    trusted_client_secret: str
    assertion_secret: str
    # slash-api (NSE delayed data). Both set = the /nse MCP server and its data gateway are
    # mounted; empty = disabled.
    slash_api_url: str
    slash_api_jwt_secret: str
    # Second public address of this same process, listed in Meta's Muse, with its own sign-in
    # and its own limit on scripts running at once. Empty = the address is off.
    muse_url: str
    muse_max_concurrent_runs: int
    # Tool calls one user may make per minute on each extra address.
    muse_user_calls_per_minute: int
    # A second fixed-code account for Muse's reviewers, who need two. It works on the second address
    # only; everywhere else this email address signs in with an emailed code. Empty = off.
    muse_test_email: str = ""
    muse_test_code: str = ""
    # Third public address, listed in Claude's directory. It works like the second one, and runs
    # only scripts that analyse market data (script_rules). Empty = the address is off.
    claude_url: str = ""
    claude_max_concurrent_runs: int = 2
    # Where the MCP endpoint is, right after public_url.
    mcp_path: str = "/"

    @property
    def identity_assertion_enabled(self) -> bool:
        return bool(self.trusted_client_id and self.trusted_client_secret and self.assertion_secret)

    @property
    def nse_enabled(self) -> bool:
        return bool(self.slash_api_url and self.slash_api_jwt_secret)

    @property
    def muse_enabled(self) -> bool:
        return bool(self.muse_url)

    @property
    def extra_urls(self) -> tuple[str, ...]:
        """The addresses besides the main one that are switched on."""
        return tuple(url for url in (self.muse_url, self.claude_url) if url)

    @property
    def mcp_url(self) -> str:
        return f"{self.public_url}{self.mcp_path}"

    @property
    def nse_mcp_url(self) -> str:
        return f"{self.public_url}/nse"

    @property
    def workspace_dir(self) -> Path:
        return self.state_dir / "workspace"

    @property
    def cache_dir(self) -> Path:
        return self.state_dir / "cache"


def _extra_url(name: str, public_url: str) -> str:
    """An address besides the main one: a path on the main one (https://host/name),
    an origin on a host name of its own, or empty."""
    url = _env(name).rstrip("/")
    if not url:
        return ""
    p = urlparse(url)
    if p.path:
        if url != public_url + p.path or urlparse(public_url).path:
            raise ConfigError(f"{name} with a path must be on the main address")
        if not re.fullmatch(r"/[a-z0-9-]+", p.path):
            raise ConfigError(f"{name} can have one path part, such as /muse")
        return url
    if p.scheme not in ("https", "http") or not p.hostname or p.query or p.fragment:
        raise ConfigError(f"{name} must be a URL such as https://mcp.example.com")
    if p.scheme == "http" and p.hostname not in ("localhost", "127.0.0.1"):
        raise ConfigError(f"{name} must use https")
    if p.hostname == urlparse(public_url).hostname:
        raise ConfigError(f"{name} needs its own host name or a path")
    return url


def _same_place(a: str, b: str) -> bool:
    """Do both URLs reach the same address? Requests are told apart by host name and path."""
    one, two = urlparse(a), urlparse(b)
    return (one.hostname, one.path) == (two.hostname, two.path)


def load_settings() -> Settings:
    database_url = _env("DATABASE_URL")
    if not database_url:
        raise ConfigError("DATABASE_URL must be set")
    api_key, api_secret = _env("KITE_API_KEY"), _env("KITE_API_SECRET")
    if not api_key or not api_secret:
        raise ConfigError("KITE_API_KEY and KITE_API_SECRET must be set")
    state_dir = Path(_env("ZAP_KITE_MCP_STATE_DIR") or "~/.zap-kite-mcp").expanduser()
    trusted = (
        _env("ZAP_KITE_MCP_TRUSTED_CLIENT_ID"),
        _env("ZAP_KITE_MCP_TRUSTED_CLIENT_SECRET"),
        _env("ZAP_KITE_MCP_ASSERTION_SECRET"),
    )
    if any(trusted) and not all(trusted):
        raise SystemExit(
            "Set all of ZAP_KITE_MCP_TRUSTED_CLIENT_ID, ZAP_KITE_MCP_TRUSTED_CLIENT_SECRET and "
            "ZAP_KITE_MCP_ASSERTION_SECRET, or none of them."
        )
    if trusted[2] and len(trusted[2]) < 32:
        raise SystemExit("ZAP_KITE_MCP_ASSERTION_SECRET must be at least 32 characters.")
    slash_api = (_env("SLASH_API_URL").rstrip("/"), _env("SLASH_API_JWT_SECRET"))
    if any(slash_api) and not all(slash_api):
        raise ConfigError("Set both SLASH_API_URL and SLASH_API_JWT_SECRET, or neither.")
    if slash_api[1] and len(slash_api[1]) < MIN_SECRET_LEN:
        raise ConfigError(f"SLASH_API_JWT_SECRET must be at least {MIN_SECRET_LEN} characters")
    public_url = (_env("ZAP_KITE_MCP_PUBLIC_URL") or DEFAULT_PUBLIC_URL).rstrip("/")
    muse_url = _extra_url("ZAP_KITE_MCP_MUSE_URL", public_url)
    claude_url = _extra_url("ZAP_KITE_MCP_CLAUDE_URL", public_url)
    if claude_url and _same_place(claude_url, muse_url):
        raise ConfigError("ZAP_KITE_MCP_CLAUDE_URL and ZAP_KITE_MCP_MUSE_URL must differ")
    return Settings(
        database_url=database_url,
        public_url=public_url,
        app_url=(_env("ZAP_KITE_MCP_APP_URL") or "http://127.0.0.1:3019").rstrip("/"),
        host=_env("ZAP_KITE_MCP_HOST") or "127.0.0.1",
        port=_int("ZAP_KITE_MCP_PORT", DEFAULT_PORT),
        kite_api_key=api_key,
        kite_api_secret=api_secret,
        kite_base_url=(_env("KITE_BASE_URL") or "https://api.kite.trade").rstrip("/"),
        kite_login_url=_env("KITE_LOGIN_URL") or "https://kite.zerodha.com/connect/login",
        session_secret=_secret("SESSION_SECRET"),
        creds_encryption_key=_secret("CREDS_ENCRYPTION_KEY"),
        resend_api_key=_env("RESEND_API_KEY"),
        email_from=_env("EMAIL_FROM") or "Slash Markets <login-link@slash.markets>",
        sweep_secret=_env("SWEEP_SECRET"),
        sweep_interval_s=_int("SWEEP_INTERVAL_SECONDS", 60),
        state_dir=state_dir,
        script_timeout_s=_int("SCRIPT_TIMEOUT_SECONDS", 60),
        script_max_timeout_s=_int("SCRIPT_MAX_TIMEOUT_SECONDS", 180),
        script_timeout_openai_s=_int("SCRIPT_TIMEOUT_OPENAI_SECONDS", 50),
        max_output_bytes=_int("SCRIPT_MAX_OUTPUT_BYTES", 64 * 1024),
        max_concurrent_runs=_int("MAX_CONCURRENT_RUNS", 2),
        call_budget=_int("ZAPKITE_CALL_BUDGET", 40),
        watchers_max_armed=_int("WATCHERS_MAX_ARMED", 10),
        watchers_min_gap_minutes=_int("WATCHERS_MIN_GAP_MINUTES", 15),
        dev_login_email=_env("DEV_LOGIN_EMAIL").lower(),
        dev_login_code=_env("DEV_LOGIN_CODE"),
        risk_free_rate=_env("ZAPKITE_RISK_FREE_RATE"),
        openai_apps_challenge=_env("OPENAI_APPS_CHALLENGE_TOKEN"),
        trusted_client_id=trusted[0],
        trusted_client_secret=trusted[1],
        assertion_secret=trusted[2],
        slash_api_url=slash_api[0],
        slash_api_jwt_secret=slash_api[1],
        muse_url=muse_url,
        muse_max_concurrent_runs=_int("MUSE_MAX_CONCURRENT_RUNS", 2),
        muse_user_calls_per_minute=_int("MUSE_USER_CALLS_PER_MINUTE", 30),
        muse_test_email=_env("MUSE_TEST_EMAIL").lower(),
        muse_test_code=_env("MUSE_TEST_CODE"),
        claude_url=claude_url,
        claude_max_concurrent_runs=_int("CLAUDE_MAX_CONCURRENT_RUNS", 2),
    )
