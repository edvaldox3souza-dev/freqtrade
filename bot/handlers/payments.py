import logging

from aiogram import Router
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.utils.text_decorations import html_decoration
from sqlalchemy import select, update

from bot.callbacks import (
    AdminOrderCb,
    BuyPackCb,
    BuyPlanCb,
    OrderCancelCb,
    OrderCheckCb,
    OrderNotifyAdminCb,
)
from bot.config import settings
from bot.database import get_session
from bot.models import Order, Plan, ResellerPackage
from bot.services.iptv_service import get_or_create_user
from bot.services.order_service import (
    confirm_order_payment,
    create_plan_order,
    create_reseller_pack_order,
    format_account_card,
    format_brl,
)
from bot.services.pix_service import (
    PixChargeResult,
    check_pushinpay_payment_details,
)
from bot.services.settings_service import get_effective_pix_config
from bot.ui import back_home_keyboard, payment_keyboard, safe_edit_or_send

logger = logging.getLogger("brazil_iptv.payments")
router = Router(name="payments_router")


async def _send_pix_invoice(
    query: CallbackQuery,
    order: Order,
    pix: PixChargeResult,
    item_title: str,
) -> None:
    safe_title = html_decoration.quote(item_title)
    kb = payment_keyboard(order.id, allow_check=(pix.mode == "PUSHINPAY"))

    if pix.mode in ("PUSHINPAY", "STATIC_PIX") and pix.pix_code:
        safe_pix = html_decoration.quote(pix.pix_code)
        body = (
            f"💳 <b>Pagamento PIX — Pedido #{order.id}</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📦 <b>Item:</b> {safe_title}\n"
            f"💰 <b>Valor:</b> <code>{format_brl(order.amount_cents)}</code>\n\n"
            f"📋 <b>PIX Copia e Cola:</b>\n<code>{safe_pix}</code>\n\n"
            "<i>Pague no app do seu banco e clique em Verificar PIX ou Já Paguei.</i>"
        )
        if pix.qr_png_bytes and query.message:
            photo = BufferedInputFile(pix.qr_png_bytes, filename=f"pix_{order.id}.png")
            if len(body) <= 1000:
                await query.message.answer_photo(photo=photo, caption=body, reply_markup=kb)
            else:
                await query.message.answer_photo(
                    photo=photo,
                    caption=(
                        f"💳 <b>QR Code PIX — Pedido #{order.id}</b> "
                        f"({format_brl(order.amount_cents)})"
                    ),
                )
                await query.message.answer(body, reply_markup=kb)
            await query.answer()
            return
        await safe_edit_or_send(query, body, kb)
        return

    # Modo sem chave PIX configurada ainda -> encaminha para aprovação/atendimento
    support = html_decoration.quote(settings.SUPPORT_USERNAME or "@suporte")
    body = (
        f"🧾 <b>Pedido #{order.id} Registrado</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>Item:</b> {safe_title}\n"
        f"💰 <b>Valor:</b> <code>{format_brl(order.amount_cents)}</code>\n\n"
        f"📲 Solicite a chave PIX ou envie o comprovante para {support} "
        "e clique em <b>✅ Já Paguei</b>."
    )
    await safe_edit_or_send(query, body, kb)


@router.callback_query(BuyPlanCb.filter())
async def cb_buy_plan(query: CallbackQuery, callback_data: BuyPlanCb) -> None:
    u = query.from_user
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=u.id, username=u.username, full_name=u.full_name
        )
        plan = (
            await session.execute(
                select(Plan).where(Plan.id == callback_data.plan_id, Plan.is_active.is_(True))
            )
        ).scalar_one_or_none()
        if not plan:
            await query.answer("Plano indisponível.", show_alert=True)
            return
        order, pix = await create_plan_order(session, user, plan)

    await _send_pix_invoice(query, order, pix, plan.name)


@router.callback_query(BuyPackCb.filter())
async def cb_buy_pack(query: CallbackQuery, callback_data: BuyPackCb) -> None:
    u = query.from_user
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=u.id, username=u.username, full_name=u.full_name
        )
        pack = (
            await session.execute(
                select(ResellerPackage).where(
                    ResellerPackage.id == callback_data.pack_id,
                    ResellerPackage.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if not pack:
            await query.answer("Pacote indisponível.", show_alert=True)
            return
        order, pix = await create_reseller_pack_order(session, user, pack)

    await _send_pix_invoice(query, order, pix, f"Revenda {pack.name}")


@router.callback_query(OrderCheckCb.filter())
async def cb_check_order_pix(query: CallbackQuery, callback_data: OrderCheckCb) -> None:
    u = query.from_user
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=u.id, username=u.username, full_name=u.full_name
        )
        order = (
            await session.execute(
                select(Order).where(Order.id == callback_data.order_id, Order.user_id == user.id)
            )
        ).scalar_one_or_none()
        if not order:
            await query.answer("Pedido não encontrado.", show_alert=True)
            return
        if order.status == "PAID":
            await query.answer("Este pedido já foi confirmado!", show_alert=True)
            return
        if order.status == "CANCELLED":
            await query.answer("Este pedido foi cancelado.", show_alert=True)
            return
        if order.payment_provider != "PUSHINPAY" or not order.external_payment_id:
            await query.answer("Use o botão 'Já Paguei' para enviar para análise.", show_alert=True)
            return

        try:
            cfg = await get_effective_pix_config(session)
            status, val_cents = await check_pushinpay_payment_details(
                order.external_payment_id,
                pushinpay_token=cfg.pushinpay_token,
                pushinpay_api_url=cfg.pushinpay_api_url,
            )
        except Exception as exc:
            logger.warning("Erro ao consultar PushinPay pedido #%s: %s", order.id, exc)
            await query.answer(
                "Não foi possível consultar agora. Tente em instantes.", show_alert=True
            )
            return

        if status not in ("paid", "approved", "completed", "settled"):
            await query.answer(
                f"Status atual do PIX: {status}. Aguarde compensação.", show_alert=True
            )
            return
        if val_cents is not None and val_cents < order.amount_cents:
            await query.answer(
                "Valor pago diverge do valor do pedido. Contate o suporte.", show_alert=True
            )
            return

        ok, _, account, msg = await confirm_order_payment(session, order.id)

    if not ok:
        await query.answer(msg, show_alert=True)
        return

    if account:
        await safe_edit_or_send(query, format_account_card(account), back_home_keyboard())
    else:
        if order.order_type == "PLAN" and settings.ADMIN_TELEGRAM_ID and query.bot:
            try:
                await query.bot.send_message(
                    settings.ADMIN_TELEGRAM_ID,
                    f"📦 <b>PIX Pago com Estoque Zerado</b>\n"
                    f"Pedido: <code>#{order.id}</code>\n"
                    f"Cliente: {html_decoration.quote(u.full_name)} (<code>{u.id}</code>)\n"
                    f"Use: <code>/entregar {order.id} host|usuario|senha</code>",
                )
            except Exception as exc:
                logger.warning("Falha ao notificar admin sobre pedido #%s: %s", order.id, exc)
        safe_msg = html_decoration.quote(msg)
        await safe_edit_or_send(
            query,
            f"✅ <b>Pedido #{order.id} Confirmado!</b>\n━━━━━━━━━━━━━━━━━━━━━━\n{safe_msg}",
            back_home_keyboard(),
        )


@router.callback_query(OrderNotifyAdminCb.filter())
async def cb_notify_admin_paid(query: CallbackQuery, callback_data: OrderNotifyAdminCb) -> None:
    u = query.from_user
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=u.id, username=u.username, full_name=u.full_name
        )
        order = (
            await session.execute(
                select(Order).where(Order.id == callback_data.order_id, Order.user_id == user.id)
            )
        ).scalar_one_or_none()
        if not order:
            await query.answer("Pedido não encontrado.", show_alert=True)
            return
        if order.status == "PAID":
            await query.answer("Este pedido já foi aprovado!", show_alert=True)
            return
        if order.status == "CANCELLED":
            await query.answer("Este pedido foi cancelado.", show_alert=True)
            return
        if order.status == "WAITING_ADMIN":
            await query.answer(
                "Este pedido já está na fila de análise do administrador.", show_alert=True
            )
            return

        upd = await session.execute(
            update(Order)
            .where(Order.id == order.id, Order.status == "PENDING")
            .values(status="WAITING_ADMIN")
        )
        await session.commit()
        if upd.rowcount != 1:
            await query.answer("Este pedido já foi encaminhado para análise.", show_alert=True)
            return

    if settings.ADMIN_TELEGRAM_ID and query.bot:
        admin_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Aprovar",
                        callback_data=AdminOrderCb(action="approve", order_id=order.id).pack(),
                    ),
                    InlineKeyboardButton(
                        text="❌ Recusar",
                        callback_data=AdminOrderCb(action="reject", order_id=order.id).pack(),
                    ),
                ]
            ]
        )
        user_mention = f"@{u.username}" if u.username else f"ID {u.id}"
        safe_uname = html_decoration.quote(u.full_name)
        safe_mention = html_decoration.quote(user_mention)
        try:
            await query.bot.send_message(
                settings.ADMIN_TELEGRAM_ID,
                f"💸 <b>Aviso de Pagamento — Pedido #{order.id}</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 <b>Cliente:</b> {safe_uname} ({safe_mention})\n"
                f"📦 <b>Tipo:</b> {order.order_type}\n"
                f"💰 <b>Valor:</b> <code>{format_brl(order.amount_cents)}</code>\n\n"
                "<i>Valide o recebimento no seu banco e aprove abaixo:</i>",
                reply_markup=admin_kb,
            )
        except Exception as exc:
            logger.warning("Erro ao notificar admin sobre pedido #%s: %s", order.id, exc)

    await safe_edit_or_send(
        query,
        f"⏳ <b>Pedido #{order.id} em Análise</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Avisamos o administrador sobre o seu pagamento PIX.\n"
        "Assim que confirmado, você receberá seu acesso aqui automaticamente!",
        back_home_keyboard(),
    )


@router.callback_query(OrderCancelCb.filter())
async def cb_cancel_order(query: CallbackQuery, callback_data: OrderCancelCb) -> None:
    u = query.from_user
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=u.id, username=u.username, full_name=u.full_name
        )
        res = await session.execute(
            update(Order)
            .where(
                Order.id == callback_data.order_id,
                Order.user_id == user.id,
                Order.status.in_(["PENDING", "WAITING_ADMIN"]),
            )
            .values(status="CANCELLED")
        )
        await session.commit()
        if res.rowcount != 1:
            existing = (
                await session.execute(
                    select(Order).where(
                        Order.id == callback_data.order_id, Order.user_id == user.id
                    )
                )
            ).scalar_one_or_none()
            if existing and existing.status == "PAID":
                await query.answer(
                    "Este pedido já foi pago e não pode ser cancelado.", show_alert=True
                )
            else:
                await query.answer("Pedido já cancelado ou indisponível.", show_alert=True)
            return

    await safe_edit_or_send(
        query,
        f"❌ <b>Pedido #{callback_data.order_id} Cancelado</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Você pode gerar um novo pedido quando desejar.",
        back_home_keyboard(),
    )
