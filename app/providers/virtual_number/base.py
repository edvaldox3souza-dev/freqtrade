from abc import ABC, abstractmethod
from typing import Any


class VirtualNumberProvider(ABC):
    """Interface abstrata para compra e gerenciamento de números virtuais temporários."""

    @abstractmethod
    async def buy_number(self, country: str = "brazil", operator: str = "any", product: str = "whatsapp") -> dict[str, Any]:
        """Adquire um número temporário."""

    @abstractmethod
    async def check_order(self, order_id: str) -> dict[str, Any]:
        """Verifica o status da ordem e número atribuído."""

    @abstractmethod
    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        """Cancela a ordem caso o número não tenha sido utilizado."""
