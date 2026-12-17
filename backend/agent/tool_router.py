"""Tool validation, permission classification, and safe execution routing."""

import logging
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field, ValidationError

from backend.agent.llm import ToolCallRequest
from backend.agent.tool_registry import PermissionLevel, ToolContext, ToolRegistry

logger = logging.getLogger("workpilot.tool_router")

ApprovalRequester = Callable[[ToolContext, str, dict[str, Any]], dict[str, Any]]


class ToolRoutingResult(BaseModel):
    """Structured outcome produced by routing a single LLM tool call."""

    tool_call_id: str
    tool_name: str
    permission_level: str
    status: Literal[
        "executed",
        "approval_required",
        "validation_error",
        "unknown_tool",
        "execution_error",
        "loop_blocked",
    ]
    arguments: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] = Field(default_factory=dict)
    approval_id: str | None = None


class ToolRouter:
    """Validates, classifies, and safely routes registered tool calls."""

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry

    def route_and_execute(
        self,
        tool_call: ToolCallRequest,
        context: ToolContext,
        approval_requester: ApprovalRequester | None = None,
    ) -> ToolRoutingResult:
        """Validate a tool call, enforce permission boundaries, and execute if allowed."""
        tool_def = self._registry.get(tool_call.name)
        if tool_def is None:
            logger.warning("Blocked call to unregistered tool '%s'", tool_call.name)
            return ToolRoutingResult(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                permission_level="unknown",
                status="unknown_tool",
                arguments=tool_call.arguments,
                output={
                    "ok": False,
                    "error": f"Tool '{tool_call.name}' is not registered. Only registered tools may be called.",
                },
            )

        if tool_call.parse_error:
            return ToolRoutingResult(
                tool_call_id=tool_call.id,
                tool_name=tool_def.name,
                permission_level=tool_def.permission_level.value,
                status="validation_error",
                arguments={},
                output={
                    "ok": False,
                    "error": "Invalid tool argument JSON.",
                    "detail": tool_call.parse_error,
                },
            )

        try:
            validated_model = tool_def.args_schema.model_validate(tool_call.arguments)
        except ValidationError as exc:
            return ToolRoutingResult(
                tool_call_id=tool_call.id,
                tool_name=tool_def.name,
                permission_level=tool_def.permission_level.value,
                status="validation_error",
                arguments=tool_call.arguments,
                output={
                    "ok": False,
                    "error": "Tool argument validation failed.",
                    "detail": exc.errors(include_url=False),
                },
            )

        canonical_args = validated_model.model_dump(mode="json")

        # Security boundary: SENSITIVE tools NEVER execute automatically inside the agent loop.
        if tool_def.permission_level == PermissionLevel.SENSITIVE:
            if approval_requester is not None:
                approval_record = approval_requester(context, tool_def.name, canonical_args)
            else:
                approval_record = {
                    "approval_id": None,
                    "status": "pending",
                    "action_type": tool_def.name,
                    "action_arguments": canonical_args,
                }

            approval_id = approval_record.get("approval_id")
            return ToolRoutingResult(
                tool_call_id=tool_call.id,
                tool_name=tool_def.name,
                permission_level=tool_def.permission_level.value,
                status="approval_required",
                arguments=canonical_args,
                approval_id=approval_id,
                output={
                    "ok": True,
                    "executed": False,
                    "requires_approval": True,
                    "status": "approval_required",
                    "approval_id": approval_id,
                    "action_type": tool_def.name,
                    "action_arguments": canonical_args,
                    "expires_at": approval_record.get("expires_at"),
                    "message": (
                        "Sensitive action queued for explicit human approval. "
                        "Do not treat this action as executed until the user approves it."
                    ),
                },
            )

        # READ_ONLY and DRAFT tools are permitted to execute immediately.
        try:
            tool_output = tool_def.handler(validated_model, context)
            if not isinstance(tool_output, dict):
                tool_output = {"result": tool_output}
            return ToolRoutingResult(
                tool_call_id=tool_call.id,
                tool_name=tool_def.name,
                permission_level=tool_def.permission_level.value,
                status="executed",
                arguments=canonical_args,
                output=tool_output,
            )
        except Exception as exc:
            logger.warning(
                "Tool '%s' failed during execution: %s",
                tool_def.name,
                type(exc).__name__,
            )
            return ToolRoutingResult(
                tool_call_id=tool_call.id,
                tool_name=tool_def.name,
                permission_level=tool_def.permission_level.value,
                status="execution_error",
                arguments=canonical_args,
                output={
                    "ok": False,
                    "error": str(exc) or f"{type(exc).__name__} occurred while running {tool_def.name}.",
                },
            )
