
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_active_subscription
from app.core.config import settings
from app.core.database import get_db
from app.models.assistant import AssistantConfig
from app.models.tenant import Tenant
from app.providers.virtual_number.fivesim_provider import FiveSimProvider
from app.providers.whatsapp.waha_provider import WAHAProvider

router = APIRouter(prefix="/virtual-number", tags=["Número Virtual (5sim.net - Beta)"])


class BuyVirtualNumberRequest(BaseModel):
    country: str = Field(default="brazil", description="País de origem do número (ex: brazil, usa, etc.)")
    operator: str = Field(default="any", description="Operadora desejada ou 'any'")
    confirm_risk_acknowledgement: bool = Field(
        ...,
        description="Confirmação obrigatória do cliente de que leu e assume os riscos de banimento pelo WhatsApp/Meta."
    )


class VirtualNumberOrderResponse(BaseModel):
    order_id: str
    phone: str
    pairing_code: str | None = None
    status: str
    warning: str
    beta_notice: str


@router.post("/buy", response_model=VirtualNumberOrderResponse)
async def buy_virtual_number(
    body: BuyVirtualNumberRequest,
    tenant: Tenant = Depends(require_active_subscription),
    db: AsyncSession = Depends(get_db)
):
    """
    Adquire um número virtual temporário via 5sim.net e conecta ao WAHA via Pairing Code.
    AVISO CRÍTICO: Números virtuais temporários possuem alto risco de banimento sumário
    pela Meta/WhatsApp. O usuário deve reconhecer o risco explicitamente.
    """
    if not body.confirm_risk_acknowledgement:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="É obrigatório confirmar o termo de ciência do risco de banimento para prosseguir."
        )

    # Localiza o assistente do tenant (slot 1 padrão quando não especificado)
    query = (
        select(AssistantConfig)
        .where(AssistantConfig.tenant_id == tenant.id)
        .order_by(AssistantConfig.slot_index.asc())
    )
    res = await db.execute(query)
    assistant = res.scalars().first()

    if not assistant:
        raise HTTPException(status_code=404, detail="Assistente não inicializado.")

    fivesim = FiveSimProvider()
    try:
        order = await fivesim.buy_number(country=body.country, operator=body.operator, product="whatsapp")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Falha ao adquirir número no 5sim: {e!s}")

    order_id = str(order.get("id"))
    raw_phone = str(order.get("phone", ""))
    clean_phone = "".join(filter(str.isdigit, raw_phone))

    assistant.virtual_number_order_id = order_id
    assistant.waha_phone_number = clean_phone
    await db.commit()

    # Requisita o pairing code no WAHA com o número comprado
    pairing_code = None
    waha = WAHAProvider()
    webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
    await waha.create_session(assistant.waha_session_name, webhook_url)

    try:
        pairing_code = await waha.request_pairing_code(assistant.waha_session_name, clean_phone)
    except Exception as e:
        # Não aborta a compra, mas avisa que o pairing code deve ser gerado manualmente
        pairing_code = f"Erro ao auto-gerar: {e!s}"

    return VirtualNumberOrderResponse(
        order_id=order_id,
        phone=raw_phone,
        pairing_code=pairing_code,
        status="ACQUIRED",
        warning="ATENÇÃO: Números virtuais podem ser banidos sem aviso pelo WhatsApp. Use com cautela e sob seu próprio risco.",
        beta_notice="Recurso em estágio Beta experimental."
    )


@router.get("/order/{order_id}")
async def check_order_status(
    order_id: str,
    tenant: Tenant = Depends(require_active_subscription),
    db: AsyncSession = Depends(get_db),
):
    """Consulta o status/SMS da ordem do número virtual pertencente ao tenant."""
    res = await db.execute(
        select(AssistantConfig).where(
            AssistantConfig.tenant_id == tenant.id,
            AssistantConfig.virtual_number_order_id == order_id,
        )
    )
    assistant = res.scalars().first()
    if not assistant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ordem de número virtual não encontrada para este tenant.",
        )

    fivesim = FiveSimProvider()
    try:
        return await fivesim.check_order(order_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao consultar ordem 5sim: {e!s}")


@router.post("/order/{order_id}/cancel")
async def cancel_virtual_order(
    order_id: str,
    tenant: Tenant = Depends(require_active_subscription),
    db: AsyncSession = Depends(get_db),
):
    """Cancela uma ordem pendente no 5sim pertencente ao tenant autenticado."""
    res = await db.execute(
        select(AssistantConfig).where(
            AssistantConfig.tenant_id == tenant.id,
            AssistantConfig.virtual_number_order_id == order_id,
        )
    )
    assistant = res.scalars().first()
    if not assistant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ordem de número virtual não encontrada para este tenant.",
        )

    fivesim = FiveSimProvider()
    try:
        result = await fivesim.cancel_order(order_id)
        assistant.virtual_number_order_id = None
        await db.commit()
        return {"status": "canceled", "detail": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao cancelar ordem 5sim: {e!s}")
