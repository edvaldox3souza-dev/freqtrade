from app.providers.llm.base import LLMProvider
from app.providers.llm.gemini_provider import GeminiProvider
from app.providers.llm.openai_provider import OpenAIProvider


def get_llm_provider(provider_name: str, api_key: str, model: str | None = None) -> LLMProvider:
    """Factory para instanciar o provedor de LLM adequado."""
    normalized = (provider_name or "").lower().strip()
    if normalized == "gemini":
        return GeminiProvider(api_key=api_key, model=model or "gemini-1.5-flash")
    # Padrão OpenAI
    return OpenAIProvider(api_key=api_key, model=model or "gpt-4o-mini")


__all__ = ["GeminiProvider", "LLMProvider", "OpenAIProvider", "get_llm_provider"]
