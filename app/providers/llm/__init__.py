from app.core.config import settings
from app.providers.llm.base import (
    LLMProvider,
    ProviderConfigError,
    ProviderError,
    ProviderOutOfCreditError,
    ProviderRateLimitError,
    ProviderRefusedError,
    ProviderUnavailableError,
)
from app.providers.llm.edenai_provider import EdenAIProvider
from app.providers.llm.gemini_provider import GeminiProvider
from app.providers.llm.openai_provider import OpenAIProvider


def get_llm_provider(provider_name: str, api_key: str | None = None, model: str | None = None) -> LLMProvider:
    """Factory para instanciar o provedor de LLM adequado (OpenAI, Gemini ou Eden AI)."""
    normalized = (provider_name or "").lower().strip()
    if normalized == "gemini":
        return GeminiProvider(api_key=api_key or "", model=model or "gemini-1.5-flash")
    if normalized == "edenai":
        return EdenAIProvider(
            api_key=api_key or settings.EDENAI_API_KEY or "",
            model=model or settings.EDENAI_DEFAULT_MODEL,
        )
    # Padrão OpenAI (BYOK)
    return OpenAIProvider(api_key=api_key or "", model=model or "gpt-4o-mini")


__all__ = [
    "EdenAIProvider",
    "GeminiProvider",
    "LLMProvider",
    "OpenAIProvider",
    "ProviderConfigError",
    "ProviderError",
    "ProviderOutOfCreditError",
    "ProviderRateLimitError",
    "ProviderRefusedError",
    "ProviderUnavailableError",
    "get_llm_provider",
]
