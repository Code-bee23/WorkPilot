"""Google OAuth 2.0 integration, encrypted token storage, and signed session handling."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from google_auth_oauthlib.flow import Flow
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.config import Settings, get_settings
from backend.models import OAuthToken, User

logger = logging.getLogger("workpilot.google_auth")

# Least-privilege Google Workspace scopes required for WorkPilot's 11 tools.
GOOGLE_OAUTH_SCOPES: tuple[str, ...] = (
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.metadata.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
)


class OAuthConfigurationError(Exception):
    """Raised when Google OAuth client credentials are not configured."""


class OAuthFlowError(Exception):
    """Raised when OAuth authorization, state validation, or token exchange fails."""


class TokenCipher:
    """Fernet symmetric encryption for OAuth tokens and short-lived OAuth state cookies."""

    def __init__(self, secret_key: str) -> None:
        digest = hashlib.sha256(f"workpilot-fernet:{secret_key}".encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt_json(self, payload: dict[str, Any]) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return self._fernet.encrypt(raw).decode("ascii")

    def decrypt_json(self, token: str, ttl_seconds: int | None = None) -> dict[str, Any]:
        try:
            raw = self._fernet.decrypt(token.encode("ascii"), ttl=ttl_seconds)
            data = json.loads(raw.decode("utf-8"))
        except (InvalidToken, json.JSONDecodeError, ValueError) as exc:
            raise OAuthFlowError("Invalid or expired encrypted token payload.") from exc

        if not isinstance(data, dict):
            raise OAuthFlowError("Corrupted token payload.")
        return data


class SessionManager:
    """HMAC-SHA256 signed HttpOnly session cookie serializer."""

    def __init__(self, secret_key: str, max_age_seconds: int = 60 * 60 * 24 * 7) -> None:
        self._key = hashlib.sha256(f"workpilot-session:{secret_key}".encode("utf-8")).digest()
        self._max_age = max_age_seconds

    def create_session_token(self, user_id: str, email: str) -> str:
        exp = int((datetime.now(timezone.utc) + timedelta(seconds=self._max_age)).timestamp())
        payload = json.dumps({"uid": user_id, "email": email, "exp": exp}, separators=(",", ":"))
        payload_b64 = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
        sig = hmac.new(self._key, payload_b64.encode("ascii"), hashlib.sha256).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
        return f"{payload_b64}.{sig_b64}"

    def verify_session_token(self, token: str | None) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        try:
            payload_b64, sig_b64 = token.split(".", 1)
            expected_sig = hmac.new(self._key, payload_b64.encode("ascii"), hashlib.sha256).digest()
            expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
            if not hmac.compare_digest(sig_b64, expected_b64):
                return None

            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            if not isinstance(data, dict):
                return None
            if int(data.get("exp", 0)) < int(datetime.now(timezone.utc).timestamp()):
                return None
            if not data.get("uid") or not data.get("email"):
                return None
            return data
        except Exception:
            return None


class GoogleOAuthService:
    """Manages Google OAuth 2.0 flows, encrypted persistence, and credential refresh."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._cipher = TokenCipher(self._settings.secret_key)

    def _build_client_config(self) -> dict[str, Any]:
        if not self._settings.is_google_oauth_configured:
            raise OAuthConfigurationError(
                "Google OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET."
            )
        return {
            "web": {
                "client_id": self._settings.google_client_id,
                "client_secret": self._settings.google_client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [self._settings.google_redirect_uri],
            }
        }

    def create_authorization_request(self) -> tuple[str, str]:
        """Generate Google OAuth authorization URL and encrypted state/PKCE cookie value."""
        client_config = self._build_client_config()
        flow = Flow.from_client_config(
            client_config,
            scopes=list(GOOGLE_OAUTH_SCOPES),
            redirect_uri=self._settings.google_redirect_uri,
        )
        auth_url, state = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
        )
        state_cookie = self._cipher.encrypt_json(
            {
                "state": state,
                "code_verifier": flow.code_verifier,
            }
        )
        return auth_url, state_cookie

    def complete_authorization(
        self,
        code: str,
        state: str,
        state_cookie: str | None,
    ) -> tuple[Credentials, str]:
        """Verify CSRF state, exchange code for credentials, and fetch user's email."""
        if not state_cookie:
            raise OAuthFlowError("Missing OAuth state cookie. Please restart Google sign-in.")

        state_data = self._cipher.decrypt_json(state_cookie, ttl_seconds=600)
        expected_state = str(state_data.get("state", ""))
        if not expected_state or not hmac.compare_digest(state, expected_state):
            raise OAuthFlowError("OAuth state mismatch. Possible CSRF or expired login attempt.")

        code_verifier = state_data.get("code_verifier")
        client_config = self._build_client_config()

        flow = Flow.from_client_config(
            client_config,
            scopes=list(GOOGLE_OAUTH_SCOPES),
            state=expected_state,
            redirect_uri=self._settings.google_redirect_uri,
            code_verifier=code_verifier,
        )

        try:
            # Google OAuth frequently reorders scopes or returns previously granted scopes.
            os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
            flow.fetch_token(code=code)
        except Exception as exc:
            err_code = getattr(exc, "error", None)
            err_desc = getattr(exc, "description", None)
            logger.warning(
                "OAuth token exchange failed (%s): %s",
                type(exc).__name__,
                err_code or str(exc),
            )
            detail = err_desc or err_code or str(exc) or "Failed to exchange authorization code with Google."
            raise OAuthFlowError(f"Failed to exchange authorization code with Google: {detail}") from exc

        credentials = flow.credentials
        email = self._fetch_google_user_email(credentials)
        return credentials, email

    def _fetch_google_user_email(self, credentials: Credentials) -> str:
        """Retrieve verified email address for the authenticated Google account."""
        try:
            oauth2 = build("oauth2", "v2", credentials=credentials, cache_discovery=False)
            user_info = oauth2.userinfo().get().execute()
            email = (user_info or {}).get("email")
        except Exception as exc:
            logger.warning("Failed to fetch Google userinfo via oauth2 v2: %s", type(exc).__name__)
            email = None

        if not email:
            try:
                from google.auth.transport.requests import AuthorizedSession

                resp = AuthorizedSession(credentials).get(
                    "https://openidconnect.googleapis.com/v1/userinfo",
                    timeout=10,
                )
                if resp.ok:
                    email = (resp.json() or {}).get("email")
            except Exception as exc:
                logger.warning("Fallback OpenID userinfo lookup failed: %s", type(exc).__name__)

        if not email or not isinstance(email, str):
            raise OAuthFlowError("Unable to verify Google account email address.")
        return email.strip().lower()

    def upsert_user_credentials(
        self,
        db: Session,
        email: str,
        credentials: Credentials,
    ) -> User:
        """Create/update the User record and store Fernet-encrypted OAuth credentials."""
        normalized_email = email.strip().lower()
        user = db.execute(select(User).where(User.email == normalized_email)).scalar_one_or_none()
        if user is None:
            user = User(email=normalized_email)
            db.add(user)
            db.commit()
            db.refresh(user)

        creds_payload = json.loads(credentials.to_json())
        encrypted = self._cipher.encrypt_json(creds_payload)
        granted_scopes = " ".join(credentials.scopes or GOOGLE_OAUTH_SCOPES)

        existing_token = db.execute(
            select(OAuthToken).where(OAuthToken.user_id == user.id)
        ).scalar_one_or_none()

        if existing_token is None:
            db.add(
                OAuthToken(
                    user_id=user.id,
                    encrypted_credentials=encrypted,
                    scopes=granted_scopes,
                )
            )
        else:
            existing_token.encrypted_credentials = encrypted
            existing_token.scopes = granted_scopes
        db.commit()
        return user

    def load_user_credentials(self, db: Session, user_id: str) -> Credentials | None:
        """Load, decrypt, and automatically refresh stored OAuth credentials for a user."""
        token_row = db.execute(
            select(OAuthToken).where(OAuthToken.user_id == user_id)
        ).scalar_one_or_none()
        if token_row is None:
            return None

        try:
            creds_data = self._cipher.decrypt_json(token_row.encrypted_credentials)
            credentials = Credentials.from_authorized_user_info(creds_data)
        except (OAuthFlowError, ValueError) as exc:
            logger.warning("Unable to decrypt stored OAuth credentials for user=%s: %s", user_id, exc)
            return None

        if credentials.expired and credentials.refresh_token:
            try:
                credentials.refresh(GoogleAuthRequest())
                refreshed_payload = json.loads(credentials.to_json())
                token_row.encrypted_credentials = self._cipher.encrypt_json(refreshed_payload)
                db.commit()
            except GoogleAuthError as exc:
                logger.warning("Failed to refresh expired Google token for user=%s: %s", user_id, exc)
                return None

        return credentials

    def delete_user_credentials(self, db: Session, user_id: str) -> bool:
        """Remove stored OAuth credentials for the user."""
        token_row = db.execute(
            select(OAuthToken).where(OAuthToken.user_id == user_id)
        ).scalar_one_or_none()
        if token_row is None:
            return False
        db.delete(token_row)
        db.commit()
        return True

    def get_integration_status(self, db: Session, user: User | None) -> dict[str, Any]:
        """Return safe, secret-free Google Workspace connection and scope status."""
        if user is None:
            return {
                "google_oauth_configured": self._settings.is_google_oauth_configured,
                "connected": False,
                "user_email": None,
                "services": {"gmail": False, "sheets": False, "calendar": False},
            }

        token_row = db.execute(
            select(OAuthToken).where(OAuthToken.user_id == user.id)
        ).scalar_one_or_none()
        if token_row is None:
            return {
                "google_oauth_configured": self._settings.is_google_oauth_configured,
                "connected": False,
                "user_email": None,
                "services": {"gmail": False, "sheets": False, "calendar": False},
            }

        scopes = set(token_row.scopes.split())
        gmail_ok = any("gmail" in s for s in scopes)
        sheets_ok = any("spreadsheets" in s for s in scopes)
        calendar_ok = any("calendar" in s for s in scopes)
        return {
            "google_oauth_configured": self._settings.is_google_oauth_configured,
            "connected": True,
            "user_email": user.email,
            "services": {
                "gmail": gmail_ok,
                "sheets": sheets_ok,
                "calendar": calendar_ok,
            },
        }
