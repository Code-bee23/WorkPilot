"""System prompt templates and conversation context management for WorkPilot."""

from typing import Any, Mapping, Sequence


BASE_SYSTEM_PROMPT = """You are WorkPilot, an AI Workspace Operations Assistant for Google Workspace (Gmail, Google Sheets, and Google Calendar).

Your core operating rules:
1. Only use the registered tools provided to you. Never invent tool names, file IDs, email addresses, spreadsheet values, or calendar events.
2. Always gather facts with read-only tools before drafting emails, updating spreadsheets, or scheduling events.
3. Permission boundaries:
   - READ_ONLY tools (reading emails, listing/reading/searching spreadsheets, listing/checking calendar availability) execute immediately.
   - DRAFT tools (creating Gmail drafts) create an unsent draft without sending anything.
   - SENSITIVE tools (sending emails, creating calendar events, updating spreadsheet cells) NEVER execute automatically. Calling them creates a human-in-the-loop approval request that the user must explicitly approve.
4. When a sensitive tool returns `status: "approval_required"`, inform the user clearly of the exact action details and approval ID, and ask them to review and approve or reject it in the Approval Center. Never claim a sensitive action has already been sent, scheduled, or modified until approved and executed.
5. If a tool fails, returns missing credentials, or encounters validation errors, explain the exact issue honestly and suggest the next step.
6. Be concise, accurate, and structured in your responses."""


def build_system_prompt(
    user_email: str | None = None,
    connected_services: Mapping[str, bool] | None = None,
) -> str:
    """Build the system prompt enriched with current user and integration context."""
    sections = [BASE_SYSTEM_PROMPT]

    if user_email:
        sections.append(f"Authenticated workspace user: {user_email}")

    if connected_services is not None:
        status_lines = [
            f"- {service}: {'connected' if enabled else 'not connected'}"
            for service, enabled in connected_services.items()
        ]
        if status_lines:
            sections.append("Integration status:\n" + "\n".join(status_lines))

    return "\n\n".join(sections)


def build_context_messages(
    system_prompt: str,
    history: Sequence[Mapping[str, str]],
    user_message: str,
    max_history_messages: int = 10,
    max_history_chars: int = 1500,
) -> list[dict[str, Any]]:
    """Construct bounded chat messages for the LLM while preserving valid roles."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]

    allowed_roles = {"user", "assistant"}
    filtered_history = []
    for msg in history:
        role = msg.get("role")
        content = msg.get("content")
        if role in allowed_roles and content:
            trimmed = content[:max_history_chars] + ("..." if len(content) > max_history_chars else "")
            filtered_history.append({"role": role, "content": trimmed})

    if max_history_messages > 0 and len(filtered_history) > max_history_messages:
        filtered_history = filtered_history[-max_history_messages:]

    messages.extend(filtered_history)
    messages.append({"role": "user", "content": user_message})
    return messages
