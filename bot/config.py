from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Configurações do Brazil IPTV Bot carregadas do arquivo .env."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    TELEGRAM_BOT_TOKEN: str = ""
    BOT_USERNAME: str = "BrazilIPTVBot"
    BOT_NAME: str = "Brazil IPTV Bot"
    ADMIN_TELEGRAM_ID: int = 0

    # Modo e Servidor Web (Fly.io / Render Web Service)
    PORT: int = 8000
    HOST: str = "0.0.0.0"  # noqa: S104
    TELEGRAM_MODE: str = "auto"  # auto | webhook | polling
    WEBHOOK_BASE_URL: str = ""
    FLY_APP_NAME: str = ""
    RENDER_EXTERNAL_URL: str = ""
    WEBSITE_URL: str = ""
    TELEGRAM_WEBHOOK_SECRET: str = ""
    WEB_SESSION_SECRET: str = ""
    ADMIN_WEB_LOGIN: str = "admin"
    ADMIN_WEB_PASSWORD: str = ""
    APK_DOWNLOAD_URL: str = ""
    APP_VERSION_CODE: int = 6
    APP_VERSION_NAME: str = "2.4.0"

    DATABASE_URL: str = f"sqlite+aiosqlite:///{(BASE_DIR / 'brazil_iptv.db').as_posix()}"
    DB_SCHEMA: str = "brazil_iptv"

    # Dispatcharr (servidor principal de canais, filmes e séries)
    DISPATCHARR_ENABLED: bool = False
    DISPATCHARR_URL: str = "https://dispatcharr.go.altare.global"
    DISPATCHARR_API_KEY: str = ""

    # Xtream Codes Admin API externa (opcional)
    XTREAM_ADMIN_URL: str = ""
    XTREAM_DEFAULT_BOUQUET: str = "[]"

    PIX_KEY: str = ""
    PIX_RECEIVER_NAME: str = "Brazil IPTV"
    PIX_CITY: str = "SAO PAULO"

    PUSHINPAY_TOKEN: str = ""
    PUSHINPAY_API_URL: str = "https://api.pushinpay.com.br"

    SUPPORT_USERNAME: str = "@suporte"
    DROP_PENDING_UPDATES: bool = False
    THROTTLE_RATE_SECONDS: float = 0.6
    TRIAL_CHECK_INTERVAL_SECONDS: int = 60

    # Keep-Alive anti-hibernação (Render Free 15 min idle window)
    KEEPALIVE_ENABLED: bool = True
    KEEPALIVE_INTERVAL_SECONDS: int = 180
    KEEPALIVE_PING_PUBLIC_URL: bool = True

    def effective_webhook_base_url(self) -> str:
        """Retorna URL pública base para webhook (WEBHOOK_BASE_URL, FLY_APP_NAME ou RENDER)."""
        raw = (self.WEBHOOK_BASE_URL or self.RENDER_EXTERNAL_URL or "").strip().rstrip("/")
        if raw.startswith(("https://", "http://")):
            return raw
        fly_app = (self.FLY_APP_NAME or "").strip()
        if fly_app:
            return f"https://{fly_app}.fly.dev"
        return ""

    def effective_website_url(self) -> str:
        """Retorna URL pública do Website (WEBSITE_URL, base do webhook ou URL padrão)."""
        raw = (self.WEBSITE_URL or self.effective_webhook_base_url() or "").strip().rstrip("/")
        if raw.startswith(("https://", "http://")):
            return raw
        return "https://brazil-iptv-bot.fly.dev"

    def effective_mode(self) -> str:
        """Resolve modo efetivo: webhook quando há URL pública configurada, senão polling."""
        mode = (self.TELEGRAM_MODE or "auto").strip().lower()
        if mode in ("webhook", "polling"):
            return mode
        return "webhook" if self.effective_webhook_base_url() else "polling"


settings = Settings()
