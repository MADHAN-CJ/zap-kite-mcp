from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import secrets
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx
import jwt
import psycopg
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    IdentityAssertionParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from psycopg.types.json import Jsonb
from pydantic import AnyUrl

from .config import (
    CLAUDE_ORIGIN,
    MUSE_ALERTS_SCOPE,
    MUSE_ORIGIN,
    MUSE_READ_SCOPE,
    SCOPE,
    SECOND_ADDRESS_ORIGINS,
    Settings,
)
from .crypto import token_hash
from .db import Database

log = logging.getLogger("zap_kite_mcp.oauth")

TXN_TTL_S = 900
CODE_TTL_S = 300
ACCESS_TTL_S = 3600
REFRESH_TTL_S = 30 * 24 * 3600
JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
# RFC 7523 §3 / SEP-990: an assertion is a short-lived, single-use grant.
ASSERTION_MAX_LIFETIME_S = 300
ASSERTION_TYP = "oauth-id-jag+jwt"

OIDC_SCOPES = ("openid", "email")
ALL_SCOPES = (SCOPE, *OIDC_SCOPES)

CIMD_TTL_S = 3600
CIMD_MAX_BYTES = 64 * 1024
CIMD_TIMEOUT_S = 5.0


class LoginExpired(RuntimeError):
    """The authorization transaction is gone; the user must start again from the client."""


def _now() -> datetime:
    return datetime.now(UTC)


def _ts(seconds: int) -> datetime:
    return _now() + timedelta(seconds=seconds)


def same_resource(a: str | None, b: str) -> bool:
    """RFC 8707 resource comparison: scheme/host case-insensitive, trailing slash ignored."""
    if not a:
        return False
    pa, pb = urlparse(a), urlparse(b)
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and pa.netloc.lower() == pb.netloc.lower()
        and pa.path.rstrip("/") == pb.path.rstrip("/")
        and not pa.query
        and not pa.fragment
    )


def is_cimd_client_id(client_id: str) -> bool:
    """A Client ID Metadata Document id is an https URL on port 443 with a host name."""
    p = urlparse(client_id)
    if p.scheme != "https" or not p.hostname or p.fragment or "@" in p.netloc:
        return False
    try:
        if p.port not in (None, 443):
            return False
    except ValueError:
        return False
    host = p.hostname.lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


Resolver = Callable[[str], Awaitable[list[str]]]


async def resolve_host(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def public_address(addresses: list[str]) -> str | None:
    """The address to connect to, or None unless EVERY resolved address is publicly routable."""
    if not addresses:
        return None
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(raw.split("%", 1)[0])
        except ValueError:
            return None
        mapped = getattr(ip, "ipv4_mapped", None)
        if not (mapped or ip).is_global:
            return None
    return addresses[0]


class OAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """SDK provider: the SDK validates the protocol (PKCE, DCR, redirects); this stores state.

    Clients come from dynamic registration (stored in Postgres) or from a Client ID Metadata
    Document fetched from the client_id URL (ChatGPT's preferred method); CIMD clients are
    public clients (`none`) and are cached in memory for an hour. Every client may request any
    of our scopes, whatever it registered with, so clients registered before a scope existed
    keep working.

    A `dedicated` provider signs users in for one second address (`settings.public_url`). Both
    addresses share the tables, so everything minted here is bound to this address: a sign-in,
    code or token of one address is refused by the other. There the user picks on the sign-in
    page whether the connection may also manage alerts.
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        http: httpx.AsyncClient | None = None,
        resolver: Resolver | None = None,
        *,
        dedicated: bool = False,
    ) -> None:
        self._settings = settings
        self._dedicated = dedicated
        self.read_scope = MUSE_READ_SCOPE if dedicated else SCOPE
        self.scopes: tuple[str, ...] = (
            (MUSE_READ_SCOPE, MUSE_ALERTS_SCOPE) if dedicated else ALL_SCOPES
        )
        self._db = db
        # An injected client (tests) is used as given; ours connects to the vetted address.
        self._pin = http is None
        self._http = http or httpx.AsyncClient(timeout=CIMD_TIMEOUT_S, follow_redirects=False)
        self._resolve = resolver or resolve_host
        self._cimd: dict[str, tuple[float, OAuthClientInformationFull]] = {}

    def for_address(self, settings: Settings) -> OAuthProvider:
        """A provider dedicated to the second address `settings.public_url`."""
        http = None if self._pin else self._http
        return OAuthProvider(settings, self._db, http, self._resolve, dedicated=True)

    def trusted_client(self) -> OAuthClientInformationFull | None:
        """The first-party app allowed to mint user tokens with jwt-bearer (config, not DCR)."""
        s = self._settings
        if not s.identity_assertion_enabled:
            return None
        return OAuthClientInformationFull(
            client_id=s.trusted_client_id,
            client_secret=s.trusted_client_secret,
            client_name="/markets app",
            redirect_uris=[AnyUrl(f"{s.app_url}/")],
            grant_types=[JWT_BEARER],
            response_types=["code"],
            token_endpoint_auth_method="client_secret_post",
            scope=SCOPE,
        )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        trusted = self.trusted_client()
        if trusted is not None and client_id == trusted.client_id:
            return trusted
        row = self._db.one("SELECT data FROM oauth_clients WHERE client_id = %s", (client_id,))
        if row:
            client = OAuthClientInformationFull.model_validate(row["data"])
            client.scope = " ".join(self.scopes)
            return client
        if is_cimd_client_id(client_id):
            return await self._client_from_cimd(client_id)
        return None

    async def _client_from_cimd(self, client_id: str) -> OAuthClientInformationFull | None:
        cached = self._cimd.get(client_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        raw = await self._fetch_cimd(client_id)
        if raw is None:
            return None
        try:
            doc = json.loads(raw)
        except ValueError:
            return None
        client = _client_from_document(client_id, doc, self.scopes)
        if client is None:
            log.warning("CIMD document for %s is not usable", client_id)
            return None
        self._cimd[client_id] = (time.monotonic() + CIMD_TTL_S, client)
        return client

    async def _fetch_cimd(self, client_id: str) -> bytes | None:
        """Fetch the document from a public address only, reading at most CIMD_MAX_BYTES.

        The host is resolved once and the connection goes to that address (certificate and
        Host still checked against the name), so a name that resolves to a private, loopback
        or link-local address is refused and cannot be swapped between check and connect.
        """
        host = urlparse(client_id).hostname or ""
        try:
            address = public_address(await self._resolve(host))
        except OSError as e:
            log.warning("CIMD host %s did not resolve: %s", host, e)
            return None
        if address is None:
            log.warning("CIMD host %s is not a public address", host)
            return None
        url, headers = client_id, {"Accept": "application/json"}
        extensions: dict[str, Any] = {}
        if self._pin:
            literal = f"[{address}]" if ":" in address else address
            url = str(httpx.URL(client_id).copy_with(host=literal))
            headers["Host"] = host
            extensions["sni_hostname"] = host
        try:
            async with self._http.stream("GET", url, headers=headers, extensions=extensions) as r:
                if r.status_code != 200:
                    log.warning("CIMD rejected for %s: status %s", client_id, r.status_code)
                    return None
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > CIMD_MAX_BYTES:
                        log.warning("CIMD rejected for %s: document too large", client_id)
                        return None
                return bytes(body)
        except httpx.HTTPError as e:
            log.warning("CIMD fetch failed for %s: %s", client_id, e)
            return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self._db.execute(
            "INSERT INTO oauth_clients (client_id, data) VALUES (%s, %s) "
            "ON CONFLICT (client_id) DO UPDATE SET data = excluded.data",
            (client_info.client_id, Jsonb(json.loads(client_info.model_dump_json()))),
        )

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        resource = params.resource or self._settings.mcp_url
        if not self._may_request(resource):
            raise AuthorizeError("invalid_target", "This server does not serve that resource.")
        txn = secrets.token_urlsafe(24)
        # A client that asks for nothing in particular leaves the choice to the user.
        scopes = list(params.scopes or (self.scopes if self._dedicated else ()))
        if self.read_scope not in scopes:
            scopes.insert(0, self.read_scope)
        payload = {
            "client_id": client.client_id,
            "state": params.state,
            "scopes": scopes,
            "code_challenge": params.code_challenge,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": resource,
            "address": self._settings.public_url,
        }
        self._db.execute(
            "INSERT INTO oauth_txns (txn_id, params, expires_at) VALUES (%s, %s, %s)",
            (txn, Jsonb(payload), _ts(TXN_TTL_S)),
        )
        return f"{self._settings.public_url}/login?txn={txn}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self._db.one(
            "SELECT data FROM oauth_codes WHERE code = %s AND expires_at > now()",
            (authorization_code,),
        )
        if row is None:
            return None
        code = AuthorizationCode.model_validate(row["data"])
        if code.client_id != client.client_id or not self._may_request(code.resource):
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        self._db.execute("DELETE FROM oauth_codes WHERE code = %s", (authorization_code.code,))
        return self._issue(
            client.client_id,
            authorization_code.subject or "",
            authorization_code.scopes,
            authorization_code.resource,
            origin=_assistant(client),
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        row = self._db.one(
            "SELECT data, expires_at FROM oauth_tokens WHERE token_hash = %s AND kind = 'refresh' "
            "AND NOT revoked AND expires_at > now()",
            (token_hash(refresh_token),),
        )
        if row is None or row["data"].get("client_id") != client.client_id:
            return None
        if not self._may_request(row["data"].get("resource")):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=client.client_id,
            scopes=row["data"]["scopes"],
            expires_at=int(row["expires_at"].timestamp()),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        row = self._db.one(
            "SELECT data, pair FROM oauth_tokens WHERE token_hash = %s AND kind = 'refresh'",
            (token_hash(refresh_token.token),),
        )
        if row is None:
            raise TokenError("invalid_grant", "This login was disconnected.")
        data = row["data"]
        return self._issue(
            client.client_id,
            data["subject"],
            scopes or data["scopes"],
            data.get("resource"),
            replaces=row["pair"],
            origin=data.get("origin", MUSE_ORIGIN),
        )

    def _accepted_resources(self) -> list[str]:
        """RFC 8707 audiences this deployment serves: the main MCP and, when enabled, the /nse MCP.
        Both MCPs share one provider (same accounts, same scope), so a token minted for either is
        accepted by both; tokens for any other resource are refused. Before 2026-12-09 only the
        main URL was accepted, which made every /nse connector loop on 401 after a successful login.
        A dedicated address serves only itself."""
        s = self._settings
        out = [s.mcp_url]
        if s.nse_enabled and not self._dedicated:
            out.append(s.nse_mcp_url)
        return out

    def _may_request(self, resource: str | None) -> bool:
        """May a sign-in on this address lead to a token for `resource`? A dedicated address only
        signs in for itself. The main one refuses just the dedicated address; a token for any
        other foreign resource is issued as before and then refused by load_access_token."""
        if self._dedicated:
            return any(same_resource(resource, r) for r in self._accepted_resources())
        muse = self._settings.muse_url
        return not (muse and same_resource(resource, muse))

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self._db.one(
            "SELECT data, expires_at FROM oauth_tokens WHERE token_hash = %s AND kind = 'access' "
            "AND NOT revoked AND expires_at > now()",
            (token_hash(token),),
        )
        if row is None:
            return None
        resource = row["data"].get("resource")
        # Tokens from before audiences were stored carry none; only the main address takes them.
        unbound_ok = not resource and not self._dedicated
        if not unbound_ok and not any(
            same_resource(resource, r) for r in self._accepted_resources()
        ):
            log.warning("access token issued for another resource: %s", resource)
            return None
        return AccessToken(
            token=token,
            client_id=row["data"]["client_id"],
            scopes=row["data"]["scopes"],
            expires_at=int(row["expires_at"].timestamp()),
            resource=resource,
            subject=row["data"]["subject"],
            claims={"origin": row["data"].get("origin")},
        )

    async def exchange_identity_assertion(
        self, client: OAuthClientInformationFull, params: IdentityAssertionParams
    ) -> OAuthToken:
        """Trusted-app grant: the /markets app asserts WHICH user it acts for; we issue its token.

        The assertion is an HS256 JWT signed with the shared ZAP_KITE_MCP_ASSERTION_SECRET:
        iss = client_id = the trusted client, aud = this issuer, sub = users.id, jti single-use,
        lifetime <= 5 minutes. Only the trusted client may present one (the SDK already requires a
        confidential client; DCR clients never carry the jwt-bearer grant type). Access token only —
        no refresh token: the app simply mints again.
        """
        s = self._settings
        trusted = self.trusted_client()
        if trusted is None or client.client_id != trusted.client_id:
            raise TokenError("unauthorized_client", "This client may not use the jwt-bearer grant.")
        try:
            header = jwt.get_unverified_header(params.assertion)
            claims = jwt.decode(
                params.assertion,
                s.assertion_secret,
                algorithms=["HS256"],
                audience=s.public_url,
                issuer=client.client_id,
                leeway=10,
                options={"require": ["exp", "iat", "sub", "jti", "aud", "iss"]},
            )
        except jwt.PyJWTError as e:
            raise TokenError("invalid_grant", f"Assertion rejected: {e}") from e
        if header.get("typ") != ASSERTION_TYP:
            raise TokenError("invalid_grant", f"Assertion typ must be {ASSERTION_TYP}.")
        if claims.get("client_id") != client.client_id:
            raise TokenError("invalid_grant", "Assertion client_id does not match the client.")
        if int(claims["exp"]) - int(claims["iat"]) > ASSERTION_MAX_LIFETIME_S:
            raise TokenError("invalid_grant", "Assertion lifetime is too long.")
        resource = claims.get("resource") or params.resource
        if resource is not None and resource.rstrip("/") != s.public_url.rstrip("/"):
            raise TokenError("invalid_grant", "Assertion resource is not this server.")
        scopes = params.scopes or [SCOPE]
        if any(scope != SCOPE for scope in scopes):
            raise TokenError("invalid_scope", f"Only {SCOPE} can be granted.")
        try:
            subject = str(uuid.UUID(str(claims["sub"])))
        except ValueError as e:
            raise TokenError("invalid_grant", "Assertion sub is not a user id.") from e
        try:
            self._db.execute(
                "INSERT INTO oauth_assertions (jti, expires_at) VALUES (%s, to_timestamp(%s))",
                (str(claims["jti"]), int(claims["exp"])),
            )
        except psycopg.errors.UniqueViolation as e:
            raise TokenError("invalid_grant", "Assertion already used.") from e
        if self._db.one("SELECT 1 FROM users WHERE id = %s", (subject,)) is None:
            raise TokenError("invalid_grant", "Assertion sub is not a known user.")
        return self._issue_access(client.client_id, subject, [SCOPE])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self._db.execute(
            "UPDATE oauth_tokens SET revoked = true WHERE pair = "
            "(SELECT pair FROM oauth_tokens WHERE token_hash = %s)",
            (token_hash(token.token),),
        )

    def disconnect(self, client_id: str, token: str) -> str | None:
        """End the login that `token` belongs to and return its user, or None if there is none.

        An access token that has expired still names its login. A token that a renewal has
        replaced is only cleaned up; the login goes on with the new ones.
        """
        row = self._db.one(
            "DELETE FROM oauth_tokens WHERE pair IN (SELECT pair FROM oauth_tokens "
            "WHERE token_hash = %s AND data->>'client_id' = %s "
            "AND data->>'origin' = ANY(%s)) RETURNING data->>'subject' AS subject",
            (token_hash(token), client_id, list(SECOND_ADDRESS_ORIGINS)),
        )
        return str(row["subject"]) if row else None

    def _issue(
        self,
        client_id: str,
        subject: str,
        scopes: list[str],
        resource: str | None,
        replaces: str | None = None,
        origin: str = MUSE_ORIGIN,
    ) -> OAuthToken:
        access, refresh, pair = (
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(32),
            secrets.token_hex(8),
        )
        # Every new token carries an audience; a client that sent none gets this server's.
        resource = resource or self._settings.mcp_url
        fields = {
            "client_id": client_id,
            "subject": subject,
            "scopes": scopes,
            "resource": resource,
        }
        if self._dedicated:
            fields["origin"] = origin
        data = Jsonb(fields)
        # In one step, so that a user who renews is never seen without a login. A login that was
        # disconnected meanwhile has no old tokens left to replace.
        with self._db.connection() as conn, conn.transaction():
            alive = replaces is None or bool(
                conn.execute(
                    "UPDATE oauth_tokens SET revoked = true WHERE pair = %s", (replaces,)
                ).rowcount
            )
            if alive:
                conn.execute(
                    "INSERT INTO oauth_tokens (token_hash, kind, data, pair, expires_at) VALUES "
                    "(%s, 'access', %s, %s, %s), (%s, 'refresh', %s, %s, %s)",
                    (
                        token_hash(access),
                        data,
                        pair,
                        _ts(ACCESS_TTL_S),
                        token_hash(refresh),
                        data,
                        pair,
                        _ts(REFRESH_TTL_S),
                    ),
                )
        if not alive:
            raise TokenError("invalid_grant", "This login was disconnected.")
        self._db.execute("DELETE FROM oauth_tokens WHERE expires_at < now() - interval '1 day'")
        self._db.execute("DELETE FROM oauth_txns WHERE expires_at < now()")
        self._db.execute("DELETE FROM oauth_codes WHERE expires_at < now()")
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL_S,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )

    def _issue_access(self, client_id: str, subject: str, scopes: list[str]) -> OAuthToken:
        """Access token only (1 h) for the trusted-app grant; the app re-mints, never refreshes."""
        access = secrets.token_urlsafe(32)
        data = Jsonb(
            {
                "client_id": client_id,
                "subject": subject,
                "scopes": scopes,
                "resource": self._settings.mcp_url,
            }
        )
        self._db.execute(
            "INSERT INTO oauth_tokens (token_hash, kind, data, pair, expires_at) VALUES "
            "(%s, 'access', %s, %s, %s)",
            (token_hash(access), data, secrets.token_hex(8), _ts(ACCESS_TTL_S)),
        )
        self._db.execute(
            "DELETE FROM oauth_assertions WHERE expires_at < now() - interval '1 hour'"
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL_S,
            scope=" ".join(scopes),
        )

    def txn(self, txn_id: str) -> dict[str, Any] | None:
        row = self._db.one(
            "SELECT params, email FROM oauth_txns WHERE txn_id = %s AND expires_at > now()",
            (txn_id,),
        )
        if row is None:
            return None
        # A sign-in continues on the address it started on. Rows without an address were written
        # by the version before this one, which served the main address only.
        address = row["params"].get("address")
        if address != self._settings.public_url and (address or self._dedicated):
            return None
        return {**row["params"], "email": row["email"]}

    def txn_set_email(self, txn_id: str, email: str) -> None:
        self._db.execute("UPDATE oauth_txns SET email = %s WHERE txn_id = %s", (email, txn_id))

    def txn_offers_alerts(self, t: dict[str, Any]) -> bool:
        """Did the client ask for enough that the user has a choice to make?"""
        return MUSE_ALERTS_SCOPE in t["scopes"]

    def txn_set_access(self, txn_id: str, *, alerts: bool) -> None:
        """Record what the user allowed. `finish_login` never grants more than was asked for."""
        granted = [MUSE_READ_SCOPE, *([MUSE_ALERTS_SCOPE] if alerts else [])]
        self._db.execute(
            "UPDATE oauth_txns SET params = params || %s WHERE txn_id = %s",
            (Jsonb({"granted": granted}), txn_id),
        )

    def _granted(self, t: dict[str, Any]) -> list[str]:
        if not self._dedicated:
            return list(t["scopes"])
        allowed = t.get("granted") or [self.read_scope]
        return [scope for scope in allowed if scope in t["scopes"]]

    def finish_login(self, txn_id: str, user_id: str) -> str:
        """Mint the authorization code for a verified user and return the client redirect URL."""
        t = self.txn(txn_id)
        if t is None:
            raise LoginExpired(
                "Login session expired. Go back to your AI assistant and connect again."
            )
        code = secrets.token_urlsafe(32)
        model = AuthorizationCode(
            code=code,
            scopes=self._granted(t),
            expires_at=int(_ts(CODE_TTL_S).timestamp()),
            client_id=t["client_id"],
            code_challenge=t["code_challenge"],
            redirect_uri=t["redirect_uri"],
            redirect_uri_provided_explicitly=t["redirect_uri_provided_explicitly"],
            resource=t.get("resource"),
            subject=user_id,
        )
        self._db.execute(
            "INSERT INTO oauth_codes (code, data, expires_at) VALUES (%s, %s, %s)",
            (code, Jsonb(json.loads(model.model_dump_json())), _ts(CODE_TTL_S)),
        )
        self._db.execute("DELETE FROM oauth_txns WHERE txn_id = %s", (txn_id,))
        return construct_redirect_uri(
            t["redirect_uri"], code=code, state=t["state"], iss=self._settings.public_url
        )


CLAUDE_HOSTS = frozenset({"claude.ai", "claude.com"})


def _assistant(client: OAuthClientInformationFull) -> str:
    """Whose login this is on the second address. Claude signs in with a client document or a
    redirect on its own host; every other client counts as Muse, whom the address was made for."""
    addresses = [str(client.client_id), *(str(uri) for uri in client.redirect_uris or [])]
    parsed = [urlparse(address) for address in addresses]
    ours = any(p.scheme == "https" and p.hostname in CLAUDE_HOSTS for p in parsed)
    return CLAUDE_ORIGIN if ours else MUSE_ORIGIN


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_loopback(uri: str) -> bool:
    """A native app's own-machine redirect (RFC 8252 §7.3): plain http to a loopback host."""
    p = urlparse(uri)
    return p.scheme == "http" and p.hostname in LOOPBACK_HOSTS and "@" not in p.netloc


class _DocumentClient(OAuthClientInformationFull):
    """A client loaded from its metadata document. Desktop apps (Codex, Claude Code) listen on
    a port picked at run time, so a loopback redirect matches its registered form on any port."""

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None and _is_loopback(str(redirect_uri)):
            asked = urlparse(str(redirect_uri))
            for registered in self.redirect_uris or []:
                known = urlparse(str(registered))
                if (
                    _is_loopback(str(registered))
                    and known.hostname == asked.hostname
                    and known.path == asked.path
                    and not asked.query
                    and not asked.fragment
                ):
                    return redirect_uri
        return super().validate_redirect_uri(redirect_uri)


def _client_from_document(
    client_id: str, doc: Any, scopes: tuple[str, ...]
) -> OAuthClientInformationFull | None:
    if not isinstance(doc, dict) or doc.get("client_id") != client_id:
        return None
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        return None
    if not all(urlparse(u).scheme == "https" or _is_loopback(u) for u in uris):
        return None
    methods = doc.get("token_endpoint_auth_methods_supported") or [
        doc.get("token_endpoint_auth_method", "none")
    ]
    if "none" not in methods:
        return None
    grants = doc.get("grant_types") or ["authorization_code", "refresh_token"]
    if "authorization_code" not in grants:
        return None
    try:
        return _DocumentClient(
            client_id=client_id,
            client_secret=None,
            redirect_uris=uris,
            token_endpoint_auth_method="none",
            grant_types=[g for g in grants if g in ("authorization_code", "refresh_token")],
            response_types=["code"],
            scope=" ".join(scopes),
            client_name=doc.get("client_name") or None,
            client_uri=doc.get("client_uri") or None,
            logo_uri=doc.get("logo_uri") or None,
            application_type="native" if any(_is_loopback(u) for u in uris) else "web",
        )
    except ValueError:
        return None
