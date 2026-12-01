import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from sqlalchemy import select

from app.api.deps import limiter
from app.api.v1 import api_v1_router
from app.api.web.views import web_router
from app.core.config import settings
from app.core.database import AsyncSessionLocal, Base, engine
from app.core.middleware import MultiTenantMiddleware
from app.core.security import hash_password
from app.models.tenant import Tenant, User
from app.services.health_service import collect_system_health
from app.services.keepalive import keepalive_service
from app.services.settings_service import load_runtime_settings
from app.telegram_bot import TelegramBotSupervisor, bot, dp

# Configuração de Logs
logging.basicConfig(
    level=logging.INFO if not settings.DEBUG else logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("app.main")


async def ensure_admin_account():
    """Garante a existência do usuário master admin no banco de dados."""
    async with AsyncSessionLocal() as session:
        admin_query = select(User).where(User.email == settings.ADMIN_EMAIL.lower())
        res = await session.execute(admin_query)
        user = res.scalar_one_or_none()

        if not user:
            t_query = select(Tenant).where(Tenant.telegram_id == settings.ADMIN_TELEGRAM_ID)
            t_res = await session.execute(t_query)
            tenant = t_res.scalar_one_or_none()

            if not tenant:
                tenant = Tenant(
                    name="Administração ZapFlow AI",
                    telegram_id=settings.ADMIN_TELEGRAM_ID,
                    is_active=True,
                    subscription_active_until=datetime.now(UTC) + timedelta(days=3650)
                )
                session.add(tenant)
                await session.flush()
            else:
                tenant.subscription_active_until = datetime.now(UTC) + timedelta(days=3650)

            admin_user = User(
                tenant_id=tenant.id,
                email=settings.ADMIN_EMAIL.lower(),
                hashed_password=hash_password(settings.ADMIN_PASSWORD),
                role="admin",
                is_active=True
            )
            session.add(admin_user)
            await session.commit()
            logger.info(f"Usuário Master Admin provisionado com sucesso: {settings.ADMIN_EMAIL}")
        else:
            if user.role != "admin":
                user.role = "admin"
                await session.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Ciclo de vida assíncrono da aplicação (startup e shutdown)."""
    logger.info(f"Inicializando SaaS AI WhatsApp Assistant na porta {settings.PORT}...")

    # Garante que as tabelas existem no banco SQLite/Postgres
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("Tabelas do banco de dados verificadas/sincronizadas.")

    # Garante usuário admin no banco e carrega configurações persistentes
    await ensure_admin_account()
    async with AsyncSessionLocal() as settings_session:
        await load_runtime_settings(settings_session)

    # Inicia serviço de Keep-Alive anti-idle sleep
    if settings.KEEPALIVE_ENABLED:
        keepalive_service.interval_seconds = settings.KEEPALIVE_INTERVAL_SECONDS
        keepalive_service.ping_public_url = settings.KEEPALIVE_PING_PUBLIC_URL
        keepalive_service.start()

    bot_supervisor: TelegramBotSupervisor | None = None

    # Gerencia modo do Bot do Telegram (Polling supervisionado com Watchdog vs Webhook)
    if bot and dp and not settings.TELEGRAM_BOT_TOKEN.startswith("123456789:AAFake"):
        if settings.TELEGRAM_MODE == "polling":
            bot_supervisor = TelegramBotSupervisor(bot=bot, dp=dp)
            await bot_supervisor.start()
            logger.info("Bot do Telegram iniciado via Supervisor Resiliente com Watchdog ativo.")
        elif settings.BASE_PUBLIC_URL.startswith("https://"):
            telegram_webhook_url = f"{settings.BASE_PUBLIC_URL.rstrip('/')}/api/v1/webhooks/telegram"
            try:
                from app.telegram_bot.bot import sync_bot_commands
                await bot.delete_webhook(drop_pending_updates=True)
                await bot.set_webhook(
                    url=telegram_webhook_url,
                    secret_token=settings.TELEGRAM_WEBHOOK_SECRET,
                    drop_pending_updates=True
                )
                await sync_bot_commands(bot)
                logger.info(f"Webhook do Telegram configurado em: {telegram_webhook_url}")
            except Exception as e:
                logger.warning(f"Não foi possível registrar o webhook do Telegram automaticamente: {e!s}")

    app.state.bot_supervisor = bot_supervisor
    if dp:
        dp["bot_supervisor"] = bot_supervisor

    yield

    logger.info("Encerrando serviços e liberando conexões...")
    if settings.KEEPALIVE_ENABLED:
        await keepalive_service.stop()

    if bot_supervisor:
        await bot_supervisor.stop()
    elif bot and bot.session:
        await bot.session.close()

    await engine.dispose()
    logger.info("Aplicação finalizada com sucesso.")


app = FastAPI(
    title="SaaS AI WhatsApp Assistant",
    description="Plataforma SaaS Multi-tenant para Assistentes de IA no WhatsApp com pagamentos PIX e integração WAHA.",
    version="1.0.0",
    lifespan=lifespan
)

# Registra Rate Limiter do SlowAPI
app.state.limiter = limiter

@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": "Muitas requisições. Por favor, aguarde alguns instantes antes de tentar novamente."}
    )

# Middlewares
app.add_middleware(MultiTenantMiddleware)

# Rotas da API e Painel Web
app.include_router(api_v1_router)
app.include_router(web_router)


@app.get("/health", tags=["Health Check"])
async def health_check(request: Request):
    """
    Endpoint de verificação de integridade para a plataforma Altare,
    orquestradores de nuvem e monitoramento de Keep-Alive.
    """
    supervisor: TelegramBotSupervisor | None = getattr(request.app.state, "bot_supervisor", None)
    return await collect_system_health(bot_supervisor=supervisor, include_waha=False)


if __name__ == "__main__":
    import os

    import uvicorn

    # Altare define a porta via variável PORT
    port = int(os.environ.get("PORT", settings.PORT))
    host = os.environ.get("HOST", settings.HOST)
    logger.info(f"Iniciando Uvicorn em {host}:{port}")
    uvicorn.run("app.main:app", host=host, port=port, reload=settings.DEBUG)
