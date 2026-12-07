import asyncio
import logging
from datetime import UTC, datetime, timedelta

from aiogram import F, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.text_decorations import html_decoration
from sqlalchemy import delete, func, select, update

from bot.callbacks import AdminActionCb, AdminOrderCb, AdminPresetCb
from bot.config import settings
from bot.database import get_session
from bot.models import ChannelItem, IPTVAccount, Order, Plan, User
from bot.services.auth_service import generate_reseller_web_credentials, hash_password
from bot.services.channel_service import (
    get_catalog_summary,
    import_channels_from_text,
    import_channels_from_url,
)
from bot.services.iptv_service import (
    _parse_iptv_line,
    add_stock_accounts_bulk,
    count_available_stock,
)
from bot.services.order_service import confirm_order_payment, format_account_card, format_brl
from bot.services.pix_service import test_pushinpay_connection
from bot.services.settings_service import (
    KEY_PIX_KEY,
    KEY_PUSHINPAY_TOKEN,
    delete_m3u_preset,
    get_effective_pix_config,
    get_saved_m3u_lists,
    mask_secret,
    save_m3u_preset,
    set_dynamic_setting,
)
from bot.ui import (
    admin_channels_keyboard,
    admin_home_keyboard,
    admin_pix_keyboard,
    admin_stock_type_keyboard,
    back_home_keyboard,
    safe_edit_or_send,
)

logger = logging.getLogger("brazil_iptv.admin")
router = Router(name="admin_router")

SAFE_BROADCAST_DELAY = 0.04  # 25 msgs/s conforme limite seguro da Telegram Bot API


class AdminStates(StatesGroup):
    waiting_stock_lines = State()
    waiting_broadcast_text = State()
    waiting_pushinpay_token = State()
    waiting_pix_key = State()
    waiting_reseller_credits = State()
    waiting_channels_m3u = State()
    waiting_preset_save = State()


def _is_admin(telegram_id: int | None) -> bool:
    return bool(telegram_id and telegram_id == settings.ADMIN_TELEGRAM_ID)


async def _render_admin_home(event: Message | CallbackQuery) -> None:
    async with get_session() as session:
        users_total = int((await session.execute(select(func.count(User.id)))).scalar_one() or 0)
        resellers_total = int(
            (
                await session.execute(select(func.count(User.id)).where(User.is_reseller.is_(True)))
            ).scalar_one()
            or 0
        )
        stock_paid = await count_available_stock(session, is_trial=False)
        stock_trial = await count_available_stock(session, is_trial=True)
        stock_avail = stock_paid + stock_trial
        pending_orders = int(
            (
                await session.execute(
                    select(func.count(Order.id)).where(
                        Order.status.in_(["PENDING", "WAITING_ADMIN"])
                    )
                )
            ).scalar_one()
            or 0
        )
        revenue_cents = int(
            (
                await session.execute(
                    select(func.coalesce(func.sum(Order.amount_cents), 0)).where(
                        Order.status == "PAID"
                    )
                )
            ).scalar_one()
            or 0
        )

    text = (
        "🛡️ <b>Painel Administrativo — Brazil IPTV</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>Usuários:</b> <code>{users_total}</code> "
        f"(Revendedores: <code>{resellers_total}</code>)\n"
        f"📦 <b>Estoque disponível:</b> <code>{stock_avail}</code> contas "
        f"(<code>{stock_paid}</code> pagas • <code>{stock_trial}</code> teste)\n"
        f"⏳ <b>Pedidos pendentes:</b> <code>{pending_orders}</code>\n"
        f"💰 <b>Receita confirmada:</b> <code>{format_brl(revenue_cents)}</code>\n\n"
        "<i>Comandos rápidos: /entregar ID host|user|pass</i>"
    )
    await safe_edit_or_send(event, text, admin_home_keyboard())


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    await _render_admin_home(message)


@router.callback_query(AdminActionCb.filter(F.action == "home"))
async def cb_admin_home(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    await _render_admin_home(query)


@router.callback_query(AdminActionCb.filter(F.action == "pending"))
async def cb_admin_pending(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return

    async with get_session() as session:
        orders = list(
            (
                await session.execute(
                    select(Order)
                    .where(Order.status.in_(["PENDING", "WAITING_ADMIN"]))
                    .order_by(Order.id.desc())
                    .limit(6)
                )
            ).scalars()
        )

    if not orders:
        await safe_edit_or_send(
            query,
            "⏳ <b>Pedidos Pendentes</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Nenhum pedido aguardando aprovação.",
            admin_home_keyboard(),
        )
        return

    rows: list[list[InlineKeyboardButton]] = []
    lines = ["⏳ <b>Últimos Pedidos Pendentes</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    for o in orders:
        lines.append(
            f"• <b>#{o.id}</b> — {o.order_type} • "
            f"<code>{format_brl(o.amount_cents)}</code> ({o.status})"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"✅ Aprovar #{o.id}"[:15],
                    callback_data=AdminOrderCb(action="approve", order_id=o.id).pack(),
                ),
                InlineKeyboardButton(
                    text=f"❌ Recusar #{o.id}"[:15],
                    callback_data=AdminOrderCb(action="reject", order_id=o.id).pack(),
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 Painel Admin",
                callback_data=AdminActionCb(action="home").pack(),
            )
        ]
    )
    await safe_edit_or_send(query, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(AdminOrderCb.filter())
async def cb_admin_order_decision(
    query: CallbackQuery, callback_data: AdminOrderCb, state: FSMContext
) -> None:
    await state.clear()
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return

    if callback_data.action == "reject":
        async with get_session() as session:
            upd = await session.execute(
                update(Order)
                .where(
                    Order.id == callback_data.order_id,
                    Order.status.in_(["PENDING", "WAITING_ADMIN"]),
                )
                .values(status="CANCELLED")
            )
            await session.commit()
            if upd.rowcount != 1:
                await query.answer(
                    f"Pedido #{callback_data.order_id} já foi pago ou cancelado.",
                    show_alert=True,
                )
                return
            rejected_order = (
                await session.execute(select(Order).where(Order.id == callback_data.order_id))
            ).scalar_one_or_none()
            buyer_tg_id = None
            if rejected_order:
                buyer = (
                    await session.execute(select(User).where(User.id == rejected_order.user_id))
                ).scalar_one_or_none()
                buyer_tg_id = buyer.telegram_id if buyer else None

        if buyer_tg_id and query.bot:
            try:
                await query.bot.send_message(
                    buyer_tg_id,
                    f"❌ <b>Pedido #{callback_data.order_id} Recusado</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    "O pagamento não foi confirmado pelo administrador. "
                    "Caso tenha pago, entre em contato com o suporte.",
                    reply_markup=back_home_keyboard(),
                )
            except Exception as exc:
                logger.warning("Erro ao notificar recusa para %s: %s", buyer_tg_id, exc)

        await query.answer(f"Pedido #{callback_data.order_id} recusado.", show_alert=True)
        await _render_admin_home(query)
        return

    if callback_data.action != "approve":
        await query.answer("Ação desconhecida.", show_alert=True)
        return

    async with get_session() as session:
        ok, order, account, msg = await confirm_order_payment(session, callback_data.order_id)
        buyer_tg_id = None
        if order:
            buyer = (
                await session.execute(select(User).where(User.id == order.user_id))
            ).scalar_one_or_none()
            buyer_tg_id = buyer.telegram_id if buyer else None

    if not ok or not order:
        await query.answer(msg, show_alert=True)
        return

    if buyer_tg_id and query.bot:
        try:
            if account:
                await query.bot.send_message(
                    buyer_tg_id,
                    format_account_card(account, title=f"Pedido #{order.id} Aprovado"),
                    reply_markup=back_home_keyboard(),
                )
            else:
                await query.bot.send_message(
                    buyer_tg_id,
                    f"✅ <b>Pedido #{order.id} Aprovado!</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"{html_decoration.quote(msg)}",
                    reply_markup=back_home_keyboard(),
                )
        except Exception as exc:
            logger.warning("Erro ao notificar cliente %s: %s", buyer_tg_id, exc)

    await query.answer(f"Pedido #{order.id} aprovado!", show_alert=True)
    await _render_admin_home(query)


@router.callback_query(AdminActionCb.filter(F.action == "stock"))
async def cb_admin_stock_start(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    await safe_edit_or_send(
        query,
        "📥 <b>Adicionar Estoque IPTV</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Escolha em qual estoque deseja inserir as contas:\n\n"
        "• <b>Estoque Pago:</b> usado em assinaturas e painel de revenda\n"
        "• <b>Estoque Teste (6h):</b> usado no botão de Teste Grátis",
        admin_stock_type_keyboard(),
    )


@router.callback_query(AdminActionCb.filter(F.action.in_(["stock_paid", "stock_trial"])))
async def cb_admin_stock_choose_type(
    query: CallbackQuery, callback_data: AdminActionCb, state: FSMContext
) -> None:
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    is_trial = callback_data.action == "stock_trial"
    await state.set_state(AdminStates.waiting_stock_lines)
    await state.update_data(is_trial=is_trial)
    tipo_label = "Teste Grátis (6h)" if is_trial else "Pago (Planos/Revenda)"
    await safe_edit_or_send(
        query,
        f"📥 <b>Adicionar Estoque — {tipo_label}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie uma ou mais linhas (1 conta por linha) no formato:\n"
        "<code>http://servidor.com:8080|usuario|senha</code>\n"
        "ou cole a URL M3U completa:\n"
        "<code>http://servidor.com:8080/get.php?username=u&password=p</code>\n\n"
        "<i>Envie /cancel para cancelar.</i>",
        admin_home_keyboard(),
    )


@router.message(AdminStates.waiting_stock_lines, Command("cancel"))
async def msg_admin_stock_cancel(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await _render_admin_home(message)


@router.message(AdminStates.waiting_stock_lines, F.text, ~F.text.startswith("/"))
async def msg_admin_stock_lines(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("⚠️ Envie ao menos uma linha válida ou /cancel.")
        return

    data = await state.get_data()
    is_trial = bool(data.get("is_trial", False))
    async with get_session() as session:
        added = await add_stock_accounts_bulk(session, raw, is_trial=is_trial)
        avail_type = await count_available_stock(session, is_trial=is_trial)
        avail_total = await count_available_stock(session)

    tipo_label = "Teste Grátis (6h)" if is_trial else "Pago"
    await state.clear()
    await safe_edit_or_send(
        message,
        f"✅ <b>Estoque {tipo_label} Atualizado</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Contas adicionadas: <code>{added}</code>\n"
        f"• Disponível ({tipo_label}): <code>{avail_type}</code>\n"
        f"• Total geral disponível: <code>{avail_total}</code>",
        admin_home_keyboard(),
    )


@router.message(Command("entregar"))
async def cmd_manual_deliver(message: Message, state: FSMContext) -> None:
    """Uso: /entregar <order_id> <host|user|pass ou URL M3U>"""
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not (parts[1].isascii() and parts[1].isdecimal()):
        await message.answer("Uso: <code>/entregar 12 http://dns:8080|usuario|senha</code>")
        return

    order_id = int(parts[1])
    parsed = _parse_iptv_line(parts[2])
    if not parsed:
        await message.answer("⚠️ Formato inválido. Use <code>host|usuario|senha</code> ou URL M3U.")
        return

    async with get_session() as session:
        order = (
            await session.execute(select(Order).where(Order.id == order_id))
        ).scalar_one_or_none()
        if not order:
            await message.answer("Pedido não encontrado.")
            return
        if order.order_type == "RESELLER_PACK":
            await message.answer(
                "⚠️ Este pedido é de pacote de créditos de revenda. "
                "Aprove pelo botão em /admin -> Pedidos Pendentes."
            )
            return
        if order.status == "CANCELLED":
            await message.answer(f"⚠️ O pedido #{order_id} está CANCELADO e não pode ser entregue.")
            return
        if order.status == "PAID" and not order.delivery_pending:
            await message.answer(
                f"⚠️ O pedido #{order_id} já foi entregue anteriormente "
                f"({html_decoration.quote(order.delivered_summary or 'já concluído')})."
            )
            return

        now = datetime.now(UTC)
        if order.order_type == "TRIAL":
            expires_at = now + timedelta(hours=6)
            screens = 1
        else:
            duration_days = 30
            screens = 1
            if order.plan_id:
                plan = (
                    await session.execute(select(Plan).where(Plan.id == order.plan_id))
                ).scalar_one_or_none()
                if plan:
                    duration_days = plan.duration_days
                    screens = plan.screens
            expires_at = now + timedelta(days=duration_days)

        buyer = (await session.execute(select(User).where(User.id == order.user_id))).scalar_one()
        account = IPTVAccount(
            host=(parsed["host"] or "")[:255],
            username=(parsed["username"] or "")[:128],
            password=(parsed["password"] or "")[:128],
            m3u_url=parsed["m3u_url"],
            max_connections=screens,
            is_trial=(order.order_type == "TRIAL"),
            is_used=True,
            assigned_user_id=buyer.id,
            assigned_order_id=order.id,
            client_label=None,
            expires_at=expires_at,
        )
        session.add(account)
        order.status = "PAID"
        order.paid_at = order.paid_at or now
        order.delivery_pending = False
        order.delivered_summary = f"Entrega manual: {account.username}"
        await session.commit()

    if message.bot:
        try:
            await message.bot.send_message(
                buyer.telegram_id,
                format_account_card(account, title=f"Acesso Liberado — Pedido #{order.id}"),
                reply_markup=back_home_keyboard(),
            )
        except Exception as exc:
            logger.warning("Erro ao enviar entrega manual para %s: %s", buyer.telegram_id, exc)
    await message.answer(f"✅ Acesso entregue ao cliente do pedido #{order_id}!")


@router.callback_query(AdminActionCb.filter(F.action == "broadcast"))
async def cb_admin_broadcast_start(query: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_broadcast_text)
    await safe_edit_or_send(
        query,
        "📢 <b>Enviar Broadcast</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Digite a mensagem de aviso/promoção para enviar a todos os usuários ativos.\n"
        "<i>(Envio seguro limitado a 25 msgs/s. Envie /cancel para cancelar).</i>",
        admin_home_keyboard(),
    )


@router.message(AdminStates.waiting_broadcast_text, Command("cancel"))
async def msg_admin_broadcast_cancel(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await _render_admin_home(message)


@router.message(AdminStates.waiting_broadcast_text, F.text, ~F.text.startswith("/"))
async def msg_admin_broadcast_send(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("⚠️ Mensagem vazia ou envie /cancel.")
        return
    await state.clear()

    async with get_session() as session:
        users = list(
            (await session.execute(select(User).where(User.is_blocked.is_(False)))).scalars()
        )

    sent = 0
    blocked = 0
    safe_text = html_decoration.quote(text)
    for user in users:
        if not message.bot:
            break
        try:
            await message.bot.send_message(
                user.telegram_id,
                f"📢 <b>Comunicado Brazil IPTV</b>\n━━━━━━━━━━━━━━━━━━━━━━\n{safe_text}",
            )
            sent += 1
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
            try:
                await message.bot.send_message(
                    user.telegram_id,
                    f"📢 <b>Comunicado Brazil IPTV</b>\n━━━━━━━━━━━━━━━━━━━━━━\n{safe_text}",
                )
                sent += 1
            except Exception as retry_exc:
                logger.warning("Falha no reenvio para %s: %s", user.telegram_id, retry_exc)
        except TelegramForbiddenError:
            blocked += 1
            async with get_session() as session:
                await session.execute(
                    update(User).where(User.id == user.id).values(is_blocked=True)
                )
                await session.commit()
        except Exception as send_exc:
            logger.warning("Falha no broadcast para %s: %s", user.telegram_id, send_exc)
        await asyncio.sleep(SAFE_BROADCAST_DELAY)

    await message.answer(
        f"✅ Broadcast concluído!\n"
        f"• Enviados: <code>{sent}</code>\n"
        f"• Bloqueados: <code>{blocked}</code>",
        reply_markup=admin_home_keyboard(),
    )


async def _render_pix_config(event: Message | CallbackQuery) -> None:
    async with get_session() as session:
        cfg = await get_effective_pix_config(session)
    wh_base = settings.effective_website_url()
    wh_url = f"{wh_base}/webhook/pushinpay"
    pp_status = (
        f"🟢 <code>{html_decoration.quote(mask_secret(cfg.pushinpay_token))}</code>"
        if cfg.pushinpay_token
        else "⚪ Não configurado"
    )
    pix_status = (
        f"🟢 <code>{html_decoration.quote(mask_secret(cfg.pix_key))}</code>"
        if cfg.pix_key
        else "⚪ Não configurado"
    )
    text = (
        "💳 <b>Configuração PIX &amp; PushinPay</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔑 <b>Token PushinPay:</b> {pp_status}\n"
        f"🏷️ <b>Chave PIX Manual:</b> {pix_status}\n"
        f"🌐 <b>Webhook PushinPay:</b>\n<code>{html_decoration.quote(wh_url)}</code>\n\n"
        "<i>Com o token PushinPay salvo, o PIX automático com QR Code e "
        "baixa instantânea por webhook é ativado imediatamente.</i>"
    )
    await safe_edit_or_send(event, text, admin_pix_keyboard())


@router.callback_query(AdminActionCb.filter(F.action == "pix_cfg"))
async def cb_admin_pix_cfg(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    await _render_pix_config(query)


@router.callback_query(AdminActionCb.filter(F.action == "set_pp"))
async def cb_admin_set_pushinpay(query: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_pushinpay_token)
    await safe_edit_or_send(
        query,
        "🔑 <b>Configurar Token PushinPay</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie agora o seu <b>Bearer Token</b> da PushinPay.\n\n"
        "• Para remover o token salvo, envie <code>limpar</code>\n"
        "• Para cancelar, envie <code>/cancel</code>",
        admin_pix_keyboard(),
    )


@router.message(AdminStates.waiting_pushinpay_token, Command("cancel"))
async def msg_admin_pushinpay_cancel(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await _render_pix_config(message)


@router.message(AdminStates.waiting_pushinpay_token, F.text, ~F.text.startswith("/"))
async def msg_admin_pushinpay_token(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("⚠️ Token vazio. Envie o token, <code>limpar</code> ou /cancel.")
        return

    val = "" if raw.lower() == "limpar" else raw
    async with get_session() as session:
        await set_dynamic_setting(session, KEY_PUSHINPAY_TOKEN, val)
    await state.clear()
    try:
        await message.delete()
    except Exception:
        logger.debug("Não foi possível apagar mensagem com token PushinPay do chat.")
    await _render_pix_config(message)


@router.callback_query(AdminActionCb.filter(F.action == "set_pix"))
async def cb_admin_set_pix_key(query: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_pix_key)
    await safe_edit_or_send(
        query,
        "🏷️ <b>Configurar Chave PIX Manual (Fallback)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie a chave PIX (CPF/CNPJ, E-mail, Telefone ou Chave Aleatória).\n\n"
        "• Para limpar, envie <code>limpar</code>\n"
        "• Para cancelar, envie <code>/cancel</code>",
        admin_pix_keyboard(),
    )


@router.message(AdminStates.waiting_pix_key, Command("cancel"))
async def msg_admin_pix_key_cancel(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await _render_pix_config(message)


@router.message(AdminStates.waiting_pix_key, F.text, ~F.text.startswith("/"))
async def msg_admin_pix_key(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("⚠️ Chave PIX vazia. Envie a chave, <code>limpar</code> ou /cancel.")
        return

    val = "" if raw.lower() == "limpar" else raw
    async with get_session() as session:
        await set_dynamic_setting(session, KEY_PIX_KEY, val)
    await state.clear()
    await _render_pix_config(message)


@router.callback_query(AdminActionCb.filter(F.action == "test_pp"))
async def cb_admin_test_pushinpay(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    async with get_session() as session:
        cfg = await get_effective_pix_config(session)
    _ok, info = await test_pushinpay_connection(cfg.pushinpay_token, cfg.pushinpay_api_url)
    await query.answer(info[:190], show_alert=True)


@router.callback_query(AdminActionCb.filter(F.action == "resellers"))
async def cb_admin_resellers(query: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(query.from_user.id):
        await query.answer("Acesso restrito.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_reseller_credits)
    async with get_session() as session:
        resellers = list(
            (
                await session.execute(
                    select(User)
                    .where(User.is_reseller.is_(True))
                    .order_by(User.reseller_credits.desc(), User.id.asc())
                    .limit(10)
                )
            ).scalars()
        )
    lines = ["🤝 <b>Gestão de Revendedores</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    if resellers:
        for r in resellers:
            w = r.web_login or "sem login web"
            lines.append(
                f"• <code>{r.telegram_id}</code> ({html_decoration.quote(r.full_name)}) — "
                f"<b>{r.reseller_credits}</b> créd. • site: <code>{html_decoration.quote(w)}</code>"
            )
    else:
        lines.append("Nenhum revendedor cadastrado ainda.")
    lines.append(
        "\nPara adicionar ou remover créditos, envie:\n"
        "<code>TELEGRAM_ID QUANTIDADE</code> "
        "(ex: <code>1560345442 10</code> ou <code>1560345442 -5</code>)\n"
        "<i>Envie /cancel para voltar.</i>"
    )
    await safe_edit_or_send(query, "\n".join(lines), admin_home_keyboard())


@router.message(AdminStates.waiting_reseller_credits, Command("cancel"))
async def msg_admin_reseller_credits_cancel(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await _render_admin_home(message)


@router.message(AdminStates.waiting_reseller_credits, F.text, ~F.text.startswith("/"))
async def msg_admin_reseller_credits(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        return
    raw = (message.text or "").strip()
    parts = raw.split()
    raw_qty = parts[1] if len(parts) == 2 else ""
    qty_digits = raw_qty[1:] if raw_qty.startswith("-") else raw_qty
    if (
        len(parts) != 2
        or not (parts[0].isascii() and parts[0].isdecimal())
        or not (qty_digits.isascii() and qty_digits.isdecimal())
    ):
        await message.answer(
            "⚠️ Use o formato: <code>TELEGRAM_ID QUANTIDADE</code> "
            "(ex: <code>1560345442 10</code> ou <code>1560345442 -5</code>)"
        )
        return
    tg_id = int(parts[0])
    qty = int(parts[1])
    if tg_id <= 0 or qty == 0 or abs(qty) > 10000:
        await message.answer(
            "⚠️ Informe um TELEGRAM_ID válido (> 0) e quantidade entre "
            "-10000 e 10000 (diferente de 0)."
        )
        return

    generated_login: str | None = None
    generated_password: str | None = None
    async with get_session() as session:
        user = (
            await session.execute(select(User).where(User.telegram_id == tg_id))
        ).scalar_one_or_none()
        if user is None:
            if qty < 0:
                await message.answer("⚠️ Usuário não encontrado para remoção de créditos.")
                return
            user = User(
                telegram_id=tg_id,
                full_name=f"Revendedor {tg_id}",
                is_reseller=True,
                reseller_credits=qty,
            )
            session.add(user)
            await session.flush()
        else:
            if qty > 0:
                user.is_reseller = True
            user.reseller_credits = max(0, user.reseller_credits + qty)

        if qty > 0 and (not user.web_login or not user.web_password_hash):
            generated_login, generated_password = await generate_reseller_web_credentials(
                session, user
            )
            user.web_login = generated_login
            user.web_password_hash = hash_password(generated_password)

        await session.commit()
        new_credits = user.reseller_credits
        effective_login = user.web_login

    await state.clear()

    notified = False
    if message.bot and qty > 0:
        revenda_url = f"{settings.effective_website_url().rstrip('/')}/revenda"
        if generated_login and generated_password:
            safe_login = html_decoration.quote(generated_login)
            safe_pw = html_decoration.quote(generated_password)
            cred_info = (
                f"\n\n🌐 <b>Portal do Revendedor:</b> {html_decoration.quote(revenda_url)}"
                f"\n👤 <b>Login:</b> <code>{safe_login}</code>"
                f"\n🔑 <b>Senha provisória:</b> <code>{safe_pw}</code>"
                "\n\n<i>Você pode alterar essas credenciais no bot com /site.</i>"
            )
        else:
            safe_login = html_decoration.quote(effective_login or "")
            cred_info = (
                f"\n\n🌐 <b>Portal do Revendedor:</b> {html_decoration.quote(revenda_url)}"
                f"\n👤 <b>Seu Login:</b> <code>{safe_login}</code>"
            )
        try:
            await message.bot.send_message(
                tg_id,
                "🤝 <b>Créditos de Revenda Adicionados!</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Créditos adicionados: <code>+{qty}</code>\n"
                f"• Saldo atual: <code>{new_credits}</code>"
                f"{cred_info}",
                reply_markup=back_home_keyboard(),
            )
            notified = True
        except Exception as exc:
            logger.warning("Não foi possível notificar revendedor %s: %s", tg_id, exc)

    delta_label = f"+{qty}" if qty > 0 else f"{qty}"
    extra_admin = ""
    if generated_login and generated_password:
        extra_admin = (
            f"\n• Login web gerado: <code>{html_decoration.quote(generated_login)}</code>"
            f"\n• Senha provisória: <code>{html_decoration.quote(generated_password)}</code>"
        )
    if qty > 0:
        notify_txt = "Sim" if notified else "Não (usuário ainda não iniciou o bot)"
        extra_admin += f"\n• Notificado no Telegram: {notify_txt}"

    await safe_edit_or_send(
        message,
        f"✅ <b>Revendedor Atualizado</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• ID Telegram: <code>{tg_id}</code>\n"
        f"• Ajuste de créditos: <code>{delta_label}</code>\n"
        f"• Saldo total de créditos: <code>{new_credits}</code>"
        f"{extra_admin}",
        admin_home_keyboard(),
    )


async def _render_admin_channels(event: Message | CallbackQuery) -> None:
    async with get_session() as session:
        summary = await get_catalog_summary(session)
    by_cat = summary["by_category"]
    admin_url = f"{settings.effective_website_url().rstrip('/')}/admin"
    text = (
        "📺 <b>Catálogo do App IPTV (Somente Admin)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Total ativo: <code>{summary['total_active']}</code>\n"
        f"• Canais: <code>{by_cat.get('Canais', 0)}</code> | "
        f"Filmes: <code>{by_cat.get('Filmes', 0)}</code> | "
        f"Séries: <code>{by_cat.get('Séries', 0)}</code>\n"
        f"• Versão Sync APK: <code>{summary['catalog_version']}</code>\n\n"
        f"🌐 <b>Painel Web Admin:</b> {html_decoration.quote(admin_url)}\n"
        "<i>Qualquer lista importada aqui atualiza direto no APK.</i>"
    )
    await safe_edit_or_send(event, text, admin_channels_keyboard())


@router.callback_query(AdminActionCb.filter(F.action == "channels"))
async def cb_admin_channels(cb: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cb.from_user.id):
        await cb.answer("Acesso restrito ao administrador.", show_alert=True)
        return
    await state.clear()
    await _render_admin_channels(cb)


async def _render_saved_presets(event: Message | CallbackQuery) -> None:
    async with get_session() as session:
        lists = await get_saved_m3u_lists(session)
    lines = ["📋 <b>Listas M3U Salvas</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    rows: list[list[InlineKeyboardButton]] = []
    if not lists:
        lines.append("Nenhuma lista salva nas configurações ainda.")
    else:
        for idx, it in enumerate(lists, start=1):
            lines.append(
                f"{idx}. <b>{html_decoration.quote(it['name'])}</b> "
                f"(<code>{html_decoration.quote(it.get('status', 'Active'))}</code>)"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"✅ Ativar #{idx}",
                        callback_data=AdminPresetCb(action="activate", preset_id=it["id"]).pack(),
                    ),
                    InlineKeyboardButton(
                        text=f"🗑️ Apagar #{idx}",
                        callback_data=AdminPresetCb(action="delete", preset_id=it["id"]).pack(),
                    ),
                ]
            )
    rows.append(
        [
            InlineKeyboardButton(
                text="➕ Salvar Nova Lista",
                callback_data=AdminActionCb(action="channels_save_preset").pack(),
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Voltar",
                callback_data=AdminActionCb(action="channels").pack(),
            )
        ]
    )
    await safe_edit_or_send(event, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(AdminActionCb.filter(F.action == "channels_presets"))
async def cb_admin_channels_presets(cb: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cb.from_user.id):
        await cb.answer("Acesso restrito ao administrador.", show_alert=True)
        return
    await state.clear()
    await _render_saved_presets(cb)


@router.callback_query(AdminActionCb.filter(F.action == "channels_save_preset"))
async def cb_admin_channels_save_preset_prompt(cb: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cb.from_user.id):
        await cb.answer("Acesso restrito ao administrador.", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_preset_save)
    await safe_edit_or_send(
        cb,
        "➕ <b>Salvar Nova Lista M3U</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie no formato:\n"
        "<code>Nome da Lista | http://servidor/get.php?...</code>\n\n"
        "Ou envie apenas o link <code>http://...</code>\n"
        "Use /cancelar para desistir.",
        admin_channels_keyboard(),
    )


@router.message(AdminStates.waiting_preset_save, Command("cancel", "cancelar"))
async def msg_admin_preset_save_cancel(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    await state.clear()
    await _render_saved_presets(message)


@router.message(AdminStates.waiting_preset_save)
async def msg_admin_preset_save_receive(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        await state.clear()
        await _render_saved_presets(message)
        return
    if "|" in raw:
        name, url = [p.strip() for p in raw.split("|", 1)]
    else:
        name, url = "Lista M3U", raw
    async with get_session() as session:
        ok, msg, _ = await save_m3u_preset(session, name=name, url=url, status="Salva")
    if not ok:
        await message.answer(f"❌ {html_decoration.quote(msg)}")
        return
    await state.clear()
    await _render_saved_presets(message)


@router.callback_query(AdminPresetCb.filter(F.action == "delete"))
async def cb_admin_delete_preset(
    cb: CallbackQuery, callback_data: AdminPresetCb, state: FSMContext
) -> None:
    if not _is_admin(cb.from_user.id):
        await cb.answer("Acesso restrito ao administrador.", show_alert=True)
        return
    await state.clear()
    async with get_session() as session:
        await delete_m3u_preset(session, callback_data.preset_id)
    await cb.answer("Lista removida!", show_alert=True)
    await _render_saved_presets(cb)


@router.callback_query(AdminPresetCb.filter(F.action == "activate"))
async def cb_admin_activate_preset(
    cb: CallbackQuery, callback_data: AdminPresetCb, state: FSMContext
) -> None:
    if not _is_admin(cb.from_user.id):
        await cb.answer("Acesso restrito ao administrador.", show_alert=True)
        return
    await state.clear()
    await cb.answer("⏳ Importando lista para o APK...")
    async with get_session() as session:
        lists = await get_saved_m3u_lists(session)
        target = next((it for it in lists if it["id"] == callback_data.preset_id), None)
        if target is None:
            await safe_edit_or_send(cb, "❌ Lista não encontrada.", admin_channels_keyboard())
            return
        ok, msg_res, total, counts = await import_channels_from_url(
            session, target["url"], replace_existing=True
        )
    if not ok:
        await safe_edit_or_send(
            cb, f"❌ Falha ao ativar: {html_decoration.quote(msg_res)}", admin_channels_keyboard()
        )
        return
    await safe_edit_or_send(
        cb,
        f"✅ <b>Lista Ativada no APK: {html_decoration.quote(target['name'])}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Total importado: <code>{total}</code>\n"
        f"• Canais: <code>{counts.get('Canais', 0)}</code> | "
        f"Filmes: <code>{counts.get('Filmes', 0)}</code> | "
        f"Séries: <code>{counts.get('Séries', 0)}</code>",
        admin_channels_keyboard(),
    )


@router.callback_query(
    AdminActionCb.filter(F.action.in_({"channels_add_m3u", "channels_replace_m3u"}))
)
async def cb_admin_channels_m3u_prompt(
    cb: CallbackQuery, callback_data: AdminActionCb, state: FSMContext
) -> None:
    if not _is_admin(cb.from_user.id):
        await cb.answer("Acesso restrito ao administrador.", show_alert=True)
        return
    replace_mode = callback_data.action == "channels_replace_m3u"
    await state.set_state(AdminStates.waiting_channels_m3u)
    await state.update_data(replace_channels=replace_mode)
    mode_label = "SUBSTITUIR toda a lista atual" if replace_mode else "ADICIONAR à lista atual"
    await safe_edit_or_send(
        cb,
        f"📺 <b>Importar Lista M3U ({mode_label})</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie uma das opções abaixo:\n"
        "1️⃣ Link <code>http://...</code> ou <code>https://...</code> de uma playlist M3U\n"
        "2️⃣ Arquivo <code>.m3u</code> / <code>.m3u8</code> / <code>.txt</code>\n"
        "3️⃣ Texto colado com <code>#EXTM3U</code> ou <code>Nome | Categoria | URL | Logo</code>\n\n"
        "Use /cancelar para desistir.",
        admin_channels_keyboard(),
    )


@router.callback_query(AdminActionCb.filter(F.action == "channels_clear"))
async def cb_admin_channels_clear(cb: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(cb.from_user.id):
        await cb.answer("Acesso restrito ao administrador.", show_alert=True)
        return
    await state.clear()
    async with get_session() as session:
        await session.execute(delete(ChannelItem))
        await session.commit()
    await cb.answer("Catálogo limpo com sucesso!", show_alert=True)
    await _render_admin_channels(cb)


@router.message(AdminStates.waiting_channels_m3u, Command("cancel", "cancelar"))
async def msg_admin_channels_cancel(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    await state.clear()
    await _render_admin_channels(message)


@router.message(AdminStates.waiting_channels_m3u)
async def msg_admin_channels_m3u_receive(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        return

    data = await state.get_data()
    replace_mode = bool(data.get("replace_channels", False))

    raw_text = (message.text or "").strip()
    if raw_text.startswith("/"):
        await state.clear()
        await _render_admin_channels(message)
        return

    if message.document and message.bot:
        if (message.document.file_size or 0) > 5 * 1024 * 1024:
            await message.answer("⚠️ Arquivo M3U excede o limite de 5 MB.")
            return
        file_info = await message.bot.get_file(message.document.file_id)
        if file_info.file_path:
            buf = await message.bot.download_file(file_info.file_path)
            if buf is not None:
                raw_text = buf.read().decode("utf-8", errors="replace")

    if not raw_text:
        await message.answer("⚠️ Envie uma URL M3U, texto #EXTM3U ou arquivo .m3u.")
        return

    async with get_session() as session:
        if raw_text.startswith(("http://", "https://")) and "\n" not in raw_text:
            ok, msg_res, total, counts = await import_channels_from_url(
                session, raw_text, replace_existing=replace_mode
            )
        else:
            total, counts = await import_channels_from_text(
                session, raw_text, replace_existing=replace_mode
            )
            ok = total > 0
            msg_res = (
                f"{total} itens importados com sucesso."
                if ok
                else "Nenhum canal/filme válido encontrado."
            )

    if not ok:
        await message.answer(f"❌ {html_decoration.quote(msg_res)}")
        return

    await state.clear()
    await safe_edit_or_send(
        message,
        f"✅ <b>Catálogo Atualizado para o APK!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Total importado: <code>{total}</code>\n"
        f"• Canais: <code>{counts.get('Canais', 0)}</code> | "
        f"Filmes: <code>{counts.get('Filmes', 0)}</code> | "
        f"Séries: <code>{counts.get('Séries', 0)}</code>",
        admin_channels_keyboard(),
    )
