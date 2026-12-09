from __future__ import annotations

from typing import Any


class SlashNseError(Exception):
    """Base class for every error raised by slashnse."""


class ApiError(SlashNseError):
    """The NSE data API answered with an error."""

    def __init__(self, message: str, status: int, code: str = "", body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body


class InvalidArgument(ApiError):
    """A parameter was missing or malformed, or a date window was too large."""


class InstrumentNotFound(ApiError):
    """No instrument or underlying matched the given reference."""


class Unavailable(ApiError):
    """The data service is unreachable, not configured, or a query timed out; retry later."""


class CallBudgetExceeded(SlashNseError):
    """A single script made more data requests than its budget allows."""


def classify(status: int, payload: Any, fallback: str) -> ApiError:
    code, message = "", fallback
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        code = str(payload["error"].get("code") or "")
        message = str(payload["error"].get("message") or fallback)
    text = f"NSE data error {status} {code}: {message}".replace("  ", " ")
    if code in ("INSTRUMENT_NOT_FOUND", "NOT_FOUND") or status == 404:
        return InstrumentNotFound(message, status, code, payload)
    if code in ("INVALID_ARGUMENT", "RANGE_TOO_LARGE") or status == 400:
        return InvalidArgument(message, status, code, payload)
    if status in (502, 503, 504) or code == "QUERY_TIMEOUT":
        return Unavailable(text, status, code, payload)
    return ApiError(text, status, code, payload)
