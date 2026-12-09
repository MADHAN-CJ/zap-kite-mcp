"""Read-only Python library over the /markets NSE data API (15-minute delayed NSE feed plus
NSE's official end-of-day files), used by scripts the AI assistant writes."""

from __future__ import annotations

from typing import Any

from .errors import (
    ApiError,
    CallBudgetExceeded,
    InstrumentNotFound,
    InvalidArgument,
    SlashNseError,
    Unavailable,
)
from .http import session

__version__ = "0.1.0"


def api_get(path: str, **params: Any) -> dict[str, Any]:
    """Raw GET of one v1 endpoint (e.g. "market/status"); returns the full response envelope."""
    return session().get(path, params)


__all__ = [
    "ApiError",
    "CallBudgetExceeded",
    "InstrumentNotFound",
    "InvalidArgument",
    "SlashNseError",
    "Unavailable",
    "__version__",
    "api_get",
]
