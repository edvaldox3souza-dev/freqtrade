import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.settings import SaaSSetting

logger = logging.getLogger("app.services.settings")

KEY_SUBSCRIPTION_PRICE = "subscription_price_brl"
KEY_SUBSCRIPTION_DAYS = "subscription_days"


async def _upsert_setting(db: AsyncSession, key: str, value: str) -> None:
    res = await db.execute(select(SaaSSetting).where(SaaSSetting.key == key))
    row = res.scalar_one_or_none()
    if row:
        row.value = value
        row.updated_at = datetime.now(UTC)
    else:
        db.add(SaaSSetting(key=key, value=value, updated_at=datetime.now(UTC)))


async def load_runtime_settings(db: AsyncSession) -> tuple[float, int]:
    """Carrega preço e duração salvos no banco para sincronizar o singleton settings."""
    res = await db.execute(
        select(SaaSSetting).where(
            SaaSSetting.key.in_([KEY_SUBSCRIPTION_PRICE, KEY_SUBSCRIPTION_DAYS])
        )
    )
    rows = {r.key: r.value for r in res.scalars().all()}

    if KEY_SUBSCRIPTION_PRICE in rows:
        try:
            price = float(rows[KEY_SUBSCRIPTION_PRICE])
            if price >= 1.0:
                settings.SUBSCRIPTION_PRICE_BRL = round(price, 2)
        except ValueError:
            logger.warning("Valor inválido para subscription_price_brl no banco.")

    if KEY_SUBSCRIPTION_DAYS in rows:
        try:
            days = int(rows[KEY_SUBSCRIPTION_DAYS])
            if 1 <= days <= 3650:
                settings.SUBSCRIPTION_DAYS = days
        except ValueError:
            logger.warning("Valor inválido para subscription_days no banco.")

    return settings.SUBSCRIPTION_PRICE_BRL, settings.SUBSCRIPTION_DAYS


async def save_pricing_settings(
    db: AsyncSession,
    price_brl: float | None = None,
    days: int | None = None,
) -> tuple[float, int]:
    """Persiste preço e/ou dias da assinatura no banco e sincroniza o runtime."""
    if price_brl is not None:
        clean_price = round(float(price_brl), 2)
        if clean_price < 1.0:
            raise ValueError("O preço mínimo da assinatura é R$ 1,00.")
        await _upsert_setting(db, KEY_SUBSCRIPTION_PRICE, f"{clean_price:.2f}")
        settings.SUBSCRIPTION_PRICE_BRL = clean_price

    if days is not None:
        clean_days = int(days)
        if clean_days < 1 or clean_days > 3650:
            raise ValueError("O ciclo de dias deve estar entre 1 e 3650 dias.")
        await _upsert_setting(db, KEY_SUBSCRIPTION_DAYS, str(clean_days))
        settings.SUBSCRIPTION_DAYS = clean_days

    await db.commit()
    return settings.SUBSCRIPTION_PRICE_BRL, settings.SUBSCRIPTION_DAYS
