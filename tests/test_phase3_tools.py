"""Phase 3 tests: 11 Google Workspace tools, schemas, permissions, and multi-step workflows."""

import base64
from types import SimpleNamespace
from typing import Any, Sequence
from unittest.mock import MagicMock

from googleapiclient.errors import HttpError
import httplib2
import pytest

from backend.agent import (
    AgentOrchestrator,
    BaseLLMClient,
    LLMResult,
    PermissionLevel,
    ToolCallRequest,
    ToolContext,
)
from backend.tools import build_default_tool_registry


class ScriptedWorkflowLLM(BaseLLMClient):
    """Deterministic LLM stub for testing multi-step Workspace tool workflows."""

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
            return LLMResult(content="Finished.", tool_calls=[], model=self._model)
        return self._responses.pop(0)


def test_default_registry_contains_all_11_tools_and_correct_permissions():
    """Verify all 11 Gmail, Sheets, and Calendar tools are registered with strict permissions."""
    registry = build_default_tool_registry()
    tools = {t.name: t for t in registry.list_tools()}

    expected_permissions = {
        "search_emails": PermissionLevel.READ_ONLY,
        "read_email": PermissionLevel.READ_ONLY,
        "create_email_draft": PermissionLevel.DRAFT,
        "send_email": PermissionLevel.SENSITIVE,
        "list_spreadsheets": PermissionLevel.READ_ONLY,
        "read_sheet": PermissionLevel.READ_ONLY,
        "search_sheet": PermissionLevel.READ_ONLY,
        "update_sheet_cell": PermissionLevel.SENSITIVE,
        "list_events": PermissionLevel.READ_ONLY,
        "check_availability": PermissionLevel.READ_ONLY,
        "create_calendar_event": PermissionLevel.SENSITIVE,
    }
    assert set(tools.keys()) == set(expected_permissions.keys())
    for name, expected_perm in expected_permissions.items():
        assert tools[name].permission_level == expected_perm

    schemas = registry.get_llm_schemas()
    assert len(schemas) == 11
    for schema in schemas:
        assert schema["type"] == "function"
        assert "name" in schema["function"]
        assert "description" in schema["function"]
        assert "parameters" in schema["function"]


def test_gmail_tools_search_read_and_draft_with_mocked_api():
    """Gmail search, read (base64 decoding), and draft creation should call Google API cleanly."""
    registry = build_default_tool_registry()
    encoded_body = base64.urlsafe_b64encode(b"Please review the Q4 tasks by Friday.").decode("ascii")

    mock_gmail = MagicMock()
    mock_gmail.users().messages().list().execute.return_value = {
        "messages": [{"id": "msg_1"}]
    }
    mock_gmail.users().messages().get().execute.return_value = {
        "id": "msg_1",
        "threadId": "thr_1",
        "snippet": "Please review...",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "Subject", "value": "Q4 Review"},
                {"name": "From", "value": "alice@example.com"},
                {"name": "To", "value": "team@example.com"},
            ],
            "body": {"data": encoded_body},
        },
    }
    mock_gmail.users().drafts().create().execute.return_value = {
        "id": "draft_101",
        "message": {"id": "msg_draft_101"},
    }

    ctx = ToolContext(
        user_id="user-1",
        extra={"service_overrides": {"gmail": mock_gmail}},
    )

    search_tool = registry.get("search_emails")
    search_res = search_tool.handler(search_tool.args_schema(query="Q4 Review"), ctx)
    assert search_res["ok"] is True
    assert search_res["count"] == 1
    assert search_res["messages"][0]["subject"] == "Q4 Review"

    read_tool = registry.get("read_email")
    read_res = read_tool.handler(read_tool.args_schema(message_id="msg_1"), ctx)
    assert read_res["ok"] is True
    assert "Q4 tasks by Friday" in read_res["body"]

    draft_tool = registry.get("create_email_draft")
    draft_res = draft_tool.handler(
        draft_tool.args_schema(
            to=["bob@example.com"],
            subject="Pending Tasks",
            body="Hi Bob, please check your pending tasks.",
        ),
        ctx,
    )
    assert draft_res["ok"] is True
    assert draft_res["draft_id"] == "draft_101"
    assert draft_res["status"] == "draft_created"


def test_read_email_strips_html_and_bounds_body_length():
    """HTML-only emails should be converted to compact text and capped cleanly."""
    registry = build_default_tool_registry()
    html_payload = (
        "<html><head><style>body{color:red}</style></head>"
        "<body><h1>Action Item</h1><p>Please sign off by Friday.</p>"
        + ("<div>noise</div>" * 800)
        + "</body></html>"
    )
    encoded_html = base64.urlsafe_b64encode(html_payload.encode("utf-8")).decode("ascii")

    mock_gmail = MagicMock()
    mock_gmail.users().messages().get().execute.return_value = {
        "id": "msg_html",
        "threadId": "thr_html",
        "payload": {
            "mimeType": "text/html",
            "headers": [{"name": "Subject", "value": "HTML Update"}],
            "body": {"data": encoded_html},
        },
    }

    ctx = ToolContext(user_id="user-1", extra={"service_overrides": {"gmail": mock_gmail}})
    read_tool = registry.get("read_email")
    res = read_tool.handler(read_tool.args_schema(message_id="msg_html"), ctx)

    assert res["ok"] is True
    assert "<style>" not in res["body"]
    assert "<html>" not in res["body"]
    assert "Action Item" in res["body"]
    assert len(res["body"]) <= 2520


def test_sheets_tools_list_read_search_and_validation():
    """Sheets tools should list, read, search rows, and validate A1 cell notation."""
    registry = build_default_tool_registry()
    mock_drive = MagicMock()
    mock_drive.files().list().execute.return_value = {
        "files": [{"id": "sheet_1", "name": "Project Tracker", "modifiedTime": "2026-12-17T10:00:00Z"}]
    }

    mock_sheets = MagicMock()
    mock_sheets.spreadsheets().get().execute.return_value = {
        "properties": {"title": "Project Tracker"},
        "sheets": [{"properties": {"title": "Tasks"}}],
    }
    mock_sheets.spreadsheets().values().get().execute.return_value = {
        "range": "Tasks!A1:D4",
        "values": [
            ["Task", "Owner", "Status"],
            ["API Auth", "alice@example.com", "Done"],
            ["Approval UI", "bob@example.com", "Pending"],
        ],
    }

    ctx = ToolContext(
        user_id="user-1",
        extra={"service_overrides": {"drive": mock_drive, "sheets": mock_sheets}},
    )

    list_tool = registry.get("list_spreadsheets")
    list_res = list_tool.handler(list_tool.args_schema(query="Project"), ctx)
    assert list_res["ok"] is True
    assert list_res["spreadsheets"][0]["id"] == "sheet_1"

    read_tool = registry.get("read_sheet")
    read_res = read_tool.handler(read_tool.args_schema(spreadsheet_id="sheet_1"), ctx)
    assert read_res["ok"] is True
    assert read_res["title"] == "Project Tracker"
    assert read_res["row_count"] == 3

    search_tool = registry.get("search_sheet")
    search_res = search_tool.handler(
        search_tool.args_schema(spreadsheet_id="sheet_1", query="pending"),
        ctx,
    )
    assert search_res["ok"] is True
    assert search_res["match_count"] == 1
    assert search_res["matches"][0]["mapped"]["Owner"] == "bob@example.com"

    update_tool = registry.get("update_sheet_cell")
    with pytest.raises(ValueError):
        update_tool.args_schema(spreadsheet_id="sheet_1", cell_range="not a cell!", value="Done")


def test_calendar_tools_list_availability_and_validation():
    """Calendar tools should list events, check free/busy, and validate event timestamps."""
    registry = build_default_tool_registry()
    mock_calendar = MagicMock()
    mock_calendar.events().list().execute.return_value = {
        "items": [
            {
                "id": "ev_1",
                "summary": "Standup",
                "start": {"dateTime": "2026-12-18T09:00:00Z"},
                "end": {"dateTime": "2026-12-18T09:30:00Z"},
            }
        ]
    }
    mock_calendar.freebusy().query().execute.return_value = {
        "calendars": {"primary": {"busy": []}}
    }

    ctx = ToolContext(
        user_id="user-1",
        extra={"service_overrides": {"calendar": mock_calendar}},
    )

    events_tool = registry.get("list_events")
    ev_res = events_tool.handler(events_tool.args_schema(), ctx)
    assert ev_res["ok"] is True
    assert ev_res["events"][0]["summary"] == "Standup"

    avail_tool = registry.get("check_availability")
    avail_res = avail_tool.handler(
        avail_tool.args_schema(
            time_min="2026-12-18T14:00:00Z",
            time_max="2026-12-18T15:00:00Z",
        ),
        ctx,
    )
    assert avail_res["ok"] is True
    assert avail_res["availability"]["primary"]["is_free"] is True

    create_tool = registry.get("create_calendar_event")
    with pytest.raises(ValueError):
        create_tool.args_schema(
            summary="Bad Time Order",
            start_time="2026-12-18T15:00:00Z",
            end_time="2026-12-18T14:00:00Z",
        )


def test_tools_handle_missing_credentials_and_google_http_errors():
    """Tools must report missing OAuth credentials and Google HttpError safely."""
    registry = build_default_tool_registry()
    read_tool = registry.get("read_sheet")

    # Missing credentials
    res_no_auth = read_tool.handler(
        read_tool.args_schema(spreadsheet_id="sheet_1"),
        ToolContext(user_id="user-1", google_credentials=None),
    )
    assert res_no_auth["ok"] is False
    assert res_no_auth["error_type"] == "auth_required"

    # Simulated Google 403 HttpError
    mock_sheets = MagicMock()
    resp = httplib2.Response({"status": 403})
    mock_sheets.spreadsheets().get().execute.side_effect = HttpError(resp=resp, content=b"Forbidden")

    res_http_err = read_tool.handler(
        read_tool.args_schema(spreadsheet_id="sheet_1"),
        ToolContext(user_id="user-1", extra={"service_overrides": {"sheets": mock_sheets}}),
    )
    assert res_http_err["ok"] is False
    assert res_http_err["error_type"] == "google_api_error"
    assert res_http_err["status_code"] == 403


def test_multistep_project_workflow_executes_read_and_draft_but_queues_calendar_approval():
    """End-to-end multi-step orchestration: read sheet -> draft email -> queue calendar approval."""
    registry = build_default_tool_registry()

    mock_sheets = MagicMock()
    mock_sheets.spreadsheets().get().execute.return_value = {
        "properties": {"title": "Project Plan"},
        "sheets": [{"properties": {"title": "Tasks"}}],
    }
    mock_sheets.spreadsheets().values().get().execute.return_value = {
        "range": "Tasks!A1:C3",
        "values": [
            ["Task", "Owner", "Status"],
            ["Finalize OAuth", "bob@example.com", "Pending"],
        ],
    }

    mock_gmail = MagicMock()
    mock_gmail.users().drafts().create().execute.return_value = {
        "id": "draft_77",
        "message": {"id": "msg_77"},
    }

    mock_calendar = MagicMock()

    llm = ScriptedWorkflowLLM(
        responses=[
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="c1",
                        name="read_sheet",
                        arguments_raw='{"spreadsheet_id": "proj-1"}',
                        arguments={"spreadsheet_id": "proj-1"},
                    )
                ],
                model="test-groq-model",
            ),
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="c2",
                        name="create_email_draft",
                        arguments_raw='{"to": ["bob@example.com"], "subject": "Pending Task: Finalize OAuth", "body": "Hi Bob, please prepare for our review."}',
                        arguments={
                            "to": ["bob@example.com"],
                            "subject": "Pending Task: Finalize OAuth",
                            "body": "Hi Bob, please prepare for our review.",
                        },
                    ),
                    ToolCallRequest(
                        id="c3",
                        name="create_calendar_event",
                        arguments_raw='{"summary": "Project Review", "start_time": "2026-12-20T15:00:00Z", "end_time": "2026-12-20T15:30:00Z", "attendees": ["bob@example.com"]}',
                        arguments={
                            "summary": "Project Review",
                            "start_time": "2026-12-20T15:00:00Z",
                            "end_time": "2026-12-20T15:30:00Z",
                            "attendees": ["bob@example.com"],
                        },
                    ),
                ],
                model="test-groq-model",
            ),
            LLMResult(
                content="I read Project Plan, created draft_77 for Bob, and queued the Project Review meeting for your approval.",
                tool_calls=[],
                model="test-groq-model",
            ),
        ]
    )

    queued: list[dict[str, Any]] = []

    def approval_requester(_ctx: ToolContext, action_type: str, args: dict[str, Any]) -> dict[str, Any]:
        rec = {"approval_id": "apr-cal-1", "action_type": action_type, "action_arguments": args}
        queued.append(rec)
        return rec

    orchestrator = AgentOrchestrator(llm_client=llm, registry=registry)
    ctx = ToolContext(
        user_id="user-1",
        extra={
            "service_overrides": {
                "sheets": mock_sheets,
                "gmail": mock_gmail,
                "calendar": mock_calendar,
            }
        },
    )

    result = orchestrator.run(
        user_message="Read my project spreadsheet, draft an email, and schedule a review meeting.",
        context=ctx,
        approval_requester=approval_requester,
    )

    assert result.status == "awaiting_approval"
    assert [s.status for s in result.steps] == ["executed", "executed", "approval_required"]
    assert len(queued) == 1
    assert queued[0]["action_type"] == "create_calendar_event"
    # Calendar insert must NOT have been called automatically
    mock_calendar.events().insert.assert_not_called()
