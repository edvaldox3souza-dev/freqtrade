import logging
from typing import Any

import httpx

from app.core.config import settings
from app.providers.payment.base import PaymentProvider

logger = logging.getLogger("app.providers.payment.pushinpay")


class PushinPayProvider(PaymentProvider):
    """
    Integração oficial com a API da PushinPay (https://app.theneo.io/pushinpay/pix/pix/criar-pix).
    Opera valores estritamente em CENTAVOS (inteiros) e implementa criação de cobranças PIX Cash-In
    e consulta pontual de transação via GET /api/transaction/{id}.
    """

    def __init__(self, token: str | None = None, api_url: str | None = None):
        self.token = token or settings.PUSHINPAY_TOKEN
        self.base_url = (api_url or settings.PUSHINPAY_API_URL).rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def create_pix_payment(
        self,
        amount: float,
        description: str,
        payer_email: str,
        external_reference: str,
    ) -> dict[str, Any]:
        """
        Cria cobrança PIX via PushinPay POST /api/pix/cashIn.
        ATENÇÃO: O parâmetro `value` deve ser enviado em CENTAVOS (ex: R$ 49,90 = 4990).
        """
        # Converte o valor em reais para centavos
        value_in_cents = int(round(amount * 100))
        if value_in_cents < 50:
            value_in_cents = 50  # Valor mínimo permitido pela PushinPay (R$ 0,50)

        webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/pushinpay"
        if settings.PUSHINPAY_WEBHOOK_SECRET:
            webhook_url = f"{webhook_url}?secret={settings.PUSHINPAY_WEBHOOK_SECRET}"

        # Simulação para testes e sandbox local sem token real configurado
        if not self.token or self.token.startswith("pushinpay_token_placeholder"):
            logger.info("PushinPay em modo simulação/sandbox: gerando cobrança PIX simulada.")
            return {
                "id": f"pip_sim_{external_reference}",
                "status": "created",
                "value": value_in_cents,
                "webhook_url": webhook_url,
                "qr_code": f"00020126580014BR.GOV.BCB.PIX0136{external_reference}5204000053039865405{amount:.2f}5802BR5915PUSHINPAY6009SAO_PAULO62070503***6304E1D2",
                "qr_code_base64": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                "split_rules": [],
                "external_reference": external_reference
            }

        endpoint = f"{self.base_url}/api/pix/cashIn"
        payload = {
            "value": value_in_cents,
            "webhook_url": webhook_url,
            "split_rules": []
        }

        async with httpx.AsyncClient(timeout=20.0) as client:
            try:
                res = await client.post(endpoint, json=payload, headers=self._headers())
                res.raise_for_status()
                data = res.json()
                data["external_reference"] = external_reference
                return data
            except httpx.HTTPStatusError as e:
                logger.error(f"Erro na API PushinPay create_pix_payment: {e.response.status_code} - {e.response.text}")
                raise ValueError(f"PushinPay error: {e.response.text}")
            except Exception as e:
                logger.error(f"Exceção na chamada PushinPay create_pix_payment: {e!s}")
                raise

    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        """
        Consulta os dados da transação por ID via GET /api/transactions/{id}.
        AVISO PUSHINPAY: Consultas contínuas/automatizadas (polling) são proibidas e podem
        bloquear a conta. Use apenas para validação sob demanda do usuário ou confirmação de webhook.
        """
        clean_id = str(payment_id).strip()
        if clean_id.startswith("pip_sim_"):
            return {
                "id": clean_id,
                "status": "paid",
                "value": None,
                "external_reference": clean_id.replace("pip_sim_", ""),
            }

        endpoint = f"{self.base_url}/api/transactions/{clean_id}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                res = await client.get(endpoint, headers=self._headers())
                res.raise_for_status()
                return res.json()
            except httpx.HTTPStatusError as e:
                logger.error(
                    f"Erro ao buscar transação {clean_id} na PushinPay: {e.response.status_code} - {e.response.text}"
                )
                if e.response.status_code == 404:
                    raise ValueError("Transação PIX não encontrada ou expirada na PushinPay.") from e
                raise
            except Exception as e:
                logger.error(f"Erro ao buscar transação {clean_id} na PushinPay: {e!s}")
                raise
