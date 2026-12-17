"""Pydantic schemas for Google OAuth status and logout responses."""

from pydantic import BaseModel


class ServiceConnectionStatus(BaseModel):
    """Per-service Google Workspace connection state."""

    gmail: bool
    sheets: bool
    calendar: bool


class IntegrationStatusResponse(BaseModel):
    """Secret-free Google Workspace connection status for the dashboard."""

    google_oauth_configured: bool
    connected: bool
    user_email: str | None = None
    services: ServiceConnectionStatus


class LogoutResponse(BaseModel):
    """Structured response returned by POST /auth/logout."""

    ok: bool
    message: str
