"""Google OAuth 2.0 endpoints (/auth/google, /auth/callback, /auth/logout) and status."""

from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from backend.api.dependencies import (
    get_oauth_service,
    get_optional_authenticated_user,
    get_session_manager,
)
from backend.api.rate_limit import enforce_rate_limit
from backend.config import Settings, get_settings
from backend.database import get_db
from backend.integrations import (
    GoogleOAuthService,
    OAuthConfigurationError,
    OAuthFlowError,
    SessionManager,
)
from backend.models import User
from backend.schemas import IntegrationStatusResponse, LogoutResponse

auth_router = APIRouter(prefix="/auth", tags=["auth"])
integrations_router = APIRouter(tags=["integrations"])

OAUTH_STATE_COOKIE_NAME = "workpilot_oauth_state"


@auth_router.get(
    "/google",
    dependencies=[Depends(enforce_rate_limit("auth_google"))],
    summary="Initiate Google OAuth 2.0 sign-in",
)
def google_login(
    request: Request,
    mode: str = Query(default="redirect", pattern="^(redirect|json)$"),
    settings: Settings = Depends(get_settings),
    oauth_service: GoogleOAuthService = Depends(get_oauth_service),
):
    """Create Google OAuth authorization URL with CSRF state cookie."""
    # Ensure localhost vs 127.0.0.1 matches GOOGLE_REDIRECT_URI so state/session cookies align.
    redirect_parsed = urlparse(settings.google_redirect_uri)
    req_host = request.url.hostname
    if (
        mode == "redirect"
        and req_host in {"localhost", "127.0.0.1"}
        and redirect_parsed.hostname in {"localhost", "127.0.0.1"}
        and req_host != redirect_parsed.hostname
    ):
        aligned_port = f":{redirect_parsed.port}" if redirect_parsed.port else ""
        aligned_url = f"{redirect_parsed.scheme}://{redirect_parsed.hostname}{aligned_port}/auth/google"
        return RedirectResponse(url=aligned_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)

    try:
        auth_url, state_cookie = oauth_service.create_authorization_request()
    except OAuthConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    is_prod = settings.app_env.lower() == "production"
    if mode == "json":
        response = JSONResponse(content={"authorization_url": auth_url})
    else:
        response = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)

    response.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=state_cookie,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=is_prod,
        path="/",
    )
    return response


@auth_router.get("/callback", summary="Handle Google OAuth 2.0 callback")
def google_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    oauth_service: GoogleOAuthService = Depends(get_oauth_service),
    session_manager: SessionManager = Depends(get_session_manager),
):
    """Validate OAuth state, exchange authorization code, encrypt tokens, and set session."""
    if error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Google OAuth authorization declined or failed: {error}",
        )
    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing OAuth 'code' or 'state' query parameter.",
        )

    state_cookie = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
    try:
        credentials, email = oauth_service.complete_authorization(
            code=code,
            state=state,
            state_cookie=state_cookie,
        )
    except OAuthConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except OAuthFlowError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    user = oauth_service.upsert_user_credentials(db=db, email=email, credentials=credentials)
    session_token = session_manager.create_session_token(user_id=user.id, email=user.email)

    redirect_target = f"{settings.frontend_url.rstrip('/')}/?{urlencode({'auth': 'connected'})}"
    response = RedirectResponse(url=redirect_target, status_code=status.HTTP_302_FOUND)
    is_prod = settings.app_env.lower() == "production"

    response.set_cookie(
        key=settings.session_cookie_name,
        value=session_token,
        max_age=60 * 60 * 24 * 7,
        httponly=True,
        samesite="lax",
        secure=is_prod,
        path="/",
    )
    response.delete_cookie(key=OAUTH_STATE_COOKIE_NAME, path="/")
    return response


@auth_router.post(
    "/logout",
    response_model=LogoutResponse,
    summary="Sign out and remove stored Google OAuth credentials",
)
def logout(
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    oauth_service: GoogleOAuthService = Depends(get_oauth_service),
    user: User | None = Depends(get_optional_authenticated_user),
) -> LogoutResponse:
    """Clear session cookie and delete stored OAuth credentials for the signed-in user."""
    if user is not None:
        oauth_service.delete_user_credentials(db=db, user_id=user.id)

    response.delete_cookie(key=settings.session_cookie_name, path="/")
    response.delete_cookie(key=OAUTH_STATE_COOKIE_NAME, path="/")
    return LogoutResponse(ok=True, message="Signed out and disconnected Google Workspace.")


@integrations_router.get(
    "/integrations/status",
    response_model=IntegrationStatusResponse,
    summary="Get Google Workspace connection status for the current user",
)
def get_integrations_status(
    db: Session = Depends(get_db),
    oauth_service: GoogleOAuthService = Depends(get_oauth_service),
    user: User | None = Depends(get_optional_authenticated_user),
) -> IntegrationStatusResponse:
    """Return connection booleans for Gmail, Sheets, and Calendar without exposing tokens."""
    status_data = oauth_service.get_integration_status(db=db, user=user)
    return IntegrationStatusResponse(**status_data)
