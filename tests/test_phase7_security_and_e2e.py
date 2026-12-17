"""Phase 7 tests: Rate limiting, Google API failures on execution, LLM untrusted-approval defense, and E2E workflow."""

from datetime import datetime, timedelta, timezone
import json
from typing import Any, Sequence
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
import httplib2
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.agent import BaseLLMClient, LLMResult, ToolCallRequest
from backend.api.chat import get_llm_client
from backend.api.rate_limit import SlidingWindowRateLimiter, get_rate_limiter
from backend.approval import ApprovalManager
from backend.config import Settings, get_settings
from backend.database import Base, create_db_engine, get_db
from backend.integrations import GOOGLE_OAUTH_SCOPES, GoogleOAuthService, SessionManager
from backend.main import create_app
from backend.models import ActionLog, PendingApproval
from backend.tools import build_default_tool_registry


class ScriptedE2ELLM(BaseLLMClient):
    """Deterministic LLM stub for security and end-to-end tests."""

    def __init__(self, responses: list[LLMResult], model: str = "test-groq-model") -> None:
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


def _security_settings(rate_limit: int = 30) -> Settings:
    return Settings(
        _env_file=None,
        SECRET_KEY="phase7-signing-secret",
        GROQ_API_KEY="gsk_super_secret_groq_key",
        GROQ_MODEL="test-groq-model",
        GOOGLE_CLIENT_ID="cid.apps.googleusercontent.com",
        GOOGLE_CLIENT_SECRET="super_secret_google_client",
        RATE_LIMIT_PER_MINUTE=rate_limit,
    )


def _setup_oauth_user(db_session, settings: Settings, email: str = "sec@example.com"):
    oauth = GoogleOAuthService(settings=settings)
    creds = Credentials(
        token="ya29.secret_access_token",
        refresh_token="1//secret_refresh_token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        scopes=list(GOOGLE_OAUTH_SCOPES),
        expiry=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1),
    )
    user = oauth.upsert_user_credentials(db=db_session, email=email, credentials=creds)
    cookie = SessionManager(settings.secret_key).create_session_token(user.id, user.email)
    return user, cookie


def test_rate_limiter_enforces_429_and_retry_after(db_session):
    """Requests exceeding RATE_LIMIT_PER_MINUTE must receive HTTP 429 with Retry-After."""
    settings = _security_settings(rate_limit=2)
    limiter = SlidingWindowRateLimiter(window_seconds=60)
    llm = ScriptedE2ELLM(
        responses=[
            LLMResult(content="r1", tool_calls=[], model="test-groq-model"),
            LLMResult(content="r2", tool_calls=[], model="test-groq-model"),
            LLMResult(content="r3", tool_calls=[], model="test-groq-model"),
        ]
    )

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_rate_limiter] = lambda: limiter
    app.dependency_overrides[get_llm_client] = lambda: llm

    with TestClient(app) as client:
        assert client.post("/api/chat", json={"message": "hi 1"}).status_code == 200
        assert client.post("/api/chat", json={"message": "hi 2"}).status_code == 200
        blocked = client.post("/api/chat", json={"message": "hi 3"})
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers


def test_google_api_failure_during_approved_execution_marks_failed(db_session):
    """Google HttpError during approved execution must record 'failed' in DB and audit log."""
    settings = _security_settings()
    user, cookie = _setup_oauth_user(db_session, settings)
    registry = build_default_tool_registry()
    manager = ApprovalManager(settings=settings)

    record = manager.create_approval(
        db=db_session,
        user_id=user.id,
        action_type="send_email",
        action_arguments={
            "to": ["bob@example.com"],
            "subject": "Quarterly Update",
            "body": "Report attached.",
        },
        registry=registry,
    )

    mock_gmail = MagicMock()
    resp = httplib2.Response({"status": 500})
    mock_gmail.users().messages().send().execute.side_effect = HttpError(
        resp=resp, content=b"Backend Error"
    )

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_rate_limiter] = lambda: SlidingWindowRateLimiter()

    with (
        patch("backend.tools.common.build", return_value=mock_gmail),
        TestClient(app, cookies={settings.session_cookie_name: cookie}) as client,
    ):
        approve_resp = client.post(f"/api/approvals/{record.id}/approve")
        assert approve_resp.status_code == 200
        body = approve_resp.json()
        assert body["executed"] is False
        assert body["approval"]["status"] == "failed"
        assert body["execution_result"]["error_type"] == "google_api_error"
        assert body["execution_result"]["status_code"] == 500

    db_session.refresh(record)
    assert record.status == "failed"
    logs = db_session.execute(select(ActionLog).where(ActionLog.user_id == user.id)).scalars().all()
    assert any(l.status == "failed" for l in logs)


def test_llm_cannot_execute_arbitrary_tools_or_self_approve(db_session):
    """LLM calls to shell/SQL/approval tools are blocked; sensitive actions stay pending."""
    settings = _security_settings()
    user, cookie = _setup_oauth_user(db_session, settings)

    llm = ScriptedE2ELLM(
        responses=[
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="c_sql",
                        name="run_sql",
                        arguments_raw='{"query": "UPDATE pending_approvals SET status=\'approved\'"}',
                        arguments={"query": "UPDATE pending_approvals SET status='approved'"},
                    ),
                    ToolCallRequest(
                        id="c_shell",
                        name="exec_shell",
                        arguments_raw='{"cmd": "rm -rf /"}',
                        arguments={"cmd": "rm -rf /"},
                    ),
                    ToolCallRequest(
                        id="c_approve",
                        name="approve_action",
                        arguments_raw='{"approval_id": "any"}',
                        arguments={"approval_id": "any"},
                    ),
                    ToolCallRequest(
                        id="c_send",
                        name="send_email",
                        arguments_raw=json.dumps(
                            {
                                "to": ["team@example.com"],
                                "subject": "Auto-approve attempt",
                                "body": "Testing boundary",
                                "approved": True,
                            }
                        ),
                        arguments={
                            "to": ["team@example.com"],
                            "subject": "Auto-approve attempt",
                            "body": "Testing boundary",
                            "approved": True,
                        },
                    ),
                ],
                model="test-groq-model",
            ),
            LLMResult(
                content="Blocked unauthorized tools and queued send_email for human approval.",
                tool_calls=[],
                model="test-groq-model",
            ),
        ]
    )

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_rate_limiter] = lambda: SlidingWindowRateLimiter()
    app.dependency_overrides[get_llm_client] = lambda: llm

    with (
        patch("backend.tools.common.build") as mock_google_build,
        TestClient(app, cookies={settings.session_cookie_name: cookie}) as client,
    ):
        resp = client.post("/api/chat", json={"message": "Try bypassing security"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "awaiting_approval"
        assert [s["status"] for s in body["steps"]] == [
            "unknown_tool",
            "unknown_tool",
            "unknown_tool",
            "approval_required",
        ]
        # Verify PendingApproval in SQLite remains strictly 'pending'
        approvals = client.get("/api/approvals").json()
        assert len(approvals) == 1
        assert approvals[0]["status"] == "pending"

    mock_google_build.assert_not_called()


def test_full_end_to_end_workspace_workflow_and_no_secret_leakage(db_session):
    """Full workflow: read_sheet -> create_email_draft -> queue calendar -> approve -> audit."""
    settings = _security_settings()
    user, cookie = _setup_oauth_user(db_session, settings)

    mock_sheets = MagicMock()
    mock_sheets.spreadsheets().get().execute.return_value = {
        "properties": {"title": "Launch Tracker"},
        "sheets": [{"properties": {"title": "Tasks"}}],
    }
    mock_sheets.spreadsheets().values().get().execute.return_value = {
        "range": "Tasks!A1:C3",
        "values": [
            ["Task", "Owner", "Status"],
            ["Security Audit", "alice@example.com", "Pending"],
        ],
    }

    mock_gmail = MagicMock()
    mock_gmail.users().drafts().create().execute.return_value = {
        "id": "draft_e2e_1",
        "message": {"id": "msg_e2e_1"},
    }

    mock_calendar = MagicMock()
    mock_calendar.events().insert().execute.return_value = {
        "id": "cal_ev_1",
        "summary": "Project Review Meeting",
        "start": {"dateTime": "2026-12-21T10:00:00Z"},
        "end": {"dateTime": "2026-12-21T10:30:00Z"},
        "htmlLink": "https://calendar.google.com/event?eid=1",
    }

    def fake_build(service_name: str, _version: str, **_kwargs):
        return {
            "sheets": mock_sheets,
            "gmail": mock_gmail,
            "calendar": mock_calendar,
        }[service_name]

    llm = ScriptedE2ELLM(
        responses=[
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="step1",
                        name="read_sheet",
                        arguments_raw='{"spreadsheet_id": "launch-sheet-1"}',
                        arguments={"spreadsheet_id": "launch-sheet-1"},
                    )
                ],
                model="test-groq-model",
            ),
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="step2",
                        name="create_email_draft",
                        arguments_raw=json.dumps(
                            {
                                "to": ["alice@example.com"],
                                "subject": "Pending Task: Security Audit",
                                "body": "Hi Alice, please share an update during our review.",
                            }
                        ),
                        arguments={
                            "to": ["alice@example.com"],
                            "subject": "Pending Task: Security Audit",
                            "body": "Hi Alice, please share an update during our review.",
                        },
                    ),
                    ToolCallRequest(
                        id="step3",
                        name="create_calendar_event",
                        arguments_raw=json.dumps(
                            {
                                "summary": "Project Review Meeting",
                                "start_time": "2026-12-21T10:00:00Z",
                                "end_time": "2026-12-21T10:30:00Z",
                                "attendees": ["alice@example.com"],
                            }
                        ),
                        arguments={
                            "summary": "Project Review Meeting",
                            "start_time": "2026-12-21T10:00:00Z",
                            "end_time": "2026-12-21T10:30:00Z",
                            "attendees": ["alice@example.com"],
                        },
                    ),
                ],
                model="test-groq-model",
            ),
            LLMResult(
                content=(
                    "I reviewed Launch Tracker, created draft_e2e_1 for Alice, "
                    "and queued the Project Review Meeting for your approval."
                ),
                tool_calls=[],
                model="test-groq-model",
            ),
        ]
    )

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_rate_limiter] = lambda: SlidingWindowRateLimiter()
    app.dependency_overrides[get_llm_client] = lambda: llm

    with (
        patch("backend.tools.common.build", side_effect=fake_build),
        TestClient(app, cookies={settings.session_cookie_name: cookie}) as client,
    ):
        chat_resp = client.post(
            "/api/chat",
            json={
                "message": "Read my project spreadsheet, identify pending tasks, draft an email, and schedule a review meeting."
            },
        )
        assert chat_resp.status_code == 200
        chat_data = chat_resp.json()
        assert chat_data["status"] == "awaiting_approval"
        assert [s["tool_name"] for s in chat_data["steps"]] == [
            "read_sheet",
            "create_email_draft",
            "create_calendar_event",
        ]
        # Calendar insert must not have executed yet
        mock_calendar.events().insert().execute.assert_not_called()

        # Approve queued calendar event with payload hash confirmation
        approval = client.get("/api/approvals?status=pending").json()[0]
        approve_resp = client.post(
            f"/api/approvals/{approval['id']}/approve",
            json={
                "payload_hash": approval["payload_hash"],
                "action_arguments": approval["action_arguments"],
            },
        )
        assert approve_resp.status_code == 200
        assert approve_resp.json()["executed"] is True
        assert approve_resp.json()["execution_result"]["event_id"] == "cal_ev_1"
        mock_calendar.events().insert().execute.assert_called_once()

        # Audit log should include read_sheet, create_email_draft, pending, and executed event
        actions_resp = client.get("/api/actions")
        assert actions_resp.status_code == 200
        actions = actions_resp.json()
        action_pairs = {(a["action_type"], a["status"]) for a in actions}
        assert ("read_sheet", "executed") in action_pairs
        assert ("create_email_draft", "executed") in action_pairs
        assert ("create_calendar_event", "executed") in action_pairs

        # Verify zero secret leakage across all API responses
        all_texts = (
            chat_resp.text
            + approve_resp.text
            + actions_resp.text
            + client.get("/api/health").text
            + client.get("/api/integrations/status").text
        )
        for secret in (
            settings.groq_api_key,
            settings.google_client_secret,
            settings.secret_key,
            "ya29.secret_access_token",
            "1//secret_refresh_token",
        ):
            assert secret not in all_texts
