from abc import ABC, abstractmethod


class LLMProvider(ABC):
    """Interface abstrata para provedores de Modelos de Linguagem (LLM)."""

    def __init__(self, api_key: str, model: str = ""):
        self.api_key = api_key
        self.model = model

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
