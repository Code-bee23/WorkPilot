"""Phase 1 foundation tests: configuration, SQLite models/constraints, and health API."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.config import Settings, clear_settings_cache
from backend.database import Base, create_db_engine, get_db
from backend.main import create_app
from backend.models import ActionLog, Conversation, Message, PendingApproval, User


@pytest.fixture()
def test_db_session():
    """Create an isolated in-memory SQLite database and session for each test."""
    test_engine = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=test_engine)
    TestingSessionLocal = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=test_engine,
        expire_on_commit=False,
    )
    session = TestingSessionLocal()
    try:
        yield session, test_engine
    finally:
        session.close()
        Base.metadata.drop_all(bind=test_engine)
        test_engine.dispose()


def test_settings_env_configuration(monkeypatch):
    """Settings should read model and credentials cleanly from environment variables."""
    clear_settings_cache()
    monkeypatch.setenv("GROQ_MODEL", "llama-3.1-8b-instant")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_secret_value")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "client-id.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "client-secret-value")

    settings = Settings(_env_file=None)
    assert settings.groq_model == "llama-3.1-8b-instant"
    assert settings.is_groq_configured is True
    assert settings.is_google_oauth_configured is True

    pg_settings = Settings(_env_file=None, DATABASE_URL="postgres://user:pass@host:5432/workpilot")
    assert pg_settings.database_url == "postgresql+psycopg://user:pass@host:5432/workpilot"
    clear_settings_cache()


def test_database_tables_created(test_db_session):
    """All five Phase 1 tables should exist after initialization."""
    _session, test_engine = test_db_session
    inspector = inspect(test_engine)
    tables = set(inspector.get_table_names())
    assert {
        "users",
        "conversations",
        "messages",
        "pending_approvals",
        "action_logs",
    }.issubset(tables)


def test_database_relationships_and_constraints(test_db_session):
    """Verify foreign keys, unique email, and check constraints on SQLite."""
    session, _engine = test_db_session

    user = User(email="architect@example.com")
    session.add(user)
    session.commit()

    # Duplicate email must fail
    session.add(User(email="architect@example.com"))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    # Conversation + Message relationship
    conversation = Conversation(user_id=user.id, title="Project Review")
    session.add(conversation)
    session.commit()

    message = Message(
        conversation_id=conversation.id,
        role="user",
        content="Read my project spreadsheet.",
    )
    session.add(message)
    session.commit()
    session.refresh(conversation)
    assert len(conversation.messages) == 1

    # Invalid message role must violate CheckConstraint
    session.add(
        Message(
            conversation_id=conversation.id,
            role="invalid_role",
            content="Should fail",
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    # Foreign key enforcement on PendingApproval
    session.add(
        PendingApproval(
            user_id="non-existent-user-id",
            action_type="send_email",
            action_arguments='{"to": "a@b.com"}',
            payload_hash="abc123",
            status="pending",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    # Valid ActionLog persistence
    log = ActionLog(
        user_id=user.id,
        action_type="read_sheet",
        arguments='{"spreadsheet_id": "sheet123"}',
        status="executed",
        result='{"rows": 5}',
    )
    session.add(log)
    session.commit()
    assert log.id is not None


def test_health_endpoint_returns_200_and_hides_secrets(test_db_session, monkeypatch):
    """GET /api/health should verify DB connectivity without exposing secrets."""
    session, _engine = test_db_session
    clear_settings_cache()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_super_secret_should_not_appear")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "google_secret_should_not_appear")

    app = create_app()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app) as client:
        response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["app_name"] == "WorkPilot"
    assert body["database"] == "connected"
    assert body["groq_configured"] is True
    assert "gsk_super_secret_should_not_appear" not in response.text
    assert "google_secret_should_not_appear" not in response.text
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    clear_settings_cache()


def test_structured_404_error_response(monkeypatch, tmp_path):
    """HTTP errors should return the structured ErrorResponse schema."""
    clear_settings_cache()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    app = create_app()
    with TestClient(app) as client:
        response = client.get("/api/does-not-exist")

    assert response.status_code == 404
    body = response.json()
    assert body["error"] == "HTTP Error"
    assert body["code"] == "HTTP_404"
    clear_settings_cache()
