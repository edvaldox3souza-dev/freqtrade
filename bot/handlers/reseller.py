import math

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.text_decorations import html_decoration
from sqlalchemy import func, select

from bot.callbacks import (
    MenuCb,
    ResellerActionCb,
    ResellerPackDetailCb,
    ResellerPackListCb,
)
from bot.database import get_session
from bot.models import IPTVAccount, ResellerPackage
from bot.services.iptv_service import generate_reseller_access, get_or_create_user
from bot.services.order_service import format_account_card, format_brl
from bot.ui import (
    PAGE_SIZE,
    back_home_keyboard,
    reseller_menu_keyboard,
    reseller_pack_detail_keyboard,
    reseller_packs_keyboard,
    safe_edit_or_send,
)

router = Router(name="reseller_router")


class ResellerStates(StatesGroup):
    waiting_client_name = State()


async def _render_reseller_home(
    event: Message | CallbackQuery, telegram_id: int, full_name: str, username: str | None
) -> None:
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=telegram_id, username=username, full_name=full_name
        )
        clients_count = int(
            (
                await session.execute(
                    select(func.count(IPTVAccount.id)).where(
                        IPTVAccount.assigned_user_id == user.id,
                        IPTVAccount.client_label.is_not(None),
                    )
                )
            ).scalar_one()
            or 0
        )

    text = (
        "🤝 <b>Área do Revendedor IPTV</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎟️ <b>Créditos disponíveis:</b> <code>{user.reseller_credits}</code>\n"
        f"👥 <b>Acessos gerados:</b> <code>{clients_count}</code>\n\n"
        "📌 <b>Como funciona a revenda:</b>\n"
        "• Cada crédito libera <b>1 acesso IPTV de 30 dias</b>\n"
        "• Quanto maior o pacote, menor o custo por crédito\n"
        "• Entrega instantânea das credenciais Xtream + Lista M3U\n\n"
        "<i>Selecione uma opção abaixo:</i>"
    )
    await safe_edit_or_send(event, text, reseller_menu_keyboard(user.reseller_credits))


@router.message(Command("revenda"))
async def cmd_reseller(message: Message, state: FSMContext) -> None:
    await state.clear()
    u = message.from_user
    if u:
        await _render_reseller_home(message, u.id, u.full_name, u.username)


@router.callback_query(MenuCb.filter(F.action == "reseller"))
async def cb_reseller_home(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    u = query.from_user
    await _render_reseller_home(query, u.id, u.full_name, u.username)


@router.callback_query(ResellerPackListCb.filter())
async def cb_reseller_packs(query: CallbackQuery, callback_data: ResellerPackListCb) -> None:
    async with get_session() as session:
        total = int(
            (
                await session.execute(
                    select(func.count(ResellerPackage.id)).where(
                        ResellerPackage.is_active.is_(True)
                    )
                )
            ).scalar_one()
            or 0
        )
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        safe_page = max(1, min(callback_data.page, total_pages))
        offset = (safe_page - 1) * PAGE_SIZE
        packs = list(
            (
                await session.execute(
                    select(ResellerPackage)
                    .where(ResellerPackage.is_active.is_(True))
                    .order_by(ResellerPackage.sort_order.asc(), ResellerPackage.id.asc())
                    .offset(offset)
                    .limit(PAGE_SIZE)
                )
            ).scalars()
        )

    if not packs:
        await safe_edit_or_send(
            query,
            "🎟️ <b>Pacotes de Créditos para Revenda</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Nenhum pacote ativo disponível no momento.",
            reseller_menu_keyboard(0),
        )
        return

    lines = [
        "🎟️ <b>Pacotes de Créditos para Revenda</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    for pack in packs:
        total_c = pack.credits + pack.bonus_credits
        unit = pack.price_cents // max(1, total_c)
        bonus_txt = f" (+{pack.bonus_credits} bônus)" if pack.bonus_credits else ""
        lines.append(
            f"• <b>{html_decoration.quote(pack.name)}</b>{bonus_txt} — "
            f"<code>{format_brl(pack.price_cents)}</code> ({format_brl(unit)}/un.)"
        )
    lines.append("\n<i>Escolha um pacote para adquirir via PIX:</i>")
    await safe_edit_or_send(
        query,
        "\n".join(lines),
        reseller_packs_keyboard(packs, safe_page, total_pages),
    )


@router.callback_query(ResellerPackDetailCb.filter())
async def cb_pack_detail(query: CallbackQuery, callback_data: ResellerPackDetailCb) -> None:
    async with get_session() as session:
        pack = (
            await session.execute(
                select(ResellerPackage).where(
                    ResellerPackage.id == callback_data.pack_id,
                    ResellerPackage.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()

    if not pack:
        await query.answer("Pacote não encontrado.", show_alert=True)
        return

    total_c = pack.credits + pack.bonus_credits
    unit = pack.price_cents // max(1, total_c)
    text = (
        f"🎟️ <b>{html_decoration.quote(pack.name)}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>Créditos base:</b> {pack.credits}\n"
        f"🎁 <b>Bônus:</b> +{pack.bonus_credits}\n"
        f"🔢 <b>Total de acessos:</b> <code>{total_c}</code>\n"
        f"💵 <b>Custo por crédito:</b> {format_brl(unit)}\n"
        f"💰 <b>Valor total:</b> <code>{format_brl(pack.price_cents)}</code>\n\n"
        "<i>Os créditos não expiram e ficam disponíveis imediatamente após o pagamento.</i>"
    )
    await safe_edit_or_send(query, text, reseller_pack_detail_keyboard(pack.id))


@router.callback_query(ResellerActionCb.filter(F.action == "gen"))
async def cb_reseller_gen_start(query: CallbackQuery, state: FSMContext) -> None:
    async with get_session() as session:
        user = await get_or_create_user(
            session,
            telegram_id=query.from_user.id,
            username=query.from_user.username,
            full_name=query.from_user.full_name,
        )
    if user.reseller_credits < 1:
        await query.answer("Você não possui créditos disponíveis.", show_alert=True)
        return

    await state.set_state(ResellerStates.waiting_client_name)
    await safe_edit_or_send(
        query,
        "➕ <b>Gerar Novo Acesso (1 Crédito)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie o <b>nome ou identificador do seu cliente</b> (ex: <code>João Silva</code>).\n\n"
        "<i>Ou clique em Menu Principal para cancelar.</i>",
        back_home_keyboard(),
    )


@router.message(ResellerStates.waiting_client_name, F.text == "/cancel")
async def msg_reseller_client_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    u = message.from_user
    if u:
        await _render_reseller_home(message, u.id, u.full_name, u.username)


@router.message(ResellerStates.waiting_client_name, F.text, ~F.text.startswith("/"))
async def msg_reseller_client_name(message: Message, state: FSMContext) -> None:
    client_label = (message.text or "").strip()
    if len(client_label) < 2:
        await message.answer(
            "⚠️ Envie um nome válido com pelo menos 2 caracteres (ex: João Silva) ou /cancel."
        )
        return

    u = message.from_user
    if not u:
        return
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=u.id, username=u.username, full_name=u.full_name
        )
        ok, info_msg, account = await generate_reseller_access(
            session, reseller=user, client_label=client_label[:64], duration_days=30
        )

    await state.clear()
    if not ok or not account:
        err_html = html_decoration.quote(info_msg)
        await safe_edit_or_send(
            message,
            f"⚠️ <b>Não foi possível gerar o acesso</b>\n━━━━━━━━━━━━━━━━━━━━━━\n{err_html}",
            reseller_menu_keyboard(user.reseller_credits),
        )
        return

    card = format_account_card(account, title="Acesso de Revenda Gerado")
    card += f"\n\n🎟️ <b>Créditos restantes:</b> <code>{user.reseller_credits}</code>"
    await safe_edit_or_send(message, card, reseller_menu_keyboard(user.reseller_credits))


@router.callback_query(ResellerActionCb.filter(F.action == "clients"))
async def cb_reseller_clients(query: CallbackQuery) -> None:
    async with get_session() as session:
        user = await get_or_create_user(
            session,
            telegram_id=query.from_user.id,
            username=query.from_user.username,
            full_name=query.from_user.full_name,
        )
        accounts = list(
            (
                await session.execute(
                    select(IPTVAccount)
                    .where(
                        IPTVAccount.assigned_user_id == user.id,
                        IPTVAccount.client_label.is_not(None),
                        IPTVAccount.assigned_order_id.is_(None),
                    )
                    .order_by(IPTVAccount.id.desc())
                    .limit(10)
                )
            ).scalars()
        )

    if not accounts:
        await safe_edit_or_send(
            query,
            "👥 <b>Meus Clientes</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Você ainda não gerou acessos de revenda.",
            reseller_menu_keyboard(user.reseller_credits),
        )
        return

    lines = ["👥 <b>Últimos Clientes Gerados</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    for acc in accounts:
        exp = acc.expires_at.strftime("%d/%m/%Y") if acc.expires_at else "-"
        lbl = html_decoration.quote(acc.client_label or "Cliente")
        uname = html_decoration.quote(acc.username)
        lines.append(f"• <b>{lbl}</b> — <code>{uname}</code> (até {exp})")
    await safe_edit_or_send(query, "\n".join(lines), reseller_menu_keyboard(user.reseller_credits))
