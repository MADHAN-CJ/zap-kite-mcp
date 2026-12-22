from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

import httpx

from .config import Settings, settings
from .errors import ApiError, CallBudgetExceeded, SlashNseError, Unavailable, classify

PREFIX = "/nse-data/"


class Session:
    """One script's connection to the local NSE-data gateway, with a per-script call budget."""

    def __init__(self, cfg: Settings, client: httpx.Client | None = None) -> None:
        if not cfg.gateway_url or not cfg.run_token:
            raise SlashNseError(
                "slashnse runs inside the /markets NSE sandbox; SLASHNSE_GATEWAY_URL and "
                "SLASHNSE_RUN_TOKEN are not set"
            )
        self.cfg = cfg
        self.calls = 0
        self.last_meta: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._headers = {"Authorization": f"Bearer {cfg.run_token}"}
        self._client = client or httpx.Client(
            transport=httpx.HTTPTransport(uds=cfg.gateway_socket) if cfg.gateway_socket else None,
            trust_env=False,
        )

    def _spend(self) -> None:
        with self._lock:
            if self.calls >= self.cfg.call_budget:
                raise CallBudgetExceeded(
                    f"This script already made {self.calls} data requests (budget "
                    f"{self.cfg.call_budget}). Batch instruments into one call, use wider "
                    "intervals, or split the work across scripts."
                )
            self.calls += 1

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """GET one v1 endpoint and return the whole envelope (`data`, `data_as_of`, ...)."""
        self._spend()
        query = {k: _param(v) for k, v in (params or {}).items() if v is not None}
        try:
            r = self._client.get(
                f"{self.cfg.gateway_url}{PREFIX}{path.strip('/')}",
                params=query,
                headers=self._headers,
                timeout=self.cfg.timeout_s + 5.0,
            )
        except httpx.HTTPError as e:
            raise Unavailable(f"NSE data request failed: {e}", 0) from e
        try:
            payload: Any = r.json()
        except ValueError:
            payload = None
        if r.status_code >= 400:
            raise classify(r.status_code, payload, f"HTTP {r.status_code} on {path}")
        if not isinstance(payload, dict):
            raise ApiError(f"Unexpected response from {path}", r.status_code)
        self.last_meta = {k: v for k, v in payload.items() if k != "data"}
        return payload


def _param(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ",".join(str(v) for v in value)
    return str(value)


_session: Session | None = None
_session_lock = threading.Lock()


def session() -> Session:
    global _session
    with _session_lock:
        if _session is None:
            _session = Session(settings())
        return _session


def configure(cfg: Settings | None = None, client: httpx.Client | None = None) -> Session:
    """Install an explicit session (tests) and reset the call budget."""
    global _session
    with _session_lock:
        _session = Session(cfg or settings(), client)
        return _session


def reset() -> None:
    global _session
    with _session_lock:
        _session = None
