from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from bot.config import settings
from bot.models import Base


def normalize_database_url(url: str) -> str:
    """Normaliza URLs Postgres/Supabase para asyncpg com parâmetro ssl=."""
    raw = (url or "").strip()
    if raw.startswith("postgres://"):
        raw = "postgresql+asyncpg://" + raw[len("postgres://") :]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+asyncpg://" + raw[len("postgresql://") :]
    if raw.startswith("postgresql+asyncpg://") and "sslmode=" in raw:
        raw = raw.replace("sslmode=", "ssl=")
    return raw


def build_engine(database_url: str | None = None) -> AsyncEngine:
    """Cria engine assíncrona resiliente para Supabase/PostgreSQL ou SQLite."""
    url = normalize_database_url(database_url or settings.DATABASE_URL)
    is_sqlite = url.startswith("sqlite")
    if is_sqlite:
        return create_async_engine(url, pool_pre_ping=True)

    is_supabase = "supabase.co" in url or "supabase.com" in url
    connect_args: dict[str, object] = {
        "statement_cache_size": 0,
        "server_settings": {"search_path": f"{settings.DB_SCHEMA},public"},
    }
    if is_supabase and "ssl=" not in url:
        connect_args["ssl"] = "require"

    return create_async_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_size=5,
        max_overflow=10,
        connect_args=connect_args,
    )


engine = build_engine()
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def init_db(target_engine: AsyncEngine | None = None) -> None:
    """Garante schema e tabelas no SQLite local ou valida conexão no Supabase."""
    eng = target_engine or engine
    url = str(eng.url)
    if url.startswith("sqlite"):
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return

    # Em PostgreSQL/Supabase as tabelas são geridas no schema dedicado via migração;
    # garantimos apenas conectividade e search_path ativo.
    async with eng.begin() as conn:
        await conn.execute(text(f"SET search_path TO {settings.DB_SCHEMA}, public"))
        await conn.run_sync(Base.metadata.create_all)


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Context manager para sessões assíncronas com fechamento seguro."""
    async with AsyncSessionLocal() as session:
        yield session
