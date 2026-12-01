from abc import ABC, abstractmethod
from typing import Any


class PaymentProvider(ABC):
    """Interface abstrata para provedores de pagamento (Mercado Pago, etc.)."""

    @abstractmethod
    async def create_pix_payment(
        self,
        amount: float,
        description: str,
        payer_email: str,
        external_reference: str,
    ) -> dict[str, Any]:
        """Cria cobrança PIX e retorna dados do QR Code e ID do pagamento."""

    @abstractmethod
    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        """Consulta dados e status de um pagamento."""
