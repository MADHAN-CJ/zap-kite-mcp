from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_CALL_BUDGET = 40
DEFAULT_TIMEOUT_S = 20.0


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    gateway_url: str
    gateway_socket: str
    run_token: str
    call_budget: int
    timeout_s: float


def settings() -> Settings:
    return Settings(
        gateway_url=os.environ.get("SLASHNSE_GATEWAY_URL", "").strip().rstrip("/"),
        gateway_socket=os.environ.get("SLASHNSE_GATEWAY_SOCKET", "").strip(),
        run_token=os.environ.get("SLASHNSE_RUN_TOKEN", "").strip(),
        call_budget=int(_env_number("SLASHNSE_CALL_BUDGET", DEFAULT_CALL_BUDGET)),
        timeout_s=_env_number("SLASHNSE_TIMEOUT_S", DEFAULT_TIMEOUT_S),
    )
