"""Protected endpoints for reviewing, approving, rejecting, and auditing actions."""

import json
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.agent import ToolRegistry
from backend.api.chat import get_tool_registry
from backend.api.dependencies import get_current_user, get_oauth_service
from backend.approval import (
    ApprovalExecutor,
    ApprovalExpiredError,
    ApprovalForbiddenError,
    ApprovalIntegrityError,
    ApprovalManager,
    ApprovalNotFoundError,
    ApprovalStateError,
)
from backend.config import Settings, get_settings
from backend.database import get_db
from backend.integrations import GoogleOAuthService
from backend.models import ActionLog, PendingApproval, User
from backend.schemas import (
    ActionLogOut,
    ApprovalExecutionResponse,
    ApprovalOut,
    ApproveActionRequest,
    RejectActionRequest,
)

router = APIRouter(tags=["approvals"])


def get_approval_manager(settings: Settings = Depends(get_settings)) -> ApprovalManager:
    """Provide configured ApprovalManager instance."""
    return ApprovalManager(settings=settings)


def _safe_json_dict(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {"raw": raw}


def _to_approval_out(record: PendingApproval) -> ApprovalOut:
    return ApprovalOut(
        id=record.id,
        user_id=record.user_id,
        action_type=record.action_type,
        action_arguments=_safe_json_dict(record.action_arguments) or {},
        payload_hash=record.payload_hash,
        status=record.status,
        expires_at=record.expires_at,
        created_at=record.created_at,
    )


def _raise_approval_http_error(exc: Exception) -> None:
    if isinstance(exc, ApprovalNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, ApprovalForbiddenError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if isinstance(exc, ApprovalExpiredError):
        raise HTTPException(status_code=status.HTTP_410_GONE, detail=str(exc)) from exc
    if isinstance(exc, (ApprovalStateError, ApprovalIntegrityError)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    raise exc


@router.get(
    "/approvals",
    response_model=list[ApprovalOut],
    summary="List approval requests owned by the authenticated user",
)
def list_approvals(
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    manager: ApprovalManager = Depends(get_approval_manager),
) -> list[ApprovalOut]:
    """Return user's pending and historical approval records."""
    records = manager.list_approvals(db=db, user_id=current_user.id, status_filter=status_filter)
    return [_to_approval_out(r) for r in records]


@router.get(
    "/approvals/{approval_id}",
    response_model=ApprovalOut,
    summary="Get exact details of a single approval request",
)
def get_approval_detail(
    approval_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    manager: ApprovalManager = Depends(get_approval_manager),
) -> ApprovalOut:
    """Fetch a single approval record after enforcing ownership."""
    try:
        record = manager.get_approval(db=db, approval_id=approval_id, user_id=current_user.id)
    except Exception as exc:
        _raise_approval_http_error(exc)
    return _to_approval_out(record)


@router.post(
    "/approvals/{approval_id}/approve",
    response_model=ApprovalExecutionResponse,
    summary="Explicitly approve and execute a pending sensitive action",
)
def approve_action(
    approval_id: str,
    payload: ApproveActionRequest | None = Body(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    manager: ApprovalManager = Depends(get_approval_manager),
    registry: ToolRegistry = Depends(get_tool_registry),
    oauth_service: GoogleOAuthService = Depends(get_oauth_service),
) -> ApprovalExecutionResponse:
    """Verify approval ownership, expiry, and payload integrity, then execute once."""
    executor = ApprovalExecutor(
        manager=manager,
        registry=registry,
        oauth_service=oauth_service,
    )
    try:
        updated_record, exec_result = executor.approve_and_execute(
            db=db,
            approval_id=approval_id,
            user=current_user,
            expected_payload_hash=payload.payload_hash if payload else None,
            expected_arguments=payload.action_arguments if payload else None,
        )
    except Exception as exc:
        _raise_approval_http_error(exc)

    return ApprovalExecutionResponse(
        approval=_to_approval_out(updated_record),
        executed=bool(exec_result.get("ok", True)),
        execution_result=exec_result,
    )


@router.post(
    "/approvals/{approval_id}/reject",
    response_model=ApprovalExecutionResponse,
    summary="Reject a pending sensitive action without executing it",
)
def reject_action(
    approval_id: str,
    payload: RejectActionRequest | None = Body(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    manager: ApprovalManager = Depends(get_approval_manager),
) -> ApprovalExecutionResponse:
    """Reject a pending approval and record rejection in ActionLogs."""
    try:
        updated_record = manager.reject_approval(
            db=db,
            approval_id=approval_id,
            user_id=current_user.id,
            reason=payload.reason if payload else None,
        )
    except Exception as exc:
        _raise_approval_http_error(exc)

    return ApprovalExecutionResponse(
        approval=_to_approval_out(updated_record),
        executed=False,
        execution_result=None,
    )


@router.get(
    "/actions",
    response_model=list[ActionLogOut],
    summary="List action execution audit logs for the authenticated user",
)
def list_action_logs(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ActionLogOut]:
    """Return newest-first action audit logs owned by the current user."""
    rows = (
        db.execute(
            select(ActionLog)
            .where(ActionLog.user_id == current_user.id)
            .order_by(ActionLog.created_at.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [
        ActionLogOut(
            id=row.id,
            user_id=row.user_id,
            action_type=row.action_type,
            arguments=_safe_json_dict(row.arguments) or {},
            status=row.status,
            result=_safe_json_dict(row.result),
            created_at=row.created_at,
        )
        for row in rows
    ]
