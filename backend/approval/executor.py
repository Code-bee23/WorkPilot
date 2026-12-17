"""Verified execution of human-approved sensitive Workspace actions."""

from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from backend.agent.tool_registry import PermissionLevel, ToolContext, ToolRegistry
from backend.approval.manager import (
    ApprovalIntegrityError,
    ApprovalManager,
)
from backend.integrations import GoogleOAuthService
from backend.models import PendingApproval, User


class ApprovalExecutor:
    """Executes sensitive actions strictly after backend approval verification."""

    def __init__(
        self,
        manager: ApprovalManager,
        registry: ToolRegistry,
        oauth_service: GoogleOAuthService | None = None,
    ) -> None:
        self._manager = manager
        self._registry = registry
        self._oauth_service = oauth_service or GoogleOAuthService()

    def approve_and_execute(
        self,
        db: Session,
        approval_id: str,
        user: User,
        expected_payload_hash: str | None = None,
        expected_arguments: dict[str, Any] | None = None,
        service_overrides: dict[str, Any] | None = None,
    ) -> tuple[PendingApproval, dict[str, Any]]:
        """Verify approval boundaries, execute the authorized tool once, and log outcome."""
        record, parsed_args = self._manager.claim_for_execution(
            db=db,
            approval_id=approval_id,
            user_id=user.id,
            expected_payload_hash=expected_payload_hash,
            expected_arguments=expected_arguments,
        )

        tool_def = self._registry.get(record.action_type)
        if tool_def is None or tool_def.permission_level != PermissionLevel.SENSITIVE:
            error_result = {
                "ok": False,
                "error": f"Tool '{record.action_type}' is unavailable or not authorized for approval execution.",
            }
            updated = self._manager.finalize_execution(db, record, executed_ok=False, result_payload=error_result)
            raise ApprovalIntegrityError(error_result["error"])

        try:
            validated_args = tool_def.args_schema.model_validate(parsed_args)
        except ValidationError as exc:
            error_result = {
                "ok": False,
                "error": "Stored arguments failed Pydantic validation.",
                "detail": exc.errors(include_url=False),
            }
            self._manager.finalize_execution(db, record, executed_ok=False, result_payload=error_result)
            raise ApprovalIntegrityError(error_result["error"]) from exc

        credentials = None
        if not service_overrides:
            credentials = self._oauth_service.load_user_credentials(db=db, user_id=user.id)

        context = ToolContext(
            user_id=user.id,
            user_email=user.email,
            db=db,
            google_credentials=credentials,
            extra={"service_overrides": service_overrides or {}},
        )

        try:
            raw_result = tool_def.handler(validated_args, context)
            result_payload = raw_result if isinstance(raw_result, dict) else {"result": raw_result}
        except Exception as exc:
            result_payload = {
                "ok": False,
                "error": f"Execution failed: {type(exc).__name__}",
            }

        executed_ok = bool(result_payload.get("ok", True))
        updated_record = self._manager.finalize_execution(
            db=db,
            record=record,
            executed_ok=executed_ok,
            result_payload=result_payload,
        )
        return updated_record, result_payload
