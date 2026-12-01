from abc import ABC, abstractmethod
from typing import Any


class WhatsAppProvider(ABC):
    """Interface abstrata para provedores de Gateway WhatsApp (WAHA, Evolution, etc.)."""

    @abstractmethod
    async def create_session(self, session_name: str, webhook_url: str) -> dict[str, Any]:
        """Inicializa ou registra uma nova sessão para o tenant com webhooks configurados."""

    @abstractmethod
    async def get_session_status(self, session_name: str) -> dict[str, Any]:
        """Retorna o status atual da sessão (STOPPED, STARTING, SCAN_QR_CODE, WORKING, etc.)."""

    @abstractmethod
    async def get_qr_code(self, session_name: str) -> str | None:
        """Obtém imagem base64 ou dados do QR Code para conexão."""

    @abstractmethod
    async def request_pairing_code(self, session_name: str, phone_number: str) -> str:
        """Solicita o código de pareamento de 8 dígitos para o número informado."""

    @abstractmethod
    async def send_text_message(self, session_name: str, chat_id: str, text: str) -> dict[str, Any]:
        """Envia mensagem de texto para o destinatário (chat_id, ex: 5511999999999@c.us)."""

    @abstractmethod
    async def stop_session(self, session_name: str) -> dict[str, Any]:
        """Encerra ou pausa a sessão especificada."""

    @abstractmethod
    async def start_typing(self, session_name: str, chat_id: str) -> None:
        """Sinaliza que o bot está digitando no chat especificado."""

    @abstractmethod
    async def stop_typing(self, session_name: str, chat_id: str) -> None:
        """Encerra a sinalização de digitação no chat especificado."""
