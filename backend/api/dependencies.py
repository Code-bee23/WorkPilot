"""Shared FastAPI dependencies for authentication, user ownership, and OAuth services."""

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.config import Settings, get_settings
from backend.database import get_db
from backend.integrations import GoogleOAuthService, SessionManager
from backend.models import User

DEFAULT_LOCAL_EMAIL = "local@workpilot.local"


def get_oauth_service(settings: Settings = Depends(get_settings)) -> GoogleOAuthService:
    """Provide the GoogleOAuthService configured from application settings."""
    return GoogleOAuthService(settings=settings)


def get_session_manager(settings: Settings = Depends(get_settings)) -> SessionManager:
    """Provide the signed session cookie manager."""
    return SessionManager(secret_key=settings.secret_key)


def get_optional_authenticated_user(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    session_manager: SessionManager = Depends(get_session_manager),
) -> User | None:
    """Resolve the signed-in User from the HttpOnly session cookie, or return None."""
    cookie_value = request.cookies.get(settings.session_cookie_name)
    session_data = session_manager.verify_session_token(cookie_value)
    if not session_data:
        return None

    user = db.execute(select(User).where(User.id == session_data["uid"])).scalar_one_or_none()
    return user


def get_current_user(
    user: User | None = Depends(get_optional_authenticated_user),
) -> User:
    """Require an authenticated WorkPilot user session (HTTP 401 otherwise)."""
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please sign in with Google.",
        )
    return user


def get_workspace_user(
    db: Session = Depends(get_db),
    authenticated_user: User | None = Depends(get_optional_authenticated_user),
) -> User:
    """Return the signed-in user or fall back to a local unauthenticated workspace user."""
    if authenticated_user is not None:
        return authenticated_user

    user = db.execute(select(User).where(User.email == DEFAULT_LOCAL_EMAIL)).scalar_one_or_none()
    if user is None:
        user = User(email=DEFAULT_LOCAL_EMAIL)
        db.add(user)
        db.commit()
        db.refresh(user)
    return user
