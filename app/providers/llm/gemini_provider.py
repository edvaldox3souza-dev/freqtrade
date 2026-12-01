import logging

import httpx

from app.providers.llm.base import LLMProvider

logger = logging.getLogger("app.providers.llm.gemini")


class GeminiProvider(LLMProvider):
    """Implementação do provedor Google Gemini via REST API."""

    def __init__(self, api_key: str, model: str = "gemini-1.5-flash"):
        super().__init__(api_key, model or "gemini-1.5-flash")

    async def generate_response(
        self,
        prompt: str,
        system_prompt: str,
        history: list[dict[str, str]] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 800,
    ) -> str:
        # Endpoint oficial da API do Gemini
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"

        contents = []
        if history:
            for item in history:
                role = "model" if item.get("role") in ["assistant", "model"] else "user"
                contents.append({
                    "role": role,
                    "parts": [{"text": item.get("content", "")}]
                })

        contents.append({
            "role": "user",
            "parts": [{"text": prompt}]
        })

        payload = {
            "contents": contents,
            "systemInstruction": {
                "parts": [{"text": system_prompt}]
            },
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens
            }
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                response = await client.post(endpoint, json=payload)
                response.raise_for_status()
                data = response.json()
                candidate = data.get("candidates", [])[0]
                text = candidate.get("content", {}).get("parts", [])[0].get("text", "")
                return text.strip()
            except httpx.HTTPStatusError as e:
                logger.error(f"Erro na API Gemini: {e.response.status_code} - {e.response.text}")
                return "Desculpe, ocorreu uma instabilidade temporária ao consultar o modelo de inteligência artificial."
            except Exception as e:
                logger.error(f"Exceção inesperada na chamada Gemini: {e!s}")
                return "Desculpe, não consegui processar sua solicitação no momento."
