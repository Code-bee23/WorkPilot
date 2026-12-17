"""Shared Pydantic API schemas for health checks and structured errors."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """Structured health status response returned by GET /api/health."""

    status: str = Field(..., description="Overall service status: healthy or degraded")
    app_name: str
    version: str
    environment: str
    database: str = Field(..., description="Database status: connected or unavailable")
    groq_configured: bool
    google_oauth_configured: bool
    timestamp: datetime


class ErrorResponse(BaseModel):
    """Structured error payload returned for API errors."""

    error: str
    detail: Any = None
    code: str
