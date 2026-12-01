import logging

import httpx

from app.providers.llm.base import LLMProvider

logger = logging.getLogger("app.providers.llm.openai")


class OpenAIProvider(LLMProvider):
    """Implementação do provedor OpenAI via API assíncrona HTTP."""

    def __init__(self, api_key: str, model: str = "gpt-4o-mini"):
        super().__init__(api_key, model or "gpt-4o-mini")
        self.endpoint = "https://api.openai.com/v1/chat/completions"

    async def generate_response(
        self,
        prompt: str,
        system_prompt: str,
        history: list[dict[str, str]] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 800,
    ) -> str:
        messages = [{"role": "system", "content": system_prompt}]
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": prompt})

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                response = await client.post(self.endpoint, json=payload, headers=headers)
                response.raise_for_status()
                data = response.json()
                return data["choices"][0]["message"]["content"].strip()
            except httpx.HTTPStatusError as e:
                logger.error(f"Erro na API OpenAI: {e.response.status_code} - {e.response.text}")
                return "Desculpe, ocorreu uma instabilidade temporária ao consultar o modelo de inteligência artificial."
            except Exception as e:
                logger.error(f"Exceção inesperada na chamada OpenAI: {e!s}")
                return "Desculpe, não consegui processar sua solicitação no momento."
