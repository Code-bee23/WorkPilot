"""Google Sheets tools: list_spreadsheets, read_sheet, search_sheet, update_sheet_cell."""

from typing import Any

from pydantic import BaseModel, Field, field_validator

from backend.agent.tool_registry import PermissionLevel, ToolContext, ToolDefinition
from backend.tools.common import (
    build_google_service,
    handle_google_api_error,
    validate_a1_range,
)


class ListSpreadsheetsArgs(BaseModel):
    """Arguments for listing accessible Google Spreadsheets via Google Drive."""

    query: str | None = Field(
        default=None,
        max_length=200,
        description="Optional spreadsheet name filter.",
    )
    max_results: int = Field(
        default=15,
        ge=1,
        le=50,
        description="Maximum number of spreadsheets to list (1-50).",
    )


class ReadSheetArgs(BaseModel):
    """Arguments for reading cells from a Google Spreadsheet."""

    spreadsheet_id: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Google Spreadsheet ID.",
    )
    range_name: str = Field(
        default="A1:Z100",
        min_length=1,
        max_length=100,
        description="A1 range to read (e.g. 'A1:F50' or 'Tasks!A1:E30').",
    )


class SearchSheetArgs(BaseModel):
    """Arguments for searching rows in a Google Spreadsheet."""

    spreadsheet_id: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Google Spreadsheet ID.",
    )
    query: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Case-insensitive text to match across spreadsheet cells (e.g. 'Pending').",
    )
    range_name: str = Field(
        default="A1:Z200",
        min_length=1,
        max_length=100,
        description="A1 range to search (default 'A1:Z200').",
    )


class UpdateSheetCellArgs(BaseModel):
    """Arguments for updating a Google Sheets cell/range (SENSITIVE — requires approval)."""

    spreadsheet_id: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Google Spreadsheet ID.",
    )
    cell_range: str = Field(
        ...,
        min_length=2,
        max_length=100,
        description="Target A1 cell notation (e.g. 'Sheet1!C4' or 'D2').",
    )
    value: str | int | float | bool = Field(
        ...,
        description="New cell value to write.",
    )

    @field_validator("cell_range")
    @classmethod
    def check_a1_range(cls, value: str) -> str:
        return validate_a1_range(value)


def list_spreadsheets_handler(args: ListSpreadsheetsArgs, context: ToolContext) -> dict[str, Any]:
    """List Google Spreadsheets owned by or shared with the authenticated user."""
    try:
        drive = build_google_service("drive", "v3", context)
        q_parts = [
            "mimeType='application/vnd.google-apps.spreadsheet'",
            "trashed=false",
        ]
        if args.query:
            escaped = args.query.replace("\\", "\\\\").replace("'", "\\'")
            q_parts.append(f"name contains '{escaped}'")

        response = (
            drive.files()
            .list(
                q=" and ".join(q_parts),
                pageSize=args.max_results,
                fields="files(id, name, modifiedTime, webViewLink)",
                orderBy="modifiedTime desc",
            )
            .execute()
        )
        files = response.get("files", []) or []
        return {
            "ok": True,
            "count": len(files),
            "spreadsheets": [
                {
                    "id": f.get("id"),
                    "name": f.get("name"),
                    "modified_time": f.get("modifiedTime"),
                    "url": f.get("webViewLink"),
                }
                for f in files
            ],
        }
    except Exception as exc:
        return handle_google_api_error(exc, "list_spreadsheets")


def read_sheet_handler(args: ReadSheetArgs, context: ToolContext) -> dict[str, Any]:
    """Read spreadsheet metadata and cell values for the specified range."""
    try:
        sheets = build_google_service("sheets", "v4", context)
        meta = (
            sheets.spreadsheets()
            .get(
                spreadsheetId=args.spreadsheet_id,
                fields="properties.title,sheets.properties.title",
            )
            .execute()
        )
        values_resp = (
            sheets.spreadsheets()
            .values()
            .get(spreadsheetId=args.spreadsheet_id, range=args.range_name)
            .execute()
        )
        values = values_resp.get("values", []) or []
        truncated = len(values) > 60
        bounded_values = values[:60]
        sheet_tabs = [
            s.get("properties", {}).get("title")
            for s in (meta.get("sheets") or [])
            if s.get("properties", {}).get("title")
        ]
        return {
            "ok": True,
            "spreadsheet_id": args.spreadsheet_id,
            "title": (meta.get("properties") or {}).get("title", ""),
            "sheets": sheet_tabs,
            "range": values_resp.get("range", args.range_name),
            "row_count": len(values),
            "truncated": truncated,
            "values": bounded_values,
        }
    except Exception as exc:
        return handle_google_api_error(exc, "read_sheet")


def search_sheet_handler(args: SearchSheetArgs, context: ToolContext) -> dict[str, Any]:
    """Search rows in a spreadsheet range matching a case-insensitive query string."""
    try:
        sheets = build_google_service("sheets", "v4", context)
        values_resp = (
            sheets.spreadsheets()
            .values()
            .get(spreadsheetId=args.spreadsheet_id, range=args.range_name)
            .execute()
        )
        rows = values_resp.get("values", []) or []
        headers = rows[0] if rows else []
        needle = args.query.strip().lower()

        matches: list[dict[str, Any]] = []
        for idx, row in enumerate(rows, start=1):
            if any(needle in str(cell).lower() for cell in row):
                row_obj: dict[str, Any] = {"row_number": idx, "cells": row}
                if headers and idx > 1:
                    row_obj["mapped"] = {
                        str(headers[i]): row[i] if i < len(row) else ""
                        for i in range(len(headers))
                    }
                matches.append(row_obj)

        return {
            "ok": True,
            "spreadsheet_id": args.spreadsheet_id,
            "query": args.query,
            "headers": headers,
            "match_count": len(matches),
            "truncated": len(matches) > 30,
            "matches": matches[:30],
        }
    except Exception as exc:
        return handle_google_api_error(exc, "search_sheet")


def update_sheet_cell_handler(args: UpdateSheetCellArgs, context: ToolContext) -> dict[str, Any]:
    """Update a Google Sheets cell (executed only after explicit human approval)."""
    try:
        sheets = build_google_service("sheets", "v4", context)
        updated = (
            sheets.spreadsheets()
            .values()
            .update(
                spreadsheetId=args.spreadsheet_id,
                range=args.cell_range,
                valueInputOption="USER_ENTERED",
                body={"values": [[args.value]]},
            )
            .execute()
        )
        return {
            "ok": True,
            "spreadsheet_id": args.spreadsheet_id,
            "updated_range": updated.get("updatedRange", args.cell_range),
            "updated_cells": updated.get("updatedCells", 1),
            "value": args.value,
            "status": "updated",
        }
    except Exception as exc:
        return handle_google_api_error(exc, "update_sheet_cell")


def get_sheets_tools() -> list[ToolDefinition]:
    """Return all Google Sheets ToolDefinition objects."""
    return [
        ToolDefinition(
            name="list_spreadsheets",
            description="List Google Spreadsheets available in Google Drive, optionally filtered by name.",
            args_schema=ListSpreadsheetsArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=list_spreadsheets_handler,
            service="sheets",
        ),
        ToolDefinition(
            name="read_sheet",
            description="Read sheet tab names and cell values from a Google Spreadsheet.",
            args_schema=ReadSheetArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=read_sheet_handler,
            service="sheets",
        ),
        ToolDefinition(
            name="search_sheet",
            description="Search rows inside a Google Spreadsheet for a text match (e.g. 'Pending').",
            args_schema=SearchSheetArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=search_sheet_handler,
            service="sheets",
        ),
        ToolDefinition(
            name="update_sheet_cell",
            description=(
                "Update a specific cell or range in a Google Spreadsheet. "
                "This is a sensitive action that requires explicit human approval before execution."
            ),
            args_schema=UpdateSheetCellArgs,
            permission_level=PermissionLevel.SENSITIVE,
            handler=update_sheet_cell_handler,
            service="sheets",
        ),
    ]
