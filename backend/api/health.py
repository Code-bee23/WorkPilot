"""Health check endpoint."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from backend.config import Settings, get_settings
from backend.database import check_db_connection, get_db
from backend.schemas import HealthResponse

router = APIRouter(tags=["health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Check service and database health",
)
def get_health(
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HealthResponse:
    """Verify database connectivity and report non-sensitive configuration readiness."""
    db_ok = check_db_connection(db)
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return HealthResponse(
        status="healthy" if db_ok else "degraded",
        app_name=settings.app_name,
        version=settings.app_version,
        environment=settings.app_env,
        database="connected" if db_ok else "unavailable",
        groq_configured=settings.is_groq_configured,
        google_oauth_configured=settings.is_google_oauth_configured,
        timestamp=datetime.now(timezone.utc),
    )
