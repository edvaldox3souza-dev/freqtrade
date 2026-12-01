import logging
import time
from typing import Any

import httpx

from app.core.config import settings
from app.providers.whatsapp.base import WhatsAppProvider

logger = logging.getLogger("app.providers.whatsapp.waha")


class WAHAProvider(WhatsAppProvider):
    """
    Integração com a API REST do WAHA (WhatsApp HTTP API).
    Suporta criação de sessões multi-tenant, webhook assinado e envio de mensagens.
    """

    def __init__(self, api_url: str | None = None, api_key: str | None = None):
        self.api_url = (api_url or settings.WAHA_API_URL).rstrip("/")
        self.api_key = api_key or settings.WAHA_API_KEY

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        return headers

    async def create_session(self, session_name: str, webhook_url: str) -> dict[str, Any]:
        """Cria ou inicia sessão no WAHA com webhooks configurados."""
        endpoint = f"{self.api_url}/api/sessions"

        # Estrutura oficial WAHA de configuração de webhook por sessão
        payload = {
            "name": session_name,
            "start": True,
            "config": {
                "webhooks": [
                    {
                        "url": webhook_url,
                        "events": ["message", "session.status"],
                        "hmac": {
                            "key": settings.WAHA_WEBHOOK_SECRET
                        }
                    }
                ]
            }
        }

        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                # Verifica se a sessão já existe
                check_res = await client.get(f"{endpoint}/{session_name}", headers=self._headers())
                if check_res.status_code == 200:
                    data = check_res.json()
                    status = data.get("status")
                    if status == "STOPPED":
                        await client.post(f"{endpoint}/{session_name}/start", headers=self._headers())
                    return data

                # Se não existe, cria nova
                res = await client.post(endpoint, json=payload, headers=self._headers())
                if res.status_code in [200, 201]:
                    return res.json()
                logger.warning(f"Resposta inesperada ao criar sessão WAHA: {res.status_code} - {res.text}")
                return {"name": session_name, "status": "STARTING"}
            except Exception as e:
                logger.error(f"Erro ao conectar com WAHA create_session: {e!s}")
                return {"name": session_name, "status": "FAILED", "error": str(e)}

    async def get_session_status(self, session_name: str) -> dict[str, Any]:
        """Consulta o status da sessão no WAHA."""
        endpoint = f"{self.api_url}/api/sessions/{session_name}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.get(endpoint, headers=self._headers())
                if res.status_code == 200:
                    return res.json()
                return {"name": session_name, "status": "STOPPED"}
            except Exception as e:
                logger.warning(f"Erro ao obter status WAHA: {e!s}")
                return {"name": session_name, "status": "UNKNOWN", "error": str(e)}

    async def get_qr_code(self, session_name: str) -> str | None:
        """Obtém imagem do QR Code para autenticação via scan."""
        endpoint = f"{self.api_url}/api/{session_name}/auth/qr"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.get(endpoint, headers=self._headers())
                if res.status_code == 200:
                    # Pode retornar JSON ou imagem binária
                    content_type = res.headers.get("content-type", "")
                    if "application/json" in content_type:
                        val = res.json().get("value")
                        if isinstance(val, str) and val and not val.startswith(("data:", "http")):
                            return f"data:image/png;base64,{val}"
                        return val
                    import base64
                    return f"data:image/png;base64,{base64.b64encode(res.content).decode('utf-8')}"
                return None
            except Exception as e:
                logger.error(f"Erro ao requisitar QR code WAHA: {e!s}")
                return None

    async def request_pairing_code(self, session_name: str, phone_number: str) -> str:
        """
        Requisita o código de pareamento (Pairing Code) de 8 dígitos para conectar
        o WhatsApp sem câmera/QR code.
        """
        clean_phone = "".join(filter(str.isdigit, phone_number))
        endpoint = f"{self.api_url}/api/{session_name}/auth/request-code"
        payload = {"phoneNumber": clean_phone}

        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                res = await client.post(endpoint, json=payload, headers=self._headers())
                if res.status_code == 200:
                    data = res.json()
                    return data.get("code") or data.get("pairingCode") or str(data)
                logger.error(f"Falha ao gerar pairing code: {res.status_code} - {res.text}")
                raise ValueError(f"WAHA retornou erro: {res.text}")
            except Exception as e:
                logger.error(f"Exceção ao solicitar pairing code WAHA: {e!s}")
                raise

    async def send_text_message(self, session_name: str, chat_id: str, text: str) -> dict[str, Any]:
        """Envia mensagem de texto via WAHA."""
        endpoint = f"{self.api_url}/api/sendText"
        payload = {
            "session": session_name,
            "chatId": chat_id,
            "text": text
        }

        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                res = await client.post(endpoint, json=payload, headers=self._headers())
                if res.status_code in [200, 201]:
                    return res.json()
                logger.error(f"Erro ao enviar mensagem WAHA: {res.status_code} - {res.text}")
                return {"success": False, "error": res.text}
            except Exception as e:
                logger.error(f"Exceção ao enviar mensagem WAHA: {e!s}")
                return {"success": False, "error": str(e)}

    async def stop_session(self, session_name: str) -> dict[str, Any]:
        """Encerra uma sessão ativa."""
        endpoint = f"{self.api_url}/api/sessions/{session_name}/stop"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.post(endpoint, headers=self._headers())
                return res.json() if res.status_code == 200 else {"status": "STOPPED"}
            except Exception as e:
                return {"status": "ERROR", "error": str(e)}

    async def start_typing(self, session_name: str, chat_id: str) -> None:
        """Sinaliza 'Digitando...' no WhatsApp via WAHA POST /api/startTyping."""
        endpoint = f"{self.api_url}/api/startTyping"
        payload = {"session": session_name, "chatId": chat_id}
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(endpoint, json=payload, headers=self._headers())
        except Exception as e:
            logger.debug(f"Falha não-bloqueante ao enviar startTyping WAHA: {e!s}")

    async def stop_typing(self, session_name: str, chat_id: str) -> None:
        """Encerra sinalização 'Digitando...' via WAHA POST /api/stopTyping."""
        endpoint = f"{self.api_url}/api/stopTyping"
        payload = {"session": session_name, "chatId": chat_id}
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(endpoint, json=payload, headers=self._headers())
        except Exception as e:
            logger.debug(f"Falha não-bloqueante ao enviar stopTyping WAHA: {e!s}")

    async def check_health(self) -> dict[str, Any]:
        """Verifica conectividade e sessões ativas no gateway WAHA."""
        endpoint = f"{self.api_url}/api/sessions"
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                res = await client.get(endpoint, headers=self._headers())
            latency_ms = round((time.perf_counter() - t0) * 1000, 2)
            if res.status_code == 200:
                sessions = res.json()
                working = sum(1 for s in sessions if s.get("status") == "WORKING") if isinstance(sessions, list) else 0
                total = len(sessions) if isinstance(sessions, list) else 0
                return {
                    "online": True,
                    "latency_ms": latency_ms,
                    "sessions_count": total,
                    "working_count": working,
                    "error": None,
                }
            return {
                "online": False,
                "latency_ms": latency_ms,
                "sessions_count": 0,
                "working_count": 0,
                "error": f"HTTP {res.status_code}",
            }
        except Exception as e:
            latency_ms = round((time.perf_counter() - t0) * 1000, 2)
            return {
                "online": False,
                "latency_ms": latency_ms,
                "sessions_count": 0,
                "working_count": 0,
                "error": str(e),
            }
