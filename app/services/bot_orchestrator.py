import asyncio
import logging
from collections import OrderedDict
from typing import Any
from weakref import WeakValueDictionary

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decrypt_secret
from app.models.assistant import AssistantConfig
from app.models.tenant import Tenant
from app.providers.llm import (
    ProviderError,
    ProviderRefusedError,
    get_llm_provider,
)
from app.providers.whatsapp.waha_provider import WAHAProvider
from app.services.plan_service import get_tenant_period_usage, record_edenai_usage

logger = logging.getLogger("app.services.bot_orchestrator")

# Cache LRU limitado de contexto recente em memória por conversa (session:chat_id)
_CONVERSATION_HISTORY: OrderedDict[str, list[dict[str, str]]] = OrderedDict()
_CHAT_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_MAX_HISTORY_MESSAGES = 6
_MAX_CONVERSATION_KEYS = 2000


def _get_chat_lock(history_key: str) -> asyncio.Lock:
    lock = _CHAT_LOCKS.get(history_key)
    if lock is None:
        lock = asyncio.Lock()
        _CHAT_LOCKS[history_key] = lock
    return lock


class BotOrchestrator:
    """
    Orquestrador central de atendimento WhatsApp:
    Valida assinatura do tenant, filtra horários comerciais, preserva memória
    de contexto da conversa, invoca o LLM e envia respostas pelo WAHA.
    """

    def __init__(self, db: AsyncSession):
        self.db = db
        self.waha_provider = WAHAProvider()

    async def handle_waha_event(self, event_type: str, session_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Despacha eventos recebidos pelo webhook do WAHA."""
        if event_type == "session.status":
            return await self._handle_session_status(session_name, payload)
        elif event_type in ["message", "message.any"]:
            return await self._handle_message(session_name, payload)

        logger.info(f"Evento {event_type} ignorado para sessão {session_name}.")
        return {"status": "ignored", "reason": f"unhandled event {event_type}"}

    async def _handle_session_status(self, session_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Atualiza o status da sessão do WAHA no banco."""
        status = payload.get("status") or payload.get("state") or "UNKNOWN"
        me = payload.get("me", {})
        phone_number = me.get("id", "").split("@")[0] if isinstance(me, dict) else None

        query = select(AssistantConfig).where(AssistantConfig.waha_session_name == session_name)
        res = await self.db.execute(query)
        assistant = res.scalar_one_or_none()

        if assistant:
            assistant.waha_status = str(status).upper()
            if phone_number:
                assistant.waha_phone_number = phone_number
            await self.db.commit()
            logger.info(f"Status da sessão {session_name} atualizado para {assistant.waha_status}.")
            return {"status": "updated", "waha_status": assistant.waha_status}

        return {"status": "not_found"}

    async def _handle_message(self, session_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Processa mensagens recebidas do WhatsApp."""
        from_me = payload.get("fromMe", False)
        if from_me:
            # Não responder mensagens enviadas pelo próprio bot para evitar loops infinitos
            return {"status": "skipped", "reason": "from_me"}

        body = (payload.get("body") or "").strip()
        if not body:
            return {"status": "skipped", "reason": "empty_body"}

        # Truncar mensagens muito longas para prevenir estouro de contexto e abuso
        if len(body) > 2000:
            body = body[:2000]

        chat_id = payload.get("from")
        if not chat_id:
            return {"status": "skipped", "reason": "missing_chat_id"}

        # Ignorar mensagens de grupos ou canais (broadcast)
        if "@g.us" in chat_id or "@broadcast" in chat_id:
            return {"status": "skipped", "reason": "group_or_broadcast"}

        # 1. Carrega configuração do assistente
        q_assistant = select(AssistantConfig).where(AssistantConfig.waha_session_name == session_name)
        r_assistant = await self.db.execute(q_assistant)
        assistant = r_assistant.scalar_one_or_none()

        if not assistant:
            logger.warning(f"Sessão {session_name} não encontrada em assistant_configs.")
            return {"status": "error", "reason": "assistant_not_found"}

        if not assistant.is_active:
            logger.info(f"Assistente {assistant.id} ({session_name}) está desativado.")
            return {"status": "skipped", "reason": "assistant_inactive"}

        # 2. Carrega e valida o Tenant
        q_tenant = select(Tenant).where(Tenant.id == assistant.tenant_id)
        r_tenant = await self.db.execute(q_tenant)
        tenant = r_tenant.scalar_one_or_none()

        if not tenant:
            return {"status": "error", "reason": "tenant_not_found"}

        # INVARIANTE CRÍTICO: Verificar se a assinatura do tenant está ativa
        if not tenant.has_active_subscription():
            logger.warning(f"Tentativa de uso para tenant {tenant.id} com assinatura inativa/expirada.")
            return {"status": "rejected", "reason": "subscription_expired"}

        # 3. Validação de horário comercial (usa fuso horário America/Sao_Paulo por padrão)
        if not assistant.is_within_business_hours():
            logger.info(f"Mensagem recebida fora do horário de atendimento para tenant {tenant.id}.")
            if assistant.out_of_hours_message:
                await self.waha_provider.send_text_message(
                    session_name=session_name,
                    chat_id=chat_id,
                    text=assistant.out_of_hours_message
                )
            return {"status": "out_of_hours_replied"}

        provider_name = (assistant.llm_provider or "openai").lower().strip()
        is_edenai = provider_name == "edenai"

        # 4. Credenciais & teto de consumo (Eden AI usa chave da plataforma + limite; BYOK é ilimitado)
        api_key = ""
        if is_edenai:
            usage_info = await get_tenant_period_usage(self.db, tenant)
            if usage_info["limit_reached"]:
                fallback_msg = settings.EDENAI_LIMIT_FALLBACK_MSG
                await self.waha_provider.send_text_message(session_name, chat_id, fallback_msg)
                return {"status": "usage_limit_reached", "usage": usage_info}
            api_key = (settings.EDENAI_API_KEY or "").strip()
        else:
            if assistant.encrypted_api_key:
                try:
                    api_key = decrypt_secret(assistant.encrypted_api_key)
                except Exception as e:
                    logger.error(f"Falha ao descriptografar chave de API para tenant {tenant.id}: {e!s}")

            if not api_key:
                warning_msg = (
                    "Olá! Sou o assistente virtual desta empresa, mas minhas credenciais de inteligência "
                    "artificial ainda não foram configuradas no painel. Por favor, tente novamente em breve."
                )
                await self.waha_provider.send_text_message(session_name, chat_id, warning_msg)
                return {"status": "missing_api_key"}

        # 5. Instancia provedor LLM
        llm = get_llm_provider(
            provider_name=provider_name,
            api_key=api_key,
            model=assistant.llm_model
        )

        # 6. Recupera contexto histórico isolado por (tenant_id, assistant_id, chat_id) sob lock
        history_key = f"{tenant.id}:{assistant.id}:{chat_id}"
        system_prompt = (assistant.system_prompt or "")[:4000]
        chat_lock = _get_chat_lock(history_key)

        ai_reply = ""
        had_provider_error = False
        async with chat_lock:
            conversation_context = list(_CONVERSATION_HISTORY.get(history_key, []))

            # 7. Sinaliza 'Digitando...' e gera resposta da IA com histórico
            await self.waha_provider.start_typing(session_name, chat_id)
            try:
                ai_reply = await llm.generate_response(
                    prompt=body,
                    system_prompt=system_prompt,
                    history=conversation_context,
                    temperature=assistant.temperature,
                    max_tokens=800
                )
            except ProviderRefusedError:
                had_provider_error = True
                ai_reply = "Não consegui responder a essa mensagem no momento."
            except ProviderError as exc:
                had_provider_error = True
                logger.error("Erro do provedor %s para tenant %s: %s", provider_name, tenant.id, exc)
                ai_reply = "Desculpe, ocorreu uma instabilidade temporária ao consultar o modelo de inteligência artificial."
            finally:
                await self.waha_provider.stop_typing(session_name, chat_id)

            # 8. Atualiza histórico apenas se resposta válida e registra consumo Eden AI
            is_fallback_error = (
                had_provider_error
                or ai_reply.startswith("Desculpe, ocorreu uma instabilidade")
                or ai_reply.startswith("Desculpe, não consegui")
            )
            if not is_fallback_error:
                history_list = list(_CONVERSATION_HISTORY.get(history_key, []))
                history_list.append({"role": "user", "content": body})
                history_list.append({"role": "assistant", "content": ai_reply})
                _CONVERSATION_HISTORY[history_key] = history_list[-_MAX_HISTORY_MESSAGES:]
                _CONVERSATION_HISTORY.move_to_end(history_key)
                while len(_CONVERSATION_HISTORY) > _MAX_CONVERSATION_KEYS:
                    _CONVERSATION_HISTORY.popitem(last=False)

                if is_edenai:
                    await record_edenai_usage(
                        self.db,
                        tenant,
                        assistant.id,
                        tokens=getattr(llm, "last_usage_tokens", 0),
                    )
                    await self.db.commit()

        # 9. Envia a resposta de volta ao WhatsApp
        send_res = await self.waha_provider.send_text_message(
            session_name=session_name,
            chat_id=chat_id,
            text=ai_reply
        )

        return {"status": "success", "waha_result": send_res}
