"""Chat and conversation endpoints powered by the WorkPilot agent orchestrator."""

import json

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.agent import (
    AgentOrchestrator,
    BaseLLMClient,
    GroqLLMClient,
    ToolContext,
    ToolRegistry,
    ToolRouter,
)
from backend.api.dependencies import get_oauth_service, get_workspace_user
from backend.api.rate_limit import enforce_rate_limit
from backend.approval import ApprovalManager
from backend.config import Settings, get_settings
from backend.database import get_db
from backend.integrations import GoogleOAuthService
from backend.models import ActionLog, Conversation, Message, User
from backend.schemas import (
    ChatRequest,
    ChatResponse,
    ChatStepOut,
    ConversationDetail,
    ConversationSummary,
    MessageOut,
)
from backend.tools import build_default_tool_registry

router = APIRouter(tags=["chat"])


def get_llm_client(settings: Settings = Depends(get_settings)) -> BaseLLMClient:
    """Provide the configured Groq LLM client."""
    return GroqLLMClient(settings=settings)


def get_tool_registry() -> ToolRegistry:
    """Provide the default ToolRegistry populated with all Workspace tools."""
    return build_default_tool_registry()


@router.get(
    "/conversations",
    response_model=list[ConversationSummary],
    summary="List conversations for the active user",
)
def list_conversations(
    db: Session = Depends(get_db),
    user: User = Depends(get_workspace_user),
) -> list[ConversationSummary]:
    """Return user conversations ordered from newest to oldest."""
    rows = (
        db.execute(
            select(Conversation)
            .where(Conversation.user_id == user.id)
            .order_by(Conversation.created_at.desc())
        )
        .scalars()
        .all()
    )
    return [
        ConversationSummary(id=c.id, title=c.title, created_at=c.created_at)
        for c in rows
    ]


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationDetail,
    summary="Get a conversation and its messages",
)
def get_conversation(
    conversation_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_workspace_user),
) -> ConversationDetail:
    """Fetch a single conversation owned by the active user."""
    conversation = db.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.user_id == user.id,
        )
    ).scalar_one_or_none()
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")

    return ConversationDetail(
        id=conversation.id,
        title=conversation.title,
        created_at=conversation.created_at,
        messages=[
            MessageOut(
                id=m.id,
                role=m.role,
                content=m.content,
                created_at=m.created_at,
            )
            for m in conversation.messages
        ],
    )


@router.post(
    "/chat",
    response_model=ChatResponse,
    dependencies=[Depends(enforce_rate_limit("chat"))],
    summary="Send a natural-language instruction to the WorkPilot agent",
)
def post_chat(
    payload: ChatRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: User = Depends(get_workspace_user),
    oauth_service: GoogleOAuthService = Depends(get_oauth_service),
    llm_client: BaseLLMClient = Depends(get_llm_client),
    registry: ToolRegistry = Depends(get_tool_registry),
) -> ChatResponse:
    """Persist user prompt, run agent orchestration loop, and save assistant response."""
    if isinstance(llm_client, GroqLLMClient) and not settings.is_groq_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Groq API is not configured. Set GROQ_API_KEY and GROQ_MODEL in .env.",
        )

    if payload.conversation_id:
        conversation = db.execute(
            select(Conversation).where(
                Conversation.id == payload.conversation_id,
                Conversation.user_id == user.id,
            )
        ).scalar_one_or_none()
        if conversation is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found.",
            )
    else:
        title = payload.message.strip()[:80]
        conversation = Conversation(user_id=user.id, title=title)
        db.add(conversation)
        db.commit()
        db.refresh(conversation)

    prior_messages = (
        db.execute(
            select(Message)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.asc())
        )
        .scalars()
        .all()
    )
    history = [{"role": m.role, "content": m.content} for m in prior_messages]

    user_msg = Message(
        conversation_id=conversation.id,
        role="user",
        content=payload.message,
    )
    db.add(user_msg)
    db.commit()

    google_credentials = oauth_service.load_user_credentials(db=db, user_id=user.id)
    integration_status = oauth_service.get_integration_status(db=db, user=user)
    approval_manager = ApprovalManager(settings=settings)

    def create_pending_approval(ctx: ToolContext, action_type: str, args: dict) -> dict:
        record = approval_manager.create_approval(
            db=db,
            user_id=ctx.user_id,
            action_type=action_type,
            action_arguments=args,
            registry=registry,
        )
        return {
            "approval_id": record.id,
            "status": record.status,
            "expires_at": record.expires_at.isoformat(),
            "payload_hash": record.payload_hash,
        }

    orchestrator = AgentOrchestrator(
        llm_client=llm_client,
        registry=registry,
        router=ToolRouter(registry),
        max_iterations=settings.agent_max_iterations,
    )
    context = ToolContext(
        user_id=user.id,
        user_email=user.email,
        conversation_id=conversation.id,
        db=db,
        google_credentials=google_credentials,
    )

    run_result = orchestrator.run(
        user_message=payload.message,
        context=context,
        history=history,
        approval_requester=create_pending_approval,
        connected_services=integration_status["services"],
    )

    # Record non-sensitive executed/failed tool steps in ActionLogs for Activity History.
    for step in run_result.steps:
        if step.status in ("executed", "execution_error"):
            db.add(
                ActionLog(
                    user_id=user.id,
                    action_type=step.tool_name,
                    arguments=json.dumps(step.arguments, sort_keys=True),
                    status="executed" if step.status == "executed" else "failed",
                    result=json.dumps({"summary": step.summary}),
                )
            )

    assistant_msg = Message(
        conversation_id=conversation.id,
        role="assistant",
        content=run_result.reply,
    )
    db.add(assistant_msg)
    db.commit()

    return ChatResponse(
        conversation_id=conversation.id,
        reply=run_result.reply,
        status=run_result.status,
        iterations_used=run_result.iterations_used,
        steps=[ChatStepOut(**step.model_dump()) for step in run_result.steps],
        pending_approvals=run_result.pending_approvals,
        model=run_result.model,
    )
