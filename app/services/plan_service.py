import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.assistant import AssistantConfig
from app.models.payment import Payment
from app.models.plan import DEFAULT_PLANS, Plan
from app.models.tenant import Tenant
from app.models.usage import UsageCounter

logger = logging.getLogger("app.services.plan")


def build_waha_session_name(tenant_id: str, slot_index: int) -> str:
    """Gera nome único de sessão WAHA por slot, evitando colisão com tenant_<id> legado."""
    prefix = tenant_id.replace("-", "")[:12]
    return f"tenant_{prefix}_{slot_index}"


async def ensure_plans_seeded(db: AsyncSession) -> dict[str, Plan]:
    """Garante existência dos planos padrões ('single' e 'duo') e retorna mapa por code."""
    res = await db.execute(select(Plan))
    plans_by_code = {p.code: p for p in res.scalars().all()}

    created = False
    for spec in DEFAULT_PLANS:
        code = str(spec["code"])
        if code not in plans_by_code:
            plan = Plan(
                code=code,
                display_name=str(spec["display_name"]),
                price_cents=int(spec["price_cents"]),  # type: ignore[arg-type]
                max_assistants=int(spec["max_assistants"]),  # type: ignore[arg-type]
                billing_cycle_days=int(spec["billing_cycle_days"]),  # type: ignore[arg-type]
                is_active=bool(spec["is_active"]),
            )
            db.add(plan)
            plans_by_code[code] = plan
            created = True

    if created:
        await db.flush()
    return plans_by_code


async def get_plan_by_code(db: AsyncSession, code: str) -> Plan | None:
    plans = await ensure_plans_seeded(db)
    return plans.get((code or "").strip().lower())


async def resolve_plan_for_payment(db: AsyncSession, payment: Payment | None = None, amount_cents: int | None = None) -> Plan:
    """Mapeia o plano a partir de payment.plan_id ou do valor em centavos recebido."""
    plans = await ensure_plans_seeded(db)
    if payment and payment.plan_id:
        for plan in plans.values():
            if plan.id == payment.plan_id:
                return plan

    cents = amount_cents
    if cents is None and payment is not None:
        cents = int(round(payment.amount * 100))

    if cents is not None:
        for plan in plans.values():
            if plan.price_cents == cents:
                return plan
        if cents == 3590:
            return plans["duo"]

    return plans["single"]


async def get_tenant_plan(db: AsyncSession, tenant: Tenant) -> Plan:
    """Retorna o plano atual do tenant (fallback seguro para 'single')."""
    plans = await ensure_plans_seeded(db)
    if tenant.plan_id:
        for plan in plans.values():
            if plan.id == tenant.plan_id:
                return plan
    return plans["single"]


async def count_active_assistants(db: AsyncSession, tenant_id: str) -> int:
    """Conta quantos assistentes ativos o tenant possui atualmente."""
    stmt = select(func.count(AssistantConfig.id)).where(
        AssistantConfig.tenant_id == tenant_id,
        AssistantConfig.is_active.is_(True),
    )
    return int((await db.execute(stmt)).scalar_one() or 0)


async def list_tenant_assistants(db: AsyncSession, tenant_id: str) -> list[AssistantConfig]:
    """Lista todos os assistentes do tenant ordenados por slot_index."""
    stmt = (
        select(AssistantConfig)
        .where(AssistantConfig.tenant_id == tenant_id)
        .order_by(AssistantConfig.slot_index.asc())
    )
    return list((await db.execute(stmt)).scalars().all())


async def create_assistant_slot(
    db: AsyncSession,
    tenant: Tenant,
    *,
    slot_index: int | None = None,
    bot_name: str = "Assistente WhatsApp",
) -> AssistantConfig:
    """Cria (ou reativa slot existente) validando o limite max_assistants do plano do tenant."""
    plan = await get_tenant_plan(db, tenant)
    active_count = await count_active_assistants(db, tenant.id)
    if active_count >= plan.max_assistants:
        raise ValueError(
            f"Limite do plano atingido ({active_count}/{plan.max_assistants} assistentes ativos). "
            "Faça upgrade para o Plano 2 Assistentes para conectar outro WhatsApp."
        )

    existing_rows = await list_tenant_assistants(db, tenant.id)
    by_slot = {a.slot_index: a for a in existing_rows}

    if slot_index is not None:
        if slot_index < 1 or slot_index > plan.max_assistants:
            raise ValueError(f"Slot {slot_index} fora do limite permitido pelo plano ({plan.max_assistants}).")
        target_slot = slot_index
    else:
        target_slot = 1
        while target_slot <= plan.max_assistants:
            existing = by_slot.get(target_slot)
            if existing is None or not existing.is_active:
                break
            target_slot += 1

    existing_at_slot = by_slot.get(target_slot)
    if existing_at_slot:
        if existing_at_slot.is_active:
            raise ValueError(f"O slot {target_slot} já possui um assistente ativo.")
        existing_at_slot.is_active = True
        await db.flush()
        return existing_at_slot

    assistant = AssistantConfig(
        tenant_id=tenant.id,
        slot_index=target_slot,
        is_active=True,
        bot_name=bot_name,
        waha_session_name=build_waha_session_name(tenant.id, target_slot),
        waha_status="STOPPED",
    )
    db.add(assistant)
    await db.flush()
    return assistant


async def reactivate_assistant(db: AsyncSession, tenant: Tenant, assistant: AssistantConfig) -> AssistantConfig:
    """Reativa um assistente respeitando o limite max_assistants do plano."""
    if assistant.is_active:
        return assistant
    plan = await get_tenant_plan(db, tenant)
    active_count = await count_active_assistants(db, tenant.id)
    if active_count >= plan.max_assistants:
        raise ValueError(
            f"Limite do plano atingido ({active_count}/{plan.max_assistants}). Faça upgrade antes de reativar."
        )
    assistant.is_active = True
    await db.flush()
    return assistant


async def set_tenant_plan(db: AsyncSession, tenant: Tenant, plan_code: str) -> Plan:
    """Atualiza o plano do tenant sem remover ou desativar assistentes existentes em downgrade."""
    plan = await get_plan_by_code(db, plan_code)
    if not plan:
        raise ValueError(f"Plano '{plan_code}' não encontrado.")
    tenant.plan_id = plan.id
    await db.flush()
    return plan


def get_current_usage_period(
    tenant: Tenant, plan: Plan | None = None, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """Calcula janela (period_start, period_end) alinhada ao ciclo de assinatura do tenant."""
    ref_now = now or datetime.now(UTC)
    cycle_days = max(1, int(plan.billing_cycle_days if plan else settings.SUBSCRIPTION_DAYS or 30))

    sub_end = tenant.subscription_active_until
    if sub_end is None:
        start = ref_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start, start + timedelta(days=cycle_days)

    if sub_end.tzinfo is None:
        sub_end = sub_end.replace(tzinfo=UTC)

    period_end = sub_end
    period_start = period_end - timedelta(days=cycle_days)
    # Caso haja múltiplos ciclos acumulados à frente, ajusta para a janela vigente contendo ref_now
    while period_start > ref_now and (period_start - ref_now) >= timedelta(days=cycle_days):
        period_end = period_start
        period_start = period_end - timedelta(days=cycle_days)

    return period_start, period_end


def get_tenant_edenai_limit(plan: Plan | None) -> int:
    """Retorna teto configurável de requisições Eden AI no período para o plano."""
    code = (plan.code if plan else "single").lower()
    if code == "duo":
        return max(1, int(settings.EDENAI_LIMIT_DUO))
    return max(1, int(settings.EDENAI_LIMIT_SINGLE))


async def get_tenant_period_usage(
    db: AsyncSession, tenant: Tenant, plan: Plan | None = None
) -> dict[str, Any]:
    """Consulta uso acumulado Eden AI do tenant na janela atual contra o teto do plano."""
    resolved_plan = plan or await get_tenant_plan(db, tenant)
    period_start, period_end = get_current_usage_period(tenant, resolved_plan)
    limit_val = get_tenant_edenai_limit(resolved_plan)

    stmt = select(
        func.coalesce(func.sum(UsageCounter.requests_count), 0),
        func.coalesce(func.sum(UsageCounter.tokens_estimated), 0),
    ).where(
        UsageCounter.tenant_id == tenant.id,
        UsageCounter.period_start == period_start,
        UsageCounter.period_end == period_end,
    )
    req_sum, tok_sum = (await db.execute(stmt)).one()
    req_count = int(req_sum or 0)
    tok_count = int(tok_sum or 0)

    return {
        "requests_count": req_count,
        "tokens_estimated": tok_count,
        "limit": limit_val,
        "remaining": max(0, limit_val - req_count),
        "limit_reached": req_count >= limit_val,
        "period_start": period_start,
        "period_end": period_end,
    }


async def record_edenai_usage(
    db: AsyncSession,
    tenant: Tenant,
    assistant_id: str,
    tokens: int = 0,
    plan: Plan | None = None,
) -> UsageCounter:
    """Incrementa contador de uso Eden AI do assistente dentro do ciclo vigente."""
    resolved_plan = plan or await get_tenant_plan(db, tenant)
    period_start, period_end = get_current_usage_period(tenant, resolved_plan)

    stmt = select(UsageCounter).where(
        UsageCounter.assistant_id == assistant_id,
        UsageCounter.period_start == period_start,
        UsageCounter.period_end == period_end,
    )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row:
        row.requests_count += 1
        row.tokens_estimated += max(0, int(tokens))
        row.updated_at = datetime.now(UTC)
    else:
        row = UsageCounter(
            tenant_id=tenant.id,
            assistant_id=assistant_id,
            period_start=period_start,
            period_end=period_end,
            requests_count=1,
            tokens_estimated=max(0, int(tokens)),
            updated_at=datetime.now(UTC),
        )
        db.add(row)

    await db.flush()
    return row
