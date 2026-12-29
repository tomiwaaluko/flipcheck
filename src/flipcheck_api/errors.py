"""Structured API domain errors and exception helpers."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """Domain error translated to ErrorResponse with X-AGPL-Source."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
        self.headers = headers or {}


class SpendCapExceededError(ApiError):
    """Raised when run, daily, global, or overrun spend guards block a model call."""

    def __init__(self, reason: str, message: str | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            status_code=402,
            code="SPEND_CAP_EXCEEDED",
            message=message or f"Spend guard blocked model call: {reason}",
            details={"reason": reason, **(details or {})},
        )
        self.reason = reason


class LeaseLostError(RuntimeError):
    """Raised when a worker write fails its (lease_owner, attempt) fencing check."""
