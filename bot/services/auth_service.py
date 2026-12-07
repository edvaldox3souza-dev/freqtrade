import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import string
import time
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.models import IPTVAccount, User
from bot.services.settings_service import (
    KEY_ADMIN_WEB_LOGIN,
    KEY_ADMIN_WEB_PASSWORD_HASH,
    get_dynamic_setting,
    set_dynamic_setting,
)

PortalRole = Literal["user", "reseller", "admin"]
_LOGIN_RE = re.compile(r"^[a-z0-9._-]{3,64}$")


def normalize_login(raw_login: str) -> str:
    """Normaliza nome de usuário web (minúsculas, sem @ ou espaços extras)."""
    return (raw_login or "").strip().lstrip("@").lower()


def is_valid_login(raw_login: str) -> bool:
    """Valida formato seguro de login web (3-64 chars: a-z, 0-9, ., _, -)."""
    return bool(_LOGIN_RE.match(normalize_login(raw_login)))


def hash_password(password: str) -> str:
    """Gera hash criptográfico scrypt com salt aleatório de 16 bytes."""
    salt = os.urandom(16)
    n, r, p = 16384, 8, 1
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str | None) -> bool:
    """Verifica senha em tempo constante contra hash scrypt armazenado."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    computed = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected)
    )
    return hmac.compare_digest(computed, expected)


_EPHEMERAL_SESSION_SECRET = secrets.token_bytes(32)


def _session_secret() -> bytes:
    explicit = (settings.WEB_SESSION_SECRET or settings.TELEGRAM_WEBHOOK_SECRET or "").strip()
    if explicit:
        return hashlib.sha256(explicit.encode("utf-8")).digest()
    bot_tok = (settings.TELEGRAM_BOT_TOKEN or "").strip()
    if bot_tok:
        return hashlib.sha256(f"brazil-iptv-web:{bot_tok}".encode("utf-8")).digest()
    return _EPHEMERAL_SESSION_SECRET


def sign_session_token(user_id: int, role: PortalRole, ttl_seconds: int = 86400 * 7) -> str:
    """Emite token de sessão assinado via HMAC-SHA256 para o portal web."""
    payload = {
        "uid": int(user_id),
        "role": role,
        "exp": int(time.time()) + int(ttl_seconds),
    }
    raw_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    sig = hmac.new(_session_secret(), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw_b64}.{sig}"


def verify_session_token(token: str | None) -> tuple[int, PortalRole] | None:
    """Valida assinatura e expiração do token de sessão do portal web."""
    if not token or "." not in token:
        return None
    raw_b64, sig = token.rsplit(".", 1)
    expected_sig = hmac.new(_session_secret(), raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        padded = raw_b64 + "=" * (-len(raw_b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        uid = int(data["uid"])
        role = str(data["role"])
        exp = int(data["exp"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    if exp < int(time.time()) or role not in ("user", "reseller", "admin"):
        return None
    return uid, role  # type: ignore[return-value]


def _const_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def authenticate_admin_web(raw_login: str, raw_password: str) -> tuple[bool, str]:
    """Autentica administrador de forma síncrona usando .env ou padrão admin/admin."""
    configured_login = normalize_login(settings.ADMIN_WEB_LOGIN or "admin")
    configured_pass = (settings.ADMIN_WEB_PASSWORD or "").strip() or "admin"
    provided_login = normalize_login(raw_login)
    if not provided_login or not raw_password:
        return False, "Informe login e senha de administrador."
    login_ok = _const_eq(provided_login, configured_login)
    pass_ok = _const_eq(raw_password, configured_pass)
    if not (login_ok and pass_ok):
        return False, "Credenciais de administrador inválidas."
    return True, "Administrador autenticado."


async def authenticate_admin_web_async(
    session: AsyncSession,
    raw_login: str,
    raw_password: str,
) -> tuple[bool, str, bool]:
    """
    Autentica o administrador no Painel Web (/admin).
    Ordem de precedência:
    1) Hash salvo no banco (BotSetting: admin_web_password_hash)
    2) ADMIN_WEB_PASSWORD no .env (se definida)
    3) Padrão inicial: login='admin', senha='admin' (retorna using_default=True)
    """
    provided_login = normalize_login(raw_login)
    if not provided_login or not raw_password:
        return False, "Informe login e senha de administrador.", False

    db_login = await get_dynamic_setting(
        session, KEY_ADMIN_WEB_LOGIN, settings.ADMIN_WEB_LOGIN or "admin"
    )
    configured_login = normalize_login(db_login) or "admin"
    if not _const_eq(provided_login, configured_login):
        return False, "Credenciais de administrador inválidas.", False

    db_hash = await get_dynamic_setting(session, KEY_ADMIN_WEB_PASSWORD_HASH, "")
    if db_hash:
        if not verify_password(raw_password, db_hash):
            return False, "Credenciais de administrador inválidas.", False
        return True, "Administrador autenticado.", False

    env_pass = (settings.ADMIN_WEB_PASSWORD or "").strip()
    if env_pass:
        if not _const_eq(raw_password, env_pass):
            return False, "Credenciais de administrador inválidas.", False
        return True, "Administrador autenticado.", False

    if not _const_eq(raw_password, "admin"):
        return False, "Credenciais de administrador inválidas.", False
    return True, "Administrador autenticado (usando senha padrão).", True


async def change_admin_web_credentials(
    session: AsyncSession,
    current_password: str,
    new_password: str,
    new_login: str | None = None,
) -> tuple[bool, str]:
    """Valida a senha atual do admin e grava novo hash scrypt no banco."""
    db_login = await get_dynamic_setting(
        session, KEY_ADMIN_WEB_LOGIN, settings.ADMIN_WEB_LOGIN or "admin"
    )
    ok, msg, _ = await authenticate_admin_web_async(session, db_login, current_password)
    if not ok:
        return False, "Senha atual do administrador incorreta."
    if len(new_password) < 6 or len(new_password) > 128:
        return False, "A nova senha deve ter entre 6 e 128 caracteres."

    if new_login is not None and new_login.strip():
        norm_new = normalize_login(new_login)
        if not is_valid_login(norm_new):
            return False, "Login inválido (3-64 chars: letras, números, ., _, -)."
        await set_dynamic_setting(session, KEY_ADMIN_WEB_LOGIN, norm_new)

    await set_dynamic_setting(session, KEY_ADMIN_WEB_PASSWORD_HASH, hash_password(new_password))
    return True, "Senha do administrador atualizada com sucesso."


async def set_user_web_credentials(
    session: AsyncSession,
    user: User,
    raw_login: str,
    raw_password: str,
) -> tuple[bool, str]:
    """Define ou atualiza login e senha web para um usuário Telegram existente."""
    norm_login = normalize_login(raw_login)
    if not _LOGIN_RE.match(norm_login):
        return (
            False,
            "Login inválido. Use de 3 a 64 caracteres (letras, números, ponto, hífen ou _).",
        )
    if len(raw_password) < 6 or len(raw_password) > 128:
        return False, "A senha deve ter entre 6 e 128 caracteres."

    conflict = (
        await session.execute(select(User).where(User.web_login == norm_login, User.id != user.id))
    ).scalar_one_or_none()
    if conflict is not None:
        return False, "Este login já está em uso por outra conta. Escolha outro."

    user.web_login = norm_login
    user.web_password_hash = hash_password(raw_password)
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        return False, "Este login já está em uso por outra conta. Escolha outro."
    await session.refresh(user)
    return True, norm_login


async def authenticate_portal_user(
    session: AsyncSession,
    portal_type: PortalRole,
    raw_login: str,
    raw_password: str,
) -> tuple[bool, str, User | None]:
    """
    Autentica usuário no portal web separando estritamente:
    - 'user': login web do usuário OU credencial IPTV ativa (iptv_accounts.username/password)
    - 'reseller': exclusivamente login web com permissão de revendedor (is_reseller ou créditos > 0)
    """
    clean_raw = (raw_login or "").strip()
    norm_login = normalize_login(clean_raw)
    if not clean_raw or not raw_password:
        return False, "Preencha usuário e senha.", None

    user = (
        await session.execute(select(User).where(User.web_login == norm_login))
    ).scalar_one_or_none()

    if portal_type == "reseller":
        if user is None or not verify_password(raw_password, user.web_password_hash):
            return False, "Usuário ou senha de revendedor inválidos.", None
        if user.is_blocked:
            return False, "Esta conta está bloqueada. Procure o suporte.", None
        if not user.is_reseller and user.reseller_credits <= 0:
            return (
                False,
                "Esta conta é de Usuário Comum e ainda não está habilitada como Revendedor.",
                None,
            )
        return True, "Autenticado como Revendedor.", user

    # Portal Usuário Comum: 1) credencial web própria
    if user is not None and verify_password(raw_password, user.web_password_hash):
        if user.is_blocked:
            return False, "Esta conta está bloqueada. Procure o suporte.", None
        return True, "Autenticado com login web.", user

    # Portal Usuário Comum: 2) fallback com login/senha apenas de conta IPTV pessoal
    # (exclui clientes gerados por revendedor: client_label preenchido sem assigned_order_id)
    accounts = (
        (
            await session.execute(
                select(IPTVAccount)
                .where(
                    IPTVAccount.username == clean_raw,
                    IPTVAccount.is_used.is_(True),
                    (
                        IPTVAccount.client_label.is_(None)
                        | IPTVAccount.assigned_order_id.is_not(None)
                    ),
                )
                .order_by(IPTVAccount.id.desc())
            )
        )
        .scalars()
        .all()
    )
    now_utc = datetime.now(UTC)
    for acc in accounts:
        if acc.expires_at is not None:
            exp = (
                acc.expires_at.replace(tzinfo=UTC)
                if acc.expires_at.tzinfo is None
                else acc.expires_at
            )
            if exp <= now_utc:
                continue
        if _const_eq(raw_password, acc.password) and acc.assigned_user_id:
            owner = (
                await session.execute(select(User).where(User.id == acc.assigned_user_id))
            ).scalar_one_or_none()
            if owner and not owner.is_blocked:
                return True, "Autenticado com credenciais do acesso IPTV.", owner

    return False, "Usuário ou senha inválidos.", None


_ALNUM_CHARS = string.ascii_letters + string.digits


async def generate_reseller_web_credentials(session: AsyncSession, user: User) -> tuple[str, str]:
    """Gera login único compatível com o WebPainel e senha provisória segura."""
    raw_base = normalize_login(user.username or "")
    sanitized = re.sub(r"[^a-z0-9._-]", "", raw_base)[:40]
    if len(sanitized) < 3:
        sanitized = f"revenda_{user.telegram_id}"

    candidate = sanitized
    for attempt in range(8):
        existing_id = (
            await session.execute(select(User.id).where(User.web_login == candidate))
        ).scalar_one_or_none()
        if existing_id is None or existing_id == user.id:
            break
        suffix = f"_{user.telegram_id}" if attempt == 0 else f"_{secrets.randbelow(9000) + 1000}"
        candidate = f"{sanitized[: 64 - len(suffix)]}{suffix}"

    password = "".join(secrets.choice(_ALNUM_CHARS) for _ in range(10))
    return candidate, password
