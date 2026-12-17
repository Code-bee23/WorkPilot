"""Phase 2 tests: Groq LLM wrapper, tool routing, agent orchestration, and chat API."""

from types import SimpleNamespace
from typing import Any, Sequence

from fastapi.testclient import TestClient
import groq
import httpx
from pydantic import BaseModel, Field
import pytest
from sqlalchemy.orm import sessionmaker

from backend.agent import (
    AgentOrchestrator,
    BaseLLMClient,
    GroqLLMClient,
    LLMConfigurationError,
    LLMRateLimitError,
    LLMResult,
    LLMTimeoutError,
    PermissionLevel,
    ToolCallRequest,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
)
from backend.api.chat import get_llm_client, get_tool_registry
from backend.config import Settings, clear_settings_cache
from backend.database import Base, create_db_engine, get_db
from backend.main import create_app


class EchoArgs(BaseModel):
    query: str = Field(..., min_length=1)


class SensitiveArgs(BaseModel):
    recipient: str
    subject: str


class ScriptedLLMClient(BaseLLMClient):
    """Deterministic LLM stub returning scripted LLMResult responses in sequence."""

    def __init__(self, responses: list[LLMResult], model: str = "configured-test-model") -> None:
        self._responses = list(responses)
        self._model = model
        self.recorded_calls: list[dict[str, Any]] = []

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
        self.recorded_calls.append(
            {
                "messages": list(messages),
                "tools": list(tools) if tools else None,
                "tool_choice": tool_choice,
            }
        )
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


def _build_sample_registry(sensitive_tracker: list[dict[str, Any]] | None = None) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="read_sample",
            description="Read sample items",
            args_schema=EchoArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=lambda args, _ctx: {"ok": True, "items": [f"result:{args.query}"]},
        )
    )

    def _sensitive_handler(args: SensitiveArgs, _ctx: ToolContext) -> dict[str, Any]:
        if sensitive_tracker is not None:
            sensitive_tracker.append(args.model_dump())
        return {"ok": True, "sent": True}

    registry.register(
        ToolDefinition(
            name="sensitive_send",
            description="Send an external message (requires approval)",
            args_schema=SensitiveArgs,
            permission_level=PermissionLevel.SENSITIVE,
            handler=_sensitive_handler,
        )
    )
    return registry


def test_groq_llm_client_uses_configured_model_and_parses_tool_calls():
    """GroqLLMClient should pass Settings.groq_model and parse native tool calls."""
    captured_kwargs: dict[str, Any] = {}

    class FakeCompletions:
        def create(self, **kwargs):
            captured_kwargs.update(kwargs)
            return SimpleNamespace(
                model=kwargs["model"],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                choices=[
                    SimpleNamespace(
                        finish_reason="tool_calls",
                        message=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    id="call_1",
                                    function=SimpleNamespace(
                                        name="read_sample",
                                        arguments='{"query": "Q4 tasks"}',
                                    ),
                                )
                            ],
                        ),
                    )
                ],
            )

    fake_sdk = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    settings = Settings(_env_file=None, GROQ_API_KEY="gsk_test", GROQ_MODEL="custom-groq-model")
    llm = GroqLLMClient(settings=settings, client=fake_sdk)

    result = llm.complete(
        messages=[{"role": "user", "content": "Check Q4 tasks"}],
        tools=_build_sample_registry().get_llm_schemas(),
    )

    assert captured_kwargs["model"] == "custom-groq-model"
    assert captured_kwargs["tool_choice"] == "auto"
    assert len(captured_kwargs["tools"]) == 2
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].name == "read_sample"
    assert result.tool_calls[0].arguments == {"query": "Q4 tasks"}
    assert result.usage == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


def test_groq_llm_client_handles_timeouts_and_rate_limits():
    """Groq SDK timeout, rate-limit, and auth errors should raise typed LLMError subclasses."""
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp_429 = httpx.Response(429, request=req)
    resp_401 = httpx.Response(401, request=req)

    class ErrorCompletions:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        def create(self, **_kwargs):
            raise self._exc

    settings = Settings(_env_file=None, GROQ_API_KEY="gsk_secret", GROQ_MODEL="test-model")

    timeout_client = SimpleNamespace(
        chat=SimpleNamespace(completions=ErrorCompletions(groq.APITimeoutError(request=req)))
    )
    with pytest.raises(LLMTimeoutError):
        GroqLLMClient(settings=settings, client=timeout_client).complete([{"role": "user", "content": "hi"}])

    rate_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=ErrorCompletions(
                groq.RateLimitError("rate limited", response=resp_429, body=None)
            )
        )
    )
    with pytest.raises(LLMRateLimitError):
        GroqLLMClient(settings=settings, client=rate_client).complete([{"role": "user", "content": "hi"}])

    auth_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=ErrorCompletions(
                groq.AuthenticationError("bad key", response=resp_401, body=None)
            )
        )
    )
    with pytest.raises(LLMConfigurationError):
        GroqLLMClient(settings=settings, client=auth_client).complete([{"role": "user", "content": "hi"}])


def test_orchestrator_executes_read_only_and_blocks_sensitive_execution():
    """READ_ONLY tools execute, while SENSITIVE tools queue approval and never auto-execute."""
    sensitive_execs: list[dict[str, Any]] = []
    registry = _build_sample_registry(sensitive_tracker=sensitive_execs)
    queued_approvals: list[dict[str, Any]] = []

    def fake_approval_requester(ctx: ToolContext, action_type: str, args: dict[str, Any]) -> dict[str, Any]:
        record = {
            "approval_id": "apr-123",
            "user_id": ctx.user_id,
            "action_type": action_type,
            "action_arguments": args,
            "status": "pending",
        }
        queued_approvals.append(record)
        return record

    llm = ScriptedLLMClient(
        responses=[
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="tc1",
                        name="read_sample",
                        arguments_raw='{"query": "pending"}',
                        arguments={"query": "pending"},
                    )
                ],
                model="test-model",
            ),
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="tc2",
                        name="sensitive_send",
                        arguments_raw='{"recipient": "alice@example.com", "subject": "Update"}',
                        arguments={"recipient": "alice@example.com", "subject": "Update"},
                    )
                ],
                model="test-model",
            ),
            LLMResult(
                content="I found pending items and queued an approval request (apr-123) to email Alice.",
                tool_calls=[],
                model="test-model",
            ),
        ]
    )

    orchestrator = AgentOrchestrator(llm_client=llm, registry=registry, max_iterations=5)
    result = orchestrator.run(
        user_message="Check pending items and email Alice.",
        context=ToolContext(user_id="user-1", user_email="u@example.com"),
        approval_requester=fake_approval_requester,
    )

    assert result.status == "awaiting_approval"
    assert result.iterations_used == 3
    assert len(sensitive_execs) == 0  # Critical: sensitive tool did NOT execute!
    assert len(queued_approvals) == 1
    assert result.pending_approvals[0]["approval_id"] == "apr-123"
    assert [s.status for s in result.steps] == ["executed", "approval_required"]


def test_orchestrator_blocks_unregistered_tools_and_invalid_arguments():
    """Unregistered tool calls and invalid Pydantic payloads must be rejected safely."""
    registry = _build_sample_registry()
    llm = ScriptedLLMClient(
        responses=[
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="tc_bad_tool",
                        name="execute_shell",
                        arguments_raw='{"cmd": "whoami"}',
                        arguments={"cmd": "whoami"},
                    ),
                    ToolCallRequest(
                        id="tc_bad_args",
                        name="read_sample",
                        arguments_raw='{"query": ""}',
                        arguments={"query": ""},
                    ),
                ],
                model="test-model",
            ),
            LLMResult(content="Handled errors safely.", tool_calls=[], model="test-model"),
        ]
    )

    orchestrator = AgentOrchestrator(llm_client=llm, registry=registry, max_iterations=4)
    result = orchestrator.run(
        user_message="Test invalid tool calls",
        context=ToolContext(user_id="user-1"),
    )

    assert result.status == "completed"
    assert result.steps[0].status == "unknown_tool"
    assert result.steps[1].status == "validation_error"


def test_orchestrator_prevents_infinite_loops_and_enforces_max_iterations():
    """Duplicate identical calls should be blocked and max_iterations enforced."""
    registry = _build_sample_registry()
    repeated_call = ToolCallRequest(
        id="tc_repeat",
        name="read_sample",
        arguments_raw='{"query": "same"}',
        arguments={"query": "same"},
    )
    llm = ScriptedLLMClient(
        responses=[
            LLMResult(tool_calls=[repeated_call], model="test-model"),
            LLMResult(tool_calls=[repeated_call], model="test-model"),
            LLMResult(tool_calls=[repeated_call], model="test-model"),
            LLMResult(content="Stopped cleanly after max iterations.", tool_calls=[], model="test-model"),
        ]
    )

    orchestrator = AgentOrchestrator(
        llm_client=llm,
        registry=registry,
        max_iterations=3,
        max_duplicate_calls=2,
    )
    result = orchestrator.run(
        user_message="Keep reading",
        context=ToolContext(user_id="user-1"),
    )

    assert result.status == "max_iterations_reached"
    assert result.iterations_used == 3
    assert result.steps[2].status == "loop_blocked"


def test_orchestrator_bounds_tool_observations_and_context_budget():
    """Oversized tool outputs and long histories must be trimmed to avoid LLM 413 errors."""
    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="huge_read",
            description="Return large payload",
            args_schema=EchoArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=lambda _args, _ctx: {"ok": True, "blob": "X" * 10000},
        )
    )

    llm = ScriptedLLMClient(
        responses=[
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="tc_huge",
                        name="huge_read",
                        arguments_raw='{"query": "all"}',
                        arguments={"query": "all"},
                    )
                ],
                model="test-model",
            ),
            LLMResult(content="Summarized safely.", tool_calls=[], model="test-model"),
        ]
    )

    long_history = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "H" * 2000}
        for i in range(10)
    ]
    orchestrator = AgentOrchestrator(llm_client=llm, registry=registry)
    result = orchestrator.run(
        user_message="Summarize huge data",
        context=ToolContext(user_id="user-1"),
        history=long_history,
    )

    assert result.status == "completed"
    second_call_messages = llm.recorded_calls[1]["messages"]
    tool_msg = next(m for m in second_call_messages if m["role"] == "tool")
    assert len(tool_msg["content"]) <= 3600
    assert sum(len(str(m)) for m in second_call_messages) <= 18000


def test_chat_endpoint_returns_503_when_groq_not_configured(db_session, monkeypatch):
    """POST /api/chat should return HTTP 503 when GROQ_API_KEY is missing."""
    clear_settings_cache()
    monkeypatch.setenv("GROQ_API_KEY", "")
    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)

    with TestClient(app) as client:
        resp = client.post("/api/chat", json={"message": "Hello"})

    assert resp.status_code == 503
    assert "Groq API is not configured" in resp.json()["detail"]
    clear_settings_cache()


def test_chat_endpoint_persists_conversation_and_history(db_session):
    """POST /api/chat should persist conversation turns and support multi-turn history."""
    registry = _build_sample_registry()
    scripted_llm = ScriptedLLMClient(
        responses=[
            LLMResult(
                tool_calls=[
                    ToolCallRequest(
                        id="tc1",
                        name="read_sample",
                        arguments_raw='{"query": "roadmap"}',
                        arguments={"query": "roadmap"},
                    )
                ],
                model="test-model",
            ),
            LLMResult(content="Here is the roadmap summary.", tool_calls=[], model="test-model"),
            LLMResult(content="Follow-up answered using history.", tool_calls=[], model="test-model"),
        ]
    )

    app = create_app()
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    app.dependency_overrides[get_llm_client] = lambda: scripted_llm
    app.dependency_overrides[get_tool_registry] = lambda: registry

    with TestClient(app) as client:
        turn1 = client.post("/api/chat", json={"message": "Summarize roadmap"})
        assert turn1.status_code == 200
        data1 = turn1.json()
        conv_id = data1["conversation_id"]
        assert data1["reply"] == "Here is the roadmap summary."
        assert data1["status"] == "completed"
        assert len(data1["steps"]) == 1
        assert data1["steps"][0]["tool_name"] == "read_sample"

        turn2 = client.post(
            "/api/chat",
            json={"message": "What did we just discuss?", "conversation_id": conv_id},
        )
        assert turn2.status_code == 200
        assert turn2.json()["conversation_id"] == conv_id

        history_resp = client.get(f"/api/conversations/{conv_id}")
        assert history_resp.status_code == 200
        messages = history_resp.json()["messages"]
        assert len(messages) == 4
        assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
