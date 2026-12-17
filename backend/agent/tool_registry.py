"""Tool registry definitions, permission levels, and Groq/OpenAI schema generation."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from pydantic import BaseModel
from sqlalchemy.orm import Session


class PermissionLevel(str, Enum):
    """Security classification controlling whether a tool requires human approval."""

    READ_ONLY = "read_only"
    DRAFT = "draft"
    SENSITIVE = "sensitive"


@dataclass
class ToolContext:
    """Execution context supplied to tool handlers and approval requesters."""

    user_id: str
    user_email: str | None = None
    conversation_id: str | None = None
    db: Session | None = None
    google_credentials: Any = None
    extra: dict[str, Any] = field(default_factory=dict)


ToolHandler = Callable[[BaseModel, ToolContext], dict[str, Any]]


def _strip_schema_titles(node: Any) -> Any:
    """Recursively remove redundant Pydantic 'title' fields to keep tool schemas compact."""
    if isinstance(node, dict):
        return {
            k: _strip_schema_titles(v)
            for k, v in node.items()
            if k != "title"
        }
    if isinstance(node, list):
        return [_strip_schema_titles(item) for item in node]
    return node


@dataclass(frozen=True)
class ToolDefinition:
    """Registered tool specification with Pydantic schema and permission metadata."""

    name: str
    description: str
    args_schema: type[BaseModel]
    permission_level: PermissionLevel
    handler: ToolHandler
    service: str = "workspace"

    def to_llm_schema(self) -> dict[str, Any]:
        """Serialize tool definition into Groq/OpenAI native function-calling schema."""
        parameters = _strip_schema_titles(self.args_schema.model_json_schema())
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": parameters,
            },
        }


class ToolRegistry:
    """Central registry of authorized WorkPilot tools."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        """Register a tool definition, rejecting duplicate names."""
        if tool.name in self._tools:
            raise ValueError(f"Tool '{tool.name}' is already registered.")
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition | None:
        """Return a registered tool by name, or None if unregistered."""
        return self._tools.get(name)

    def has_tool(self, name: str) -> bool:
        """Return True when the named tool is registered."""
        return name in self._tools

    def list_tools(self) -> list[ToolDefinition]:
        """Return all registered tool definitions in registration order."""
        return list(self._tools.values())

    def get_llm_schemas(self) -> list[dict[str, Any]]:
        """Return native tool schemas for all registered tools."""
        return [tool.to_llm_schema() for tool in self._tools.values()]
