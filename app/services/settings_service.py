import logging
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decrypt_secret, encrypt_secret
from app.models.settings import SaaSSetting

logger = logging.getLogger("app.services.settings")

# Chaves persistidas no banco
KEY_SUBSCRIPTION_PRICE = "subscription_price_brl"
KEY_SUBSCRIPTION_DAYS = "subscription_days"

KEY_PAYMENT_GATEWAY = "payment_gateway"
KEY_PUSHINPAY_API_URL = "pushinpay_api_url"
KEY_PUSHINPAY_TOKEN = "pushinpay_token"  # noqa: S105
KEY_PUSHINPAY_WEBHOOK_SECRET = "pushinpay_webhook_secret"  # noqa: S105
KEY_MERCADOPAGO_TOKEN = "mercado_pago_access_token"  # noqa: S105
KEY_MERCADOPAGO_WEBHOOK_SECRET = "mercado_pago_webhook_secret"  # noqa: S105

KEY_WAHA_API_URL = "waha_api_url"
KEY_WAHA_API_KEY = "waha_api_key"
KEY_WAHA_WEBHOOK_SECRET = "waha_webhook_secret"  # noqa: S105

KEY_FIVESIM_API_KEY = "fivesim_api_key"
KEY_FIVESIM_COUNTRY = "fivesim_country"
KEY_FIVESIM_OPERATOR = "fivesim_operator"

KEY_BASE_PUBLIC_URL = "base_public_url"
KEY_ADMIN_TELEGRAM_ID = "admin_telegram_id"
KEY_TELEGRAM_WEBHOOK_SECRET = "telegram_webhook_secret"  # noqa: S105
KEY_KEEPALIVE_ENABLED = "keepalive_enabled"
KEY_KEEPALIVE_INTERVAL = "keepalive_interval_seconds"
KEY_KEEPALIVE_PING_PUBLIC = "keepalive_ping_public_url"

KEY_EDENAI_API_KEY = "edenai_api_key"
KEY_EDENAI_DEFAULT_MODEL = "edenai_default_model"
KEY_EDENAI_ALLOWED_MODELS = "edenai_allowed_models"
KEY_EDENAI_LIMIT_SINGLE = "edenai_limit_single"
KEY_EDENAI_LIMIT_DUO = "edenai_limit_duo"
KEY_EDENAI_LIMIT_FALLBACK_MSG = "edenai_limit_fallback_msg"

# Mapeamento declarativo: db_key -> (attr_em_settings, tipo, is_secret, nullable)
_SETTING_SPECS: dict[str, tuple[str, str, bool, bool]] = {
    KEY_SUBSCRIPTION_PRICE: ("SUBSCRIPTION_PRICE_BRL", "float", False, False),
    KEY_SUBSCRIPTION_DAYS: ("SUBSCRIPTION_DAYS", "int", False, False),
    KEY_PAYMENT_GATEWAY: ("PAYMENT_GATEWAY", "str", False, False),
    KEY_PUSHINPAY_API_URL: ("PUSHINPAY_API_URL", "str", False, False),
    KEY_PUSHINPAY_TOKEN: ("PUSHINPAY_TOKEN", "str", True, False),
    KEY_PUSHINPAY_WEBHOOK_SECRET: ("PUSHINPAY_WEBHOOK_SECRET", "str", True, True),
    KEY_MERCADOPAGO_TOKEN: ("MERCADO_PAGO_ACCESS_TOKEN", "str", True, False),
    KEY_MERCADOPAGO_WEBHOOK_SECRET: ("MERCADO_PAGO_WEBHOOK_SECRET", "str", True, True),
    KEY_WAHA_API_URL: ("WAHA_API_URL", "str", False, False),
    KEY_WAHA_API_KEY: ("WAHA_API_KEY", "str", True, True),
    KEY_WAHA_WEBHOOK_SECRET: ("WAHA_WEBHOOK_SECRET", "str", True, False),
    KEY_FIVESIM_API_KEY: ("FIVESIM_API_KEY", "str", True, True),
    KEY_FIVESIM_COUNTRY: ("FIVESIM_COUNTRY", "str", False, False),
    KEY_FIVESIM_OPERATOR: ("FIVESIM_OPERATOR", "str", False, False),
    KEY_BASE_PUBLIC_URL: ("BASE_PUBLIC_URL", "str", False, False),
    KEY_ADMIN_TELEGRAM_ID: ("ADMIN_TELEGRAM_ID", "int", False, False),
    KEY_TELEGRAM_WEBHOOK_SECRET: ("TELEGRAM_WEBHOOK_SECRET", "str", True, True),
    KEY_KEEPALIVE_ENABLED: ("KEEPALIVE_ENABLED", "bool", False, False),
    KEY_KEEPALIVE_INTERVAL: ("KEEPALIVE_INTERVAL_SECONDS", "int", False, False),
    KEY_KEEPALIVE_PING_PUBLIC: ("KEEPALIVE_PING_PUBLIC_URL", "bool", False, False),
    KEY_EDENAI_API_KEY: ("EDENAI_API_KEY", "str", True, True),
    KEY_EDENAI_DEFAULT_MODEL: ("EDENAI_DEFAULT_MODEL", "str", False, False),
    KEY_EDENAI_ALLOWED_MODELS: ("EDENAI_ALLOWED_MODELS", "str", False, False),
    KEY_EDENAI_LIMIT_SINGLE: ("EDENAI_LIMIT_SINGLE", "int", False, False),
    KEY_EDENAI_LIMIT_DUO: ("EDENAI_LIMIT_DUO", "int", False, False),
    KEY_EDENAI_LIMIT_FALLBACK_MSG: ("EDENAI_LIMIT_FALLBACK_MSG", "str", False, False),
}

_SLUG_RE = re.compile(r"^[a-z0-9_-]{2,32}$")
_VALID_GATEWAYS = ("pushinpay", "mercadopago")


def mask_secret(value: str | None) -> str:
    """Retorna versão mascarada de um segredo para exibição segura em UI/Bot."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if len(raw) <= 6:
        return "••••"
    if len(raw) <= 12:
        return f"{raw[:2]}••••{raw[-2:]}"
    return f"{raw[:4]}••••{raw[-4:]}"


def _is_sandbox_token(value: str | None, prefixes: tuple[str, ...]) -> bool:
    raw = (value or "").strip()
    if not raw:
        return True
    return any(raw.startswith(p) for p in prefixes)


def _validate_http_url(url: str, field_label: str) -> str:
    clean = (url or "").strip().rstrip("/")
    if not clean or any(ch.isspace() for ch in clean):
        raise ValueError(f"{field_label} inválida (não pode conter espaços ou ser vazia).")
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{field_label} deve começar com http:// ou https:// e possuir host válido.")
    return clean


def _parse_bool(raw: str | bool) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "sim")


async def _upsert_setting(db: AsyncSession, key: str, value: str) -> None:
    res = await db.execute(select(SaaSSetting).where(SaaSSetting.key == key))
    row = res.scalar_one_or_none()
    if row:
        row.value = value
        row.updated_at = datetime.now(UTC)
    else:
        db.add(SaaSSetting(key=key, value=value, updated_at=datetime.now(UTC)))


async def _upsert_secret(db: AsyncSession, key: str, raw_secret: str) -> None:
    encrypted = encrypt_secret(raw_secret) if raw_secret else ""
    await _upsert_setting(db, key, encrypted)


def _sync_keepalive_attrs() -> None:
    """Atualiza atributos de configuração no singleton keepalive_service sem efeitos colaterais de task."""
    from app.services.keepalive import keepalive_service

    keepalive_service.interval_seconds = settings.KEEPALIVE_INTERVAL_SECONDS
    keepalive_service.ping_public_url = settings.KEEPALIVE_PING_PUBLIC_URL


async def sync_keepalive_lifecycle() -> bool:
    """Inicia ou encerra a tarefa assíncrona do Keep-Alive conforme `settings.KEEPALIVE_ENABLED`."""
    from app.services.keepalive import keepalive_service

    _sync_keepalive_attrs()
    if settings.KEEPALIVE_ENABLED:
        keepalive_service.start()
        return True
    await keepalive_service.stop()
    return False


async def load_runtime_settings(db: AsyncSession) -> tuple[float, int]:
    """Carrega configurações persistidas da tabela saas_settings e aplica em `settings`."""
    res = await db.execute(select(SaaSSetting))
    rows = res.scalars().all()
    if not rows:
        return settings.SUBSCRIPTION_PRICE_BRL, settings.SUBSCRIPTION_DAYS

    for row in rows:
        spec = _SETTING_SPECS.get(row.key)
        if not spec:
            continue
        attr_name, kind, is_secret, nullable = spec
        try:
            raw_val = decrypt_secret(row.value) if is_secret and row.value else row.value
            if raw_val == "" and nullable:
                setattr(settings, attr_name, None)
            elif kind == "float":
                setattr(settings, attr_name, float(raw_val))
            elif kind == "int":
                setattr(settings, attr_name, int(raw_val))
            elif kind == "bool":
                setattr(settings, attr_name, _parse_bool(raw_val))
            else:
                if raw_val or nullable:
                    setattr(settings, attr_name, str(raw_val))
        except Exception as exc:
            logger.warning("Ignorando configuração persistida inválida/ilegível (%s): %s", row.key, exc)

    _sync_keepalive_attrs()
    logger.info(
        "Configurações SaaS carregadas: gateway=%s | R$ %.2f / %s dias | keepalive=%s (%ss)",
        settings.PAYMENT_GATEWAY,
        settings.SUBSCRIPTION_PRICE_BRL,
        settings.SUBSCRIPTION_DAYS,
        settings.KEEPALIVE_ENABLED,
        settings.KEEPALIVE_INTERVAL_SECONDS,
    )
    return settings.SUBSCRIPTION_PRICE_BRL, settings.SUBSCRIPTION_DAYS


async def save_pricing_settings(
    db: AsyncSession,
    price_brl: float | None = None,
    days: int | None = None,
) -> tuple[float, int]:
    """Valida, persiste no banco e atualiza imediatamente preço e dias do ciclo."""
    target_price = settings.SUBSCRIPTION_PRICE_BRL if price_brl is None else float(price_brl)
    target_days = settings.SUBSCRIPTION_DAYS if days is None else int(days)

    if target_price <= 0 or target_price > 100000:
        raise ValueError("Preço inválido. Informe valor entre R$ 0,01 e R$ 100.000,00.")
    if target_days < 1 or target_days > 3650:
        raise ValueError("Ciclo de dias inválido. Informe entre 1 e 3650 dias.")

    rounded_price = round(target_price, 2)
    int_days = int(target_days)

    await _upsert_setting(db, KEY_SUBSCRIPTION_PRICE, f"{rounded_price:.2f}")
    await _upsert_setting(db, KEY_SUBSCRIPTION_DAYS, str(int_days))
    await db.commit()

    settings.SUBSCRIPTION_PRICE_BRL = rounded_price
    settings.SUBSCRIPTION_DAYS = int_days
    return settings.SUBSCRIPTION_PRICE_BRL, settings.SUBSCRIPTION_DAYS


async def save_gateway_settings(
    db: AsyncSession,
    *,
    payment_gateway: str,
    pushinpay_api_url: str | None = None,
    pushinpay_token: str | None = None,
    pushinpay_webhook_secret: str | None = None,
    clear_pushinpay_webhook_secret: bool = False,
    mercado_pago_access_token: str | None = None,
    mercado_pago_webhook_secret: str | None = None,
    clear_mercado_pago_webhook_secret: bool = False,
) -> dict[str, Any]:
    """Salva configurações do Gateway PIX com criptografia Fernet para tokens e secrets."""
    gateway = (payment_gateway or "").strip().lower()
    if gateway not in _VALID_GATEWAYS:
        raise ValueError("Gateway inválido. Escolha 'pushinpay' ou 'mercadopago'.")

    await _upsert_setting(db, KEY_PAYMENT_GATEWAY, gateway)
    settings.PAYMENT_GATEWAY = gateway

    if pushinpay_api_url is not None and pushinpay_api_url.strip():
        clean_url = _validate_http_url(pushinpay_api_url, "URL da API PushinPay")
        await _upsert_setting(db, KEY_PUSHINPAY_API_URL, clean_url)
        settings.PUSHINPAY_API_URL = clean_url

    if pushinpay_token is not None and pushinpay_token.strip():
        tok = pushinpay_token.strip()
        if len(tok) < 8:
            raise ValueError("Token PushinPay muito curto (mínimo 8 caracteres).")
        await _upsert_secret(db, KEY_PUSHINPAY_TOKEN, tok)
        settings.PUSHINPAY_TOKEN = tok

    if clear_pushinpay_webhook_secret:
        await _upsert_setting(db, KEY_PUSHINPAY_WEBHOOK_SECRET, "")
        settings.PUSHINPAY_WEBHOOK_SECRET = None
    elif pushinpay_webhook_secret is not None and pushinpay_webhook_secret.strip():
        sec = pushinpay_webhook_secret.strip()
        await _upsert_secret(db, KEY_PUSHINPAY_WEBHOOK_SECRET, sec)
        settings.PUSHINPAY_WEBHOOK_SECRET = sec

    if mercado_pago_access_token is not None and mercado_pago_access_token.strip():
        mp_tok = mercado_pago_access_token.strip()
        if len(mp_tok) < 10:
            raise ValueError("Access Token do Mercado Pago muito curto.")
        await _upsert_secret(db, KEY_MERCADOPAGO_TOKEN, mp_tok)
        settings.MERCADO_PAGO_ACCESS_TOKEN = mp_tok

    if clear_mercado_pago_webhook_secret:
        await _upsert_setting(db, KEY_MERCADOPAGO_WEBHOOK_SECRET, "")
        settings.MERCADO_PAGO_WEBHOOK_SECRET = None
    elif mercado_pago_webhook_secret is not None and mercado_pago_webhook_secret.strip():
        mp_sec = mercado_pago_webhook_secret.strip()
        await _upsert_secret(db, KEY_MERCADOPAGO_WEBHOOK_SECRET, mp_sec)
        settings.MERCADO_PAGO_WEBHOOK_SECRET = mp_sec

    await db.commit()
    return get_masked_admin_settings()


async def save_integrations_settings(
    db: AsyncSession,
    *,
    waha_api_url: str | None = None,
    waha_api_key: str | None = None,
    clear_waha_api_key: bool = False,
    waha_webhook_secret: str | None = None,
    fivesim_api_key: str | None = None,
    clear_fivesim_api_key: bool = False,
    fivesim_country: str | None = None,
    fivesim_operator: str | None = None,
) -> dict[str, Any]:
    """Salva configurações de integração WAHA (WhatsApp) e 5sim (Beta)."""
    if waha_api_url is not None and waha_api_url.strip():
        clean_waha = _validate_http_url(waha_api_url, "URL do Gateway WAHA")
        await _upsert_setting(db, KEY_WAHA_API_URL, clean_waha)
        settings.WAHA_API_URL = clean_waha

    if clear_waha_api_key:
        await _upsert_setting(db, KEY_WAHA_API_KEY, "")
        settings.WAHA_API_KEY = None
    elif waha_api_key is not None and waha_api_key.strip():
        key = waha_api_key.strip()
        await _upsert_secret(db, KEY_WAHA_API_KEY, key)
        settings.WAHA_API_KEY = key

    if waha_webhook_secret is not None and waha_webhook_secret.strip():
        wsec = waha_webhook_secret.strip()
        if len(wsec) < 8:
            raise ValueError("Secret HMAC do WAHA deve ter ao menos 8 caracteres.")
        await _upsert_secret(db, KEY_WAHA_WEBHOOK_SECRET, wsec)
        settings.WAHA_WEBHOOK_SECRET = wsec

    if clear_fivesim_api_key:
        await _upsert_setting(db, KEY_FIVESIM_API_KEY, "")
        settings.FIVESIM_API_KEY = None
    elif fivesim_api_key is not None and fivesim_api_key.strip():
        fkey = fivesim_api_key.strip()
        await _upsert_secret(db, KEY_FIVESIM_API_KEY, fkey)
        settings.FIVESIM_API_KEY = fkey

    if fivesim_country is not None and fivesim_country.strip():
        country = fivesim_country.strip().lower()
        if not _SLUG_RE.match(country):
            raise ValueError("País 5sim inválido (use apenas letras minúsculas, números, _ ou -, ex: brazil).")
        await _upsert_setting(db, KEY_FIVESIM_COUNTRY, country)
        settings.FIVESIM_COUNTRY = country

    if fivesim_operator is not None and fivesim_operator.strip():
        operator = fivesim_operator.strip().lower()
        if not _SLUG_RE.match(operator):
            raise ValueError("Operadora 5sim inválida (ex: any, vivo, claro, tim).")
        await _upsert_setting(db, KEY_FIVESIM_OPERATOR, operator)
        settings.FIVESIM_OPERATOR = operator

    await db.commit()
    return get_masked_admin_settings()


async def save_system_runtime_settings(
    db: AsyncSession,
    *,
    base_public_url: str | None = None,
    admin_telegram_id: int | None = None,
    telegram_webhook_secret: str | None = None,
    clear_telegram_webhook_secret: bool = False,
    keepalive_enabled: bool | None = None,
    keepalive_interval_seconds: int | None = None,
    keepalive_ping_public_url: bool | None = None,
) -> dict[str, Any]:
    """Salva configurações operacionais do sistema (URL pública, Keep-Alive e Admin Telegram)."""
    if base_public_url is not None and base_public_url.strip():
        clean_base = _validate_http_url(base_public_url, "URL Pública do Sistema")
        await _upsert_setting(db, KEY_BASE_PUBLIC_URL, clean_base)
        settings.BASE_PUBLIC_URL = clean_base

    if admin_telegram_id is not None:
        if int(admin_telegram_id) <= 0:
            raise ValueError("ID Telegram do Admin inválido (deve ser positivo).")
        await _upsert_setting(db, KEY_ADMIN_TELEGRAM_ID, str(int(admin_telegram_id)))
        settings.ADMIN_TELEGRAM_ID = int(admin_telegram_id)

    if clear_telegram_webhook_secret:
        await _upsert_setting(db, KEY_TELEGRAM_WEBHOOK_SECRET, "")
        settings.TELEGRAM_WEBHOOK_SECRET = None
    elif telegram_webhook_secret is not None and telegram_webhook_secret.strip():
        tsec = telegram_webhook_secret.strip()
        if len(tsec) < 8:
            raise ValueError("Telegram Webhook Secret deve ter ao menos 8 caracteres.")
        await _upsert_secret(db, KEY_TELEGRAM_WEBHOOK_SECRET, tsec)
        settings.TELEGRAM_WEBHOOK_SECRET = tsec

    if keepalive_enabled is not None:
        enabled_bool = bool(keepalive_enabled)
        await _upsert_setting(db, KEY_KEEPALIVE_ENABLED, "true" if enabled_bool else "false")
        settings.KEEPALIVE_ENABLED = enabled_bool

    if keepalive_interval_seconds is not None:
        interval = int(keepalive_interval_seconds)
        if interval < 30 or interval > 3600:
            raise ValueError("Intervalo do Keep-Alive deve estar entre 30 e 3600 segundos.")
        await _upsert_setting(db, KEY_KEEPALIVE_INTERVAL, str(interval))
        settings.KEEPALIVE_INTERVAL_SECONDS = interval

    if keepalive_ping_public_url is not None:
        ping_pub = bool(keepalive_ping_public_url)
        await _upsert_setting(db, KEY_KEEPALIVE_PING_PUBLIC, "true" if ping_pub else "false")
        settings.KEEPALIVE_PING_PUBLIC_URL = ping_pub

    await db.commit()
    _sync_keepalive_attrs()
    return get_masked_admin_settings()


def get_edenai_allowed_models() -> list[str]:
    """Retorna a lista curada de modelos Eden AI permitidos para o cliente."""
    raw = (settings.EDENAI_ALLOWED_MODELS or "").strip()
    items = [p.strip() for chunk in raw.splitlines() for p in chunk.split(",") if p.strip()]
    if not items:
        return [settings.EDENAI_DEFAULT_MODEL or "openai/gpt-latest"]
    # Preserva ordem sem duplicatas
    return list(dict.fromkeys(items))


async def save_edenai_settings(
    db: AsyncSession,
    *,
    edenai_api_key: str | None = None,
    clear_edenai_api_key: bool = False,
    edenai_default_model: str | None = None,
    edenai_allowed_models: str | None = None,
    edenai_limit_single: int | None = None,
    edenai_limit_duo: int | None = None,
    edenai_limit_fallback_msg: str | None = None,
) -> dict[str, Any]:
    """Salva configurações gerenciadas do provedor Eden AI com criptografia Fernet na chave."""
    if clear_edenai_api_key:
        await _upsert_setting(db, KEY_EDENAI_API_KEY, "")
        settings.EDENAI_API_KEY = None
    elif edenai_api_key is not None and edenai_api_key.strip():
        ekey = edenai_api_key.strip()
        if len(ekey) < 8:
            raise ValueError("Chave Eden AI muito curta.")
        await _upsert_secret(db, KEY_EDENAI_API_KEY, ekey)
        settings.EDENAI_API_KEY = ekey

    if edenai_default_model is not None and edenai_default_model.strip():
        def_m = edenai_default_model.strip()
        if "/" not in def_m:
            raise ValueError("Modelo padrão Eden AI deve usar o formato 'provider/model' (ex: openai/gpt-latest).")
        await _upsert_setting(db, KEY_EDENAI_DEFAULT_MODEL, def_m)
        settings.EDENAI_DEFAULT_MODEL = def_m

    if edenai_allowed_models is not None and edenai_allowed_models.strip():
        parsed = [
            p.strip()
            for chunk in edenai_allowed_models.splitlines()
            for p in chunk.split(",")
            if p.strip()
        ]
        if not parsed:
            raise ValueError("Informe ao menos um modelo na lista curada da Eden AI.")
        for m in parsed:
            if "/" not in m:
                raise ValueError(f"Modelo inválido '{m}'. Use o formato 'provider/model'.")
        normalized = ",".join(dict.fromkeys(parsed))
        await _upsert_setting(db, KEY_EDENAI_ALLOWED_MODELS, normalized)
        settings.EDENAI_ALLOWED_MODELS = normalized

    if edenai_limit_single is not None:
        lim_s = int(edenai_limit_single)
        if lim_s < 1:
            raise ValueError("Limite Eden AI do plano 1 Assistente deve ser >= 1.")
        await _upsert_setting(db, KEY_EDENAI_LIMIT_SINGLE, str(lim_s))
        settings.EDENAI_LIMIT_SINGLE = lim_s

    if edenai_limit_duo is not None:
        lim_d = int(edenai_limit_duo)
        if lim_d < 1:
            raise ValueError("Limite Eden AI do plano 2 Assistentes deve ser >= 1.")
        await _upsert_setting(db, KEY_EDENAI_LIMIT_DUO, str(lim_d))
        settings.EDENAI_LIMIT_DUO = lim_d

    if edenai_limit_fallback_msg is not None and edenai_limit_fallback_msg.strip():
        fb = edenai_limit_fallback_msg.strip()[:500]
        await _upsert_setting(db, KEY_EDENAI_LIMIT_FALLBACK_MSG, fb)
        settings.EDENAI_LIMIT_FALLBACK_MSG = fb

    await db.commit()
    return get_masked_admin_settings()


def get_masked_admin_settings() -> dict[str, Any]:
    """Retorna snapshot seguro das configurações atuais (segredos sempre mascarados)."""
    push_sandbox = _is_sandbox_token(settings.PUSHINPAY_TOKEN, ("pushinpay_token_placeholder",))
    mp_sandbox = _is_sandbox_token(settings.MERCADO_PAGO_ACCESS_TOKEN, ("TEST-0000000000000000",))
    fivesim_sandbox = _is_sandbox_token(settings.FIVESIM_API_KEY, ("fivesim_api_token_here",))

    return {
        "subscription_price_brl": settings.SUBSCRIPTION_PRICE_BRL,
        "subscription_days": settings.SUBSCRIPTION_DAYS,
        "payment_gateway": (settings.PAYMENT_GATEWAY or "pushinpay").lower().strip(),
        "pushinpay_api_url": settings.PUSHINPAY_API_URL,
        "pushinpay_token_masked": mask_secret(settings.PUSHINPAY_TOKEN),
        "pushinpay_sandbox": push_sandbox,
        "pushinpay_webhook_secret_masked": mask_secret(settings.PUSHINPAY_WEBHOOK_SECRET),
        "pushinpay_webhook_secret_set": bool(settings.PUSHINPAY_WEBHOOK_SECRET),
        "mercado_pago_token_masked": mask_secret(settings.MERCADO_PAGO_ACCESS_TOKEN),
        "mercado_pago_sandbox": mp_sandbox,
        "mercado_pago_webhook_secret_masked": mask_secret(settings.MERCADO_PAGO_WEBHOOK_SECRET),
        "mercado_pago_webhook_secret_set": bool(settings.MERCADO_PAGO_WEBHOOK_SECRET),
        "waha_api_url": settings.WAHA_API_URL,
        "waha_api_key_masked": mask_secret(settings.WAHA_API_KEY),
        "waha_api_key_set": bool(settings.WAHA_API_KEY),
        "waha_webhook_secret_masked": mask_secret(settings.WAHA_WEBHOOK_SECRET),
        "waha_webhook_secret_set": bool(settings.WAHA_WEBHOOK_SECRET),
        "fivesim_api_key_masked": mask_secret(settings.FIVESIM_API_KEY),
        "fivesim_sandbox": fivesim_sandbox,
        "fivesim_country": settings.FIVESIM_COUNTRY,
        "fivesim_operator": settings.FIVESIM_OPERATOR,
        "base_public_url": settings.BASE_PUBLIC_URL,
        "admin_telegram_id": settings.ADMIN_TELEGRAM_ID,
        "telegram_mode": settings.TELEGRAM_MODE,
        "telegram_webhook_secret_masked": mask_secret(settings.TELEGRAM_WEBHOOK_SECRET),
        "telegram_webhook_secret_set": bool(settings.TELEGRAM_WEBHOOK_SECRET),
        "keepalive_enabled": settings.KEEPALIVE_ENABLED,
        "keepalive_interval_seconds": settings.KEEPALIVE_INTERVAL_SECONDS,
        "keepalive_ping_public_url": settings.KEEPALIVE_PING_PUBLIC_URL,
        "edenai_api_key_masked": mask_secret(settings.EDENAI_API_KEY),
        "edenai_api_key_set": bool(settings.EDENAI_API_KEY),
        "edenai_default_model": settings.EDENAI_DEFAULT_MODEL,
        "edenai_allowed_models": settings.EDENAI_ALLOWED_MODELS,
        "edenai_allowed_models_list": get_edenai_allowed_models(),
        "edenai_limit_single": settings.EDENAI_LIMIT_SINGLE,
        "edenai_limit_duo": settings.EDENAI_LIMIT_DUO,
        "edenai_limit_fallback_msg": settings.EDENAI_LIMIT_FALLBACK_MSG,
    }
