from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.config import settings
from bot.models import Base
from bot.seed import ensure_seed_data


@pytest.fixture(autouse=True)
def _isolate_external_providers(monkeypatch):
    """Impede chamadas reais ao Dispatcharr/PushinPay durante testes unitários."""
    monkeypatch.setattr(settings, "DISPATCHARR_ENABLED", False)
    monkeypatch.setattr(settings, "PUSHINPAY_TOKEN", "")


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        await ensure_seed_data(session)
        yield session

    await engine.dispose()
