"""Custom Python agent orchestration loop with iteration limits and loop prevention."""

import json
import logging
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, Field

from backend.agent.llm import BaseLLMClient, LLMError
from backend.agent.prompts import build_context_messages, build_system_prompt
from backend.agent.tool_registry import ToolContext, ToolRegistry
from backend.agent.tool_router import ApprovalRequester, ToolRouter, ToolRoutingResult
from backend.config import get_settings

logger = logging.getLogger("workpilot.orchestrator")


class AgentStep(BaseModel):
    """Trace record of a single tool invocation decision in an agent run."""

    iteration: int
    tool_name: str
    permission_level: str
    status: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    approval_id: str | None = None
    summary: str


class AgentRunResult(BaseModel):
    """Final structured result produced by the agent orchestrator."""

    reply: str
    status: Literal["completed", "awaiting_approval", "max_iterations_reached", "error"]
    iterations_used: int
    steps: list[AgentStep] = Field(default_factory=list)
    pending_approvals: list[dict[str, Any]] = Field(default_factory=list)
    model: str


def _serialize_tool_observation(output: dict[str, Any], max_chars: int = 3500) -> str:
    """Serialize tool output cleanly while bounding character size for LLM limits."""
    raw = json.dumps(output, ensure_ascii=False)
    if len(raw) <= max_chars:
        return raw
    return json.dumps(
        {
            "ok": output.get("ok", True),
            "truncated": True,
            "preview": raw[: max_chars - 100],
        },
        ensure_ascii=False,
    )


def _trim_messages_to_budget(messages: list[dict[str, Any]], max_total_chars: int = 16000) -> list[dict[str, Any]]:
    """Keep system prompt, latest user prompt, and newest tool turns within character budget."""
    if len(messages) <= 2:
        return messages

    def _msg_size(m: dict[str, Any]) -> int:
        return len(json.dumps(m, ensure_ascii=False))

    total = sum(_msg_size(m) for m in messages)
    if total <= max_total_chars:
        return messages

    # Preserve system message (index 0) and trim oldest history/turns while keeping valid tool pairs.
    trimmed = list(messages)
    while total > max_total_chars and len(trimmed) > 3:
        # Remove index 1; if index 1 was an assistant tool_call, also remove its following tool responses.
        removed = trimmed.pop(1)
        total -= _msg_size(removed)
        if removed.get("role") == "assistant" and removed.get("tool_calls"):
            while len(trimmed) > 2 and trimmed[1].get("role") == "tool":
                tool_msg = trimmed.pop(1)
                total -= _msg_size(tool_msg)
    return trimmed
def _canonical_signature(tool_name: str, arguments: dict[str, Any]) -> tuple[str, str]:
    """Create a deterministic signature for duplicate tool-call loop detection."""
    return tool_name, json.dumps(arguments, sort_keys=True, separators=(",", ":"))


def _summarize_routing_result(result: ToolRoutingResult) -> str:
    """Create a concise, secret-free human-readable step summary."""
    if result.status == "executed":
        return f"Executed {result.tool_name} ({result.permission_level})."
    if result.status == "approval_required":
        if result.approval_id:
            return f"Queued {result.tool_name} for approval (ID: {result.approval_id})."
        return f"Queued {result.tool_name} for human approval."
    if result.status == "validation_error":
        return f"Rejected invalid arguments for {result.tool_name}."
    if result.status == "unknown_tool":
        return f"Blocked unregistered tool {result.tool_name}."
    if result.status == "loop_blocked":
        return f"Blocked repeated identical call to {result.tool_name}."
    return f"Tool {result.tool_name} returned an execution error."


class AgentOrchestrator:
    """Executes bounded multi-step reasoning and tool-calling loops."""

    def __init__(
        self,
        llm_client: BaseLLMClient,
        registry: ToolRegistry,
        router: ToolRouter | None = None,
        max_iterations: int | None = None,
        max_duplicate_calls: int = 2,
    ) -> None:
        self._llm = llm_client
        self._registry = registry
        self._router = router or ToolRouter(registry)
        settings = get_settings()
        self._max_iterations = max_iterations if max_iterations is not None else settings.agent_max_iterations
        self._max_duplicate_calls = max_duplicate_calls

    def run(
        self,
        user_message: str,
        context: ToolContext,
        history: Sequence[Mapping[str, str]] = (),
        approval_requester: ApprovalRequester | None = None,
        connected_services: Mapping[str, bool] | None = None,
    ) -> AgentRunResult:
        """Run the agent orchestration loop until final answer, approval pause, or limit."""
        system_prompt = build_system_prompt(
            user_email=context.user_email,
            connected_services=connected_services,
        )
        messages = build_context_messages(
            system_prompt=system_prompt,
            history=history,
            user_message=user_message,
        )
        tool_schemas = self._registry.get_llm_schemas()

        steps: list[AgentStep] = []
        pending_approvals: list[dict[str, Any]] = []
        call_counts: dict[tuple[str, str], int] = {}
        iterations_used = 0

        for iteration in range(1, self._max_iterations + 1):
            iterations_used = iteration
            bounded_messages = _trim_messages_to_budget(messages)
            try:
                llm_result = self._llm.complete(
                    messages=bounded_messages,
                    tools=tool_schemas if tool_schemas else None,
                    tool_choice="auto",
                )
            except LLMError as exc:
                logger.warning("LLM failed at iteration %s: %s", iteration, exc)
                return AgentRunResult(
                    reply=str(exc),
                    status="error",
                    iterations_used=iterations_used,
                    steps=steps,
                    pending_approvals=pending_approvals,
                    model=self._llm.model_name,
                )

            if not llm_result.tool_calls:
                final_reply = (llm_result.content or "").strip() or (
                    "I have completed processing your request."
                )
                run_status: Literal["completed", "awaiting_approval"] = (
                    "awaiting_approval" if pending_approvals else "completed"
                )
                return AgentRunResult(
                    reply=final_reply,
                    status=run_status,
                    iterations_used=iterations_used,
                    steps=steps,
                    pending_approvals=pending_approvals,
                    model=llm_result.model,
                )

            # Append assistant message including tool_calls per OpenAI/Groq chat format.
            messages.append(
                {
                    "role": "assistant",
                    "content": llm_result.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": tc.arguments_raw,
                            },
                        }
                        for tc in llm_result.tool_calls
                    ],
                }
            )

            for tc in llm_result.tool_calls:
                sig = _canonical_signature(tc.name, tc.arguments)
                call_counts[sig] = call_counts.get(sig, 0) + 1

                if call_counts[sig] > self._max_duplicate_calls:
                    routing_result = ToolRoutingResult(
                        tool_call_id=tc.id,
                        tool_name=tc.name,
                        permission_level="unknown",
                        status="loop_blocked",
                        arguments=tc.arguments,
                        output={
                            "ok": False,
                            "error": (
                                f"Repeated identical call to '{tc.name}' blocked to prevent an infinite loop. "
                                "Summarize your findings or ask the user for clarification."
                            ),
                        },
                    )
                else:
                    routing_result = self._router.route_and_execute(
                        tool_call=tc,
                        context=context,
                        approval_requester=approval_requester,
                    )

                steps.append(
                    AgentStep(
                        iteration=iteration,
                        tool_name=routing_result.tool_name,
                        permission_level=routing_result.permission_level,
                        status=routing_result.status,
                        arguments=routing_result.arguments,
                        approval_id=routing_result.approval_id,
                        summary=_summarize_routing_result(routing_result),
                    )
                )

                if routing_result.status == "approval_required":
                    pending_approvals.append(
                        {
                            "approval_id": routing_result.approval_id,
                            "action_type": routing_result.tool_name,
                            "action_arguments": routing_result.arguments,
                            "status": "pending",
                            "expires_at": routing_result.output.get("expires_at"),
                        }
                    )

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": _serialize_tool_observation(routing_result.output),
                    }
                )

        # Max iterations reached: ask LLM once without tools to synthesize a safe final reply.
        try:
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "Maximum tool iteration limit reached. Do not call any more tools. "
                        "Provide a clear summary of what was accomplished and any pending approvals."
                    ),
                }
            )
            synthesis = self._llm.complete(messages=messages, tools=None)
            final_reply = (synthesis.content or "").strip() or (
                "Reached maximum reasoning iterations before completing all steps."
            )
        except LLMError:
            final_reply = (
                "Reached the maximum agent iteration limit. "
                "Please review the completed steps and any pending approval requests."
            )

        return AgentRunResult(
            reply=final_reply,
            status="max_iterations_reached",
            iterations_used=iterations_used,
            steps=steps,
            pending_approvals=pending_approvals,
            model=self._llm.model_name,
        )
