import logging
from typing import Any

import httpx

from app.core.config import settings
from app.providers.virtual_number.base import VirtualNumberProvider

logger = logging.getLogger("app.providers.virtual_number.fivesim")


class FiveSimProvider(VirtualNumberProvider):
    """
    Integração oficial com a API do 5sim.net.
    ATENÇÃO: Este serviço é opcional, rotulado como BETA e sujeito a alto risco de banimento
    por parte da Meta/WhatsApp. O número adquirido deve ser vinculado exclusivamente via pairing code no WAHA.
    """

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or settings.FIVESIM_API_KEY
        self.base_url = "https://5sim.net/v1"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json"
        }

    async def buy_number(self, country: str = "brazil", operator: str = "any", product: str = "whatsapp") -> dict[str, Any]:
        """
        Compra um número virtual para ativação do WhatsApp.
        Retorna dicionário contendo 'id' e 'phone'.
        """
        if not self.api_key or self.api_key == "fivesim_api_token_here":
            logger.info("Chave 5sim não configurada ou em modo sandbox: gerando número mock para testes.")
            return {
                "id": "mock_order_998877",
                "phone": "+5511999998877",
                "operator": operator,
                "product": product,
                "price": 2.50,
                "status": "PENDING",
                "expires": "2026-12-31T23:59:59Z",
                "is_mock": True
            }

        endpoint = f"{self.base_url}/user/buy/activation/{country}/{operator}/{product}"
        async with httpx.AsyncClient(timeout=20.0) as client:
            try:
                res = await client.get(endpoint, headers=self._headers())
                res.raise_for_status()
                try:
                    data = res.json()
                except ValueError:
                    raise ValueError(f"Resposta inesperada do 5sim: {res.text[:150]}")
                if not isinstance(data, dict):
                    raise ValueError(f"Resposta inválida do 5sim: {str(data)[:150]}")
                return data
            except httpx.HTTPStatusError as e:
                logger.error(f"Erro na API 5sim buy_number: {e.response.status_code} - {e.response.text}")
                raise ValueError(f"5sim error: {e.response.text}")
            except Exception as e:
                logger.error(f"Exceção inesperada no 5sim buy_number: {e!s}")
                raise

    async def check_order(self, order_id: str) -> dict[str, Any]:
        """Consulta dados da ordem."""
        if str(order_id).startswith("mock_"):
            return {
                "id": order_id,
                "phone": "+5511999998877",
                "status": "RECEIVED",
                "sms": [],
                "is_mock": True
            }

        endpoint = f"{self.base_url}/user/check/{order_id}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                res = await client.get(endpoint, headers=self._headers())
                res.raise_for_status()
                return res.json()
            except Exception as e:
                logger.error(f"Erro ao checar ordem 5sim: {e!s}")
                raise

    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        """Cancela ordem de número virtual."""
        if str(order_id).startswith("mock_"):
            return {"id": order_id, "status": "CANCELED", "is_mock": True}

        endpoint = f"{self.base_url}/user/cancel/{order_id}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                res = await client.get(endpoint, headers=self._headers())
                res.raise_for_status()
                return res.json()
            except Exception as e:
                logger.error(f"Erro ao cancelar ordem 5sim: {e!s}")
                raise
