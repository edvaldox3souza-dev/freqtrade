from fastapi import APIRouter

from app.api.v1.assistant import router as assistant_router
from app.api.v1.auth import router as auth_router
from app.api.v1.virtual_number import router as virtual_number_router
from app.api.v1.webhooks import router as webhooks_router

api_v1_router = APIRouter(prefix="/api/v1")

api_v1_router.include_router(auth_router)
api_v1_router.include_router(assistant_router)
api_v1_router.include_router(virtual_number_router)
api_v1_router.include_router(webhooks_router)

__all__ = ["api_v1_router"]
