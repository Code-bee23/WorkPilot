"""Phase 4 tests: Google OAuth 2.0 flow, encrypted token storage, refresh, and sessions."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.config import Settings, clear_settings_cache, get_settings
from backend.database import Base, create_db_engine, get_db
from backend.integrations import (
    GOOGLE_OAUTH_SCOPES,
    GoogleOAuthService,
    SessionManager,
    TokenCipher,
)
from backend.main import create_app
from backend.models import OAuthToken, User


@pytest.fixture()
def db_session():
    """Isolated in-memory SQLite session."""
    test_engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=test_engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=test_engine, expire_on_commit=False)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=test_engine)
        test_engine.dispose()


def _oauth_settings() -> Settings:
    return Settings(
        _env_file=None,
        SECRET_KEY="super-secret-signing-key-for-tests",
        GOOGLE_CLIENT_ID="test-client-id.apps.googleusercontent.com",
        GOOGLE_CLIENT_SECRET="test-google-client-secret",
        GOOGLE_REDIRECT_URI="http://127.0.0.1:8000/auth/callback",
        FRONTEND_URL="http://127.0.0.1:8000",
    )


def test_token_cipher_and_session_manager_security():
    """Encrypted payloads must hide secrets and tampered session tokens must fail."""
    cipher = TokenCipher("test-secret-123")
    ciphertext = cipher.encrypt_json({"refresh_token": "1//secret-refresh-token"})
    assert "secret-refresh-token" not in ciphertext
    assert cipher.decrypt_json(ciphertext)["refresh_token"] == "1//secret-refresh-token"

    sm = SessionManager("test-secret-123", max_age_seconds=3600)
    token = sm.create_session_token("user-abc", "alice@example.com")
    verified = sm.verify_session_token(token)
    assert verified is not None
    assert verified["uid"] == "user-abc"
    assert verified["email"] == "alice@example.com"

    # Tampering signature must invalidate token
    payload_part, sig_part = token.split(".", 1)
    tampered = f"{payload_part}.{'A' * len(sig_part)}"
    assert sm.verify_session_token(tampered) is None


def test_auth_google_returns_503_when_unconfigured(db_session, monkeypatch):
    """GET /auth/google should fail safely with 503 when Google OAuth env vars are unset."""
    clear_settings_cache()
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "")
    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)

    with TestClient(app) as client:
        resp = client.get("/auth/google", follow_redirects=False)

    assert resp.status_code == 503
    clear_settings_cache()


def test_oauth_flow_callback_status_and_logout(db_session):
    """Verify /auth/google -> /auth/callback -> /api/integrations/status -> /auth/logout."""
    settings = _oauth_settings()
    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings

    fake_creds = Credentials(
        token="ya29.test-access-token",
        refresh_token="1//test-refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        scopes=list(GOOGLE_OAUTH_SCOPES),
    )

    with TestClient(app) as client:
        # 1. Start OAuth flow
        start_resp = client.get("/auth/google?mode=json")
        assert start_resp.status_code == 200
        auth_url = start_resp.json()["authorization_url"]
        parsed = urlparse(auth_url)
        query = parse_qs(parsed.query)
        state = query["state"][0]
        assert "code_challenge" in query
        assert "workpilot_oauth_state" in start_resp.cookies

        # 2. CSRF state mismatch must return 400
        bad_cb = client.get("/auth/callback?code=abc&state=wrong-state", follow_redirects=False)
        assert bad_cb.status_code == 400

        # 3. Complete valid callback with mocked Flow.fetch_token and userinfo
        mock_oauth2 = MagicMock()
        mock_oauth2.userinfo().get().execute.return_value = {"email": "Alice@Example.com"}

        original_from_client_config = __import__(
            "google_auth_oauthlib.flow", fromlist=["Flow"]
        ).Flow.from_client_config

        def fake_from_client_config(*args, **kwargs):
            flow = original_from_client_config(*args, **kwargs)
            flow.fetch_token = MagicMock(return_value={"access_token": "ya29.test"})
            # google_auth_oauthlib Flow.credentials is a property reading oauth2session.token;
            # overriding the property on a subclass/instance isn't needed if we mock oauth2session or wrap:
            fake_flow = MagicMock(wraps=flow)
            fake_flow.credentials = fake_creds
            fake_flow.fetch_token = MagicMock()
            return fake_flow

        with (
            patch(
                "backend.integrations.google_auth.Flow.from_client_config",
                side_effect=fake_from_client_config,
            ),
            patch("backend.integrations.google_auth.build", return_value=mock_oauth2),
        ):
            cb_resp = client.get(
                f"/auth/callback?code=auth-code-123&state={state}",
                follow_redirects=False,
            )

        assert cb_resp.status_code == 302
        assert cb_resp.headers["location"].endswith("/?auth=connected")
        assert settings.session_cookie_name in cb_resp.cookies

        # Verify encrypted token in SQLite does NOT store plaintext access/refresh tokens
        user = db_session.execute(select(User).where(User.email == "alice@example.com")).scalar_one()
        token_row = db_session.execute(select(OAuthToken).where(OAuthToken.user_id == user.id)).scalar_one()
        assert "ya29.test-access-token" not in token_row.encrypted_credentials
        assert "1//test-refresh-token" not in token_row.encrypted_credentials

        # 4. Integration status must show connected services without leaking secrets
        status_resp = client.get("/api/integrations/status")
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        assert status_body["connected"] is True
        assert status_body["user_email"] == "alice@example.com"
        assert status_body["services"] == {"gmail": True, "sheets": True, "calendar": True}
        assert "ya29.test-access-token" not in status_resp.text
        assert settings.google_client_secret not in status_resp.text

        # 5. Logout removes stored credentials and disconnects
        logout_resp = client.post("/auth/logout")
        assert logout_resp.status_code == 200
        assert logout_resp.json()["ok"] is True

        status_after = client.get("/api/integrations/status")
        assert status_after.status_code == 200
        assert status_after.json()["connected"] is False


def test_expired_credentials_auto_refresh_and_repersist(db_session):
    """Expired credentials should refresh automatically and re-encrypt updated token."""
    settings = _oauth_settings()
    service = GoogleOAuthService(settings=settings)

    expired_creds = Credentials(
        token="ya29.expired-token",
        refresh_token="1//valid-refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        scopes=list(GOOGLE_OAUTH_SCOPES),
        expiry=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1),
    )

    user = service.upsert_user_credentials(db=db_session, email="bob@example.com", credentials=expired_creds)

    def fake_refresh(self, _request):
        self.token = "ya29.refreshed-token"
        self.expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)

    with patch.object(Credentials, "refresh", new=fake_refresh):
        loaded = service.load_user_credentials(db=db_session, user_id=user.id)

    assert loaded is not None
    assert loaded.token == "ya29.refreshed-token"

    # Reload without refresh mock to confirm refreshed token was saved encrypted in SQLite
    reloaded = service.load_user_credentials(db=db_session, user_id=user.id)
    assert reloaded is not None
    assert reloaded.token == "ya29.refreshed-token"


def test_complete_authorization_allows_reordered_or_extra_google_scopes(monkeypatch):
    """Token exchange must succeed even when Google returns reordered or extra scopes."""
    monkeypatch.delenv("OAUTHLIB_RELAX_TOKEN_SCOPE", raising=False)
    settings = _oauth_settings()
    service = GoogleOAuthService(settings=settings)

    auth_url, state_cookie = service.create_authorization_request()
    state = parse_qs(urlparse(auth_url).query)["state"][0]

    token_response = MagicMock(
        status_code=200,
        headers={"content-type": "application/json"},
        text=json.dumps(
            {
                "access_token": "ya29.real-style-token",
                "refresh_token": "1//real-refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": (
                    "https://www.googleapis.com/auth/userinfo.email "
                    "https://www.googleapis.com/auth/userinfo.profile "
                    "openid "
                    "https://www.googleapis.com/auth/gmail.readonly"
                ),
            }
        ),
    )
    mock_oauth2 = MagicMock()
    mock_oauth2.userinfo().get().execute.return_value = {"email": "user@example.com"}

    with (
        patch("requests_oauthlib.oauth2_session.OAuth2Session.request", return_value=token_response),
        patch("backend.integrations.google_auth.build", return_value=mock_oauth2),
    ):
        creds, email = service.complete_authorization(
            code="sample-auth-code",
            state=state,
            state_cookie=state_cookie,
        )

    assert email == "user@example.com"
    assert creds.token == "ya29.real-style-token"
