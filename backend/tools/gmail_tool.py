"""Gmail Workspace tools: search_emails, read_email, create_email_draft, send_email."""

import base64
from email.message import EmailMessage
import html
import re
from typing import Any

from pydantic import BaseModel, Field, field_validator

from backend.agent.tool_registry import PermissionLevel, ToolContext, ToolDefinition
from backend.tools.common import (
    build_google_service,
    handle_google_api_error,
    validate_email_address,
)


class SearchEmailsArgs(BaseModel):
    """Arguments for searching Gmail messages."""

    query: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Gmail search query (e.g. 'from:alice@example.com is:unread' or 'project update').",
    )
    max_results: int = Field(
        default=5,
        ge=1,
        le=15,
        description="Maximum number of messages to return (1-15, default 5).",
    )


class ReadEmailArgs(BaseModel):
    """Arguments for reading a single Gmail message by ID."""

    message_id: str = Field(
        ...,
        min_length=1,
        max_length=200,
        description="The Gmail message ID returned by search_emails.",
    )


class CreateEmailDraftArgs(BaseModel):
    """Arguments for creating an unsent Gmail draft."""

    to: list[str] = Field(
        ...,
        min_length=1,
        description="List of recipient email addresses.",
    )
    subject: str = Field(..., min_length=1, max_length=300, description="Email subject line.")
    body: str = Field(..., min_length=1, max_length=20000, description="Plain-text email body.")
    cc: list[str] = Field(default_factory=list, description="Optional CC email addresses.")

    @field_validator("to", "cc")
    @classmethod
    def validate_recipients(cls, values: list[str]) -> list[str]:
        return [validate_email_address(v) for v in values]


class SendEmailArgs(BaseModel):
    """Arguments for sending an email (SENSITIVE — requires explicit human approval)."""

    to: list[str] = Field(
        ...,
        min_length=1,
        description="List of recipient email addresses.",
    )
    subject: str = Field(..., min_length=1, max_length=300, description="Email subject line.")
    body: str = Field(..., min_length=1, max_length=20000, description="Plain-text email body.")
    cc: list[str] = Field(default_factory=list, description="Optional CC email addresses.")
    draft_id: str | None = Field(
        default=None,
        max_length=200,
        description="Optional existing Gmail draft ID associated with this send request.",
    )

    @field_validator("to", "cc")
    @classmethod
    def validate_recipients(cls, values: list[str]) -> list[str]:
        return [validate_email_address(v) for v in values]


def _extract_headers(headers: list[dict[str, str]]) -> dict[str, str]:
    wanted = {"subject", "from", "to", "cc", "date"}
    extracted: dict[str, str] = {}
    for item in headers:
        name = item.get("name", "").lower()
        if name in wanted:
            extracted[name] = item.get("value", "")
    return extracted


def _decode_base64url(data: str | None) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8", errors="replace")


def _html_to_text(raw_html: str) -> str:
    """Strip style/script tags and HTML markup to produce compact plain text."""
    cleaned = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html)
    cleaned = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_message_body(payload: dict[str, Any]) -> str:
    """Recursively extract plain text (or stripped HTML fallback) from a Gmail payload."""
    if not payload:
        return ""

    mime_type = payload.get("mimeType", "")
    body_data = payload.get("body", {}).get("data")
    if mime_type == "text/plain" and body_data:
        return _decode_base64url(body_data).strip()

    for part in payload.get("parts", []) or []:
        if part.get("mimeType") == "text/plain":
            text = _extract_message_body(part)
            if text:
                return text

    for part in payload.get("parts", []) or []:
        text = _extract_message_body(part)
        if text:
            return text

    if body_data:
        decoded = _decode_base64url(body_data)
        if "html" in mime_type.lower() or "<html" in decoded.lower() or "<body" in decoded.lower():
            return _html_to_text(decoded)
        return decoded.strip()
    return ""


def _build_encoded_email(
    to: list[str],
    subject: str,
    body: str,
    cc: list[str],
) -> str:
    msg = EmailMessage()
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


def search_emails_handler(args: SearchEmailsArgs, context: ToolContext) -> dict[str, Any]:
    """Search Gmail messages matching the query and return compact metadata."""
    try:
        gmail = build_google_service("gmail", "v1", context)
        listing = (
            gmail.users()
            .messages()
            .list(userId="me", q=args.query, maxResults=args.max_results)
            .execute()
        )
        raw_messages = listing.get("messages", []) or []
        results: list[dict[str, Any]] = []
        for item in raw_messages:
            msg_id = item["id"]
            detail = (
                gmail.users()
                .messages()
                .get(
                    userId="me",
                    id=msg_id,
                    format="metadata",
                    metadataHeaders=["Subject", "From", "To", "Date"],
                )
                .execute()
            )
            headers = _extract_headers(detail.get("payload", {}).get("headers", []))
            results.append(
                {
                    "id": msg_id,
                    "subject": headers.get("subject", "(No subject)")[:160],
                    "from": headers.get("from", "")[:120],
                    "date": headers.get("date", "")[:64],
                    "snippet": html.unescape(detail.get("snippet", ""))[:200],
                }
            )
        return {
            "ok": True,
            "query": args.query,
            "count": len(results),
            "messages": results,
        }
    except Exception as exc:
        return handle_google_api_error(exc, "search_emails")


def read_email_handler(args: ReadEmailArgs, context: ToolContext) -> dict[str, Any]:
    """Read the headers and decoded body of a specific Gmail message."""
    try:
        gmail = build_google_service("gmail", "v1", context)
        detail = (
            gmail.users()
            .messages()
            .get(userId="me", id=args.message_id, format="full")
            .execute()
        )
        payload = detail.get("payload", {})
        headers = _extract_headers(payload.get("headers", []))
        body = _extract_message_body(payload) or detail.get("snippet", "")
        if len(body) > 2500:
            body = body[:2500] + "\n...[truncated]"

        return {
            "ok": True,
            "id": detail.get("id", args.message_id),
            "thread_id": detail.get("threadId"),
            "subject": headers.get("subject", "(No subject)"),
            "from": headers.get("from", ""),
            "to": headers.get("to", ""),
            "cc": headers.get("cc", ""),
            "date": headers.get("date", ""),
            "body": body,
        }
    except Exception as exc:
        return handle_google_api_error(exc, "read_email")


def create_email_draft_handler(args: CreateEmailDraftArgs, context: ToolContext) -> dict[str, Any]:
    """Create an unsent Gmail draft without sending it."""
    try:
        gmail = build_google_service("gmail", "v1", context)
        raw = _build_encoded_email(args.to, args.subject, args.body, args.cc)
        created = (
            gmail.users()
            .drafts()
            .create(userId="me", body={"message": {"raw": raw}})
            .execute()
        )
        return {
            "ok": True,
            "draft_id": created.get("id"),
            "message_id": (created.get("message") or {}).get("id"),
            "to": args.to,
            "cc": args.cc,
            "subject": args.subject,
            "status": "draft_created",
        }
    except Exception as exc:
        return handle_google_api_error(exc, "create_email_draft")


def send_email_handler(args: SendEmailArgs, context: ToolContext) -> dict[str, Any]:
    """Send an email via Gmail (executed only after explicit human approval)."""
    try:
        gmail = build_google_service("gmail", "v1", context)
        raw = _build_encoded_email(args.to, args.subject, args.body, args.cc)
        sent = (
            gmail.users()
            .messages()
            .send(userId="me", body={"raw": raw})
            .execute()
        )
        return {
            "ok": True,
            "message_id": sent.get("id"),
            "thread_id": sent.get("threadId"),
            "to": args.to,
            "cc": args.cc,
            "subject": args.subject,
            "draft_id": args.draft_id,
            "status": "sent",
        }
    except Exception as exc:
        return handle_google_api_error(exc, "send_email")


def get_gmail_tools() -> list[ToolDefinition]:
    """Return all Gmail ToolDefinition objects."""
    return [
        ToolDefinition(
            name="search_emails",
            description="Search Gmail messages by query string (e.g., sender, subject, or keywords).",
            args_schema=SearchEmailsArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=search_emails_handler,
            service="gmail",
        ),
        ToolDefinition(
            name="read_email",
            description="Read the full content and headers of a Gmail message using its message ID.",
            args_schema=ReadEmailArgs,
            permission_level=PermissionLevel.READ_ONLY,
            handler=read_email_handler,
            service="gmail",
        ),
        ToolDefinition(
            name="create_email_draft",
            description="Create an unsent Gmail draft. Does not send the email.",
            args_schema=CreateEmailDraftArgs,
            permission_level=PermissionLevel.DRAFT,
            handler=create_email_draft_handler,
            service="gmail",
        ),
        ToolDefinition(
            name="send_email",
            description=(
                "Send an email via Gmail. This is a sensitive action that requires explicit human approval "
                "before execution."
            ),
            args_schema=SendEmailArgs,
            permission_level=PermissionLevel.SENSITIVE,
            handler=send_email_handler,
            service="gmail",
        ),
    ]
