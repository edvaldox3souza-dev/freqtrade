import logging
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.config import settings
from app.core.security import decode_token

logger = logging.getLogger("app.middleware")

class MultiTenantMiddleware(BaseHTTPMiddleware):
    """
    Middleware que inspeciona o cabeçalho Authorization ou cookies de sessão,
    decodifica o JWT e injeta `request.state.tenant_id` e `request.state.user_id`.
    """
    async def dispatch(self, request: Request, call_next) -> Response:
        request.state.tenant_id = None
        request.state.user_id = None

        token: str | None = None
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split("Bearer ", 1)[1].strip()
        elif "access_token" in request.cookies:
            token = request.cookies.get("access_token")

        if token:
            payload = decode_token(token)
            if payload and payload.get("type") == "access":
                request.state.tenant_id = payload.get("tenant_id")
                request.state.user_id = payload.get("sub")

        # Logging estruturado de latência de requisições
        start_time = time.time()
        response = await call_next(request)
        duration_ms = (time.time() - start_time) * 1000

        # Persiste novo access_token caso get_web_user tenha renovado via refresh_token
        new_access_token = getattr(request.state, "new_access_token", None)
        if new_access_token:
            response.set_cookie(
                key="access_token",
                value=new_access_token,
                httponly=True,
                samesite="lax",
                max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
                secure=False if settings.ENVIRONMENT == "development" else True,
            )

        if not request.url.path.startswith("/static"):
            logger.info(
                f"{request.method} {request.url.path} - Status: {response.status_code} "
                f"- Latency: {duration_ms:.2f}ms - Tenant: {request.state.tenant_id}"
            )

        return response
