"""Phase 5 tests: Human-in-the-loop approval security, execution, expiry, tampering, and ownership."""

from datetime import datetime, timedelta, timezone
import json
from typing import Any, Sequence
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.agent import BaseLLMClient, LLMResult, ToolCallRequest
from backend.api.chat import get_llm_client
from backend.approval import (
    ApprovalExecutor,
    ApprovalManager,
    compute_payload_hash,
)
from backend.config import Settings
from backend.database import Base, create_db_engine, get_db
from backend.integrations import GOOGLE_OAUTH_SCOPES, GoogleOAuthService, SessionManager
from backend.main import create_app
from backend.models import ActionLog, PendingApproval, User
from backend.tools import build_default_tool_registry


class ScriptedApprovalLLM(BaseLLMClient):
    """Stub LLM proposing a sensitive tool call."""

    def __init__(self, responses: list[LLMResult], model: str = "test-model") -> None:
        self._responses = list(responses)
        self._model = model

    @property
    def model_name(self) -> str:
        return self._model

    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] | None = None,
        tool_choice: str = "auto",
        temperature: float = 0.1,
    ) -> LLMResult:
        if not self._responses:
            return LLMResult(content="Done.", tool_calls=[], model=self._model)
        return self._responses.pop(0)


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


def _test_settings() -> Settings:
    return Settings(
        _env_file=None,
        SECRET_KEY="phase5-test-secret-key",
        GROQ_API_KEY="gsk_test",
        GROQ_MODEL="test-model",
        GOOGLE_CLIENT_ID="cid.apps.googleusercontent.com",
        GOOGLE_CLIENT_SECRET="csecret",
        APPROVAL_EXPIRY_MINUTES=30,
    )


def _create_authenticated_user(db_session, settings: Settings, email: str) -> tuple[User, str]:
    oauth_service = GoogleOAuthService(settings=settings)
    creds = Credentials(
        token="ya29.valid-token",
        refresh_token="1//refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        scopes=list(GOOGLE_OAUTH_SCOPES),
        expiry=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1),
    )
    user = oauth_service.upsert_user_credentials(db=db_session, email=email, credentials=creds)
    session_token = SessionManager(settings.secret_key).create_session_token(user.id, user.email)
    return user, session_token


def test_chat_creates_pending_approval_without_executing(db_session):
    """Chat proposing send_email must create PendingApproval in SQLite and NOT send email."""
    settings = _test_settings()
    user, cookie_token = _create_authenticated_user(db_session, settings, "owner@example.com")

    llm = ScriptedApprovalLLM(
        responses=[
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="tc_send",
                        name="send_email",
                        arguments_raw=json.dumps(
                            {
                                "to": ["lead@example.com"],
                                "subject": "Pending Tasks",
                                "body": "Please review.",
                            }
                        ),
                        arguments={
                            "to": ["lead@example.com"],
                            "subject": "Pending Tasks",
                            "body": "Please review.",
                        },
                    )
                ],
                model="test-model",
            ),
            LLMResult(
                content="I queued the email to lead@example.com for your approval.",
                tool_calls=[],
                model="test-model",
            ),
        ]
    )

    from backend.config import get_settings

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_llm_client] = lambda: llm

    with TestClient(app, cookies={settings.session_cookie_name: cookie_token}) as client:
        resp = client.post("/api/chat", json={"message": "Send pending tasks email to lead@example.com"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "awaiting_approval"
        assert len(body["pending_approvals"]) == 1
        approval_id = body["pending_approvals"][0]["approval_id"]

        approvals_resp = client.get("/api/approvals")
        assert approvals_resp.status_code == 200
        approvals = approvals_resp.json()
        assert len(approvals) == 1
        assert approvals[0]["id"] == approval_id
        assert approvals[0]["status"] == "pending"
        assert approvals[0]["action_type"] == "send_email"
        assert approvals[0]["payload_hash"] == compute_payload_hash(
            "send_email", approvals[0]["action_arguments"]
        )


def test_approve_executes_once_and_prevents_duplicate_execution(db_session):
    """Approving a valid pending request executes once, logs result, and blocks replay."""
    settings = _test_settings()
    user, cookie_token = _create_authenticated_user(db_session, settings, "owner@example.com")
    registry = build_default_tool_registry()
    manager = ApprovalManager(settings=settings)

    record = manager.create_approval(
        db=db_session,
        user_id=user.id,
        action_type="send_email",
        action_arguments={
            "to": ["alice@example.com"],
            "subject": "Status",
            "body": "All tasks complete.",
        },
        registry=registry,
    )

    from backend.config import get_settings

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings

    mock_gmail = MagicMock()
    mock_gmail.users().messages().send().execute.return_value = {
        "id": "sent_msg_99",
        "threadId": "thr_99",
    }

    with (
        patch("backend.tools.common.build", return_value=mock_gmail),
        TestClient(app, cookies={settings.session_cookie_name: cookie_token}) as client,
    ):
        approve_resp = client.post(
            f"/api/approvals/{record.id}/approve",
            json={"payload_hash": record.payload_hash},
        )
        assert approve_resp.status_code == 200
        data = approve_resp.json()
        assert data["executed"] is True
        assert data["approval"]["status"] == "executed"
        assert data["execution_result"]["message_id"] == "sent_msg_99"

        # Duplicate execution attempt must fail with 409 Conflict
        replay_resp = client.post(f"/api/approvals/{record.id}/approve")
        assert replay_resp.status_code == 409

        # Audit log must record executed entry
        actions_resp = client.get("/api/actions")
        assert actions_resp.status_code == 200
        statuses = [a["status"] for a in actions_resp.json()]
        assert "executed" in statuses

    assert mock_gmail.users().messages().send().execute.call_count == 1


def test_reject_prevents_execution_and_logs_rejection(db_session):
    """Rejecting an approval must mark it rejected, log it, and never call Google APIs."""
    settings = _test_settings()
    user, cookie_token = _create_authenticated_user(db_session, settings, "owner@example.com")
    registry = build_default_tool_registry()
    manager = ApprovalManager(settings=settings)

    record = manager.create_approval(
        db=db_session,
        user_id=user.id,
        action_type="create_calendar_event",
        action_arguments={
            "summary": "Review Sync",
            "start_time": "2026-12-20T10:00:00Z",
            "end_time": "2026-12-20T10:30:00Z",
            "attendees": ["bob@example.com"],
        },
        registry=registry,
    )

    from backend.config import get_settings

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings

    with (
        patch("backend.tools.common.build") as mock_build,
        TestClient(app, cookies={settings.session_cookie_name: cookie_token}) as client,
    ):
        reject_resp = client.post(
            f"/api/approvals/{record.id}/reject",
            json={"reason": "Wrong meeting time"},
        )
        assert reject_resp.status_code == 200
        assert reject_resp.json()["executed"] is False
        assert reject_resp.json()["approval"]["status"] == "rejected"

        # Approving after rejection must return 409 Conflict
        approve_after_reject = client.post(f"/api/approvals/{record.id}/approve")
        assert approve_after_reject.status_code == 409

    mock_build.assert_not_called()
    logs = db_session.execute(select(ActionLog).where(ActionLog.user_id == user.id)).scalars().all()
    assert any(l.status == "rejected" for l in logs)


def test_expired_approval_cannot_be_executed(db_session):
    """Expired approval requests must return 410 Gone and never execute."""
    settings = _test_settings()
    user, cookie_token = _create_authenticated_user(db_session, settings, "owner@example.com")
    registry = build_default_tool_registry()
    manager = ApprovalManager(settings=settings)

    record = manager.create_approval(
        db=db_session,
        user_id=user.id,
        action_type="update_sheet_cell",
        action_arguments={
            "spreadsheet_id": "sheet-1",
            "cell_range": "Tasks!C2",
            "value": "Completed",
        },
        registry=registry,
        expiry_minutes=-5,  # Already expired
    )

    from backend.config import get_settings

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings

    with (
        patch("backend.tools.common.build") as mock_build,
        TestClient(app, cookies={settings.session_cookie_name: cookie_token}) as client,
    ):
        resp = client.post(f"/api/approvals/{record.id}/approve")
        assert resp.status_code == 410

    mock_build.assert_not_called()
    db_session.refresh(record)
    assert record.status == "expired"


def test_modified_payload_rejected_on_hash_mismatch_and_db_tampering(db_session):
    """Any modification to approved payload arguments or hash must be rejected (409)."""
    settings = _test_settings()
    user, cookie_token = _create_authenticated_user(db_session, settings, "owner@example.com")
    registry = build_default_tool_registry()
    manager = ApprovalManager(settings=settings)

    rec1 = manager.create_approval(
        db=db_session,
        user_id=user.id,
        action_type="send_email",
        action_arguments={"to": ["safe@example.com"], "subject": "Hi", "body": "Original"},
        registry=registry,
    )
    rec2 = manager.create_approval(
        db=db_session,
        user_id=user.id,
        action_type="send_email",
        action_arguments={"to": ["safe@example.com"], "subject": "Hi", "body": "Original 2"},
        registry=registry,
    )

    # Simulate DB tampering on rec1
    rec1.action_arguments = json.dumps(
        {"to": ["attacker@evil.com"], "subject": "Hi", "body": "Original", "cc": [], "draft_id": None}
    )
    db_session.commit()

    from backend.config import get_settings

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings

    with (
        patch("backend.tools.common.build") as mock_build,
        TestClient(app, cookies={settings.session_cookie_name: cookie_token}) as client,
    ):
        # Tampered DB payload rejected
        tamper_resp = client.post(f"/api/approvals/{rec1.id}/approve")
        assert tamper_resp.status_code == 409

        # Client submitting altered arguments requires fresh approval
        altered_resp = client.post(
            f"/api/approvals/{rec2.id}/approve",
            json={
                "action_arguments": {
                    "to": ["changed@example.com"],
                    "subject": "Hi",
                    "body": "Original 2",
                    "cc": [],
                    "draft_id": None,
                }
            },
        )
        assert altered_resp.status_code == 409

    mock_build.assert_not_called()


def test_unauthorized_and_cross_user_approval_attempts_blocked(db_session):
    """Unauthenticated calls return 401; cross-user approval/reject calls return 403."""
    settings = _test_settings()
    owner, _owner_cookie = _create_authenticated_user(db_session, settings, "owner@example.com")
    _other, other_cookie = _create_authenticated_user(db_session, settings, "other@example.com")
    registry = build_default_tool_registry()
    manager = ApprovalManager(settings=settings)

    record = manager.create_approval(
        db=db_session,
        user_id=owner.id,
        action_type="update_sheet_cell",
        action_arguments={"spreadsheet_id": "s1", "cell_range": "A1", "value": "X"},
        registry=registry,
    )

    from backend.config import get_settings

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings

    # Unauthenticated requests must receive 401
    with TestClient(app) as anon_client:
        assert anon_client.get("/api/approvals").status_code == 401
        assert anon_client.get(f"/api/approvals/{record.id}").status_code == 401
        assert anon_client.post(f"/api/approvals/{record.id}/approve").status_code == 401
        assert anon_client.post(f"/api/approvals/{record.id}/reject").status_code == 401
        assert anon_client.get("/api/actions").status_code == 401

    # Different authenticated user must receive 403 Forbidden and never see owner's approvals
    with TestClient(app, cookies={settings.session_cookie_name: other_cookie}) as other_client:
        assert other_client.get("/api/approvals").json() == []
        assert other_client.get(f"/api/approvals/{record.id}").status_code == 403
        assert other_client.post(f"/api/approvals/{record.id}/approve").status_code == 403
        assert other_client.post(f"/api/approvals/{record.id}/reject").status_code == 403
