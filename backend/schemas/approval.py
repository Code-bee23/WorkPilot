"""Pydantic schemas for human-in-the-loop approvals and action audit logs."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class ApproveActionRequest(BaseModel):
    """Optional integrity confirmation payload when approving an action."""

    payload_hash: str | None = None
    action_arguments: dict[str, Any] | None = None


class RejectActionRequest(BaseModel):
    """Optional rejection reason supplied by the user."""

    reason: str | None = Field(default=None, max_length=500)


class ApprovalOut(BaseModel):
    """Serialized PendingApproval record."""

    id: str
    user_id: str
    action_type: str
    action_arguments: dict[str, Any]
    payload_hash: str
    status: str
    expires_at: datetime
    created_at: datetime


class ApprovalExecutionResponse(BaseModel):
    """Response returned after approving or rejecting a pending action."""

    approval: ApprovalOut
    executed: bool
    execution_result: dict[str, Any] | None = None


class ActionLogOut(BaseModel):
    """Serialized ActionLog audit record."""

    id: str
    user_id: str
    action_type: str
    arguments: dict[str, Any]
    status: str
    result: dict[str, Any] | None = None
    created_at: datetime
