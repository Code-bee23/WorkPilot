"""Shared helpers, validators, and Google API client builder for WorkPilot tools."""

from datetime import datetime, timezone
import re
from typing import Any

from google.auth.exceptions import GoogleAuthError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from backend.agent.tool_registry import ToolContext

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
A1_RANGE_REGEX = re.compile(r"^(?:[A-Za-z0-9_ '\-]+!)?\$?[A-Za-z]{1,3}\$?[0-9]+(?::\$?[A-Za-z]{1,3}\$?[0-9]+)?$")


class ToolExecutionError(Exception):
    """Structured tool error with a safe user-facing message."""


class GoogleNotConnectedError(ToolExecutionError):
    """Raised when a Google Workspace tool is invoked without active OAuth credentials."""


def validate_email_address(value: str) -> str:
    """Validate basic email address syntax without external dependencies."""
    cleaned = value.strip()
    if not EMAIL_REGEX.match(cleaned):
        raise ValueError(f"Invalid email address: '{value}'.")
    return cleaned


def validate_iso_datetime(value: str) -> str:
    """Validate an ISO-8601 datetime string and normalize naive values to UTC."""
    cleaned = value.strip()
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            f"Invalid ISO-8601 datetime '{value}'. Example: '2026-12-18T10:00:00Z'."
        ) from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO-8601 datetime string into a timezone-aware UTC datetime."""
    iso_str = validate_iso_datetime(value)
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))


def validate_a1_range(value: str) -> str:
    """Validate Google Sheets A1 range or cell notation (e.g. 'Sheet1!B2' or 'A1:D10')."""
    cleaned = value.strip()
    if not A1_RANGE_REGEX.match(cleaned):
        raise ValueError(
            f"Invalid A1 cell/range notation '{value}'. Example: 'Sheet1!C4' or 'A1:D20'."
        )
    return cleaned


def build_google_service(service_name: str, version: str, context: ToolContext) -> Any:
    """Build an authorized Google API client or return an injected test override."""
    overrides = context.extra.get("service_overrides", {})
    if service_name in overrides:
        return overrides[service_name]

    if context.google_credentials is None:
        raise GoogleNotConnectedError(
            "Google account is not connected. Please connect your Google Workspace account first."
        )

    try:
        return build(
            service_name,
            version,
            credentials=context.google_credentials,
            cache_discovery=False,
        )
    except GoogleAuthError as exc:
        raise ToolExecutionError(
            "Google authentication failed or expired. Please reconnect your Google account."
        ) from exc


def handle_google_api_error(exc: Exception, operation: str) -> dict[str, Any]:
    """Convert Google API / auth exceptions into safe, structured tool results."""
    if isinstance(exc, GoogleNotConnectedError):
        return {
            "ok": False,
            "error_type": "auth_required",
            "error": str(exc),
        }
    if isinstance(exc, HttpError):
        status_code = getattr(getattr(exc, "resp", None), "status", None)
        reason = getattr(exc, "reason", None) or "Google API request failed"
        return {
            "ok": False,
            "error_type": "google_api_error",
            "status_code": status_code,
            "error": f"{operation} failed (HTTP {status_code}): {reason}",
        }
    if isinstance(exc, GoogleAuthError):
        return {
            "ok": False,
            "error_type": "google_auth_error",
            "error": f"{operation} failed due to invalid or expired Google credentials.",
        }
    if isinstance(exc, ToolExecutionError):
        return {
            "ok": False,
            "error_type": "tool_error",
            "error": str(exc),
        }
    return {
        "ok": False,
        "error_type": "unexpected_error",
        "error": f"{operation} failed: {type(exc).__name__}",
    }
