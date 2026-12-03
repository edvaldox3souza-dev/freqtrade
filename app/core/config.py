
import os

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Servidor
    ENVIRONMENT: str = "development"
    DEBUG: bool = True
    PORT: int = 8000
    HOST: str = "0.0.0.0"
    BASE_PUBLIC_URL: str = "http://localhost:8000"

    # Banco de Dados
    DATABASE_URL: str = "sqlite+aiosqlite:///./data.db"

    # Segurança & JWT
    JWT_SECRET: str = "super_secret_jwt_key_change_in_production_min_32_chars_123456"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    ENCRYPTION_KEY: str = "kiIGr6zPZS7CpRF5SzFI2rcs228h8dSiDXgacUK6U9k="
    WAHA_WEBHOOK_SECRET: str = "waha_super_secret_hmac_sha512_key_xyz"

    # Telegram
    TELEGRAM_BOT_TOKEN: str = "123456789:AAFakeTelegramBotTokenForTestingOnlyXYZ"
    TELEGRAM_WEBHOOK_SECRET: str | None = "telegram_secret_token_guard_12345"
    TELEGRAM_MODE: str = "polling"  # "polling" (recomendado em dev/local) ou "webhook" (produção)

    # Gateway de Pagamento Selecionado ("pushinpay" ou "mercadopago")
    PAYMENT_GATEWAY: str = "pushinpay"

    # PushinPay PIX (https://app.theneo.io/pushinpay/pix/pix/criar-pix)
    PUSHINPAY_TOKEN: str = "pushinpay_token_placeholder_xyz"
    PUSHINPAY_API_URL: str = "https://api.pushinpay.com.br"
    PUSHINPAY_WEBHOOK_SECRET: str | None = "pushinpay_webhook_secret_guard_123"

    # Mercado Pago (Fallback/Alternativa)
    MERCADO_PAGO_ACCESS_TOKEN: str = "TEST-0000000000000000-000000-00000000000000000000000000000000-000000000"
    MERCADO_PAGO_WEBHOOK_SECRET: str | None = "mp_webhook_secret_sandbox"

    # WAHA Gateway
    WAHA_API_URL: str = "http://localhost:3000"
    WAHA_API_KEY: str | None = "waha_api_key_secret_123"

    # 5sim.net
    FIVESIM_API_KEY: str | None = None
    FIVESIM_COUNTRY: str = "brazil"
    FIVESIM_OPERATOR: str = "any"

    # Eden AI (Provedor gerenciado pela plataforma)
    EDENAI_API_KEY: str | None = None
    EDENAI_DEFAULT_MODEL: str = "openai/gpt-latest"
    EDENAI_ALLOWED_MODELS: str = "openai/gpt-latest,anthropic/claude-sonnet-latest,vertex/gemini-flash-latest"
    EDENAI_LIMIT_SINGLE: int = 500
    EDENAI_LIMIT_DUO: int = 1500
    EDENAI_LIMIT_FALLBACK_MSG: str = (
        "No momento não consigo responder por conta do limite mensal de mensagens deste assistente. "
        "Em breve retornaremos!"
    )

    # Assinatura
    SUBSCRIPTION_PRICE_BRL: float = 49.90
    SUBSCRIPTION_DAYS: int = 30

    # Administrador Master
    ADMIN_TELEGRAM_ID: int = 1560345442
    ADMIN_EMAIL: str = "admin@zapflow.ai"
    ADMIN_PASSWORD: str = "adminZapFlow2026!"

    # Supabase (Banco de Dados, Auth, Storage)
    SUPABASE_URL: str | None = None
    SUPABASE_PUBLISHABLE_KEY: str | None = None
    SUPABASE_SECRET_KEY: str | None = None
    SUPABASE_JWKS_URL: str | None = None

    # Keep-Alive & Confiabilidade (SRE)
    KEEPALIVE_ENABLED: bool = True
    KEEPALIVE_INTERVAL_SECONDS: int = 180
    KEEPALIVE_PING_PUBLIC_URL: bool = True

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    @model_validator(mode="after")
    def _apply_cloud_defaults(self) -> "Settings":
        """Usa RENDER_EXTERNAL_URL no Render quando BASE_PUBLIC_URL não foi sobrescrita."""
        render_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
        if render_url and (not self.BASE_PUBLIC_URL or self.BASE_PUBLIC_URL == "http://localhost:8000"):
            self.BASE_PUBLIC_URL = render_url
        if self.SUPABASE_URL and not self.SUPABASE_JWKS_URL:
            self.SUPABASE_JWKS_URL = f"{self.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
        return self


settings = Settings()
