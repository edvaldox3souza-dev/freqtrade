import logging
from typing import Any

import httpx

from app.core.config import settings
from app.providers.payment.base import PaymentProvider

logger = logging.getLogger("app.providers.payment.mercadopago")


class MercadoPagoProvider(PaymentProvider):
    """
    Integração oficial com a API do Mercado Pago para pagamentos via PIX.
    Suporta Sandbox e Produção.
    """

    def __init__(self, access_token: str | None = None):
        self.access_token = access_token or settings.MERCADO_PAGO_ACCESS_TOKEN
        self.base_url = "https://api.mercadopago.com/v1"

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key
        return headers

    async def create_pix_payment(
        self,
        amount: float,
        description: str,
        payer_email: str,
        external_reference: str,
    ) -> dict[str, Any]:
        """Cria uma cobrança PIX via Mercado Pago."""
        # Se estiver em modo teste com token de exemplo sem internet externa
        if self.access_token.startswith("TEST-0000000000000000"):
            logger.info("Mercado Pago com token de exemplo: gerando cobrança PIX simulada para testes.")
            return {
                "id": f"mp_sim_{external_reference}",
                "status": "pending",
                "status_detail": "waiting_transfer",
                "transaction_amount": amount,
                "external_reference": external_reference,
                "point_of_interaction": {
                    "transaction_data": {
                        "qr_code": f"00020126580014BR.GOV.BCB.PIX0136{external_reference}5204000053039865405{amount:.2f}5802BR5915AI_ASSISTANT6009SAO_PAULO62070503***6304E1D2",
                        "qr_code_base64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                    }
                }
            }

        endpoint = f"{self.base_url}/payments"
        payload = {
            "transaction_amount": float(amount),
            "description": description,
            "payment_method_id": "pix",
            "payer": {
                "email": payer_email or "cliente@example.com"
            },
            "external_reference": external_reference,
            "notification_url": f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/mercadopago"
        }

        async with httpx.AsyncClient(timeout=20.0) as client:
            try:
                res = await client.post(endpoint, json=payload, headers=self._headers(idempotency_key=external_reference))
                res.raise_for_status()
                return res.json()
            except httpx.HTTPStatusError as e:
                logger.error(f"Erro Mercado Pago create_pix_payment: {e.response.status_code} - {e.response.text}")
                raise ValueError(f"Mercado Pago error: {e.response.text}")
            except Exception as e:
                logger.error(f"Exceção Mercado Pago create_pix_payment: {e!s}")
                raise

    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        """Consulta os dados do pagamento por ID."""
        if str(payment_id).startswith("mp_sim_"):
            return {
                "id": payment_id,
                "status": "approved",
                "external_reference": str(payment_id).replace("mp_sim_", "")
            }

        endpoint = f"{self.base_url}/payments/{payment_id}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                res = await client.get(endpoint, headers=self._headers())
                res.raise_for_status()
                return res.json()
            except Exception as e:
                logger.error(f"Erro ao buscar pagamento {payment_id} no Mercado Pago: {e!s}")
                raise
