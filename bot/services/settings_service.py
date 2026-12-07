from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.models import BotSetting

KEY_PUSHINPAY_TOKEN = "pushinpay_token"  # noqa: S105
KEY_PUSHINPAY_API_URL = "pushinpay_api_url"
KEY_PIX_KEY = "pix_key"
KEY_PIX_RECEIVER_NAME = "pix_receiver_name"
KEY_PIX_CITY = "pix_city"
KEY_ADMIN_WEB_LOGIN = "admin_web_login"
KEY_ADMIN_WEB_PASSWORD_HASH = "admin_web_password_hash"  # noqa: S105
KEY_APK_DOWNLOAD_URL = "apk_download_url"
LOCAL_APK_PATH = (
    Path(__file__).resolve().parent.parent / "web_static" / "downloads" / "brazil-iptv.apk"
)


def has_local_apk_file() -> bool:
    """Retorna True apenas se existir um arquivo .apk real não vazio no servidor."""
    try:
        return LOCAL_APK_PATH.is_file() and LOCAL_APK_PATH.stat().st_size > 0
    except OSError:
        return False


def is_valid_http_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


async def get_effective_apk_url(session: AsyncSession) -> str:
    """Retorna URL externa configurada no banco/.env para download do APK."""
    db_url = await get_dynamic_setting(session, KEY_APK_DOWNLOAD_URL, "")
    if db_url and is_valid_http_url(db_url):
        return db_url
    env_url = (settings.APK_DOWNLOAD_URL or "").strip()
    if env_url and is_valid_http_url(env_url):
        return env_url
    return ""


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
        try:
            await session.commit()
            return
        except IntegrityError:
            await session.rollback()
            row = (
                await session.execute(select(BotSetting).where(BotSetting.key == key))
            ).scalar_one()
            row.value = clean_val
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

    def _resolve(key: str, env_default: str) -> str:
        if key in db_map:
            return db_map[key]
        return env_default.strip()

    return EffectivePixConfig(
        pushinpay_token=_resolve(KEY_PUSHINPAY_TOKEN, settings.PUSHINPAY_TOKEN),
        pushinpay_api_url=(
            _resolve(KEY_PUSHINPAY_API_URL, settings.PUSHINPAY_API_URL)
            or settings.PUSHINPAY_API_URL.strip()
        ).rstrip("/"),
        pix_key=_resolve(KEY_PIX_KEY, settings.PIX_KEY),
        pix_receiver_name=_resolve(KEY_PIX_RECEIVER_NAME, settings.PIX_RECEIVER_NAME),
        pix_city=_resolve(KEY_PIX_CITY, settings.PIX_CITY),
    )
