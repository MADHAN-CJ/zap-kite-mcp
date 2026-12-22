"""Gateway from NSE-data scripts to slash-api.

A script run by the /nse MCP server holds only a run token. This gateway resolves it to the
signed-in user, signs a short-lived JWT that slash-api trusts, and forwards one read-only
GET to slash-api's v1 API. No broker session is involved.
"""

from __future__ import annotations

import time
import uuid

import httpx
import jwt
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .config import Settings
from .gateway import RunTokens

SCOPE = "nse"
PREFIX = "/nse-data/"
READ_PATHS = frozenset(
    {
        "instruments/resolve",
        "instruments/search",
        "futures",
        "candles/intraday",
        "candles/daily",
        "candles/continuous-futures",
        "prices/latest",
        "prices/day-ohlc",
        "market/status",
        "market/holidays",
    }
)
JWT_ISSUER = "zap-kite-mcp"
JWT_AUDIENCE = "slash-api"
JWT_LIFETIME_S = 60
UPSTREAM_TIMEOUT_S = 20.0


def allowed(path: str) -> bool:
    return path.strip("/") in READ_PATHS


def sign(secret: str, user_id: str, now: float | None = None) -> str:
    issued = int(now if now is not None else time.time())
    claims = {
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "sub": user_id,
        "iat": issued,
        "exp": issued + JWT_LIFETIME_S,
    }
    return jwt.encode(claims, secret, algorithm="HS256")


class NseGateway:
    """Forwards allow-listed slash-api reads for an `nse`-scoped run token."""

    def __init__(
        self,
        settings: Settings,
        tokens: RunTokens,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._tokens = tokens
        self._client = httpx.AsyncClient(
            transport=transport, timeout=UPSTREAM_TIMEOUT_S, trust_env=False
        )
        self.calls = 0

    async def handle(self, request: Request) -> Response:
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        user_id = self._tokens.resolve(token, SCOPE) if token else None
        if user_id is None:
            return _error(401, "UNAUTHENTICATED", "Run token missing or expired")
        path = request.path_params["path"].strip("/")
        if request.method != "GET" or not allowed(path):
            return _error(403, "PERMISSION_DENIED", f"{request.method} /{path} is not allowed")
        s = self._settings
        if not s.nse_enabled:
            return _error(503, "UNAVAILABLE", "NSE data is not configured on this server")
        request_id = uuid.uuid4().hex
        self.calls += 1
        try:
            upstream = await self._client.get(
                f"{s.slash_api_url}/v1/{path}",
                params=list(request.query_params.multi_items()),
                headers={
                    "Authorization": f"Bearer {sign(s.slash_api_jwt_secret, user_id)}",
                    "x-request-id": request_id,
                },
            )
        except httpx.HTTPError:
            return _error(502, "UPSTREAM_UNAVAILABLE", "NSE data service is unreachable")
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
            headers={"x-request-id": upstream.headers.get("x-request-id", request_id)},
        )

    async def aclose(self) -> None:
        await self._client.aclose()


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)
