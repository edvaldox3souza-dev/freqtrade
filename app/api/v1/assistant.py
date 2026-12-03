from fastapi import APIRouter, Depends, HTTPException, Query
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
from app.services.plan_service import (
    build_waha_session_name,
    create_assistant_slot,
    list_tenant_assistants,
)

router = APIRouter(prefix="/assistant", tags=["Assistente & WhatsApp"])


def map_assistant_to_response(assistant: AssistantConfig) -> AssistantConfigResponse:
    return AssistantConfigResponse(
        id=assistant.id,
        tenant_id=assistant.tenant_id,
        slot_index=assistant.slot_index,
        is_active=assistant.is_active,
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
        updated_at=assistant.updated_at,
    )


async def _resolve_tenant_assistant(
    db: AsyncSession,
    tenant_id: str,
    assistant_id: str | None = None,
    slot_index: int | None = None,
    *,
    auto_create_first: bool = False,
) -> AssistantConfig | None:
    stmt = select(AssistantConfig).where(AssistantConfig.tenant_id == tenant_id)
    if assistant_id:
        stmt = stmt.where(AssistantConfig.id == assistant_id)
    elif slot_index is not None:
        stmt = stmt.where(AssistantConfig.slot_index == slot_index)
    else:
        stmt = stmt.order_by(AssistantConfig.slot_index.asc())

    assistant = (await db.execute(stmt)).scalars().first()
    if not assistant and auto_create_first and not assistant_id and slot_index is None:
        assistant = AssistantConfig(
            tenant_id=tenant_id,
            slot_index=1,
            is_active=True,
            bot_name="Assistente WhatsApp",
            waha_session_name=build_waha_session_name(tenant_id, 1),
            waha_status="STOPPED",
        )
        db.add(assistant)
        await db.commit()
        await db.refresh(assistant)
    return assistant


@router.get("/list", response_model=list[AssistantConfigResponse])
async def list_assistants_api(
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
):
    """Lista todos os assistentes configurados no tenant autenticado."""
    rows = await list_tenant_assistants(db, tenant.id)
    return [map_assistant_to_response(a) for a in rows]


@router.post("/create", response_model=AssistantConfigResponse)
async def create_assistant_api(
    slot_index: int | None = Query(None),
    bot_name: str = Query("Assistente WhatsApp"),
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
):
    """Cria novo slot de assistente respeitando o limite max_assistants do plano."""
    try:
        assistant = await create_assistant_slot(
            db, tenant, slot_index=slot_index, bot_name=bot_name
        )
        await db.commit()
        await db.refresh(assistant)
        return map_assistant_to_response(assistant)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("", response_model=AssistantConfigResponse)
async def get_assistant_config(
    assistant_id: str | None = Query(None),
    slot_index: int | None = Query(None),
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
):
    """Consulta a configuração do assistente de IA do tenant."""
    assistant = await _resolve_tenant_assistant(
        db, tenant.id, assistant_id=assistant_id, slot_index=slot_index, auto_create_first=True
    )
    if not assistant:
        raise HTTPException(status_code=404, detail="Assistente não encontrado.")
    return map_assistant_to_response(assistant)


@router.put("", response_model=AssistantConfigResponse)
async def update_assistant_config(
    body: AssistantConfigUpdate,
    assistant_id: str | None = Query(None),
    slot_index: int | None = Query(None),
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
):
    """Atualiza configurações do assistente (prompt, horários, provedor LLM/EdenAI/BYOK)."""
    assistant = await _resolve_tenant_assistant(
        db, tenant.id, assistant_id=assistant_id, slot_index=slot_index
    )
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

    if assistant.llm_provider == "edenai":
        assistant.encrypted_api_key = None
    elif body.api_key is not None and body.api_key.strip():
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
    assistant_id: str | None = Query(None),
    slot_index: int | None = Query(None),
    tenant: Tenant = Depends(require_active_subscription),
    db: AsyncSession = Depends(get_db),
):
    """Obtém o QR Code para conectar a sessão do WhatsApp do assistente selecionado."""
    assistant = await _resolve_tenant_assistant(
        db, tenant.id, assistant_id=assistant_id, slot_index=slot_index
    )
    if not assistant:
        raise HTTPException(status_code=404, detail="Assistente não configurado.")

    waha = WAHAProvider()
    webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
    await waha.create_session(assistant.waha_session_name, webhook_url)

    qr_data = await waha.get_qr_code(assistant.waha_session_name)
    status_info = await waha.get_session_status(assistant.waha_session_name)

    assistant.waha_status = str(status_info.get("status", assistant.waha_status)).upper()
    await db.commit()

    return {
        "assistant_id": assistant.id,
        "slot_index": assistant.slot_index,
        "status": assistant.waha_status,
        "qr_code": qr_data,
        "session": assistant.waha_session_name,
    }


@router.post("/pairing-code", response_model=PairingCodeResponse)
async def request_pairing_code(
    body: PairingCodeRequest,
    assistant_id: str | None = Query(None),
    slot_index: int | None = Query(None),
    tenant: Tenant = Depends(require_active_subscription),
    db: AsyncSession = Depends(get_db),
):
    """Solicita código de pareamento de 8 dígitos para o assistente selecionado."""
    assistant = await _resolve_tenant_assistant(
        db, tenant.id, assistant_id=assistant_id, slot_index=slot_index
    )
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
    assistant_id: str | None = Query(None),
    slot_index: int | None = Query(None),
    tenant: Tenant = Depends(get_current_tenant),
    db: AsyncSession = Depends(get_db),
):
    """Encerra a sessão WAHA do assistente selecionado."""
    assistant = await _resolve_tenant_assistant(
        db, tenant.id, assistant_id=assistant_id, slot_index=slot_index
    )
    if not assistant:
        raise HTTPException(status_code=404, detail="Assistente não configurado.")

    res_waha = await WAHAProvider().stop_session(assistant.waha_session_name)
    assistant.waha_status = str(res_waha.get("status") or "STOPPED").upper()
    await db.commit()
    return {"status": assistant.waha_status, "session": assistant.waha_session_name}
