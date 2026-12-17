"""Google Calendar tools: list_events, check_availability, create_calendar_event."""

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from backend.agent.tool_registry import PermissionLevel, ToolContext, ToolDefinition
from backend.tools.common import (
    build_google_service,
    handle_google_api_error,
    parse_iso_datetime,
    validate_email_address,
    validate_iso_datetime,
)


class ListEventsArgs(BaseModel):
    """Arguments for listing upcoming or time-bounded Google Calendar events."""

    time_min: str | None = Field(
        default=None,
        description="Optional ISO-8601 start timestamp (defaults to current UTC time).",
    )
    time_max: str | None = Field(
        default=None,
        description="Optional ISO-8601 end timestamp.",
    )
    max_results: int = Field(
        default=15,
        ge=1,
        le=50,
        description="Maximum number of events to return (1-50).",
    )
    calendar_id: str = Field(default="primary", min_length=1, max_length=200)

    @field_validator("time_min", "time_max")
    @classmethod
    def check_optional_datetime(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_iso_datetime(value)


class CheckAvailabilityArgs(BaseModel):
    """Arguments for checking free/busy availability across calendars."""

    time_min: str = Field(..., description="ISO-8601 start timestamp for the availability window.")
    time_max: str = Field(..., description="ISO-8601 end timestamp for the availability window.")
    calendar_ids: list[str] = Field(
        default_factory=lambda: ["primary"],
        min_length=1,
        description="Calendar IDs or attendee emails to inspect.",
    )

    @field_validator("time_min", "time_max")
    @classmethod
    def check_datetime(cls, value: str) -> str:
        return validate_iso_datetime(value)

    @model_validator(mode="after")
    def check_time_order(self) -> "CheckAvailabilityArgs":
        if parse_iso_datetime(self.time_max) <= parse_iso_datetime(self.time_min):
            raise ValueError("time_max must be strictly after time_min.")
        return self


class CreateCalendarEventArgs(BaseModel):
    """Arguments for creating a Google Calendar event (SENSITIVE — requires approval)."""

    summary: str = Field(..., min_length=1, max_length=300, description="Event title.")
    start_time: str = Field(..., description="ISO-8601 start datetime (e.g. '2026-12-20T14:00:00Z').")
    end_time: str = Field(..., description="ISO-8601 end datetime (e.g. '2026-12-20T14:30:00Z').")
    description: str = Field(default="", max_length=4000, description="Optional meeting agenda or notes.")
    attendees: list[str] = Field(
        default_factory=list,
        description="Optional list of attendee email addresses.",
    )
    location: str | None = Field(default=None, max_length=300, description="Optional event location.")
    calendar_id: str = Field(default="primary", min_length=1, max_length=200)

    @field_validator("start_time", "end_time")
    @classmethod
    def check_datetime(cls, value: str) -> str:
        return validate_iso_datetime(value)

    @field_validator("attendees")
    @classmethod
    def check_attendees(cls, values: list[str]) -> list[str]:
        return [validate_email_address(v) for v in values]

    @model_validator(mode="after")
    def check_time_order(self) -> "CreateCalendarEventArgs":
        if parse_iso_datetime(self.end_time) <= parse_iso_datetime(self.start_time):
            raise ValueError("end_time must be strictly after start_time.")
        return self


def list_events_handler(args: ListEventsArgs, context: ToolContext) -> dict[str, Any]:
    """List Google Calendar events within the requested window."""
    try:
        calendar = build_google_service("calendar", "v3", context)
        effective_time_min = args.time_min or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        query_params: dict[str, Any] = {
            "calendarId": args.calendar_id,
            "timeMin": effective_time_min,
            "maxResults": args.max_results,
            "singleEvents": True,
            "orderBy": "startTime",
        }
        if args.time_max:
            query_params["timeMax"] = args.time_max

        response = calendar.events().list(**query_params).execute()
        items = response.get("items", []) or []
        events = [
            {
                "id": ev.get("id"),
                "summary": ev.get("summary", "(Untitled event)"),
                "start": (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date"),
                "end": (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date"),
                "location": ev.get("location"),
                "attendees": [a.get("email") for a in (ev.get("attendees") or []) if a.get("email")],
                "html_link": ev.get("htmlLink"),
            }
            for ev in items
        ]
        return {
            "ok": True,
            "calendar_id": args.calendar_id,
            "count": len(events),
            "events": events,
        }
    except Exception as exc:
        return handle_google_api_error(exc, "list_events")


def check_availability_handler(args: CheckAvailabilityArgs, context: ToolContext) -> dict[str, Any]:
    """Query Google Calendar FreeBusy API to determine availability."""
    try:
        calendar = build_google_service("calendar", "v3", context)
        body = {
            "timeMin": args.time_min,
            "timeMax": args.time_max,
            "items": [{"id": cid} for cid in args.calendar_ids],
        }
        response = calendar.freebusy().query(body=body).execute()
        calendars_map = response.get("calendars", {}) or {}
        availability: dict[str, Any] = {}
        for cid in args.calendar_ids:
            cal_info = calendars_map.get(cid, {})
            busy_slots = cal_info.get("busy", []) or []
            availability[cid] = {
                "is_free": len(busy_slots) == 0,
                "busy": busy_slots,
                "errors": cal_info.get("errors", []),
            }

        return {
            "ok": True,
            "time_min": args.time_min,
            "time_max": args.time_max,
            "availability": availability,
        }
    except Exception as exc:
        return handle_google_api_error(exc, "check_availability")


def create_calendar_event_handler(
    args: CreateCalendarEventArgs,
    context: ToolContext,
) -> dict[str, Any]:
    """Create a Google Calendar event (executed only after explicit human approval)."""
    try:
        calendar = build_google_service("calendar", "v3", context)
        event_body: dict[str, Any] = {
            "summary": args.summary,
            "description": args.description,
            "start": {"dateTime": args.start_time},
            "end": {"dateTime": args.end_time},
        }
        if args.location:
            event_body["location"] = args.location
        if args.attendees:
            event_body["attendees"] = [{"email": email} for email in args.attendees]

        created = (
            calendar.events()
            .insert(
                calendarId=args.calendar_id,
                body=event_body,
                sendUpdates="all" if args.attendees else "none",
            )
            .execute()
        )
        return {
            "ok": True,
            "event_id": created.get("id"),
            "summary": created.get("summary", args.summary),
            "start": (created.get("start") or {}).get("dateTime", args.start_time),
            "end": (created.get("end") or {}).get("dateTime", args.end_time),
            "attendees": args.attendees,
            "html_link": created.get("htmlLink"),
            "status": "created",
        }
    except Exception as exc:
        return handle_google_api_error(exc, "create_calendar_event")


def get_calendar_tools() -> list[ToolDefinition]:
    """Return all Google Calendar ToolDefinition objects."""
    return [
        ToolDefinition(
            name="list_events",
            description="List Google Calendar events within an optional ISO-8601 time range.",
            args_schema=ListEventsArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=list_events_handler,
            service="calendar",
        ),
        ToolDefinition(
            name="check_availability",
            description="Check free/busy availability on Google Calendar for a specified time window.",
            args_schema=CheckAvailabilityArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=check_availability_handler,
            service="calendar",
        ),
        ToolDefinition(
            name="create_calendar_event",
            description=(
                "Create a Google Calendar event and optionally invite attendees. "
                "This is a sensitive action that requires explicit human approval before execution."
            ),
            args_schema=CreateCalendarEventArgs,
            permission_level=PermissionLevel.SENSITIVE,
            handler=create_calendar_event_handler,
            service="calendar",
        ),
    ]
