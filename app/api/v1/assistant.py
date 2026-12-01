from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_tenant, require_active_subscription
from app.core.config import settings
from app.core.database import get_db
from app.core.security import encrypt_secret
from app.models.assistant import AssistantConfig
from app.models.tenant import Tenant
from app.providers.whatsapp.waha_provider import WAHAProvider
from app.schemas.assistant import (
    AssistantConfigResponse,
    AssistantConfigUpdate,
    PairingCodeRequest,
    PairingCodeResponse,
)

router = APIRouter(prefix="/assistant", tags=["Assistente & WhatsApp"])


def map_assistant_to_response(assistant: AssistantConfig) -> AssistantConfigResponse:
    return AssistantConfigResponse(
        id=assistant.id,
        tenant_id=assistant.tenant_id,
        bot_name=assistant.bot_name,
        system_prompt=assistant.system_prompt,
        llm_provider=assistant.llm_provider,
        llm_model=assistant.llm_model,
        has_custom_api_key=bool(assistant.encrypted_api_key),
        temperature=assistant.temperature,
        business_hours_enabled=assistant.business_hours_enabled,
        business_hours_start=assistant.business_hours_start,
        business_hours_end=assistant.business_hours_end,
        out_of_hours_message=assistant.out_of_hours_message,
        waha_session_name=assistant.waha_session_name,
        waha_status=assistant.waha_status,
        waha_phone_number=assistant.waha_phone_number,
        virtual_number_order_id=assistant.virtual_number_order_id,
        updated_at=assistant.updated_at
    )


@router.get("", response_model=AssistantConfigResponse)
async def get_assistant_config(
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db)
):
    """Consulta a configuração do assistente de IA do tenant."""
    query = select(AssistantConfig).where(AssistantConfig.tenant_id == tenant.id)
    res = await db.execute(query)
    assistant = res.scalar_one_or_none()

    if not assistant:
        # Se não existir, inicializa
        assistant = AssistantConfig(
            tenant_id=tenant.id,
            bot_name="Assistente WhatsApp",
            waha_session_name=f"tenant_{tenant.id.replace('-', '')[:16]}",
            waha_status="STOPPED"
        )
        db.add(assistant)
        await db.commit()
        await db.refresh(assistant)

    return map_assistant_to_response(assistant)


@router.put("", response_model=AssistantConfigResponse)
async def update_assistant_config(
    body: AssistantConfigUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db)
):
    """Atualiza as configurações do assistente (prompt, horários, chave LLM com Fernet)."""
    query = select(AssistantConfig).where(AssistantConfig.tenant_id == tenant.id)
    res = await db.execute(query)
    assistant = res.scalar_one_or_none()

    if not assistant:
        raise HTTPException(status_code=404, detail="Configuração do assistente não encontrada.")

    if body.bot_name is not None:
        assistant.bot_name = body.bot_name
    if body.system_prompt is not None:
        assistant.system_prompt = body.system_prompt
    if body.llm_provider is not None:
        assistant.llm_provider = body.llm_provider
    if body.llm_model is not None:
        assistant.llm_model = body.llm_model
    if body.temperature is not None:
        assistant.temperature = body.temperature

    # Criptografia simétrica com Fernet para a chave de API
    if body.api_key is not None and body.api_key.strip():
        assistant.encrypted_api_key = encrypt_secret(body.api_key.strip())

    if body.business_hours_enabled is not None:
        assistant.business_hours_enabled = body.business_hours_enabled
    if body.business_hours_start is not None:
        assistant.business_hours_start = body.business_hours_start
    if body.business_hours_end is not None:
        assistant.business_hours_end = body.business_hours_end
    if body.out_of_hours_message is not None:
        assistant.out_of_hours_message = body.out_of_hours_message

    await db.commit()
    await db.refresh(assistant)
    return map_assistant_to_response(assistant)


@router.get("/qr")
async def get_qr_code(
    tenant: Tenant = Depends(require_active_subscription),
    db: AsyncSession = Depends(get_db)
):
    """Obtém o QR Code para conectar a sessão do WhatsApp."""
    query = select(AssistantConfig).where(AssistantConfig.tenant_id == tenant.id)
    res = await db.execute(query)
    assistant = res.scalar_one_or_none()

    if not assistant:
        raise HTTPException(status_code=404, detail="Assistente não configurado.")

    waha = WAHAProvider()
    # Garante que a sessão existe no WAHA
    webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
    await waha.create_session(assistant.waha_session_name, webhook_url)

    qr_data = await waha.get_qr_code(assistant.waha_session_name)
    status_info = await waha.get_session_status(assistant.waha_session_name)

    assistant.waha_status = str(status_info.get("status", assistant.waha_status)).upper()
    await db.commit()

    return {
        "status": assistant.waha_status,
        "qr_code": qr_data,
        "session": assistant.waha_session_name
    }


@router.post("/pairing-code", response_model=PairingCodeResponse)
async def request_pairing_code(
    body: PairingCodeRequest,
    tenant: Tenant = Depends(require_active_subscription),
    db: AsyncSession = Depends(get_db)
):
    """
    Solicita o código de pareamento (Pairing Code) de 8 dígitos para o WhatsApp
    sem necessidade de ler QR Code com a câmera.
    """
    query = select(AssistantConfig).where(AssistantConfig.tenant_id == tenant.id)
    res = await db.execute(query)
    assistant = res.scalar_one_or_none()

    if not assistant:
        raise HTTPException(status_code=404, detail="Assistente não configurado.")

    waha = WAHAProvider()
    webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
    await waha.create_session(assistant.waha_session_name, webhook_url)

    try:
        code = await waha.request_pairing_code(assistant.waha_session_name, body.phone_number)
        assistant.waha_phone_number = "".join(filter(str.isdigit, body.phone_number))
        await db.commit()
        return PairingCodeResponse(pairing_code=code, session=assistant.waha_session_name)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Erro ao requisitar pairing code: {e!s}")


@router.post("/stop")
async def stop_whatsapp_session(
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
):
    """Encerra a sessão WAHA do tenant autenticado."""
    res = await db.execute(select(AssistantConfig).where(AssistantConfig.tenant_id == tenant.id))
    assistant = res.scalar_one_or_none()
    if not assistant:
        raise HTTPException(status_code=404, detail="Assistente não configurado.")

    res_waha = await WAHAProvider().stop_session(assistant.waha_session_name)
    assistant.waha_status = str(res_waha.get("status") or "STOPPED").upper()
    await db.commit()
    return {"status": assistant.waha_status, "session": assistant.waha_session_name}
