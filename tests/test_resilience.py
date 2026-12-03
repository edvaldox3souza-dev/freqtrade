from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.services.keepalive import KeepAliveService
from app.telegram_bot.bot import ResilientAiohttpSession
from app.telegram_bot.supervisor import BotStatus, TelegramBotSupervisor


def test_resilient_aiohttp_session_configuration():
    """Valida se a sessão customizada possui as configurações de resiliência e timeouts."""
    session = ResilientAiohttpSession(
        timeout=30.0,
        connect_timeout=8.0,
        keepalive_timeout=25.0,
        limit=40
    )
    assert session.connect_timeout == 8.0
    assert session.keepalive_timeout == 25.0
    assert session._connector_init.get("enable_cleanup_closed") is True
    assert session._connector_init.get("ttl_dns_cache") == 300
    assert session._connector_init.get("keepalive_timeout") == 25.0


@pytest.mark.asyncio
async def test_telegram_bot_supervisor_lifecycle():
    """Testa o ciclo de vida start/stop do TelegramBotSupervisor sem vazamentos."""
    mock_bot = AsyncMock()
    mock_dp = AsyncMock()
    mock_dp.start_polling = AsyncMock(return_value=None)
    mock_dp.stop_polling = AsyncMock(return_value=None)

    supervisor = TelegramBotSupervisor(
        bot=mock_bot,
        dp=mock_dp,
        min_backoff=0.1,
        max_backoff=0.5,
        watchdog_interval=1
    )

    assert supervisor.status == BotStatus.STOPPED

    await supervisor.start()
    assert supervisor.status in [BotStatus.STARTING, BotStatus.RUNNING]

    health = supervisor.get_health_status()
    assert "status" in health
    assert "reconnect_count" in health

    await supervisor.stop()
    assert supervisor.status == BotStatus.STOPPED


@pytest.mark.asyncio
async def test_keepalive_service_lifecycle_and_stats():
    """Testa o serviço de Keep-Alive: start, ping_once e estatísticas."""
    service = KeepAliveService(interval_seconds=1, ping_public_url=False)

    stats_initial = service.get_stats()
    assert stats_initial["total_pings"] == 0
    assert stats_initial["last_ping_status"] == "never_run"

    # Simula ping_once
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_resp = AsyncMock()
        mock_resp.status_code = 200
        mock_get.return_value = mock_resp

        await service._ping_once()

    stats_after = service.get_stats()
    assert stats_after["total_pings"] == 1
    assert stats_after["successful_pings"] == 1
    assert "ok" in stats_after["last_ping_status"]


@pytest.mark.asyncio
async def test_deep_health_endpoint(client: AsyncClient):
    """Testa se o endpoint /health retorna o status detalhado do sistema."""
    resp = await client.get("/health")
    assert resp.status_code == 200
    data = resp.json()

    assert data["status"] in ["healthy", "degraded"]
    assert "checks" in data
    assert "database" in data["checks"]
    assert "telegram_bot" in data["checks"]
    assert "keepalive" in data["checks"]
    assert data["checks"]["database"]["status"] == "ok"


def test_normalize_database_url():
    """Garante conversão de postgres:// e postgresql:// para postgresql+asyncpg:// e sslmode -> ssl."""
    from app.core.database import normalize_database_url

    assert normalize_database_url("postgres://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"
    assert normalize_database_url("postgresql://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"
    assert normalize_database_url("postgresql+asyncpg://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"
    assert (
        normalize_database_url("postgresql://u:p@db.proj.supabase.co:5432/postgres?sslmode=require")
        == "postgresql+asyncpg://u:p@db.proj.supabase.co:5432/postgres?ssl=require"
    )
    assert normalize_database_url("sqlite+aiosqlite:///./data.db") == "sqlite+aiosqlite:///./data.db"


def test_render_external_url_fallback(monkeypatch):
    """Garante que RENDER_EXTERNAL_URL preenche BASE_PUBLIC_URL no Render quando padrão local está ativo."""
    from app.core.config import Settings

    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://zapflow-ai-saas.onrender.com/")
    cfg = Settings(
        _env_file=None,
        BASE_PUBLIC_URL="http://localhost:8000",
        SUPABASE_URL="https://khpunsfxeerpjziexmnp.supabase.co",
        SUPABASE_JWKS_URL=None,
    )
    assert cfg.BASE_PUBLIC_URL == "https://zapflow-ai-saas.onrender.com"
    assert cfg.SUPABASE_JWKS_URL == "https://khpunsfxeerpjziexmnp.supabase.co/auth/v1/.well-known/jwks.json"
