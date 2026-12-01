import hashlib
import hmac
import secrets
import string
from datetime import UTC, datetime, timedelta
from typing import Any

import bcrypt
import jwt
from cryptography.fernet import Fernet

from app.core.config import settings


# Criptografia simétrica com Fernet para API Keys de LLM
def get_fernet() -> Fernet:
    key = settings.ENCRYPTION_KEY
    if isinstance(key, str):
        key = key.encode("utf-8")
    return Fernet(key)

def encrypt_secret(secret_text: str) -> str:
    """Criptografa texto confidencial (ex: chaves de API) usando Fernet."""
    if not secret_text:
        return ""
    fernet = get_fernet()
    encrypted = fernet.encrypt(secret_text.encode("utf-8"))
    return encrypted.decode("utf-8")

def decrypt_secret(encrypted_text: str) -> str:
    """Descriptografa texto confidencial usando Fernet."""
    if not encrypted_text:
        return ""
    fernet = get_fernet()
    decrypted = fernet.decrypt(encrypted_text.encode("utf-8"))
    return decrypted.decode("utf-8")

# Hashing de Senhas com bcrypt
def hash_password(password: str) -> str:
    """Gera hash seguro bcrypt para a senha."""
    salt = bcrypt.gensalt(rounds=12)
    hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
    return hashed.decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verifica senha em texto puro contra o hash bcrypt."""
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
    except Exception:
        return False


def generate_random_password(length: int = 10) -> str:
    """Gera senha aleatória segura para criação ou redefinição de acesso."""
    chars = string.ascii_letters + string.digits + "!@#$%&*"
    return "".join(secrets.choice(chars) for _ in range(length))

# Tokens JWT
def create_access_token(data: dict[str, Any], expires_delta: timedelta | None = None) -> str:
    """Gera token JWT de acesso de curta duração (padrão 15 min)."""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(UTC) + expires_delta
    else:
        expire = datetime.now(UTC) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "type": "access"})
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt

def create_refresh_token(data: dict[str, Any], expires_delta: timedelta | None = None) -> str:
    """Gera refresh token JWT de longa duração (padrão 7 dias)."""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(UTC) + expires_delta
    else:
        expire = datetime.now(UTC) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire, "type": "refresh"})
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt

def decode_token(token: str) -> dict[str, Any] | None:
    """Decodifica e valida assinatura e expiração de um token JWT."""
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
        return payload
    except jwt.PyJWTError:
        return None

# Validação HMAC-SHA512 para Webhooks WAHA
def verify_waha_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """
    Valida a assinatura HMAC-SHA512 enviada pelo WAHA nos headers do webhook.
    Usa hmac.compare_digest para prevenir ataques de timing.
    """
    if not signature_header or not settings.WAHA_WEBHOOK_SECRET:
        return False

    secret = settings.WAHA_WEBHOOK_SECRET.encode("utf-8")
    computed_signature = hmac.new(secret, raw_body, hashlib.sha512).hexdigest()

    # Alguns provedores enviam sha512=hash ou apenas hash em hex
    received_signature = signature_header
    if received_signature.startswith("sha512="):
        received_signature = received_signature.split("sha512=", 1)[1]

    return hmac.compare_digest(computed_signature.lower(), received_signature.lower())
