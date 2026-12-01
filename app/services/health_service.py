import time
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import text

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.providers.whatsapp.waha_provider import WAHAProvider
from app.services.keepalive import keepalive_service


async def collect_system_health(
    bot_supervisor: Any = None,
    include_waha: bool = False,
) -> dict[str, Any]:
    """
    Coleta estado detalhado de saúde da infraestrutura.
    Reutilizado tanto pelo endpoint GET /health quanto pelo comando /admin no bot.
    """
    checks: dict[str, Any] = {}
    is_healthy = True

    # 1. Banco de dados (SELECT 1 + latência)
    t0 = time.perf_counter()
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
        db_latency = round((time.perf_counter() - t0) * 1000, 2)
        checks["database"] = {"status": "ok", "latency_ms": db_latency}
    except Exception as e:
        is_healthy = False
        checks["database"] = {"status": "error", "error": str(e)}

    # 2. Supervisor do Bot Telegram
    if bot_supervisor is not None:
        checks["telegram_bot"] = bot_supervisor.get_health_status()
    else:
        checks["telegram_bot"] = {
            "status": "webhook_or_disabled",
            "mode": settings.TELEGRAM_MODE,
        }

    # 3. Keep-Alive stats
    checks["keepalive"] = keepalive_service.get_stats()

    # 4. WAHA WhatsApp Gateway (quando solicitado sob demanda)
    if include_waha:
        checks["waha"] = await WAHAProvider().check_health()

    return {
        "status": "healthy" if is_healthy else "degraded",
        "timestamp": datetime.now(UTC).isoformat(),
        "environment": settings.ENVIRONMENT,
        "port": settings.PORT,
        "checks": checks,
    }


async def check_pix_gateway_health() -> dict[str, Any]:
    """
    Verifica sob demanda a configuração e conectividade TLS com o gateway PIX ativo,
    sem executar polling proibido de transações.
    """
    gw = settings.PAYMENT_GATEWAY.lower()
    if gw == "pushinpay":
        token = settings.PUSHINPAY_TOKEN or ""
        is_prod = bool(token) and not token.startswith("pushinpay_token_placeholder")
        target_url = settings.PUSHINPAY_API_URL.rstrip("/")
        gw_name = "PushinPay PIX"
    else:
        token = settings.MERCADO_PAGO_ACCESS_TOKEN or ""
        is_prod = bool(token) and not token.startswith("TEST-")
        target_url = "https://api.mercadopago.com"
        gw_name = "Mercado Pago PIX"

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(target_url)
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "gateway": gw_name,
            "configured_prod": is_prod,
            "reachable": resp.status_code < 500,
            "http_status": resp.status_code,
            "latency_ms": latency_ms,
            "error": None,
        }
    except Exception as e:
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "gateway": gw_name,
            "configured_prod": is_prod,
            "reachable": False,
            "http_status": None,
            "latency_ms": latency_ms,
            "error": str(e),
        }
