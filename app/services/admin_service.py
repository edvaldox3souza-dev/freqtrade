import math
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.security import encrypt_secret, generate_random_password, hash_password
from app.models.assistant import AssistantConfig
from app.models.payment import Payment
from app.models.plan import Plan
from app.models.tenant import Tenant, User
from app.models.usage import UsageCounter
from app.providers.whatsapp.waha_provider import WAHAProvider
from app.services.plan_service import (
    build_waha_session_name,
    create_assistant_slot,
    ensure_plans_seeded,
    get_current_usage_period,
    get_tenant_edenai_limit,
    get_tenant_plan,
    set_tenant_plan,
)

PAID_STATUSES = ("paid", "approved")
PENDING_STATUSES = ("pending", "created")


def pick_target_user(users: list[User] | None, user_id: str | None = None) -> User | None:
    """Seleciona o usuário alvo: ID explícito, senão prioriza conta cliente ('owner') antes de 'admin'."""
    if not users:
        return None
    if user_id:
        for u in users:
            if u.id == user_id:
                return u
    for u in users:
        if u.role != "admin":
            return u
    return users[0]


def _br_today_start_utc() -> datetime:
    """Retorna o início do dia atual no fuso de Brasília convertido para UTC."""
    try:
        tz = ZoneInfo("America/Sao_Paulo")
    except Exception:
        tz = timezone(timedelta(hours=-3))
    now_br = datetime.now(tz)
    start_br = now_br.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_br.astimezone(UTC)


class AdminService:
    """Serviço central de métricas agregadas e gestão operacional para o Painel Admin (Bot e Web)."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_dashboard_metrics(self) -> dict[str, Any]:
        """Executa queries SQL agregadas de faturamento, conversão, assinaturas e sessões WAHA."""
        now = datetime.now(UTC)
        today_start = _br_today_start_utc()
        last_30d = now - timedelta(days=30)

        paid_cond = Payment.status.in_(PAID_STATUSES)
        pending_cond = Payment.status.in_(PENDING_STATUSES)
        effective_pay_dt = func.coalesce(Payment.approved_at, Payment.created_at)

        # 1. Métricas de Pagamentos em query única
        pay_stmt = select(
            func.count(Payment.id).label("total_pix"),
            func.coalesce(func.sum(case((paid_cond, Payment.amount), else_=0.0)), 0.0).label("rev_total"),
            func.count(case((paid_cond, 1))).label("paid_total"),
            func.coalesce(
                func.sum(case((and_(paid_cond, effective_pay_dt >= today_start), Payment.amount), else_=0.0)),
                0.0,
            ).label("rev_today"),
            func.count(case((and_(paid_cond, effective_pay_dt >= today_start), 1))).label("paid_today"),
            func.coalesce(
                func.sum(case((and_(paid_cond, effective_pay_dt >= last_30d), Payment.amount), else_=0.0)),
                0.0,
            ).label("rev_30d"),
            func.count(case((and_(paid_cond, effective_pay_dt >= last_30d), 1))).label("paid_30d"),
            func.count(case((pending_cond, 1))).label("pending_count"),
        )
        pay_row = (await self.db.execute(pay_stmt)).one()

        total_pix = int(pay_row.total_pix or 0)
        paid_total = int(pay_row.paid_total or 0)
        conversion_rate = round((paid_total / total_pix) * 100, 1) if total_pix > 0 else 0.0

        # 2. Métricas de Tenants em query única
        active_cond = and_(
            Tenant.is_active.is_(True),
            Tenant.subscription_active_until.is_not(None),
            Tenant.subscription_active_until > now,
        )
        expired_cond = and_(
            Tenant.subscription_active_until.is_not(None),
            Tenant.subscription_active_until <= now,
        )
        tenant_stmt = select(
            func.count(Tenant.id).label("total"),
            func.count(case((active_cond, 1))).label("active"),
            func.count(case((expired_cond, 1))).label("expired"),
            func.count(case((Tenant.is_active.is_(False), 1))).label("suspended"),
        )
        t_row = (await self.db.execute(tenant_stmt)).one()

        # 3. Métricas de sessões WAHA por status
        waha_stmt = select(AssistantConfig.waha_status, func.count(AssistantConfig.id)).group_by(
            AssistantConfig.waha_status
        )
        waha_rows = (await self.db.execute(waha_stmt)).all()
        waha_counts = {str(status_name): int(cnt) for status_name, cnt in waha_rows}
        waha_working = waha_counts.get("WORKING", 0)
        waha_total = sum(waha_counts.values())

        # 4. Status do Gateway de Pagamento configurado
        gw = settings.PAYMENT_GATEWAY.lower()
        if gw == "pushinpay":
            is_prod = bool(settings.PUSHINPAY_TOKEN) and not settings.PUSHINPAY_TOKEN.startswith(
                "pushinpay_token_placeholder"
            )
            gateway_label = f"PushinPay PIX ({'Produção' if is_prod else 'Sandbox'})"
        else:
            is_prod = bool(settings.MERCADO_PAGO_ACCESS_TOKEN) and not settings.MERCADO_PAGO_ACCESS_TOKEN.startswith(
                "TEST-"
            )
            gateway_label = f"Mercado Pago ({'Produção' if is_prod else 'Sandbox'})"

        return {
            "total_revenue": float(pay_row.rev_total or 0.0),
            "paid_total": paid_total,
            "revenue_today": float(pay_row.rev_today or 0.0),
            "paid_today": int(pay_row.paid_today or 0),
            "revenue_30d": float(pay_row.rev_30d or 0.0),
            "paid_30d": int(pay_row.paid_30d or 0),
            "pending_count": int(pay_row.pending_count or 0),
            "total_pix": total_pix,
            "conversion_rate": conversion_rate,
            "total_tenants": int(t_row.total or 0),
            "active_subs": int(t_row.active or 0),
            "expired_subs": int(t_row.expired or 0),
            "suspended_tenants": int(t_row.suspended or 0),
            "waha_working": waha_working,
            "waha_total": waha_total,
            "gateway_label": gateway_label,
            "gateway_is_prod": is_prod,
        }

    async def list_tenants_paginated(
        self,
        page: int = 0,
        per_page: int = 5,
        status_filter: str = "a",
        sort_by: str = "recent",
    ) -> tuple[list[Tenant], int, int, int]:
        """Lista tenants paginados com filtro de status e ordenação por ID ou data."""
        now = datetime.now(UTC)
        where_clauses = []
        if status_filter == "act":
            where_clauses.extend([
                Tenant.is_active.is_(True),
                Tenant.subscription_active_until.is_not(None),
                Tenant.subscription_active_until > now,
            ])
        elif status_filter == "exp":
            where_clauses.extend([
                Tenant.is_active.is_(True),
                or_(
                    Tenant.subscription_active_until.is_(None),
                    Tenant.subscription_active_until <= now,
                ),
            ])
        elif status_filter == "susp":
            where_clauses.append(Tenant.is_active.is_(False))

        count_stmt = select(func.count(Tenant.id)).where(*where_clauses)
        total = int((await self.db.execute(count_stmt)).scalar_one() or 0)
        total_pages = max(1, math.ceil(total / per_page))
        safe_page = max(0, min(page, total_pages - 1))

        order_col = Tenant.id.asc() if sort_by == "id" else Tenant.created_at.desc()
        stmt = (
            select(Tenant)
            .options(selectinload(Tenant.users), selectinload(Tenant.assistants), selectinload(Tenant.plan))
            .where(*where_clauses)
            .order_by(order_col)
            .limit(per_page)
            .offset(safe_page * per_page)
        )
        tenants = list((await self.db.execute(stmt)).scalars().all())
        return tenants, total, safe_page, total_pages

    async def search_tenants(self, term: str, limit: int = 8) -> list[Tenant]:
        """Busca tenants por telegram_id, @username, nome, email do usuário ou prefixo do UUID."""
        clean = term.strip()
        if not clean:
            return []

        clean_no_at = clean.lstrip("@")
        conditions = [
            Tenant.name.ilike(f"%{clean}%"),
            Tenant.telegram_username.ilike(f"%{clean_no_at}%"),
            Tenant.id.ilike(f"{clean}%"),
        ]
        if clean.isdigit():
            conditions.append(Tenant.telegram_id == int(clean))

        # Inclui busca por email de usuário vinculado ao tenant
        email_subq = select(User.tenant_id).where(User.email.ilike(f"%{clean}%"))
        conditions.append(Tenant.id.in_(email_subq))

        stmt = (
            select(Tenant)
            .options(selectinload(Tenant.assistants), selectinload(Tenant.plan), selectinload(Tenant.users))
            .where(or_(*conditions))
            .order_by(Tenant.created_at.desc())
            .limit(limit)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def get_tenant_detail(self, tenant_id: str) -> dict[str, Any] | None:
        """Carrega ficha completa do tenant com assistants, plan, users e total pago."""
        stmt = (
            select(Tenant)
            .options(selectinload(Tenant.assistants), selectinload(Tenant.plan), selectinload(Tenant.users))
            .where(Tenant.id == tenant_id)
        )
        tenant = (await self.db.execute(stmt)).scalar_one_or_none()
        if not tenant:
            return None

        resolved_plan = await get_tenant_plan(self.db, tenant)

        pay_stmt = select(
            func.count(Payment.id),
            func.coalesce(func.sum(Payment.amount), 0.0),
        ).where(Payment.tenant_id == tenant.id, Payment.status.in_(PAID_STATUSES))
        paid_count, total_spent = (await self.db.execute(pay_stmt)).one()

        recent_payments_stmt = (
            select(Payment)
            .where(Payment.tenant_id == tenant.id)
            .order_by(Payment.created_at.desc())
            .limit(10)
        )
        recent_payments = list((await self.db.execute(recent_payments_stmt)).scalars().all())

        return {
            "tenant": tenant,
            "plan": resolved_plan,
            "paid_count": int(paid_count or 0),
            "total_spent": float(total_spent or 0.0),
            "payments": recent_payments,
        }

    async def reset_user_password(
        self, tenant_id: str, new_password: str | None = None, user_id: str | None = None
    ) -> tuple[User, str] | None:
        """
        Redefine ou gera nova senha segura em bcrypt para o usuário do tenant,
        ou cria o usuário web caso o tenant ainda não possua um.
        Retorna (user, senha_em_texto_puro).
        """
        t_res = await self.db.execute(
            select(Tenant).options(selectinload(Tenant.users)).where(Tenant.id == tenant_id)
        )
        tenant = t_res.scalar_one_or_none()
        if not tenant:
            return None

        clean_pw = new_password.strip() if new_password and new_password.strip() else generate_random_password(10)
        if len(clean_pw) < 6:
            raise ValueError("A senha deve ter pelo menos 6 caracteres.")

        target_user = pick_target_user(tenant.users, user_id=user_id)
        if target_user:
            user = target_user
            user.hashed_password = hash_password(clean_pw)
            user.is_active = True
        else:
            default_email = (
                f"telegram_{tenant.telegram_id}@meuassistente.ai"
                if tenant.telegram_id
                else f"user_{tenant.id[:8]}@meuassistente.ai"
            )
            user = User(
                tenant_id=tenant.id,
                email=default_email,
                hashed_password=hash_password(clean_pw),
                role="owner",
                is_active=True,
            )
            self.db.add(user)

        await self.db.commit()
        await self.db.refresh(user)
        return user, clean_pw

    async def update_user_email(
        self, tenant_id: str, new_email: str, user_id: str | None = None
    ) -> tuple[User | None, str | None]:
        """Atualiza o e-mail de login do usuário do tenant validando unicidade."""
        clean_email = new_email.strip().lower()
        if "@" not in clean_email or "." not in clean_email.split("@")[-1]:
            return None, "Formato de e-mail inválido."

        t_res = await self.db.execute(
            select(Tenant).options(selectinload(Tenant.users)).where(Tenant.id == tenant_id)
        )
        tenant = t_res.scalar_one_or_none()
        if not tenant:
            return None, "Cliente não encontrado."

        existing = (
            await self.db.execute(select(User).where(User.email == clean_email))
        ).scalar_one_or_none()

        target_user = pick_target_user(tenant.users, user_id=user_id)
        if target_user:
            user = target_user
            if existing and existing.id != user.id:
                return None, "Este e-mail já está em uso por outra conta."
            user.email = clean_email
        else:
            if existing:
                return None, "Este e-mail já está em uso por outra conta."
            user = User(
                tenant_id=tenant.id,
                email=clean_email,
                hashed_password=hash_password(generate_random_password(12)),
                role="owner",
                is_active=True,
            )
            self.db.add(user)

        await self.db.commit()
        await self.db.refresh(user)
        return user, None

    async def create_tenant_with_user(
        self,
        name: str,
        email: str,
        password: str | None = None,
        days: int = 30,
        telegram_id: int | None = None,
        plan_code: str = "single",
    ) -> tuple[Tenant | None, User | None, str, str | None]:
        """Cria cliente, usuário de login web e assistente WAHA manualmente pelo admin."""
        clean_email = email.strip().lower()
        clean_name = name.strip() or f"Cliente {clean_email}"
        if "@" not in clean_email or "." not in clean_email.split("@")[-1]:
            return None, None, "", "E-mail inválido."

        dup_email = (
            await self.db.execute(select(User).where(User.email == clean_email))
        ).scalar_one_or_none()
        if dup_email:
            return None, None, "", "Já existe um usuário cadastrado com este e-mail."

        if telegram_id is not None:
            dup_tg = (
                await self.db.execute(select(Tenant).where(Tenant.telegram_id == telegram_id))
            ).scalar_one_or_none()
            if dup_tg:
                return None, None, "", "Já existe um cliente vinculado a este Telegram ID."

        plain_pw = password.strip() if password and password.strip() else generate_random_password(10)
        if len(plain_pw) < 6:
            return None, None, "", "A senha deve ter pelo menos 6 caracteres."

        plans = await ensure_plans_seeded(self.db)
        selected_plan = plans.get((plan_code or "single").strip().lower(), plans["single"])

        now = datetime.now(UTC)
        tenant = Tenant(
            name=clean_name,
            telegram_id=telegram_id,
            is_active=True,
            plan_id=selected_plan.id,
            subscription_active_until=now + timedelta(days=max(0, int(days))),
        )
        self.db.add(tenant)
        await self.db.flush()

        assistant = AssistantConfig(
            tenant_id=tenant.id,
            slot_index=1,
            is_active=True,
            bot_name="Assistente WhatsApp",
            waha_session_name=build_waha_session_name(tenant.id, 1),
            waha_status="STOPPED",
        )
        self.db.add(assistant)

        user = User(
            tenant_id=tenant.id,
            email=clean_email,
            hashed_password=hash_password(plain_pw),
            role="owner",
            is_active=True,
        )
        self.db.add(user)
        await self.db.commit()
        await self.db.refresh(tenant)
        await self.db.refresh(user)
        return tenant, user, plain_pw, None

    async def change_tenant_plan(
        self, tenant_id: str, plan_code: str
    ) -> tuple[Tenant | None, Plan | None, str | None]:
        """Altera o plano do tenant sem remover assistentes já existentes."""
        res = await self.db.execute(select(Tenant).where(Tenant.id == tenant_id))
        tenant = res.scalar_one_or_none()
        if not tenant:
            return None, None, "Cliente não encontrado."
        try:
            plan = await set_tenant_plan(self.db, tenant, plan_code)
            await self.db.commit()
            await self.db.refresh(tenant)
            return tenant, plan, None
        except ValueError as exc:
            return tenant, None, str(exc)

    async def delete_tenant(self, tenant_id: str) -> tuple[bool, str | None]:
        """Exclui um cliente e todos os seus dados, protegendo contas admin master."""
        res = await self.db.execute(
            select(Tenant).options(selectinload(Tenant.users)).where(Tenant.id == tenant_id)
        )
        tenant = res.scalar_one_or_none()
        if not tenant:
            return False, "Cliente não encontrado."

        if tenant.telegram_id == settings.ADMIN_TELEGRAM_ID or any(
            u.role == "admin" for u in tenant.users
        ):
            return False, "Não é permitido excluir a conta do Administrador Master."

        await self.db.delete(tenant)
        await self.db.commit()
        return True, None

    async def update_tenant_assistant(
        self,
        tenant_id: str,
        bot_name: str,
        llm_provider: str,
        llm_model: str,
        system_prompt: str,
        api_key: str | None = None,
        business_hours_enabled: bool = True,
        business_hours_start: str = "08:00",
        business_hours_end: str = "18:00",
        assistant_id: str | None = None,
    ) -> AssistantConfig | None:
        """Atualiza configurações do assistente de IA de um tenant específico pelo admin."""
        stmt = select(AssistantConfig).where(AssistantConfig.tenant_id == tenant_id)
        if assistant_id:
            stmt = stmt.where(AssistantConfig.id == assistant_id)
        else:
            stmt = stmt.order_by(AssistantConfig.slot_index.asc())
        assistant = (await self.db.execute(stmt)).scalars().first()
        if not assistant:
            return None

        assistant.bot_name = bot_name.strip() or "Assistente WhatsApp"
        assistant.llm_provider = llm_provider.strip().lower()
        assistant.llm_model = llm_model.strip()
        assistant.system_prompt = system_prompt
        assistant.business_hours_enabled = bool(business_hours_enabled)
        assistant.business_hours_start = business_hours_start.strip() or "08:00"
        assistant.business_hours_end = business_hours_end.strip() or "18:00"
        if assistant.llm_provider == "edenai":
            assistant.encrypted_api_key = None
        elif api_key and api_key.strip():
            assistant.encrypted_api_key = encrypt_secret(api_key.strip())

        await self.db.commit()
        await self.db.refresh(assistant)
        return assistant

    async def control_waha_session(
        self, tenant_id: str, action: str, assistant_id: str | None = None
    ) -> dict[str, Any]:
        """Inicia, para ou consulta a sessão WAHA de um cliente e sincroniza o status no banco."""
        stmt = select(AssistantConfig).where(AssistantConfig.tenant_id == tenant_id)
        if assistant_id:
            stmt = stmt.where(AssistantConfig.id == assistant_id)
        else:
            stmt = stmt.order_by(AssistantConfig.slot_index.asc())
        assistant = (await self.db.execute(stmt)).scalars().first()
        if not assistant:
            return {"ok": False, "error": "Assistente não encontrado."}

        waha = WAHAProvider()
        session_name = assistant.waha_session_name

        if action == "start":
            webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
            data = await waha.create_session(session_name, webhook_url)
            new_status = str(data.get("status") or "STARTING")
            assistant.waha_status = new_status
            await self.db.commit()
            return {"ok": new_status != "FAILED", "status": new_status, "detail": data}

        if action == "stop":
            data = await waha.stop_session(session_name)
            new_status = str(data.get("status") or "STOPPED")
            assistant.waha_status = new_status
            await self.db.commit()
            return {"ok": True, "status": new_status, "detail": data}

        data = await waha.get_session_status(session_name)
        new_status = str(data.get("status") or assistant.waha_status)
        assistant.waha_status = new_status
        await self.db.commit()
        return {"ok": True, "status": new_status, "detail": data}

    async def extend_tenant_subscription(
        self, tenant_id: str, days: int | None = None
    ) -> Tenant | None:
        """Estende a assinatura de um tenant e garante conta ativa."""
        res = await self.db.execute(select(Tenant).where(Tenant.id == tenant_id))
        tenant = res.scalar_one_or_none()
        if not tenant:
            return None

        add_days = days if days is not None else settings.SUBSCRIPTION_DAYS
        now = datetime.now(UTC)
        current_expiry = tenant.subscription_active_until
        if current_expiry and current_expiry.tzinfo is None:
            current_expiry = current_expiry.replace(tzinfo=UTC)

        base_date = current_expiry if (current_expiry and current_expiry > now) else now
        tenant.subscription_active_until = base_date + timedelta(days=add_days)
        tenant.is_active = True
        await self.db.commit()
        await self.db.refresh(tenant)
        return tenant

    async def toggle_tenant_active(self, tenant_id: str) -> Tenant | None:
        """Alterna status ativo/suspenso de um tenant."""
        res = await self.db.execute(select(Tenant).where(Tenant.id == tenant_id))
        tenant = res.scalar_one_or_none()
        if not tenant:
            return None

        tenant.is_active = not tenant.is_active
        await self.db.commit()
        await self.db.refresh(tenant)
        return tenant

    async def list_payments_paginated(
        self, status_filter: str = "a", page: int = 0, per_page: int = 5
    ) -> tuple[list[Payment], int, int, int]:
        """Lista transações PIX paginadas com filtro ('a'=todas, 'p'=pagas, 'w'=pendentes)."""
        where_clauses = []
        if status_filter == "p":
            where_clauses.append(Payment.status.in_(PAID_STATUSES))
        elif status_filter == "w":
            where_clauses.append(Payment.status.in_(PENDING_STATUSES))

        count_stmt = select(func.count(Payment.id)).where(*where_clauses)
        total = int((await self.db.execute(count_stmt)).scalar_one() or 0)
        total_pages = max(1, math.ceil(total / per_page))
        safe_page = max(0, min(page, total_pages - 1))

        stmt = (
            select(Payment)
            .options(selectinload(Payment.tenant))
            .where(*where_clauses)
            .order_by(Payment.created_at.desc())
            .limit(per_page)
            .offset(safe_page * per_page)
        )
        payments = list((await self.db.execute(stmt)).scalars().all())
        return payments, total, safe_page, total_pages

    async def get_payment_detail(self, payment_id: str) -> Payment | None:
        """Carrega detalhes de um pagamento com o tenant associado."""
        stmt = (
            select(Payment)
            .options(selectinload(Payment.tenant))
            .where(Payment.id == payment_id)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_edenai_usage_summary(self, limit: int = 15) -> list[dict[str, Any]]:
        """Retorna consumo agregado da Eden AI por tenant na janela atual para prevenir 402."""
        stmt = (
            select(Tenant)
            .options(selectinload(Tenant.plan))
            .where(Tenant.id.in_(select(UsageCounter.tenant_id).distinct()))
            .limit(limit)
        )
        tenants = list((await self.db.execute(stmt)).scalars().all())
        if not tenants:
            return []

        rows: list[dict[str, Any]] = []
        for t in tenants:
            plan = t.plan
            p_start, p_end = get_current_usage_period(t, plan)
            cap = get_tenant_edenai_limit(plan)
            agg_stmt = select(
                func.coalesce(func.sum(UsageCounter.requests_count), 0),
                func.coalesce(func.sum(UsageCounter.tokens_estimated), 0),
            ).where(
                UsageCounter.tenant_id == t.id,
                UsageCounter.period_start == p_start,
                UsageCounter.period_end == p_end,
            )
            req_cnt, tok_cnt = (await self.db.execute(agg_stmt)).one()
            req_val = int(req_cnt or 0)
            tok_val = int(tok_cnt or 0)
            rows.append(
                {
                    "tenant_id": t.id,
                    "tenant_name": t.name,
                    "plan_name": plan.display_name if plan else "Plano 1 Assistente",
                    "requests_count": req_val,
                    "tokens_estimated": tok_val,
                    "limit": cap,
                    "pct": round(min(100.0, (req_val / cap) * 100), 1) if cap > 0 else 0.0,
                }
            )
        rows.sort(key=lambda r: r["requests_count"], reverse=True)
        return rows

    async def create_tenant_assistant_slot(
        self, tenant_id: str, bot_name: str = "Assistente WhatsApp"
    ) -> tuple[AssistantConfig | None, str | None]:
        """Cria novo slot de assistente para o tenant respeitando o plano."""
        tenant = (await self.db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        if not tenant:
            return None, "Cliente não encontrado."
        try:
            asst = await create_assistant_slot(
                self.db, tenant, bot_name=(bot_name or "Assistente WhatsApp").strip()[:255]
            )
            await self.db.commit()
            await self.db.refresh(asst)
            return asst, None
        except ValueError as exc:
            return None, str(exc)

    async def approve_payment_manual(self, payment_id: str) -> tuple[bool, str | None]:
        """Aprova manualmente um pagamento PIX pendente pelo painel admin."""
        from app.services.payment_service import PaymentService

        payment = await self.get_payment_detail(payment_id)
        if not payment:
            return False, "Pagamento não encontrado."
        if payment.status in PAID_STATUSES:
            return True, "Pagamento já estava aprovado."

        ok = await PaymentService(self.db).handle_payment_approval(
            identifier=payment.external_reference,
            transaction_id=payment.mercado_pago_id,
            received_cents=None,
        )
        if not ok:
            return False, "Não foi possível aprovar este pagamento."
        return True, None

    async def notify_tenant_telegram(
        self, tenant_id: str, message_text: str
    ) -> tuple[bool, str | None]:
        """Envia mensagem direta de suporte para o Telegram do cliente."""
        from aiogram.utils.text_decorations import html_decoration

        clean_msg = (message_text or "").strip()
        if not clean_msg:
            return False, "Mensagem não pode ser vazia."

        tenant = (await self.db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        if not tenant:
            return False, "Cliente não encontrado."
        if not tenant.telegram_id:
            return False, "Este cliente não possui Telegram ID vinculado."

        try:
            from app.telegram_bot.bot import bot
        except Exception as exc:
            return False, f"Bot Telegram indisponível ({exc})."

        if not bot or settings.TELEGRAM_BOT_TOKEN.startswith("123456789:AAFake"):
            return False, "Bot Telegram não está configurado."

        body = (
            "📩 <b>Mensagem da Equipe ZapFlow AI</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{html_decoration.quote(clean_msg[:3000])}"
        )
        try:
            await bot.send_message(chat_id=tenant.telegram_id, text=body, parse_mode="HTML")
            return True, None
        except Exception as exc:
            return False, f"Falha ao entregar no Telegram: {exc!s}"
