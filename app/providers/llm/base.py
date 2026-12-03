from abc import ABC, abstractmethod


class ProviderError(Exception):
    """Erro genérico em provedor de LLM."""


class ProviderConfigError(ProviderError):
    """Chave de API inválida, expirada ou ausente (HTTP 401)."""


class ProviderOutOfCreditError(ProviderError):
    """Saldo/créditos esgotados na conta do provedor (HTTP 402)."""


class ProviderRefusedError(ProviderError):
    """Conteúdo bloqueado por compliance/guardrails do provedor (HTTP 403)."""


class ProviderRateLimitError(ProviderError):
    """Limite de taxa excedido no provedor (HTTP 429)."""


class ProviderUnavailableError(ProviderError):
    """Provedor temporariamente indisponível (HTTP 5xx ou falha de rede)."""


class LLMProvider(ABC):
    """Interface abstrata para provedores de Modelos de Linguagem (LLM)."""

    def __init__(self, api_key: str, model: str = ""):
        self.api_key = api_key
        self.model = model
        self.last_usage_tokens: int = 0

    @abstractmethod
    async def generate_response(
        self,
        prompt: str,
        system_prompt: str,
        history: list[dict[str, str]] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 800,
    ) -> str:
        """Gera resposta baseada no prompt, prompt de sistema, histórico e limites de tokens."""
