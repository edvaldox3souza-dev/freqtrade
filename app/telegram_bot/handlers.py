import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.text_decorations import html_decoration
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.payment import Payment
from app.models.tenant import Tenant
from app.providers.payment import get_payment_provider
from app.services.admin_service import PAID_STATUSES
from app.services.payment_service import PaymentService
from app.services.plan_service import (
    count_active_assistants,
    ensure_plans_seeded,
    get_tenant_plan,
)
from app.services.qr_helper import build_pix_qr_png_bytes
from app.services.settings_service import load_runtime_settings

logger = logging.getLogger("app.telegram_bot.handlers")
router = Router(name="main_router")


def _has_public_web_url() -> bool:
    url = (settings.BASE_PUBLIC_URL or "").lower()
    return url.startswith(("https://", "http://")) and "localhost" not in url and "127.0.0.1" not in url


def _build_start_menu_markup(user_id: int | None) -> InlineKeyboardMarkup:
    """Monta o menu principal do bot com atalho admin quando aplicável."""
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="💳 Ver Planos & Assinar", callback_data="action:planos")],
        [InlineKeyboardButton(text="📊 Minha Assinatura", callback_data="action:status")],
    ]
    if _has_public_web_url():
        rows.append([InlineKeyboardButton(text="🌐 Acessar Painel Web", url=f"{settings.BASE_PUBLIC_URL}/login")])
    if user_id and user_id == settings.ADMIN_TELEGRAM_ID:
        rows.append([InlineKeyboardButton(text="🛡️ Painel Admin", callback_data="admin:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _safe_edit_or_send(
    event: Message | CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    toast: str | None = None,
) -> None:
    if isinstance(event, CallbackQuery):
        photo_attr = getattr(event.message, "photo", None)
        if isinstance(photo_attr, (list, tuple)) and photo_attr:
            await event.message.answer(text, reply_markup=reply_markup)
            await event.answer(toast or "")
            return
        try:
            await event.message.edit_text(text, reply_markup=reply_markup)
            await event.answer(toast or "")
        except TelegramBadRequest as exc:
            err_lower = str(exc).lower()
            if "message is not modified" in err_lower:
                await event.answer(toast or "Já atualizado!")
            elif "no text" in err_lower or "can't be edited" in err_lower:
                await event.message.answer(text, reply_markup=reply_markup)
                await event.answer(toast or "")
            else:
                logger.warning(f"Erro ao editar mensagem no bot: {exc}")
                await event.answer()
    else:
        await event.answer(text, reply_markup=reply_markup)


@router.message(CommandStart())
async def handle_start(message: Message):
    """Comando /start: Boas-vindas e apresentação da plataforma."""
    user = message.from_user
    first_name = html_decoration.quote(user.first_name if user and user.first_name else "Cliente")

    text = (
        f"👋 Olá, <b>{first_name}</b>! Seja muito bem-vindo ao <b>AI WhatsApp SaaS</b>.\n\n"
        f"🤖 Transforme seu WhatsApp em uma máquina inteligente de vendas e atendimento automatizado com "
        f"<b>OpenAI</b>, <b>Google Gemini</b> ou <b>Eden AI</b>!\n\n"
        f"📌 <b>O que você ganha:</b>\n"
        f"• Atendimento 24 horas por dia sem pausas\n"
        f"• Conexão fácil via QR Code ou Pairing Code\n"
        f"• Painel web completo e responsivo para configurar a inteligência do seu bot\n"
        f"• Respeito a horários de atendimento comercial\n"
        f"• Módulo opcional de número virtual temporário (Beta)\n\n"
        f"Selecione uma opção abaixo para começar:"
    )

    kb = _build_start_menu_markup(user.id if user else None)
    await message.answer(text, reply_markup=kb)


@router.message(Command("planos"))
@router.callback_query(F.data == "action:planos")
async def handle_planos(event: Message | CallbackQuery):
    """Comando /planos ou callback: Apresenta os planos disponíveis e botões de pagamento PIX."""
    async with AsyncSessionLocal() as session:
        _, sub_days = await load_runtime_settings(session)
        plans = await ensure_plans_seeded(session)
        await session.commit()

    p_single = plans["single"]
    p_duo = plans["duo"]

    text = (
        f"⚡ <b>Planos ZapFlow AI • Assistente WhatsApp</b>\n\n"
        f"1️⃣ <b>{html_decoration.quote(p_single.display_name)}</b> — <b>R$ {p_single.price_brl:.2f}/{sub_days}d</b>\n"
        f"   • 1 WhatsApp conectado + OpenAI/Gemini BYOK ou Eden AI\n\n"
        f"2️⃣ <b>{html_decoration.quote(p_duo.display_name)}</b> — <b>R$ {p_duo.price_brl:.2f}/{sub_days}d</b>\n"
        f"   • Até <b>2 números de WhatsApp</b> independentes no mesmo painel\n\n"
        f"<i>Ativação automática após pagamento PIX. Escolha seu plano abaixo:</i>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 1 Bot • R$ {p_single.price_brl:.2f}", callback_data="action:pay_plan:single")],
        [InlineKeyboardButton(text=f"🚀 2 Bots • R$ {p_duo.price_brl:.2f}", callback_data="action:pay_plan:duo")],
        [InlineKeyboardButton(text="⬅️ Voltar", callback_data="action:start_menu")],
    ])
    await _safe_edit_or_send(event, text, kb)


@router.callback_query(F.data == "action:pay_pix")
@router.callback_query(F.data.startswith("action:pay_plan:"))
async def handle_generate_pix(callback: CallbackQuery):
    """Gera a cobrança PIX para o usuário do Telegram no plano selecionado."""
    user = callback.from_user
    plan_code = "single"
    if callback.data and callback.data.startswith("action:pay_plan:"):
        plan_code = callback.data.split("action:pay_plan:", 1)[1].strip() or "single"

    await callback.answer("Gerando código PIX...", show_alert=False)

    try:
        async with AsyncSessionLocal() as session:
            await load_runtime_settings(session)
            payment_service = PaymentService(session)
            order = await payment_service.create_pix_order(
                payer_telegram_id=user.id,
                telegram_username=user.username,
                payer_email=f"telegram_{user.id}@meuassistente.ai",
                plan_code=plan_code,
            )
    except PermissionError:
        await callback.message.answer(
            "⛔ <b>Conta Suspensa</b>\n\nSua conta foi suspensa pelo administrador. Entre em contato com o suporte.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Menu Inicial", callback_data="action:start_menu")]
            ]),
        )
        return
    except Exception as exc:
        logger.error(f"Erro ao gerar cobrança PIX para {user.id}: {exc!s}")
        await callback.message.answer(
            "⚠️ <b>Erro ao gerar cobrança PIX.</b>\n\nTente novamente em alguns instantes ou contate o suporte.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="⬅️ Planos", callback_data="action:planos"),
                    InlineKeyboardButton(text="🏠 Menu", callback_data="action:start_menu"),
                ]
            ]),
        )
        return

    qr_code = html_decoration.quote(str(order.get("qr_code") or ""))
    amount = order.get("amount")
    plan_name = html_decoration.quote(str(order.get("plan_name") or "Plano 1 Assistente"))
    payment_id = str(order.get("payment_id") or "")

    text = (
        f"🧾 <b>PIX Gerado • {plan_name}</b>\n\n"
        f"💵 <b>Valor:</b> R$ {amount:.2f}\n"
        f"⏱ <b>Validade:</b> 30 minutos\n\n"
        f"👇 <b>Código PIX Copia e Cola:</b>\n"
        f"<code>{qr_code}</code>\n\n"
        f"<i>Escaneie o QR Code ou copie o código acima. "
        f"Após pagar, clique em Verificar Pagamento!</i>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Verificar Pagamento", callback_data=f"chkpay:{payment_id}")],
        [
            InlineKeyboardButton(text="⬅️ Planos", callback_data="action:planos"),
            InlineKeyboardButton(text="🏠 Menu", callback_data="action:start_menu"),
        ],
    ])

    png_bytes = build_pix_qr_png_bytes(order.get("qr_code"), order.get("qr_code_base64"))
    if png_bytes:
        photo_file = BufferedInputFile(png_bytes, filename="pix_qrcode.png")
        if len(text) <= 1024:
            await callback.message.answer_photo(photo=photo_file, caption=text, reply_markup=kb)
            return
        await callback.message.answer_photo(photo=photo_file, caption=f"📲 QR Code PIX • {plan_name} (R$ {amount:.2f})")

    await callback.message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("chkpay:"))
async def handle_check_pix_callback(callback: CallbackQuery):
    """Consulta o status do PIX no gateway sob demanda sem apagar o código Copia e Cola."""
    payment_id = callback.data.split("chkpay:", 1)[1].strip()
    user_id = callback.from_user.id

    async with AsyncSessionLocal() as session:
        await load_runtime_settings(session)
        res = await session.execute(
            select(Payment).where(Payment.id == payment_id)
        )
        payment = res.scalar_one_or_none()
        if not payment:
            await callback.answer("Cobrança não encontrada.", show_alert=True)
            return

        t_res = await session.execute(select(Tenant).where(Tenant.id == payment.tenant_id))
        tenant = t_res.scalar_one_or_none()
        if not tenant or tenant.telegram_id != user_id:
            await callback.answer("Acesso negado.", show_alert=True)
            return

        if payment.status in PAID_STATUSES:
            await callback.answer("✅ Pagamento já confirmado! Veja seu acesso em /status.", show_alert=True)
            return

        if not payment.mercado_pago_id:
            await callback.answer("⏳ Aguardando confirmação do banco.", show_alert=True)
            return

        try:
            tx_info = await get_payment_provider().get_payment(payment.mercado_pago_id)
            remote_status = str(tx_info.get("status") or "").lower()
            if remote_status in PAID_STATUSES:
                raw_val = tx_info.get("value")
                cents = int(raw_val) if raw_val is not None else None
                approved = await PaymentService(session).handle_payment_approval(
                    identifier=payment.external_reference,
                    transaction_id=payment.mercado_pago_id,
                    received_cents=cents,
                )
                if approved:
                    await callback.answer("✅ Pagamento confirmado! Seus dados foram enviados.", show_alert=True)
                    return
            await callback.answer(
                f"⏳ Pagamento ainda pendente ({remote_status or 'created'}). Aguarde alguns segundos após pagar e tente de novo.",
                show_alert=True,
            )
        except ValueError as ve:
            await callback.answer(f"⚠️ {str(ve)[:180]}", show_alert=True)
        except Exception as exc:
            logger.warning(f"Erro ao consultar PIX {payment_id} pelo bot: {exc!s}")
            await callback.answer("⚠️ Falha temporária ao consultar gateway. Tente em instantes.", show_alert=True)


@router.message(Command("status"))
@router.callback_query(F.data == "action:status")
async def handle_status(event: Message | CallbackQuery):
    """Comando /status ou callback: Consulta status da assinatura do usuário."""
    user = event.from_user
    async with AsyncSessionLocal() as session:
        _, sub_days = await load_runtime_settings(session)
        plans = await ensure_plans_seeded(session)
        query = select(Tenant).where(Tenant.telegram_id == user.id)
        res = await session.execute(query)
        tenant = res.scalar_one_or_none()
        plan = await get_tenant_plan(session, tenant) if tenant else None
        active_assistants_cnt = await count_active_assistants(session, tenant.id) if tenant else 0

    if not tenant:
        p1 = plans["single"]
        p2 = plans["duo"]
        text = (
            "🔍 Não encontramos nenhuma assinatura associada ao seu usuário.\n\n"
            f"• <b>1 Assistente:</b> R$ {p1.price_brl:.2f} ({sub_days} dias)\n"
            f"• <b>2 Assistentes:</b> R$ {p2.price_brl:.2f} ({sub_days} dias)\n\n"
            "Escolha seu plano abaixo para começar:"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Ver Planos & Assinar", callback_data="action:planos")],
            [InlineKeyboardButton(text="⬅️ Voltar", callback_data="action:start_menu")],
        ])
    elif not tenant.is_active:
        text = (
            "⛔ <b>Conta Suspensa</b>\n\n"
            "Sua conta está suspensa pelo administrador. Entre em contato com o suporte para mais informações."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Menu Inicial", callback_data="action:start_menu")]
        ])
    elif tenant.has_active_subscription():
        exp_date = tenant.subscription_active_until.strftime("%d/%m/%Y às %H:%M")
        plan_name = html_decoration.quote(plan.display_name) if plan else "Plano 1 Assistente"
        max_bots = plan.max_assistants if plan else 1
        text = (
            f"✅ <b>Assinatura Ativa!</b>\n\n"
            f"• <b>Plano:</b> {plan_name}\n"
            f"• <b>Assistentes:</b> {active_assistants_cnt}/{max_bots}\n"
            f"• <b>Válida até:</b> {exp_date}\n"
            f"• <b>ID do Tenant:</b> <code>{html_decoration.quote(tenant.id[:8])}...</code>\n\n"
            f"Acesse o painel web para gerenciar seus assistentes."
        )
        rows = []
        if _has_public_web_url():
            rows.append([InlineKeyboardButton(text="🌐 Acessar Painel Web", url=f"{settings.BASE_PUBLIC_URL}/login")])
        rows.append([InlineKeyboardButton(text="💳 Renovar / Estender", callback_data="action:planos")])
        rows.append([InlineKeyboardButton(text="⬅️ Voltar", callback_data="action:start_menu")])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
    else:
        text = (
            "⚠️ <b>Sua assinatura está expirada ou inativa.</b>\n\n"
            "Renove agora para continuar utilizando seu assistente no WhatsApp sem interrupções."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Renovar Agora com PIX", callback_data="action:pay_pix")],
            [
                InlineKeyboardButton(text="💳 Planos", callback_data="action:planos"),
                InlineKeyboardButton(text="⬅️ Menu", callback_data="action:start_menu"),
            ],
        ])

    await _safe_edit_or_send(event, text, kb)


@router.callback_query(F.data == "action:start_menu")
async def handle_back_menu(callback: CallbackQuery):
    """Retorna ao menu inicial."""
    user = callback.from_user
    first_name = html_decoration.quote(user.first_name if user and user.first_name else "Cliente")
    text = (
        f"👋 Olá, <b>{first_name}</b>!\n\n"
        f"Selecione uma opção abaixo:"
    )
    kb = _build_start_menu_markup(user.id if user else None)
    await _safe_edit_or_send(callback, text, kb)
