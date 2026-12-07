import logging
import math

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.text_decorations import html_decoration
from sqlalchemy import func, select

from bot.callbacks import AccountStatusCb, MenuCb, PlanDetailCb, PlanListCb
from bot.config import settings
from bot.database import get_session
from bot.models import IPTVAccount, Plan
from bot.services.dispatcharr_service import get_catalog_stats, search_catalog
from bot.services.iptv_service import claim_free_trial, get_or_create_user
from bot.services.order_service import format_account_card, format_brl
from bot.services.xtream_service import get_player_status
from bot.ui import (
    PAGE_SIZE,
    back_home_keyboard,
    catalog_keyboard,
    plan_detail_keyboard,
    plans_keyboard,
    safe_edit_or_send,
    subscriptions_keyboard,
)

logger = logging.getLogger("brazil_iptv.catalog")
router = Router(name="catalog_router")


class CatalogStates(StatesGroup):
    waiting_search_query = State()


async def _render_plans(event: Message | CallbackQuery, page: int = 1) -> None:
    async with get_session() as session:
        total = int(
            (
                await session.execute(select(func.count(Plan.id)).where(Plan.is_active.is_(True)))
            ).scalar_one()
            or 0
        )
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        safe_page = max(1, min(page, total_pages))
        offset = (safe_page - 1) * PAGE_SIZE
        plans = list(
            (
                await session.execute(
                    select(Plan)
                    .where(Plan.is_active.is_(True))
                    .order_by(Plan.sort_order.asc(), Plan.id.asc())
                    .offset(offset)
                    .limit(PAGE_SIZE)
                )
            ).scalars()
        )

    if not plans:
        await safe_edit_or_send(
            event,
            "📺 <b>Planos IPTV</b>\n━━━━━━━━━━━━━━━━━━━━━━\nNenhum plano ativo no momento.",
            back_home_keyboard(),
        )
        return

    lines = [
        "📺 <b>Planos de Assinatura IPTV</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]
    for p in plans:
        lines.append(
            f"• <b>{html_decoration.quote(p.name)}</b> — <code>{format_brl(p.price_cents)}</code> "
            f"({p.duration_days}d | {p.screens} tela{'s' if p.screens > 1 else ''})"
        )
    lines.append("\n<i>Selecione um plano abaixo para ver os detalhes e assinar:</i>")
    await safe_edit_or_send(
        event,
        "\n".join(lines),
        plans_keyboard(plans, safe_page, total_pages),
    )


async def _render_catalog(event: Message | CallbackQuery) -> None:
    stats = await get_catalog_stats()
    if stats is None:
        text = (
            "🎬 <b>Catálogo Disponível</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 📺 Canais ao vivo SD / HD / Full HD / 4K\n"
            "• ⚽ Esportes, Premiere, Combate, Telecine e HBO\n"
            "• 🎬 Milhares de Filmes e Séries sob demanda\n"
            "• 🗓️ Guia de programação (EPG) integrado\n\n"
            "<i>Solicite seu Teste Grátis de 6h para conhecer!</i>"
        )
        await safe_edit_or_send(event, text, catalog_keyboard())
        return

    cats = ", ".join(html_decoration.quote(c) for c in stats.sample_categories[:8])
    text = (
        "🎬 <b>Catálogo Oficial Dispatcharr</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• 📺 <b>Canais ao Vivo:</b> <code>{stats.channels_count:,}</code>\n"
        f"• 🎥 <b>Filmes (VOD):</b> <code>{stats.movies_count:,}</code>\n"
        f"• 📺 <b>Séries (VOD):</b> <code>{stats.series_count:,}</code>\n"
    ).replace(",", ".")
    if cats:
        text += f"\n🏷️ <b>Destaques:</b> {cats}...\n"
    text += "\n<i>Use Buscar Título para consultar qualquer filme, série ou canal!</i>"
    await safe_edit_or_send(event, text, catalog_keyboard())


@router.message(Command("planos"))
async def cmd_plans(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _render_plans(message, page=1)


@router.message(Command("catalogo"))
async def cmd_catalog(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _render_catalog(message)


@router.callback_query(MenuCb.filter(F.action == "catalog"))
async def cb_catalog(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await _render_catalog(query)


@router.callback_query(MenuCb.filter(F.action == "search"))
async def cb_catalog_search_start(query: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(CatalogStates.waiting_search_query)
    await safe_edit_or_send(
        query,
        "🔎 <b>Buscar no Catálogo</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Digite o nome do <b>filme</b>, <b>série</b> ou <b>canal</b> que deseja consultar "
        "(ex: <code>Batman</code>, <code>ESPN</code>, <code>Dorama</code>).\n\n"
        "<i>Envie /cancel para cancelar.</i>",
        back_home_keyboard(),
    )


@router.message(CatalogStates.waiting_search_query, Command("cancel"))
async def msg_catalog_search_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _render_catalog(message)


@router.message(CatalogStates.waiting_search_query, F.text, ~F.text.startswith("/"))
async def msg_catalog_search_results(message: Message, state: FSMContext) -> None:
    term = (message.text or "").strip()
    if len(term) < 2:
        await message.answer("⚠️ Digite ao menos 2 letras para buscar (ex: Batman) ou /cancel.")
        return

    await state.clear()
    res = await search_catalog(term, limit=5)
    safe_term = html_decoration.quote(term)
    lines = [f"🔎 <b>Resultados para:</b> <code>{safe_term}</code>", "━━━━━━━━━━━━━━━━━━━━━━"]

    if res["channels"]:
        lines.append("📺 <b>Canais:</b>")
        lines.extend(f"• {html_decoration.quote(c)}" for c in res["channels"])
    if res["movies"]:
        lines.append("\n🎥 <b>Filmes:</b>")
        lines.extend(f"• {html_decoration.quote(m)}" for m in res["movies"])
    if res["series"]:
        lines.append("\n📚 <b>Séries:</b>")
        lines.extend(f"• {html_decoration.quote(s)}" for s in res["series"])

    if not any(res.values()):
        lines.append("Nenhum título encontrado com esse termo.")

    await safe_edit_or_send(message, "\n".join(lines), catalog_keyboard())


@router.callback_query(PlanListCb.filter())
async def cb_plans(query: CallbackQuery, callback_data: PlanListCb, state: FSMContext) -> None:
    await state.clear()
    await _render_plans(query, page=callback_data.page)


@router.callback_query(PlanDetailCb.filter())
async def cb_plan_detail(
    query: CallbackQuery, callback_data: PlanDetailCb, state: FSMContext
) -> None:
    await state.clear()
    async with get_session() as session:
        plan = (
            await session.execute(
                select(Plan).where(Plan.id == callback_data.plan_id, Plan.is_active.is_(True))
            )
        ).scalar_one_or_none()

    if not plan:
        await query.answer("Plano não encontrado.", show_alert=True)
        return

    text = (
        f"📺 <b>{html_decoration.quote(plan.name)}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Valor:</b> <code>{format_brl(plan.price_cents)}</code>\n"
        f"📅 <b>Duração:</b> {plan.duration_days} dias\n"
        f"🖥️ <b>Telas simultâneas:</b> {plan.screens}\n"
        f"📝 <b>Incluso:</b> {html_decoration.quote(plan.description)}\n\n"
        "<i>Clique em Assinar via PIX para gerar seu pagamento instantâneo:</i>"
    )
    await safe_edit_or_send(query, text, plan_detail_keyboard(plan.id))


@router.callback_query(MenuCb.filter(F.action == "trial"))
async def cb_trial(query: CallbackQuery) -> None:
    user_tg = query.from_user
    async with get_session() as session:
        user = await get_or_create_user(
            session,
            telegram_id=user_tg.id,
            username=user_tg.username,
            full_name=user_tg.full_name,
        )
        ok, msg, account, order = await claim_free_trial(session, user)

    if not ok:
        await safe_edit_or_send(
            query,
            f"⚡ <b>Teste Grátis 6h</b>\n━━━━━━━━━━━━━━━━━━━━━━\n⚠️ {html_decoration.quote(msg)}",
            back_home_keyboard(),
        )
        return

    if account:
        card = format_account_card(account, title="Teste Grátis 6h Liberado")
        await safe_edit_or_send(query, card, back_home_keyboard())
        return

    if order and settings.ADMIN_TELEGRAM_ID and query.bot:
        try:
            await query.bot.send_message(
                settings.ADMIN_TELEGRAM_ID,
                f"⚡ <b>Novo Teste Grátis pendente de estoque!</b>\n"
                f"Pedido: <code>#{order.id}</code>\n"
                f"Usuário: {html_decoration.quote(user_tg.full_name)} (<code>{user_tg.id}</code>)\n"
                f"Use <code>/entregar {order.id} host|usuario|senha</code> para enviar.",
            )
        except Exception as exc:
            logger.warning("Falha ao notificar admin sobre teste #%s: %s", order.id, exc)

    await safe_edit_or_send(
        query,
        f"⚡ <b>Teste Grátis 6h</b>\n━━━━━━━━━━━━━━━━━━━━━━\n✅ {html_decoration.quote(msg)}",
        back_home_keyboard(),
    )


async def _render_my_subscriptions(
    event: Message | CallbackQuery,
    telegram_id: int,
    full_name: str,
    username: str | None,
) -> None:
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=telegram_id, username=username, full_name=full_name
        )
        accounts = list(
            (
                await session.execute(
                    select(IPTVAccount)
                    .where(
                        IPTVAccount.assigned_user_id == user.id,
                        (
                            IPTVAccount.client_label.is_(None)
                            | IPTVAccount.assigned_order_id.is_not(None)
                        ),
                    )
                    .order_by(IPTVAccount.id.desc())
                    .limit(5)
                )
            ).scalars()
        )

    if not accounts:
        text = (
            "📦 <b>Meus Acessos IPTV</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Você ainda não possui acessos liberados.\n\n"
            "<i>Solicite um Teste Grátis ou assine um dos nossos planos!</i>"
        )
        await safe_edit_or_send(event, text, back_home_keyboard())
        return

    blocks = ["📦 <b>Seus Últimos Acessos IPTV</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    for acc in accounts:
        exp = acc.expires_at.strftime("%d/%m/%Y") if acc.expires_at else "-"
        lbl = f" ({html_decoration.quote(acc.client_label)})" if acc.client_label else ""
        blocks.append(
            f"📺 <b>#{acc.id} • {html_decoration.quote(acc.username)}</b>{lbl}\n"
            f"• Host: <code>{html_decoration.quote(acc.host)}</code>\n"
            f"• Senha: <code>{html_decoration.quote(acc.password)}</code>\n"
            f"• Validade: {exp}"
        )
    await safe_edit_or_send(
        event,
        "\n\n".join(blocks),
        subscriptions_keyboard([a.id for a in accounts]),
    )


@router.callback_query(AccountStatusCb.filter())
async def cb_account_status(query: CallbackQuery, callback_data: AccountStatusCb) -> None:
    async with get_session() as session:
        user = await get_or_create_user(
            session,
            telegram_id=query.from_user.id,
            username=query.from_user.username,
            full_name=query.from_user.full_name,
        )
        acc = (
            await session.execute(
                select(IPTVAccount).where(
                    IPTVAccount.id == callback_data.account_id,
                    IPTVAccount.assigned_user_id == user.id,
                )
            )
        ).scalar_one_or_none()

    if not acc:
        await query.answer("Acesso não encontrado.", show_alert=True)
        return

    try:
        status_info = await get_player_status(acc.host, acc.username, acc.password)
    except Exception as exc:
        logger.warning("Erro ao consultar player_api.php acesso #%s: %s", acc.id, exc)
        status_info = None
    if not status_info:
        await safe_edit_or_send(
            query,
            format_account_card(acc, title=f"Detalhes Acesso #{acc.id}"),
            back_home_keyboard(),
        )
        return

    fmt_txt = ", ".join(status_info.formats) if status_info.formats else "ts, m3u8"
    text = (
        f"📊 <b>Status em Tempo Real — #{acc.id}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🟢 <b>Situação:</b> <code>{html_decoration.quote(status_info.status)}</code>\n"
        f"🔑 <b>Usuário:</b> <code>{html_decoration.quote(acc.username)}</code>\n"
        f"🖥️ <b>Conexões:</b> "
        f"<code>{status_info.active_cons}/{status_info.max_connections}</code>\n"
        f"🎞️ <b>Formatos:</b> {html_decoration.quote(fmt_txt)}\n"
        f"📅 <b>Expiração servidor:</b> {html_decoration.quote(status_info.expires_label)}"
    )
    if acc.m3u_url:
        text += f"\n🔗 <b>M3U:</b>\n<code>{html_decoration.quote(acc.m3u_url)}</code>"
    await safe_edit_or_send(query, text, back_home_keyboard())


@router.message(Command("acessos"))
async def cmd_subscriptions(message: Message, state: FSMContext) -> None:
    await state.clear()
    u = message.from_user
    if u:
        await _render_my_subscriptions(message, u.id, u.full_name, u.username)


@router.callback_query(MenuCb.filter(F.action == "subs"))
async def cb_subscriptions(query: CallbackQuery) -> None:
    u = query.from_user
    await _render_my_subscriptions(query, u.id, u.full_name, u.username)
