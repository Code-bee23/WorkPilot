"""Pydantic schemas for chat orchestration and conversation history."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    """Incoming user prompt for the WorkPilot agent."""

    message: str = Field(..., min_length=1, max_length=8000)
    conversation_id: str | None = None


class ChatStepOut(BaseModel):
    """Tool execution or approval step exposed to the UI."""

    iteration: int
    tool_name: str
    permission_level: str
    status: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    approval_id: str | None = None
    summary: str


class ChatResponse(BaseModel):
    """Structured response returned by POST /api/chat."""

    conversation_id: str
    reply: str
    status: str
    iterations_used: int
    steps: list[ChatStepOut] = Field(default_factory=list)
    pending_approvals: list[dict[str, Any]] = Field(default_factory=list)
    model: str


class MessageOut(BaseModel):
    """Serialized conversation message."""

    id: str
    role: str
    content: str
    created_at: datetime


class ConversationSummary(BaseModel):
    """Conversation metadata item for sidebar history."""

    id: str
    title: str | None
    created_at: datetime


class ConversationDetail(BaseModel):
    """Conversation metadata with ordered messages."""

    id: str
    title: str | None
    created_at: datetime
    messages: list[MessageOut] = Field(default_factory=list)
