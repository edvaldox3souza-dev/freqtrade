import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import generate_random_password, hash_password
from app.models.assistant import AssistantConfig
from app.models.payment import Payment
from app.models.tenant import Tenant, User
from app.providers.payment import get_payment_provider
from app.providers.whatsapp.waha_provider import WAHAProvider
from app.services.plan_service import (
    build_waha_session_name,
    ensure_plans_seeded,
    resolve_plan_for_payment,
)

logger = logging.getLogger("app.services.payment")


class PaymentService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.payment_provider = get_payment_provider()
        self.waha_provider = WAHAProvider()

    async def create_pix_order(
        self,
        payer_telegram_id: int | None = None,
        telegram_username: str | None = None,
        payer_email: str | None = None,
        plan_code: str | None = None,
    ) -> dict[str, Any]:
        """
        Gera uma cobrança PIX para assinatura utilizando o gateway ativo (PushinPay ou Mercado Pago).
        """
        plans = await ensure_plans_seeded(self.db)
        selected_plan = None
        if plan_code:
            selected_plan = plans.get(plan_code.strip().lower())
            if not selected_plan:
                raise ValueError(f"Plano inválido: {plan_code}")

        tenant: Tenant | None = None

        if payer_telegram_id:
            query = select(Tenant).where(Tenant.telegram_id == payer_telegram_id)
            result = await self.db.execute(query)
            tenant = result.scalar_one_or_none()

        if not tenant and payer_email:
            # Tenta buscar por email de usuário
            user_query = select(User).where(User.email == payer_email)
            u_res = await self.db.execute(user_query)
            user = u_res.scalar_one_or_none()
            if user:
                tenant_q = select(Tenant).where(Tenant.id == user.tenant_id)
                t_res = await self.db.execute(tenant_q)
                tenant = t_res.scalar_one_or_none()

        amount = (
            selected_plan.price_brl
            if selected_plan is not None
            else float(settings.SUBSCRIPTION_PRICE_BRL)
        )
        cycle_days = (
            selected_plan.billing_cycle_days
            if selected_plan is not None
            else int(settings.SUBSCRIPTION_DAYS)
        )
        resolved_plan = (
            selected_plan
            if selected_plan is not None
            else await resolve_plan_for_payment(self.db, amount_cents=int(round(amount * 100)))
        )

        if not tenant:
            tenant = Tenant(
                name=f"Cliente Telegram {payer_telegram_id}" if payer_telegram_id else f"Cliente {payer_email}",
                telegram_id=payer_telegram_id,
                telegram_username=telegram_username,
                is_active=True,
                plan_id=resolved_plan.id,
            )
            self.db.add(tenant)
            await self.db.flush()

            assistant = AssistantConfig(
                tenant_id=tenant.id,
                slot_index=1,
                is_active=True,
                bot_name="Assistente WhatsApp",
                waha_session_name=build_waha_session_name(tenant.id, 1),
                waha_status="STOPPED"
            )
            self.db.add(assistant)
            await self.db.flush()
        elif not tenant.is_active:
            raise PermissionError("Esta conta está suspensa pelo administrador.")

        external_ref = f"sub_{uuid.uuid4().hex[:16]}"
        description = (
            f"Assinatura {resolved_plan.display_name} ({cycle_days} dias) - {tenant.id[:8]}"
        )
        email_to_use = payer_email or f"telegram_{payer_telegram_id}@meuassistente.ai"

        provider_res = await self.payment_provider.create_pix_payment(
            amount=amount,
            description=description,
            payer_email=email_to_use,
            external_reference=external_ref
        )

        # Unifica extração de dados do QR Code (PushinPay direto vs Mercado Pago aninhado)
        qr_code = provider_res.get("qr_code")
        qr_code_base64 = provider_res.get("qr_code_base64")

        if not qr_code and "point_of_interaction" in provider_res:
            mp_data = provider_res.get("point_of_interaction", {}).get("transaction_data", {})
            qr_code = mp_data.get("qr_code")
            qr_code_base64 = mp_data.get("qr_code_base64")

        transaction_id = str(provider_res.get("id"))

        payment = Payment(
            tenant_id=tenant.id,
            plan_id=selected_plan.id if selected_plan is not None else None,
            external_reference=external_ref,
            mercado_pago_id=transaction_id,
            amount=amount,
            status=provider_res.get("status", "pending"),
            qr_code=qr_code,
            qr_code_base64=qr_code_base64,
            payer_email=payer_email,
            payer_telegram_id=payer_telegram_id
        )
        self.db.add(payment)
        await self.db.commit()

        return {
            "payment_id": payment.id,
            "external_reference": external_ref,
            "transaction_id": transaction_id,
            "amount": amount,
            "plan_code": resolved_plan.code,
            "plan_name": resolved_plan.display_name,
            "status": payment.status,
            "qr_code": qr_code,
            "qr_code_base64": qr_code_base64,
            "tenant_id": tenant.id
        }

    async def handle_payment_approval(
        self,
        identifier: str,
        transaction_id: str | None = None,
        received_cents: int | None = None
    ) -> bool:
        """
        Processa a aprovação do pagamento, identificando pelo external_reference OU pelo ID da transação
        (PushinPay / Mercado Pago). Garante idempotência e validação de montante em centavos.
        """
        query = select(Payment).where(
            or_(
                Payment.external_reference == identifier,
                Payment.mercado_pago_id == identifier,
                Payment.mercado_pago_id == transaction_id
            )
        )
        res = await self.db.execute(query)
        payment = res.scalar_one_or_none()

        if not payment:
            logger.warning(f"Pagamento com identificador={identifier} / id={transaction_id} não encontrado.")
            return False

        if payment.status == "approved":
            logger.info(f"Pagamento {payment.id} já estava aprovado (Idempotência garantida).")
            return True

        # Validação de integridade de montante contra tampering
        if received_cents is not None:
            expected_cents = int(round(payment.amount * 100))
            if received_cents != expected_cents:
                logger.error(
                    f"SEGURANÇA: Valor recebido no webhook ({received_cents} centavos) "
                    f"diverge do valor esperado ({expected_cents} centavos) para o pagamento {payment.id}!"
                )
                return False

        now = datetime.now(UTC)
        # Update atômico condicional garante idempotência mesmo sob webhooks concorrentes
        claim_stmt = (
            update(Payment)
            .where(Payment.id == payment.id, Payment.status != "approved")
            .values(
                status="approved",
                approved_at=now,
                mercado_pago_id=transaction_id if transaction_id else payment.mercado_pago_id,
            )
        )
        claim_res = await self.db.execute(claim_stmt)
        if (claim_res.rowcount or 0) == 0:
            logger.info(f"Pagamento {payment.id} já aprovado por transação concorrente (Idempotência atômica).")
            return True

        await self.db.refresh(payment)

        t_query = select(Tenant).where(Tenant.id == payment.tenant_id)
        t_res = await self.db.execute(t_query)
        tenant = t_res.scalar_one_or_none()

        if tenant:
            if not tenant.is_active:
                logger.warning(f"Pagamento {payment.id} aprovado para tenant {tenant.id}, porém conta permanece suspensa.")
            approved_plan = await resolve_plan_for_payment(
                self.db, payment=payment, amount_cents=received_cents
            )
            tenant.plan_id = approved_plan.id
            add_days = (
                approved_plan.billing_cycle_days
                if payment.plan_id is not None
                else settings.SUBSCRIPTION_DAYS
            )

            current_until = tenant.subscription_active_until
            if current_until:
                if current_until.tzinfo is None:
                    current_until = current_until.replace(tzinfo=UTC)
                if current_until > now:
                    tenant.subscription_active_until = current_until + timedelta(days=add_days)
                else:
                    tenant.subscription_active_until = now + timedelta(days=add_days)
            else:
                tenant.subscription_active_until = now + timedelta(days=add_days)

            u_query = select(User).where(User.tenant_id == tenant.id)
            u_res = await self.db.execute(u_query)
            user = u_res.scalar_one_or_none()

            plain_password = None
            if not user:
                plain_password = generate_random_password()
                user_email = payment.payer_email or f"user_{tenant.id[:8]}@meuassistente.ai"
                new_user = User(
                    tenant_id=tenant.id,
                    email=user_email,
                    hashed_password=hash_password(plain_password),
                    role="owner",
                    is_active=True
                )
                self.db.add(new_user)
                await self.db.flush()
                user = new_user

            a_query = (
                select(AssistantConfig)
                .where(AssistantConfig.tenant_id == tenant.id)
                .order_by(AssistantConfig.slot_index.asc())
            )
            assistants = list((await self.db.execute(a_query)).scalars().all())
            if not assistants:
                first_assistant = AssistantConfig(
                    tenant_id=tenant.id,
                    slot_index=1,
                    is_active=True,
                    bot_name="Assistente WhatsApp",
                    waha_session_name=build_waha_session_name(tenant.id, 1),
                    waha_status="STOPPED",
                )
                self.db.add(first_assistant)
                assistants = [first_assistant]

            await self.db.commit()

            # Chamadas externas executadas em bloco seguro pós-commit
            primary_assistant = assistants[0] if assistants else None
            if primary_assistant:
                webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
                try:
                    await self.waha_provider.create_session(primary_assistant.waha_session_name, webhook_url)
                except Exception as e:
                    logger.warning(f"Erro ao auto-iniciar sessão WAHA após pagamento: {e!s}")

            if tenant.telegram_id:
                try:
                    await self._notify_telegram_payment_approved(
                        telegram_id=tenant.telegram_id,
                        tenant=tenant,
                        user_email=user.email,
                        plain_password=plain_password
                    )
                except Exception as e:
                    logger.error(f"Erro ao notificar Telegram após pagamento aprovado: {e!s}")

            # Notifica o administrador master sobre a nova venda/renovação PIX
            try:
                await self._notify_admin_payment_approved(
                    payment=payment,
                    tenant=tenant,
                    user_email=user.email,
                    is_new_customer=bool(plain_password)
                )
            except Exception as e:
                logger.error(f"Erro ao notificar administrador sobre venda PIX: {e!s}")

            return True

        await self.db.commit()
        return False

    async def _notify_telegram_payment_approved(
        self,
        telegram_id: int,
        tenant: Tenant,
        user_email: str,
        plain_password: str | None = None
    ) -> None:
        """Envia mensagem ao cliente no Telegram com a confirmação e credenciais de acesso."""
        from aiogram.utils.text_decorations import html_decoration

        from app.telegram_bot.bot import bot
        if not bot or settings.TELEGRAM_BOT_TOKEN.startswith("123456789:AAFake"):
            return

        formatted_date = tenant.subscription_active_until.strftime("%d/%m/%Y às %H:%M")
        safe_email = html_decoration.quote(user_email)
        msg = (
            f"🎉 <b>Pagamento Confirmado com Sucesso!</b>\n\n"
            f"Sua assinatura do <b>Assistente de IA para WhatsApp</b> está ativa até <b>{formatted_date}</b>.\n\n"
            f"🔑 <b>Dados de Acesso ao Painel Web:</b>\n"
            f"• <b>URL:</b> {settings.BASE_PUBLIC_URL}/login\n"
            f"• <b>Email:</b> <code>{safe_email}</code>\n"
        )

        if plain_password:
            msg += f"• <b>Senha provisória:</b> <code>{html_decoration.quote(plain_password)}</code>\n\n"
            msg += "<i>Recomendamos alterar sua senha após o primeiro login.</i>\n\n"
        else:
            msg += "\n"

        msg += (
            "👉 Acesse o painel para conectar seu WhatsApp via QR Code ou Pairing Code, "
            "configurar o prompt da sua IA e seus horários de atendimento!"
        )

        try:
            await bot.send_message(chat_id=telegram_id, text=msg, parse_mode="HTML")
        except Exception as e:
            logger.error(f"Falha ao enviar mensagem de confirmação para o Telegram ID {telegram_id}: {e!s}")

    async def _notify_admin_payment_approved(
        self,
        payment: Payment,
        tenant: Tenant,
        user_email: str,
        is_new_customer: bool = False
    ) -> None:
        """Envia alerta em tempo real ao administrador master quando um PIX é confirmado."""
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        from aiogram.utils.text_decorations import html_decoration

        from app.telegram_bot.bot import bot

        if not bot or not settings.ADMIN_TELEGRAM_ID or settings.TELEGRAM_BOT_TOKEN.startswith("123456789:AAFake"):
            return

        kind_label = "🆕 Nova Assinatura" if is_new_customer else "♻️ Renovação"
        safe_name = html_decoration.quote(tenant.name or "Cliente")
        safe_email = html_decoration.quote(user_email or "N/D")
        tx_ref = html_decoration.quote(payment.mercado_pago_id or payment.external_reference)
        tg_handle = (
            f"@{html_decoration.quote(tenant.telegram_username)}"
            if tenant.telegram_username
            else f"ID {tenant.telegram_id or 'N/D'}"
        )
        exp_str = (
            tenant.subscription_active_until.strftime("%d/%m/%Y %H:%M")
            if tenant.subscription_active_until
            else "N/D"
        )

        msg = (
            f"💸 <b>Venda PIX Confirmada!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Tipo:</b> {kind_label}\n"
            f"• <b>Valor:</b> <b>R$ {payment.amount:.2f}</b>\n"
            f"• <b>Cliente:</b> {safe_name} ({tg_handle})\n"
            f"• <b>Email:</b> <code>{safe_email}</code>\n"
            f"• <b>Ativa até:</b> {exp_str}\n"
            f"• <b>Transação:</b> <code>{tx_ref}</code>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🛡️ Painel Admin", callback_data="admin:refresh")]
        ])
        try:
            await bot.send_message(
                chat_id=settings.ADMIN_TELEGRAM_ID,
                text=msg,
                reply_markup=kb,
                parse_mode="HTML",
            )
        except Exception as e:
            logger.error(f"Falha ao notificar admin ({settings.ADMIN_TELEGRAM_ID}) sobre venda PIX: {e!s}")
