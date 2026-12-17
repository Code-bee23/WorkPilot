"""API router aggregation for WorkPilot."""

from fastapi import APIRouter

from backend.api.approvals import router as approvals_router
from backend.api.auth import auth_router, integrations_router
from backend.api.chat import router as chat_router
from backend.api.health import router as health_router

api_router = APIRouter(prefix="/api")
api_router.include_router(health_router)
api_router.include_router(chat_router)
api_router.include_router(approvals_router)
api_router.include_router(integrations_router)

__all__ = ["api_router", "auth_router"]
