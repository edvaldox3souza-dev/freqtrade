from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.models import BotSetting

KEY_PUSHINPAY_TOKEN = "pushinpay_token"  # noqa: S105
KEY_PUSHINPAY_API_URL = "pushinpay_api_url"
KEY_PIX_KEY = "pix_key"
KEY_PIX_RECEIVER_NAME = "pix_receiver_name"
KEY_PIX_CITY = "pix_city"


@dataclass(slots=True)
class EffectivePixConfig:
    pushinpay_token: str
    pushinpay_api_url: str
    pix_key: str
    pix_receiver_name: str
    pix_city: str


def mask_secret(value: str) -> str:
    """Mascara tokens e chaves sensíveis para exibição segura no painel admin."""
    clean = (value or "").strip()
    if not clean:
        return "Não configurado"
    if len(clean) <= 8:
        return "•" * len(clean)
    return f"{clean[:4]}{'•' * 6}{clean[-4:]}"


async def get_dynamic_setting(session: AsyncSession, key: str, default: str = "") -> str:
    """Obtém uma configuração dinâmica do banco de dados."""
    row = (
        await session.execute(select(BotSetting).where(BotSetting.key == key))
    ).scalar_one_or_none()
    if row is None or not (row.value or "").strip():
        return default
    return row.value.strip()


async def set_dynamic_setting(session: AsyncSession, key: str, value: str) -> None:
    """Salva ou atualiza uma configuração dinâmica no banco (SQLite e PostgreSQL)."""
    clean_val = (value or "").strip()
    row = (
        await session.execute(select(BotSetting).where(BotSetting.key == key))
    ).scalar_one_or_none()
    if row is None:
        session.add(BotSetting(key=key, value=clean_val))
    else:
        row.value = clean_val
    await session.commit()


async def get_effective_pix_config(session: AsyncSession) -> EffectivePixConfig:
    """Resolve configurações PIX/PushinPay priorizando o banco (/admin) e caindo para .env."""
    rows = (
        await session.execute(
            select(BotSetting).where(
                BotSetting.key.in_(
                    [
                        KEY_PUSHINPAY_TOKEN,
                        KEY_PUSHINPAY_API_URL,
                        KEY_PIX_KEY,
                        KEY_PIX_RECEIVER_NAME,
                        KEY_PIX_CITY,
                    ]
                )
            )
        )
    ).scalars()
    db_map = {r.key: (r.value or "").strip() for r in rows}

    return EffectivePixConfig(
        pushinpay_token=db_map.get(KEY_PUSHINPAY_TOKEN) or settings.PUSHINPAY_TOKEN.strip(),
        pushinpay_api_url=(
            db_map.get(KEY_PUSHINPAY_API_URL) or settings.PUSHINPAY_API_URL.strip()
        ).rstrip("/"),
        pix_key=db_map.get(KEY_PIX_KEY) or settings.PIX_KEY.strip(),
        pix_receiver_name=db_map.get(KEY_PIX_RECEIVER_NAME) or settings.PIX_RECEIVER_NAME.strip(),
        pix_city=db_map.get(KEY_PIX_CITY) or settings.PIX_CITY.strip(),
    )
