import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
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
from app.services.settings_service import load_runtime_settings

logger = logging.getLogger("app.telegram_bot.handlers")
router = Router(name="main_router")


def _has_public_web_url() -> bool:
    url = (settings.BASE_PUBLIC_URL or "").lower()
    return url.startswith(("https://", "http://")) and "localhost" not in url and "127.0.0.1" not in url


async def _safe_edit_or_send(
    event: Message | CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    toast: str | None = None,
) -> None:
    if isinstance(event, CallbackQuery):
        try:
            await event.message.edit_text(text, reply_markup=reply_markup)
            await event.answer(toast or "")
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                await event.answer(toast or "Já atualizado!")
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
        f"<b>OpenAI GPT-4o-mini</b> e <b>Google Gemini</b>!\n\n"
        f"📌 <b>O que você ganha:</b>\n"
        f"• Atendimento 24 horas por dia sem pausas\n"
        f"• Conexão fácil via QR Code ou Pairing Code\n"
        f"• Painel web completo e responsivo para configurar a inteligência do seu bot\n"
        f"• Respeito a horários de atendimento comercial\n"
        f"• Módulo opcional de número virtual temporário (Beta)\n\n"
        f"Selecione uma opção abaixo para começar:"
    )

    rows = [
        [InlineKeyboardButton(text="💳 Ver Planos & Assinar", callback_data="action:planos")],
        [InlineKeyboardButton(text="📊 Minha Assinatura", callback_data="action:status")],
    ]
    if _has_public_web_url():
        rows.append([InlineKeyboardButton(text="🌐 Acessar Painel Web", url=f"{settings.BASE_PUBLIC_URL}/login")])

    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.message(Command("planos"))
@router.callback_query(F.data == "action:planos")
async def handle_planos(event: Message | CallbackQuery):
    """Comando /planos ou callback: Apresenta o plano e botão para gerar PIX."""
    async with AsyncSessionLocal() as session:
        price_brl, sub_days = await load_runtime_settings(session)

    text = (
        f"⚡ <b>Plano Pro - Assistente IA WhatsApp</b>\n\n"
        f"💰 <b>Apenas R$ {price_brl:.2f} / {sub_days} dias</b>\n\n"
        f"✅ 1 Número de WhatsApp conectado via WAHA\n"
        f"✅ Integração com OpenAI GPT-4o-mini e Gemini Flash\n"
        f"✅ Atendimento inteligente ilimitado\n"
        f"✅ Painel de controle web mobile-first\n"
        f"✅ Ativação instantânea após o pagamento PIX\n\n"
        f"Clique no botão abaixo para gerar o seu PIX com ativação imediata:"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Pagar Agora com PIX", callback_data="action:pay_pix")],
        [InlineKeyboardButton(text="⬅️ Voltar", callback_data="action:start_menu")],
    ])
    await _safe_edit_or_send(event, text, kb)


@router.callback_query(F.data == "action:pay_pix")
async def handle_generate_pix(callback: CallbackQuery):
    """Gera a cobrança PIX para o usuário do Telegram."""
    user = callback.from_user
    await callback.answer("Gerando código PIX...", show_alert=False)

    try:
        async with AsyncSessionLocal() as session:
            await load_runtime_settings(session)
            payment_service = PaymentService(session)
            order = await payment_service.create_pix_order(
                payer_telegram_id=user.id,
                telegram_username=user.username,
                payer_email=f"telegram_{user.id}@meuassistente.ai"
            )
    except PermissionError:
        await callback.message.answer(
            "⛔ <b>Conta Suspensa</b>\n\nSua conta foi suspensa pelo administrador. Entre em contato com o suporte."
        )
        return
    except Exception as exc:
        logger.error(f"Erro ao gerar cobrança PIX para {user.id}: {exc!s}")
        await callback.message.answer(
            "⚠️ <b>Erro ao gerar cobrança PIX.</b>\n\nTente novamente em alguns instantes ou contate o suporte."
        )
        return

    qr_code = html_decoration.quote(str(order.get("qr_code") or ""))
    amount = order.get("amount")
    payment_id = str(order.get("payment_id") or "")

    text = (
        f"🧾 <b>Cobrança PIX Gerada com Sucesso!</b>\n\n"
        f"💵 <b>Valor:</b> R$ {amount:.2f}\n"
        f"⏱ <b>Validade:</b> 30 minutos\n\n"
        f"👇 <b>Código PIX Copia e Cola:</b>\n"
        f"<code>{qr_code}</code>\n\n"
        f"<i>Copie a chave acima e pague em qualquer aplicativo de banco. "
        f"Assim que o pagamento for aprovado, você receberá seus dados de acesso aqui!</i>"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Verificar Pagamento", callback_data=f"chkpay:{payment_id}")]
    ])

    await callback.message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("chkpay:"))
async def handle_check_pix_callback(callback: CallbackQuery):
    """Consulta o status do PIX no gateway sob demanda sem apagar o código Copia e Cola."""
    payment_id = callback.data.split("chkpay:", 1)[1].strip()
    user_id = callback.from_user.id

    async with AsyncSessionLocal() as session:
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
                "⏳ PIX ainda não compensado. Se acabou de pagar, aguarde alguns segundos e clique novamente.",
                show_alert=True,
            )
        except Exception as exc:
            logger.warning(f"Erro ao consultar PIX {payment_id} pelo bot: {exc!s}")
            await callback.answer("⚠️ Falha temporária ao consultar gateway. Tente em instantes.", show_alert=True)


@router.message(Command("status"))
@router.callback_query(F.data == "action:status")
async def handle_status(event: Message | CallbackQuery):
    """Comando /status ou callback: Consulta status da assinatura do usuário."""
    user = event.from_user
    async with AsyncSessionLocal() as session:
        price_brl, sub_days = await load_runtime_settings(session)
        query = select(Tenant).where(Tenant.telegram_id == user.id)
        res = await session.execute(query)
        tenant = res.scalar_one_or_none()

    if not tenant:
        text = (
            "🔍 Não encontramos nenhuma assinatura associada ao seu usuário.\n\n"
            f"Gostaria de contratar agora por apenas R$ {price_brl:.2f} ({sub_days} dias)?"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Ver Planos & Assinar", callback_data="action:planos")]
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
        text = (
            f"✅ <b>Assinatura Ativa!</b>\n\n"
            f"• <b>Plano:</b> Pro Assistente IA\n"
            f"• <b>Válida até:</b> {exp_date}\n"
            f"• <b>ID do Tenant:</b> <code>{html_decoration.quote(tenant.id[:8])}...</code>\n\n"
            f"Acesse o painel web para gerenciar seu assistente."
        )
        rows = []
        if _has_public_web_url():
            rows.append([InlineKeyboardButton(text="🌐 Acessar Painel Web", url=f"{settings.BASE_PUBLIC_URL}/login")])
        rows.append([InlineKeyboardButton(text="💳 Renovar / Estender", callback_data="action:planos")])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
    else:
        text = (
            "⚠️ <b>Sua assinatura está expirada ou inativa.</b>\n\n"
            "Renove agora para continuar utilizando seu assistente no WhatsApp sem interrupções."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Renovar Agora com PIX", callback_data="action:pay_pix")]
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
    rows = [
        [InlineKeyboardButton(text="💳 Ver Planos & Assinar", callback_data="action:planos")],
        [InlineKeyboardButton(text="📊 Minha Assinatura", callback_data="action:status")],
    ]
    if _has_public_web_url():
        rows.append([InlineKeyboardButton(text="🌐 Acessar Painel Web", url=f"{settings.BASE_PUBLIC_URL}/login")])

    await _safe_edit_or_send(callback, text, InlineKeyboardMarkup(inline_keyboard=rows))
