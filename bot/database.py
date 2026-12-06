import contextlib
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from bot.config import settings
from bot.models import Base

_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_UNSUPPORTED_ASYNCPG_PARAMS = {"channel_binding", "pgbouncer", "options"}


def normalize_database_url(url: str) -> str:
    """Normaliza URLs Postgres/Supabase para asyncpg com ssl= e sem flags inválidas."""
    raw = (url or "").strip()
    if raw.startswith("postgres://"):
        raw = "postgresql+asyncpg://" + raw[len("postgres://") :]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+asyncpg://" + raw[len("postgresql://") :]
    if raw.startswith("postgresql+asyncpg://") and ("?" in raw):
        parsed = urlparse(raw)
        clean_params: list[tuple[str, str]] = []
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            if k in _UNSUPPORTED_ASYNCPG_PARAMS:
                continue
            if k == "sslmode":
                clean_params.append(("ssl", v))
            else:
                clean_params.append((k, v))
        raw = urlunparse(parsed._replace(query=urlencode(clean_params)))
    return raw


def _configure_sqlite_pragmas(eng: AsyncEngine) -> None:
    """Habilita WAL, busy_timeout e foreign_keys em conexões SQLite."""

    @event.listens_for(eng.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_conn: object, _record: object) -> None:
        cursor = dbapi_conn.cursor()  # type: ignore[attr-defined]
        with contextlib.suppress(Exception):
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def build_engine(database_url: str | None = None) -> AsyncEngine:
    """Cria engine assíncrona resiliente para Supabase/PostgreSQL ou SQLite."""
    url = normalize_database_url(database_url or settings.DATABASE_URL)
    is_sqlite = url.startswith("sqlite")
    if is_sqlite:
        eng = create_async_engine(url, pool_pre_ping=True)
        _configure_sqlite_pragmas(eng)
        return eng

    schema = settings.DB_SCHEMA if _SCHEMA_RE.match(settings.DB_SCHEMA) else "public"
    is_supabase = "supabase.co" in url or "supabase.com" in url
    connect_args: dict[str, object] = {
        "statement_cache_size": 0,
        "server_settings": {"search_path": f"{schema},public"},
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

    schema = settings.DB_SCHEMA
    if not _SCHEMA_RE.match(schema):
        raise ValueError(f"DB_SCHEMA inválido: {schema!r}")

    # Em PostgreSQL/Supabase garantimos criação do schema (quando permitido) e search_path ativo.
    async with eng.begin() as conn:
        with contextlib.suppress(Exception):
            await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        await conn.execute(text(f'SET search_path TO "{schema}", public'))
        await conn.run_sync(Base.metadata.create_all)


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Context manager para sessões assíncronas com fechamento seguro."""
    async with AsyncSessionLocal() as session:
        yield session
