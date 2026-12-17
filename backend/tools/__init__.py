"""WorkPilot Google Workspace tools package and default registry builder."""

from backend.agent.tool_registry import ToolRegistry
from backend.tools.calendar_tool import get_calendar_tools
from backend.tools.gmail_tool import get_gmail_tools
from backend.tools.sheets_tool import get_sheets_tools


def build_default_tool_registry() -> ToolRegistry:
    """Create and populate the default ToolRegistry with all Workspace tools."""
    registry = ToolRegistry()
    for tool in (*get_gmail_tools(), *get_sheets_tools(), *get_calendar_tools()):
        registry.register(tool)
    return registry


__all__ = [
    "build_default_tool_registry",
    "get_calendar_tools",
    "get_gmail_tools",
    "get_sheets_tools",
]
