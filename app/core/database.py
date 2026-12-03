from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


def normalize_database_url(url: str) -> str:
    """Garante driver asyncpg para URLs PostgreSQL e adapta sslmode -> ssl."""
    raw = (url or "").strip()
    if raw.startswith("postgres://"):
        raw = "postgresql+asyncpg://" + raw[len("postgres://"):]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+asyncpg://" + raw[len("postgresql://"):]
    if raw.startswith("postgresql+asyncpg://") and "sslmode=" in raw:
        raw = raw.replace("sslmode=", "ssl=")
    return raw


DATABASE_URL = normalize_database_url(settings.DATABASE_URL)
is_sqlite = DATABASE_URL.startswith("sqlite")
is_supabase = "supabase.co" in DATABASE_URL or "supabase.com" in DATABASE_URL

if is_sqlite:
    _connect_args: dict[str, object] = {"check_same_thread": False, "timeout": 30}
    _pg_pool_kwargs: dict[str, object] = {}
else:
    _connect_args = {"statement_cache_size": 0}
    if is_supabase and "ssl=" not in DATABASE_URL:
        _connect_args["ssl"] = "require"
    _pg_pool_kwargs = {
        "pool_recycle": 1800,
        "pool_size": 5,
        "max_overflow": 10,
    }

# Engine assíncrono SQLAlchemy com proteção contra concorrência e queda de conexões
engine = create_async_engine(
    DATABASE_URL,
    echo=settings.DEBUG,
    future=True,
    pool_pre_ping=True,
    **_pg_pool_kwargs,
    connect_args=_connect_args,
)

if is_sqlite:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

# Fábrica de sessões assíncronas
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False
)

# Base declarativa para todos os modelos
class Base(DeclarativeBase):
    pass

# Dependência do FastAPI para injeção de sessão
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
