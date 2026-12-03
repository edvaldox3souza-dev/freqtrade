import logging
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.text_decorations import html_decoration

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.providers.payment import get_payment_provider
from app.services.admin_service import PAID_STATUSES, AdminService, pick_target_user
from app.services.health_service import check_pix_gateway_health, collect_system_health
from app.services.payment_service import PaymentService
from app.services.plan_service import get_tenant_period_usage
from app.services.settings_service import (
    get_masked_admin_settings,
    load_runtime_settings,
    save_edenai_settings,
    save_gateway_settings,
    save_integrations_settings,
    save_pricing_settings,
    save_system_runtime_settings,
    sync_keepalive_lifecycle,
)

logger = logging.getLogger("app.telegram_bot.admin")
admin_router = Router(name="admin_router")

DIVIDER = "━━━━━━━━━━━━━━━━━━━━━━"


# --------------------------------------------------------------------------
# CallbackData Tipados (<= 64 bytes UTF-8) & Estados FSM
# --------------------------------------------------------------------------

class AdminPageCB(CallbackData, prefix="ap"):
    sec: str  # "t" (tenants) | "p" (payments)
    flt: str  # "a" (all) | "p" (paid) | "w" (waiting)
    p: int = 0


class AdminTenantCB(CallbackData, prefix="at"):
    act: str  # "v"|"x"|"xc"|"t"|"tc"|"pw"|"pwc"|"pwe"|"em"|"bot"|"ws"|"wx"|"del"|"delc"|"pl"|"msg"|"addbot"
    tid: str
    p: int = 0


class AdminPayCB(CallbackData, prefix="ay"):
    act: str  # "v" | "chk"
    pid: str
    flt: str = "a"
    p: int = 0


class AdminCfgCB(CallbackData, prefix="ac"):
    act: str  # "v"|"dp"|"dd"|"ep"|"ed"|"gw"|"sgw"|"eppt"|"epps"|"empt"|"emps"|"tpix"|"int"|"ewu"|"ewk"|"efk"|"sys"|"ka_t"|"ka_i"|"eburl"|"edai"|"eedk"|"eedm"
    val: int = 0


class AdminSettingsStates(StatesGroup):
    waiting_price = State()
    waiting_days = State()
    waiting_tenant_email = State()
    waiting_tenant_password = State()
    waiting_tenant_message = State()
    waiting_pushinpay_token = State()
    waiting_pushinpay_secret = State()
    waiting_mp_token = State()
    waiting_mp_secret = State()
    waiting_waha_url = State()
    waiting_waha_key = State()
    waiting_5sim_key = State()
    waiting_base_url = State()
    waiting_edenai_key = State()
    waiting_edenai_model = State()


# --------------------------------------------------------------------------
# Helpers de Segurança, Sanitização e Navegação
# --------------------------------------------------------------------------

def is_admin(user_id: int | None) -> bool:
    """Valida se o Telegram ID pertence ao administrador master."""
    return bool(user_id) and user_id == settings.ADMIN_TELEGRAM_ID


def q(val: Any, default: str = "N/D") -> str:
    """Escapa texto dinâmico para envio seguro em ParseMode.HTML."""
    if val is None or val == "":
        return default
    return html_decoration.quote(str(val))


async def _deny_access(event: Message | CallbackQuery) -> None:
    if isinstance(event, CallbackQuery):
        await event.answer("⛔ Acesso negado!", show_alert=True)
    else:
        await event.answer("⛔ <b>Acesso Negado</b>\n\nEste comando é restrito ao administrador.")


async def _safe_render(
    event: Message | CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    toast: str | None = None,
) -> None:
    """Edita ou envia mensagem tratando 'message is not modified' sem lançar exceção."""
    if isinstance(event, CallbackQuery):
        try:
            await event.message.edit_text(text, reply_markup=reply_markup)
            await event.answer(toast or "")
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                await event.answer(toast or "Já atualizado!")
            else:
                logger.warning(f"Erro ao editar mensagem admin: {exc}")
                await event.answer()
    else:
        await event.answer(text, reply_markup=reply_markup)


def _format_uptime(seconds: float) -> str:
    mins, sec = divmod(int(seconds), 60)
    hrs, mins = divmod(mins, 60)
    days, hrs = divmod(hrs, 24)
    if days > 0:
        return f"{days}d {hrs}h {mins}m"
    if hrs > 0:
        return f"{hrs}h {mins}m"
    return f"{mins}m {sec}s"


# --------------------------------------------------------------------------
# 1. Dashboard Principal (/admin e admin:refresh)
# --------------------------------------------------------------------------

@admin_router.message(Command("admin"))
@admin_router.callback_query(F.data == "admin:refresh")
async def handle_admin(event: Message | CallbackQuery, state: FSMContext):
    """Painel de gestão master do SaaS no Telegram."""
    user = event.from_user
    if not is_admin(user.id if user else None):
        await _deny_access(event)
        return

    await state.clear()

    async with AsyncSessionLocal() as session:
        price_brl, sub_days = await load_runtime_settings(session)
        metrics = await AdminService(session).get_dashboard_metrics()

    text = (
        f"🛡️ <b>Painel Admin • ZapFlow AI</b>\n"
        f"{DIVIDER}\n"
        f"💵 <b>Faturamento:</b>\n"
        f"• Hoje: <b>R$ {metrics['revenue_today']:.2f}</b> ({metrics['paid_today']} pagas)\n"
        f"• 30 dias: <b>R$ {metrics['revenue_30d']:.2f}</b> ({metrics['paid_30d']} pagas)\n"
        f"• Total: <b>R$ {metrics['total_revenue']:.2f}</b> ({metrics['paid_total']} pagas)\n"
        f"• Conversão PIX: <b>{metrics['conversion_rate']}%</b> ({metrics['pending_count']} pend.)\n\n"
        f"👥 <b>Base de Clientes ({metrics['total_tenants']}):</b>\n"
        f"• 🟢 Ativas: <b>{metrics['active_subs']}</b> | 🔴 Expiradas: <b>{metrics['expired_subs']}</b>\n"
        f"• ⛔ Suspensas: <b>{metrics['suspended_tenants']}</b> | 📱 WAHA: <b>{metrics['waha_working']}/{metrics['waha_total']}</b>\n\n"
        f"⚙️ <b>Plano:</b> R$ {price_brl:.2f} / {sub_days} dias\n"
        f"💳 <b>Gateway:</b> {q(metrics['gateway_label'])}\n"
        f"🌐 <b>URL:</b> <code>{q(settings.BASE_PUBLIC_URL)}</code>\n\n"
        f"<i>Comandos: /buscar &lt;termo&gt; • /novocliente Nome | email | dias</i>"
    )

    rows = []
    pub_url = (settings.BASE_PUBLIC_URL or "").lower()
    if pub_url.startswith(("https://", "http://")) and "localhost" not in pub_url and "127.0.0.1" not in pub_url:
        rows.append([InlineKeyboardButton(text="🌐 Painel Web Master", url=f"{settings.BASE_PUBLIC_URL}/login")])
    rows.extend([
        [
            InlineKeyboardButton(text="👥 Clientes", callback_data=AdminPageCB(sec="t", flt="a", p=0).pack()),
            InlineKeyboardButton(text="🧾 Vendas", callback_data=AdminPageCB(sec="p", flt="a", p=0).pack()),
        ],
        [
            InlineKeyboardButton(text="🩺 Saúde Infra", callback_data="admin:health"),
            InlineKeyboardButton(text="⚙️ Preço/Ciclo", callback_data=AdminCfgCB(act="v").pack()),
        ],
        [
            InlineKeyboardButton(text="🔄 Atualizar", callback_data="admin:refresh"),
            InlineKeyboardButton(text="⬅️ Menu Bot", callback_data="action:start_menu"),
        ],
    ])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    await _safe_render(
        event,
        text,
        kb,
        toast="Métricas atualizadas!" if isinstance(event, CallbackQuery) else None,
    )


# --------------------------------------------------------------------------
# 2. Gestão de Clientes Paginada, Busca e Ficha Detalhada
# --------------------------------------------------------------------------

@admin_router.callback_query(F.data == "admin:tenants")
async def handle_admin_tenants_legacy(callback: CallbackQuery):
    """Compatibilidade com callback legado admin:tenants."""
    await _render_tenants_page(callback, page=0)


@admin_router.callback_query(AdminPageCB.filter(F.sec == "t"))
async def handle_admin_tenants_page(callback: CallbackQuery, callback_data: AdminPageCB):
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return
    await _render_tenants_page(callback, page=callback_data.p, flt=callback_data.flt or "a")


async def _render_tenants_page(callback: CallbackQuery, page: int, flt: str = "a") -> None:
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return

    clean_flt = flt if flt in ("a", "act", "exp", "susp") else "a"
    async with AsyncSessionLocal() as session:
        tenants, total, safe_page, total_pages = await AdminService(session).list_tenants_paginated(
            page=page, per_page=5, status_filter=clean_flt, sort_by="id"
        )

    flt_names = {"a": "Todos", "act": "Ativos", "exp": "Expirados", "susp": "Suspensos"}
    lines = [
        f"👥 <b>Clientes ({flt_names.get(clean_flt)}: {total}) • Pág. {safe_page + 1}/{total_pages}</b>",
        DIVIDER,
    ]
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="• Todos" if clean_flt == "a" else "📋 Todos",
                callback_data=AdminPageCB(sec="t", flt="a", p=0).pack(),
            ),
            InlineKeyboardButton(
                text="• Ativos" if clean_flt == "act" else "🟢 Ativos",
                callback_data=AdminPageCB(sec="t", flt="act", p=0).pack(),
            ),
            InlineKeyboardButton(
                text="• Exp." if clean_flt == "exp" else "🔴 Exp.",
                callback_data=AdminPageCB(sec="t", flt="exp", p=0).pack(),
            ),
            InlineKeyboardButton(
                text="• Susp." if clean_flt == "susp" else "⛔ Susp.",
                callback_data=AdminPageCB(sec="t", flt="susp", p=0).pack(),
            ),
        ]
    ]

    if not tenants:
        lines.append("<i>Nenhum cliente encontrado neste filtro.</i>")
    else:
        for t in tenants:
            if not t.is_active:
                ico = "⛔"
                status_txt = "Suspenso"
            elif t.has_active_subscription():
                ico = "🟢"
                exp = t.subscription_active_until.strftime("%d/%m") if t.subscription_active_until else "Ativo"
                status_txt = f"até {exp}"
            else:
                ico = "🔴"
                status_txt = "Expirado"

            tg_ref = (
                f"@{q(t.telegram_username)}"
                if t.telegram_username
                else (f"ID {t.telegram_id}" if t.telegram_id else "Web")
            )
            max_b = t.plan.max_assistants if getattr(t, "plan", None) else 1
            act_b = sum(1 for a in (getattr(t, "assistants", None) or []) if a.is_active)
            u_obj = pick_target_user(getattr(t, "users", None))
            login_txt = q(u_obj.email) if u_obj else "Sem login"
            lines.append(
                f"{ico} <b>{q(t.name)}</b> ({tg_ref}) • {act_b}/{max_b} bots • {status_txt}\n"
                f"   ID: <code>{q(t.id)}</code>\n"
                f"   Login: <code>{login_txt}</code>"
            )

            btn_label = f"{ico} #{t.id[:6]} {(t.name or 'Cli')[:12]}".strip()[:25]
            rows.append([
                InlineKeyboardButton(
                    text=btn_label,
                    callback_data=AdminTenantCB(act="v", tid=t.id, p=safe_page).pack(),
                )
            ])

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Ant.",
                    callback_data=AdminPageCB(sec="t", flt=clean_flt, p=safe_page - 1).pack(),
                )
            )
        nav_row.append(
            InlineKeyboardButton(text=f"📄 {safe_page + 1}/{total_pages}", callback_data="admin:noop")
        )
        if safe_page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="Próx. ➡️",
                    callback_data=AdminPageCB(sec="t", flt=clean_flt, p=safe_page + 1).pack(),
                )
            )
        rows.append(nav_row)

    rows.append([InlineKeyboardButton(text="⬅️ Painel Admin", callback_data="admin:refresh")])
    await _safe_render(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


@admin_router.message(Command("buscar"))
async def handle_admin_search(message: Message):
    """Busca rápida de clientes por nome, @username, telegram_id, email ou ID."""
    if not is_admin(message.from_user.id if message.from_user else None):
        await _deny_access(message)
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer(
            "🔎 <b>Busca Rápida de Cliente</b>\n\n"
            "Uso: <code>/buscar termo</code>\n"
            "Exemplos: <code>/buscar joao</code>, <code>/buscar @usuario</code>, <code>/buscar 1560345442</code>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Painel Admin", callback_data="admin:refresh")]
            ]),
        )
        return

    term = parts[1].strip()
    async with AsyncSessionLocal() as session:
        results = await AdminService(session).search_tenants(term, limit=8)

    if not results:
        await message.answer(
            f"🔎 Nenhum cliente encontrado para <code>{q(term)}</code>.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Painel Admin", callback_data="admin:refresh")]
            ]),
        )
        return

    lines = [f"🔎 <b>Resultados para</b> <code>{q(term)}</code> ({len(results)}):", DIVIDER]
    rows: list[list[InlineKeyboardButton]] = []
    for t in results:
        ico = "⛔" if not t.is_active else ("🟢" if t.has_active_subscription() else "🔴")
        lines.append(f"{ico} <b>{q(t.name)}</b> (<code>{q(t.id[:8])}</code>)")
        rows.append([
            InlineKeyboardButton(
                text=f"{ico} {(t.name or 'Cliente')[:20]}"[:25],
                callback_data=AdminTenantCB(act="v", tid=t.id, p=0).pack(),
            )
        ])

    rows.append([InlineKeyboardButton(text="⬅️ Painel Admin", callback_data="admin:refresh")])
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@admin_router.message(Command("novocliente"))
async def handle_admin_new_client(message: Message):
    """Cria manualmente cliente + login web + assistente: /novocliente Nome | email | dias"""
    if not is_admin(message.from_user.id if message.from_user else None):
        await _deny_access(message)
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or "|" not in parts[1]:
        await message.answer(
            "➕ <b>Criar Cliente Manualmente</b>\n\n"
            "Formato: <code>/novocliente Nome | email@site.com | dias</code>\n"
            "Exemplo: <code>/novocliente Loja VIP | contato@lojavip.com | 30</code>"
        )
        return

    fields = [p.strip() for p in parts[1].split("|")]
    if len(fields) < 2:
        await message.answer("⚠️ Informe ao menos <b>Nome | email</b>.")
        return

    name = fields[0]
    email = fields[1]
    days = settings.SUBSCRIPTION_DAYS
    if len(fields) >= 3:
        if not fields[2].isdigit():
            await message.answer("⚠️ O terceiro campo (dias) deve ser um número inteiro >= 0.")
            return
        days = int(fields[2])

    async with AsyncSessionLocal() as session:
        tenant, created_user, plain_pw, err = await AdminService(session).create_tenant_with_user(
            name=name,
            email=email,
            days=days,
        )

    if err or not tenant or not created_user:
        await message.answer(f"⚠️ Não foi possível criar: {q(err)}")
        return

    text = (
        f"✅ <b>Cliente Criado com Sucesso!</b>\n"
        f"{DIVIDER}\n"
        f"• <b>Nome:</b> {q(tenant.name)}\n"
        f"• <b>Login:</b> <code>{q(created_user.email)}</code>\n"
        f"• <b>Senha:</b> <code>{q(plain_pw)}</code>\n"
        f"• <b>Ciclo:</b> {days} dias\n"
        f"• <b>Painel:</b> {q(settings.BASE_PUBLIC_URL)}/login"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="👤 Abrir Ficha",
                callback_data=AdminTenantCB(act="v", tid=tenant.id, p=0).pack(),
            ),
            InlineKeyboardButton(text="🏠 Admin", callback_data="admin:refresh"),
        ]
    ])
    await message.answer(text, reply_markup=kb)


@admin_router.callback_query(AdminTenantCB.filter())
async def handle_admin_tenant_action(
    callback: CallbackQuery, callback_data: AdminTenantCB, state: FSMContext
):
    """Visualização detalhada do tenant e ações administrativas completas."""
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return

    act = callback_data.act
    tid = callback_data.tid
    page = callback_data.p

    if act == "em":
        await state.set_state(AdminSettingsStates.waiting_tenant_email)
        await state.update_data(tid=tid, page=page)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
        ])
        await _safe_render(
            callback,
            "✉️ <b>Alterar E-mail de Login</b>\n\nEnvie o novo e-mail do cliente:",
            kb,
        )
        return

    if act == "pwe":
        await state.set_state(AdminSettingsStates.waiting_tenant_password)
        await state.update_data(tid=tid, page=page)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
        ])
        await _safe_render(
            callback,
            "🔑 <b>Definir Nova Senha</b>\n\nEnvie a nova senha do cliente (mínimo 6 caracteres):",
            kb,
        )
        return

    if act == "msg":
        await state.set_state(AdminSettingsStates.waiting_tenant_message)
        await state.update_data(tid=tid, page=page)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
        ])
        await _safe_render(
            callback,
            "💬 <b>Enviar Mensagem ao Cliente</b>\n\nDigite a mensagem que o bot enviará diretamente para este cliente no Telegram:",
            kb,
        )
        return

    await state.clear()
    new_password_msg: str | None = None
    waha_feedback: str | None = None
    plan_toast: str | None = None

    async with AsyncSessionLocal() as session:
        svc = AdminService(session)

        if act == "xc":
            updated = await svc.extend_tenant_subscription(tid, days=settings.SUBSCRIPTION_DAYS)
            if not updated:
                await callback.answer("Cliente não encontrado!", show_alert=True)
                return
            await callback.answer(f"✅ +{settings.SUBSCRIPTION_DAYS} dias adicionados!", show_alert=True)
        elif act == "tc":
            updated = await svc.toggle_tenant_active(tid)
            if not updated:
                await callback.answer("Cliente não encontrado!", show_alert=True)
                return
            msg_toast = "✅ Conta reativada!" if updated.is_active else "⛔ Conta suspensa!"
            await callback.answer(msg_toast, show_alert=True)
        elif act == "pl":
            cur_detail = await svc.get_tenant_detail(tid)
            if not cur_detail:
                await callback.answer("Cliente não encontrado!", show_alert=True)
                return
            cur_code = cur_detail["plan"].code if cur_detail.get("plan") else "single"
            next_code = "duo" if cur_code == "single" else "single"
            _, new_plan, err = await svc.change_tenant_plan(tid, next_code)
            if err or not new_plan:
                await callback.answer(err or "Erro ao alterar plano.", show_alert=True)
                return
            plan_toast = f"Plano: {new_plan.display_name}"
        elif act == "addbot":
            asst_new, err_slot = await svc.create_tenant_assistant_slot(tid)
            if err_slot or not asst_new:
                await callback.answer(err_slot or "Limite atingido.", show_alert=True)
            else:
                waha_feedback = f"✅ Slot #{asst_new.slot_index} criado!"
        elif act == "pwc":
            res_pw = await svc.reset_user_password(tid)
            if not res_pw:
                await callback.answer("Cliente não encontrado!", show_alert=True)
                return
            target_u, plain_pw = res_pw
            new_password_msg = (
                f"🔑 <b>Nova Senha Definida!</b>\n"
                f"{DIVIDER}\n"
                f"• <b>Login:</b> <code>{q(target_u.email)}</code>\n"
                f"• <b>Nova Senha:</b> <code>{q(plain_pw)}</code>\n\n"
                f"<i>Copie com 1 toque e envie ao cliente.</i>"
            )
        elif act == "ws":
            w_res = await svc.control_waha_session(tid, "start")
            waha_feedback = f"▶️ WAHA: {w_res.get('status', 'STARTING')}"
        elif act == "wx":
            w_res = await svc.control_waha_session(tid, "stop")
            waha_feedback = f"⏹️ WAHA: {w_res.get('status', 'STOPPED')}"
        elif act == "delc":
            ok, err = await svc.delete_tenant(tid)
            if not ok:
                await callback.answer(err or "Erro ao excluir!", show_alert=True)
                return
            await callback.answer("🗑️ Cliente excluído!", show_alert=True)
            await _render_tenants_page(callback, page=0)
            return

        detail = await svc.get_tenant_detail(tid)
        usage_info = (
            await get_tenant_period_usage(session, detail["tenant"], detail.get("plan"))
            if detail
            else {"requests_count": 0, "limit": 500}
        )

    if not detail:
        await callback.answer("Cliente não encontrado!", show_alert=True)
        return

    tenant = detail["tenant"]
    plan = detail.get("plan")
    assistants_list = tenant.assistants or []
    assistant = assistants_list[0] if assistants_list else None
    active_bots = sum(1 for a in assistants_list if a.is_active)
    max_bots = plan.max_assistants if plan else 1
    plan_label = plan.display_name if plan else "Plano 1 Assistente"
    users = tenant.users or []
    target_user = pick_target_user(users)
    owner_email = target_user.email if target_user else "Sem login web"

    if new_password_msg:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Ficha", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
        ])
        await _safe_render(callback, new_password_msg, kb, toast="Nova senha gerada!")
        return

    # Telas de confirmação (2 passos)
    if act == "pw":
        text = (
            f"🔑 <b>Redefinir Senha do Cliente</b>\n"
            f"{DIVIDER}\n"
            f"Cliente: <b>{q(tenant.name)}</b>\n"
            f"Login atual: <code>{q(owner_email)}</code>\n\n"
            f"<i>Nota: A senha antiga usa hash bcrypt irreversível. Escolha como deseja definir a nova:</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎲 Gerar Senha",
                    callback_data=AdminTenantCB(act="pwc", tid=tid, p=page).pack(),
                ),
                InlineKeyboardButton(
                    text="✏️ Digitar",
                    callback_data=AdminTenantCB(act="pwe", tid=tid, p=page).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ Cancelar",
                    callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack(),
                )
            ],
        ])
        await _safe_render(callback, text, kb)
        return

    if act == "del":
        text = (
            f"🗑️ <b>Confirmar Exclusão Definitiva</b>\n"
            f"{DIVIDER}\n"
            f"Cliente: <b>{q(tenant.name)}</b>\n"
            f"Login: <code>{q(owner_email)}</code>\n\n"
            f"⚠️ <i>Isso apagará usuário, assistente e histórico de pagamentos.</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Excluir",
                    callback_data=AdminTenantCB(act="delc", tid=tid, p=page).pack(),
                ),
                InlineKeyboardButton(
                    text="❌ Cancelar",
                    callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack(),
                ),
            ]
        ])
        await _safe_render(callback, text, kb)
        return

    if act in ("bot", "ws", "wx", "addbot"):
        if not assistant:
            await _safe_render(
                callback,
                f"🤖 <b>Assistente de {q(tenant.name)}</b>\n\n<i>Sem assistente configurado.</i>",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="➕ Novo Slot", callback_data=AdminTenantCB(act="addbot", tid=tid, p=page).pack())],
                    [InlineKeyboardButton(text="⬅️ Ficha", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())],
                ]),
            )
            return

        lines_bot = [f"🤖 <b>Bots &amp; WAHA • {q(tenant.name)}</b> ({active_bots}/{max_bots})", DIVIDER]
        for asst in assistants_list:
            key_state = "Plataforma (Eden AI)" if asst.llm_provider == "edenai" else ("✅ Configurada" if asst.encrypted_api_key else "⚠️ Vazia")
            hrs_state = (
                f"{asst.business_hours_start}–{asst.business_hours_end}"
                if asst.business_hours_enabled
                else "24h"
            )
            lines_bot.extend([
                f"<b>Slot #{asst.slot_index} • {q(asst.bot_name)}</b>",
                f"• Modelo: {q(asst.llm_provider)} / <code>{q(asst.llm_model)}</code> ({key_state})",
                f"• Horário: {hrs_state} | Sessão: <code>{q(asst.waha_session_name)}</code> (<b>{q(asst.waha_status)}</b>)",
            ])
        bot_text = "\n".join(lines_bot)
        bot_rows = [
            [
                InlineKeyboardButton(
                    text="▶️ Iniciar WAHA",
                    callback_data=AdminTenantCB(act="ws", tid=tid, p=page).pack(),
                ),
                InlineKeyboardButton(
                    text="⏹️ Parar WAHA",
                    callback_data=AdminTenantCB(act="wx", tid=tid, p=page).pack(),
                ),
            ],
        ]
        if active_bots < max_bots:
            bot_rows.append([
                InlineKeyboardButton(
                    text="➕ Novo Slot",
                    callback_data=AdminTenantCB(act="addbot", tid=tid, p=page).pack(),
                )
            ])
        bot_rows.append([
            InlineKeyboardButton(
                text="⬅️ Ficha",
                callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack(),
            ),
            InlineKeyboardButton(text="🏠 Admin", callback_data="admin:refresh"),
        ])
        kb = InlineKeyboardMarkup(inline_keyboard=bot_rows)
        await _safe_render(callback, bot_text, kb, toast=waha_feedback)
        return

    if act == "x":
        text = (
            f"📅 <b>Confirmar Extensão de Assinatura</b>\n"
            f"{DIVIDER}\n"
            f"Cliente: <b>{q(tenant.name)}</b>\n"
            f"Ação: Adicionar <b>+{settings.SUBSCRIPTION_DAYS} dias</b> na validade.\n\n"
            f"<i>Deseja confirmar esta operação?</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Confirmar",
                    callback_data=AdminTenantCB(act="xc", tid=tid, p=page).pack(),
                ),
                InlineKeyboardButton(
                    text="❌ Cancelar",
                    callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack(),
                ),
            ]
        ])
        await _safe_render(callback, text, kb)
        return

    if act == "t":
        action_verb = "SUSPENDER" if tenant.is_active else "REATIVAR"
        impact = (
            "O assistente no WhatsApp deixará de responder imediatamente."
            if tenant.is_active
            else "A conta voltará a operar conforme sua validade."
        )
        text = (
            f"⚠️ <b>Confirmar: {action_verb} Cliente</b>\n"
            f"{DIVIDER}\n"
            f"Cliente: <b>{q(tenant.name)}</b>\n"
            f"{impact}"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Confirmar",
                    callback_data=AdminTenantCB(act="tc", tid=tid, p=page).pack(),
                ),
                InlineKeyboardButton(
                    text="❌ Cancelar",
                    callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack(),
                ),
            ]
        ])
        await _safe_render(callback, text, kb)
        return

    # Visualização detalhada (act == "v" ou pós-ação)
    status_label = (
        "⛔ Suspensa"
        if not tenant.is_active
        else ("🟢 Ativa" if tenant.has_active_subscription() else "🔴 Expirada")
    )
    exp_str = (
        tenant.subscription_active_until.strftime("%d/%m/%Y %H:%M")
        if tenant.subscription_active_until
        else "Sem assinatura"
    )
    tg_info = (
        f"@{q(tenant.telegram_username)} (<code>{tenant.telegram_id}</code>)"
        if tenant.telegram_username
        else (f"<code>{tenant.telegram_id}</code>" if tenant.telegram_id else "N/D")
    )
    waha_info = (
        f"{q(assistant.waha_status)} • <code>{q(assistant.waha_session_name)}</code>"
        if assistant
        else "Não configurado"
    )
    waha_phone = f"+{q(assistant.waha_phone_number)}" if assistant and assistant.waha_phone_number else "N/D"

    text = (
        f"👤 <b>Ficha do Cliente</b>\n"
        f"{DIVIDER}\n"
        f"• <b>Nome:</b> {q(tenant.name)}\n"
        f"• <b>ID:</b> <code>{q(tenant.id)}</code>\n"
        f"• <b>Plano:</b> {q(plan_label)} (<b>{active_bots}/{max_bots}</b> bots)\n"
        f"• <b>Eden AI:</b> {usage_info['requests_count']}/{usage_info['limit']} reqs no ciclo\n"
        f"• <b>Status:</b> {status_label}\n"
        f"• <b>Validade:</b> {exp_str}\n"
        f"• <b>Telegram:</b> {tg_info}\n"
        f"• <b>Login:</b> <code>{q(owner_email)}</code>\n"
        f"• <b>WAHA:</b> {waha_info}\n"
        f"• <b>WhatsApp:</b> {waha_phone}\n"
        f"• <b>Total Pago:</b> R$ {detail['total_spent']:.2f} ({detail['paid_count']} PIX)"
    )

    toggle_label = "⛔ Suspender" if tenant.is_active else "✅ Reativar"
    extend_label = f"📅 +{settings.SUBSCRIPTION_DAYS} Dias"[:15]

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=extend_label,
                callback_data=AdminTenantCB(act="x", tid=tid, p=page).pack(),
            ),
            InlineKeyboardButton(
                text=toggle_label,
                callback_data=AdminTenantCB(act="t", tid=tid, p=page).pack(),
            ),
        ],
        [
            InlineKeyboardButton(
                text="🔑 Nova Senha",
                callback_data=AdminTenantCB(act="pw", tid=tid, p=page).pack(),
            ),
            InlineKeyboardButton(
                text="✏️ Alt. Email",
                callback_data=AdminTenantCB(act="em", tid=tid, p=page).pack(),
            ),
        ],
        [
            InlineKeyboardButton(
                text="📦 Trocar Plano",
                callback_data=AdminTenantCB(act="pl", tid=tid, p=page).pack(),
            ),
            InlineKeyboardButton(
                text="💬 Msg Cliente",
                callback_data=AdminTenantCB(act="msg", tid=tid, p=page).pack(),
            ),
        ],
        [
            InlineKeyboardButton(
                text="🤖 Bot / WAHA",
                callback_data=AdminTenantCB(act="bot", tid=tid, p=page).pack(),
            ),
            InlineKeyboardButton(
                text="🗑️ Excluir",
                callback_data=AdminTenantCB(act="del", tid=tid, p=page).pack(),
            ),
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Clientes",
                callback_data=AdminPageCB(sec="t", flt="a", p=page).pack(),
            ),
            InlineKeyboardButton(text="🏠 Admin", callback_data="admin:refresh"),
        ],
    ])
    await _safe_render(callback, text, kb, toast=plan_toast)


@admin_router.message(Command("cancel"))
async def handle_admin_cancel_fsm(message: Message, state: FSMContext):
    """Permite cancelar qualquer fluxo FSM do administrador via /cancel."""
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await message.answer(
        "❌ Operação cancelada. Volte ao painel abaixo:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Painel Admin", callback_data="admin:refresh")]
        ]),
    )


@admin_router.message(AdminSettingsStates.waiting_tenant_email)
async def handle_admin_input_tenant_email(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        await _deny_access(message)
        return

    data = await state.get_data()
    tid = data.get("tid", "")
    page = int(data.get("page", 0))
    if not message.text or not message.text.strip():
        await message.answer(
            "⚠️ Envie o novo e-mail em formato de texto (ou use /cancel).",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
            ]),
        )
        return
    new_email = message.text.strip()

    async with AsyncSessionLocal() as session:
        updated_user, err = await AdminService(session).update_user_email(tid, new_email)

    if err or not updated_user:
        await message.answer(
            f"⚠️ {q(err or 'Erro ao alterar e-mail.')} Tente novamente:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
            ]),
        )
        return

    await state.clear()
    await message.answer(
        f"✅ Login atualizado para <code>{q(updated_user.email)}</code>!",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👤 Abrir Ficha", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
        ]),
    )


@admin_router.message(AdminSettingsStates.waiting_tenant_password)
async def handle_admin_input_tenant_password(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        await _deny_access(message)
        return

    data = await state.get_data()
    tid = data.get("tid", "")
    page = int(data.get("page", 0))
    new_pw = (message.text or "").strip()
    if len(new_pw) < 6:
        await message.answer(
            "⚠️ Envie a nova senha em texto com pelo menos 6 caracteres (ou use /cancel).",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
            ]),
        )
        return

    try:
        async with AsyncSessionLocal() as session:
            res = await AdminService(session).reset_user_password(tid, new_password=new_pw)
    except ValueError as exc:
        await message.answer(
            f"⚠️ {q(exc)} Envie outra senha (mínimo 6 caracteres):",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
            ]),
        )
        return

    await state.clear()
    if not res:
        await message.answer("⚠️ Cliente não encontrado.")
        return

    target_u, plain_pw = res
    await message.answer(
        f"🔑 <b>Senha Atualizada!</b>\n{DIVIDER}\n"
        f"• <b>Login:</b> <code>{q(target_u.email)}</code>\n"
        f"• <b>Senha:</b> <code>{q(plain_pw)}</code>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👤 Abrir Ficha", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
        ]),
    )


@admin_router.message(AdminSettingsStates.waiting_tenant_message)
async def handle_admin_input_tenant_message(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        await _deny_access(message)
        return

    data = await state.get_data()
    tid = data.get("tid", "")
    page = int(data.get("page", 0))
    if not message.text or not message.text.strip():
        await message.answer(
            "⚠️ Envie a mensagem em texto (ou use /cancel).",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
            ]),
        )
        return

    async with AsyncSessionLocal() as session:
        ok, err = await AdminService(session).notify_tenant_telegram(tid, message.text.strip())

    await state.clear()
    if not ok:
        await message.answer(
            f"⚠️ Não foi possível enviar: {q(err)}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="👤 Abrir Ficha", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
            ]),
        )
        return

    await message.answer(
        "✅ Mensagem entregue diretamente no Telegram do cliente!",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👤 Abrir Ficha", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
        ]),
    )


# --------------------------------------------------------------------------
# 3. Gestão de Vendas PIX (Paginada, Filtrada e Verificação Sob Demanda)
# --------------------------------------------------------------------------

@admin_router.callback_query(F.data == "admin:payments")
async def handle_admin_payments_legacy(callback: CallbackQuery):
    """Compatibilidade com callback legado admin:payments."""
    await _render_payments_page(callback, flt="a", page=0)


@admin_router.callback_query(AdminPageCB.filter(F.sec == "p"))
async def handle_admin_payments_page(callback: CallbackQuery, callback_data: AdminPageCB):
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return
    await _render_payments_page(callback, flt=callback_data.flt, page=callback_data.p)


async def _render_payments_page(callback: CallbackQuery, flt: str, page: int) -> None:
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return

    async with AsyncSessionLocal() as session:
        payments, total, safe_page, total_pages = await AdminService(session).list_payments_paginated(
            status_filter=flt, page=page, per_page=5
        )

    flt_labels = {"a": "Todas", "p": "Pagas", "w": "Pendentes"}
    lines = [
        f"🧾 <b>Vendas PIX ({flt_labels.get(flt, 'Todas')}: {total}) • Pág. {safe_page + 1}/{total_pages}</b>",
        DIVIDER,
    ]

    filter_row = [
        InlineKeyboardButton(
            text="• Todas" if flt == "a" else "📋 Todas",
            callback_data=AdminPageCB(sec="p", flt="a", p=0).pack(),
        ),
        InlineKeyboardButton(
            text="• Pagas" if flt == "p" else "✅ Pagas",
            callback_data=AdminPageCB(sec="p", flt="p", p=0).pack(),
        ),
        InlineKeyboardButton(
            text="• Pend." if flt == "w" else "⏳ Pend.",
            callback_data=AdminPageCB(sec="p", flt="w", p=0).pack(),
        ),
    ]
    rows: list[list[InlineKeyboardButton]] = [filter_row]

    if not payments:
        lines.append("<i>Nenhuma transação encontrada neste filtro.</i>")
    else:
        for p in payments:
            is_paid = p.status in PAID_STATUSES
            ico = "✅" if is_paid else "⏳"
            dt_str = p.created_at.strftime("%d/%m %H:%M")
            client_name = q(p.tenant.name if p.tenant else (p.payer_email or "Cliente"))
            lines.append(f"{ico} <b>R$ {p.amount:.2f}</b> • {client_name} • {dt_str}")
            rows.append([
                InlineKeyboardButton(
                    text=f"{ico} R${p.amount:.2f} • {dt_str}"[:25],
                    callback_data=AdminPayCB(act="v", pid=p.id, flt=flt, p=safe_page).pack(),
                )
            ])

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if safe_page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Ant.",
                    callback_data=AdminPageCB(sec="p", flt=flt, p=safe_page - 1).pack(),
                )
            )
        nav_row.append(
            InlineKeyboardButton(text=f"📄 {safe_page + 1}/{total_pages}", callback_data="admin:noop")
        )
        if safe_page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="Próx. ➡️",
                    callback_data=AdminPageCB(sec="p", flt=flt, p=safe_page + 1).pack(),
                )
            )
        rows.append(nav_row)

    rows.append([InlineKeyboardButton(text="⬅️ Painel Admin", callback_data="admin:refresh")])
    await _safe_render(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


@admin_router.callback_query(AdminPayCB.filter())
async def handle_admin_payment_detail(callback: CallbackQuery, callback_data: AdminPayCB):
    """Exibe ficha da transação PIX e permite verificar status sob demanda no gateway."""
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return

    act = callback_data.act
    pid = callback_data.pid
    flt = callback_data.flt
    page = callback_data.p

    async with AsyncSessionLocal() as session:
        payment = await AdminService(session).get_payment_detail(pid)
        if not payment:
            await callback.answer("Transação não encontrada!", show_alert=True)
            return

        if act == "chk" and payment.status not in PAID_STATUSES:
            tx_id = payment.mercado_pago_id
            if not tx_id:
                await callback.answer("Sem ID externo para consultar.", show_alert=True)
            else:
                try:
                    provider = get_payment_provider()
                    tx_info = await provider.get_payment(tx_id)
                    remote_status = str(tx_info.get("status") or "").lower()
                    if remote_status in PAID_STATUSES:
                        raw_val = tx_info.get("value")
                        cents = int(raw_val) if raw_val is not None else None
                        approved = await PaymentService(session).handle_payment_approval(
                            identifier=payment.external_reference,
                            transaction_id=tx_id,
                            received_cents=cents,
                        )
                        if approved:
                            await callback.answer("✅ PIX confirmado e ativado!", show_alert=True)
                        else:
                            await callback.answer("⚠️ Divergência ao aprovar PIX.", show_alert=True)
                    else:
                        await callback.answer(f"Status no gateway: {remote_status}", show_alert=True)
                except Exception as exc:
                    logger.warning(f"Erro ao consultar PIX sob demanda ({tx_id}): {exc}")
                    await callback.answer("Falha ao consultar gateway.", show_alert=True)

            payment = await AdminService(session).get_payment_detail(pid)

    is_paid = payment.status in PAID_STATUSES
    ico = "✅" if is_paid else "⏳"
    created_str = payment.created_at.strftime("%d/%m/%Y %H:%M")
    approved_str = payment.approved_at.strftime("%d/%m/%Y %H:%M") if payment.approved_at else "—"
    tenant_name = q(payment.tenant.name if payment.tenant else "N/D")

    text = (
        f"🧾 <b>Detalhes da Transação PIX</b>\n"
        f"{DIVIDER}\n"
        f"• <b>Valor:</b> <b>R$ {payment.amount:.2f}</b>\n"
        f"• <b>Status:</b> {ico} {q(payment.status.upper())}\n"
        f"• <b>Cliente:</b> {tenant_name}\n"
        f"• <b>Email:</b> <code>{q(payment.payer_email)}</code>\n"
        f"• <b>Criada em:</b> {created_str}\n"
        f"• <b>Aprovada em:</b> {approved_str}\n"
        f"• <b>Ref:</b> <code>{q(payment.external_reference)}</code>\n"
        f"• <b>ID Gateway:</b> <code>{q(payment.mercado_pago_id)}</code>"
    )

    rows: list[list[InlineKeyboardButton]] = []
    if not is_paid and payment.mercado_pago_id:
        rows.append([
            InlineKeyboardButton(
                text="🔍 Verificar PIX",
                callback_data=AdminPayCB(act="chk", pid=pid, flt=flt, p=page).pack(),
            )
        ])

    rows.append([
        InlineKeyboardButton(
            text="👤 Ver Cliente",
            callback_data=AdminTenantCB(act="v", tid=payment.tenant_id, p=0).pack(),
        ),
        InlineKeyboardButton(
            text="⬅️ Vendas",
            callback_data=AdminPageCB(sec="p", flt=flt, p=page).pack(),
        ),
    ])
    await _safe_render(callback, text, InlineKeyboardMarkup(inline_keyboard=rows))


# --------------------------------------------------------------------------
# 4. Saúde da Infraestrutura (DB, Bot Supervisor, KeepAlive, WAHA e PIX)
# --------------------------------------------------------------------------

@admin_router.callback_query(F.data.in_({"admin:health", "admin:test_waha", "admin:test_pix"}))
async def handle_admin_health(callback: CallbackQuery, bot_supervisor: Any = None):
    """Exibe diagnóstico da infraestrutura e testes sob demanda de WAHA e Gateway PIX."""
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return

    action = callback.data
    include_waha = action == "admin:test_waha"
    health = await collect_system_health(bot_supervisor=bot_supervisor, include_waha=include_waha)

    db_info = health["checks"]["database"]
    bot_info = health["checks"]["telegram_bot"]
    ka_info = health["checks"]["keepalive"]

    db_line = (
        f"🟢 OK ({db_info['latency_ms']}ms)"
        if db_info.get("status") == "ok"
        else f"🔴 Erro ({q(db_info.get('error'))})"
    )
    ka_uptime = _format_uptime(ka_info.get("uptime_seconds", 0.0))
    ka_line = (
        f"{ka_info.get('successful_pings', 0)}/{ka_info.get('total_pings', 0)} pings "
        f"({ka_info.get('last_ping_latency_ms', 0)}ms)"
    )

    lines = [
        "🩺 <b>Saúde da Infraestrutura</b>",
        DIVIDER,
        f"• <b>Banco de Dados:</b> {db_line}",
        f"• <b>Bot Supervisor:</b> {q(bot_info.get('status'))} (reconn: {bot_info.get('reconnect_count', 0)})",
        f"• <b>Keep-Alive:</b> ⏱ {ka_uptime} | {ka_line}",
        f"• <b>Ambiente:</b> {q(settings.ENVIRONMENT)} | Porta {settings.PORT}",
        f"• <b>URL Pública:</b> <code>{q(settings.BASE_PUBLIC_URL)}</code>",
    ]

    toast = "Diagnóstico atualizado!"
    if include_waha:
        waha = health["checks"]["waha"]
        if waha.get("online"):
            lines.append(
                f"\n📡 <b>Teste WAHA:</b> 🟢 Online ({waha['latency_ms']}ms) • "
                f"{waha['working_count']}/{waha['sessions_count']} sessões ativas"
            )
            toast = "WAHA Online!"
        else:
            lines.append(
                f"\n📡 <b>Teste WAHA:</b> 🔴 Offline ({q(waha.get('error'))})"
            )
            toast = "WAHA inacessível."

    if action == "admin:test_pix":
        pix = await check_pix_gateway_health()
        reach = "🟢 Acessível" if pix["reachable"] else f"🔴 Falha ({q(pix.get('error'))})"
        mode = "Produção ✅" if pix["configured_prod"] else "Sandbox ⚠️"
        lines.append(
            f"\n💳 <b>Teste Gateway ({q(pix['gateway'])}):</b>\n"
            f"• Token: {mode} | Rede: {reach} ({pix['latency_ms']}ms)"
        )
        toast = "Gateway PIX verificado!"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📡 Testar WAHA", callback_data="admin:test_waha"),
            InlineKeyboardButton(text="💳 Testar PIX", callback_data="admin:test_pix"),
        ],
        [
            InlineKeyboardButton(text="🔄 Atualizar", callback_data="admin:health"),
            InlineKeyboardButton(text="⬅️ Admin", callback_data="admin:refresh"),
        ],
    ])
    await _safe_render(callback, "\n".join(lines), kb, toast=toast)


# --------------------------------------------------------------------------
# 5. Configurações Avançadas Persistentes pelo Bot (Assinatura, PIX, WAHA, Sistema)
# --------------------------------------------------------------------------

_FSM_PROMPTS: dict[str, tuple[State, str, str, str]] = {
    "eppt": (
        AdminSettingsStates.waiting_pushinpay_token,
        "🔑 Token Bearer PushinPay",
        "Envie o novo token da PushinPay (a mensagem será apagada por segurança):",
        "gw",
    ),
    "epps": (
        AdminSettingsStates.waiting_pushinpay_secret,
        "🔐 Webhook Secret PushinPay",
        "Envie o secret do webhook PushinPay (a mensagem será apagada por segurança):",
        "gw",
    ),
    "empt": (
        AdminSettingsStates.waiting_mp_token,
        "🔑 Access Token Mercado Pago",
        "Envie o novo Access Token (<code>APP_USR-...</code>) do Mercado Pago:",
        "gw",
    ),
    "emps": (
        AdminSettingsStates.waiting_mp_secret,
        "🔐 Webhook Secret Mercado Pago",
        "Envie o secret de assinatura do webhook Mercado Pago:",
        "gw",
    ),
    "ewu": (
        AdminSettingsStates.waiting_waha_url,
        "🌐 URL do Servidor WAHA",
        "Envie a URL HTTP/HTTPS do WAHA (ex: <code>http://localhost:3000</code>):",
        "int",
    ),
    "ewk": (
        AdminSettingsStates.waiting_waha_key,
        "🔑 WAHA API Key",
        "Envie a API Key do WAHA (a mensagem será apagada por segurança):",
        "int",
    ),
    "efk": (
        AdminSettingsStates.waiting_5sim_key,
        "🔑 5sim API Key (Beta)",
        "Envie a API Key da conta 5sim.net:",
        "int",
    ),
    "eburl": (
        AdminSettingsStates.waiting_base_url,
        "🌐 URL Pública Base",
        "Envie a URL pública do SaaS (ex: <code>https://seudominio.com</code>):",
        "sys",
    ),
    "eedk": (
        AdminSettingsStates.waiting_edenai_key,
        "🔑 Chave API Eden AI (Plataforma)",
        "Envie a chave mestra da Eden AI (a mensagem será apagada por segurança):",
        "edai",
    ),
    "eedm": (
        AdminSettingsStates.waiting_edenai_model,
        "🤖 Modelo Padrão Eden AI",
        "Envie o modelo padrão no formato <code>provider/model</code> (ex: <code>openai/gpt-latest</code>):",
        "edai",
    ),
}


@admin_router.callback_query(AdminCfgCB.filter())
async def handle_admin_settings_cb(
    callback: CallbackQuery, callback_data: AdminCfgCB, state: FSMContext
):
    """Gerencia assinatura, Gateway PIX, WAHA/5sim e Keep-Alive diretamente pelo bot."""
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return

    act = callback_data.act
    val = callback_data.val

    if act == "ep":
        await state.set_state(AdminSettingsStates.waiting_price)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act="v").pack())]
        ])
        await _safe_render(
            callback,
            "✏️ <b>Alterar Preço da Assinatura</b>\n\n"
            "Envie o novo valor em reais (ex: <code>49.90</code> ou <code>97</code>):",
            kb,
        )
        return

    if act == "ed":
        await state.set_state(AdminSettingsStates.waiting_days)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act="v").pack())]
        ])
        await _safe_render(
            callback,
            "✏️ <b>Alterar Duração do Ciclo (Dias)</b>\n\n"
            "Envie a quantidade de dias da assinatura (ex: <code>30</code> ou <code>90</code>):",
            kb,
        )
        return

    if act in _FSM_PROMPTS:
        fsm_state, title, hint, back_act = _FSM_PROMPTS[act]
        await state.set_state(fsm_state)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act=back_act).pack())]
        ])
        await _safe_render(callback, f"✏️ <b>{title}</b>\n\n{hint}", kb)
        return

    await state.clear()
    toast = None

    async with AsyncSessionLocal() as session:
        cur_price, cur_days = await load_runtime_settings(session)
        if act == "dp":
            new_price = max(1.0, round(cur_price + val, 2))
            cur_price, cur_days = await save_pricing_settings(session, price_brl=new_price)
            toast = f"Preço: R$ {cur_price:.2f}"
        elif act == "dd":
            cur_price, cur_days = await save_pricing_settings(session, days=val)
            toast = f"Ciclo: {cur_days} dias"
        elif act == "sgw":
            gw = "mercadopago" if val == 1 else "pushinpay"
            await save_gateway_settings(session, payment_gateway=gw)
            toast = f"Gateway ativo: {'Mercado Pago' if gw == 'mercadopago' else 'PushinPay'}"
            await _render_gateway_screen(callback, toast=toast)
            return
        elif act == "gw":
            await _render_gateway_screen(callback)
            return
        elif act == "tpix":
            pix_health = await check_pix_gateway_health()
            await _render_gateway_screen(callback, pix_health=pix_health, toast="Gateway PIX testado!")
            return
        elif act == "int":
            await _render_integrations_screen(callback)
            return
        elif act == "sys":
            await _render_system_screen(callback)
            return
        elif act == "ka_t":
            await save_system_runtime_settings(session, keepalive_enabled=not settings.KEEPALIVE_ENABLED)
            active = await sync_keepalive_lifecycle()
            toast = f"Keep-Alive: {'Ativado' if active else 'Pausado'}"
            await _render_system_screen(callback, toast=toast)
            return
        elif act == "ka_i":
            await save_system_runtime_settings(session, keepalive_interval_seconds=val)
            await sync_keepalive_lifecycle()
            toast = f"Intervalo Keep-Alive: {val}s"
            await _render_system_screen(callback, toast=toast)
            return
        elif act == "edai":
            await _render_edenai_screen(callback)
            return

    await _render_settings_screen(callback, cur_price, cur_days, toast=toast)


async def _handle_fsm_setting_text(
    message: Message,
    state: FSMContext,
    saver,
    render_fn,
    back_act: str,
    is_secret: bool,
    success_toast: str,
) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        await _deny_access(message)
        return

    if not message.text or not message.text.strip():
        await message.answer(
            "⚠️ Envie o valor em texto ou use /cancel.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act=back_act).pack())]
            ]),
        )
        return

    raw = message.text.strip()
    try:
        async with AsyncSessionLocal() as session:
            await saver(session, raw)
    except ValueError as exc:
        await message.answer(
            f"⚠️ Valor inválido: {q(exc)}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act=back_act).pack())]
            ]),
        )
        return

    if is_secret:
        try:
            await message.delete()
        except Exception as exc:
            logger.debug("Não foi possível apagar mensagem secreta no chat: %s", exc)

    await state.clear()
    await render_fn(message, toast=success_toast)


@admin_router.message(AdminSettingsStates.waiting_price)
async def handle_admin_input_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        await _deny_access(message)
        return

    if not message.text or not message.text.strip():
        await message.answer(
            "⚠️ Envie o valor em texto (ex: <code>49.90</code>) ou /cancel.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act="v").pack())]
            ]),
        )
        return

    raw = message.text.strip().replace(",", ".").replace("R$", "").strip()
    try:
        new_price = float(raw)
        async with AsyncSessionLocal() as session:
            cur_price, cur_days = await save_pricing_settings(session, price_brl=new_price)
    except ValueError as exc:
        await message.answer(
            f"⚠️ Valor inválido ({q(exc)}). Envie um número como <code>49.90</code>.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act="v").pack())]
            ]),
        )
        return

    await state.clear()
    await _render_settings_screen(message, cur_price, cur_days, toast="✅ Preço salvo no banco!")


@admin_router.message(AdminSettingsStates.waiting_days)
async def handle_admin_input_days(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        await _deny_access(message)
        return

    if not message.text or not message.text.strip():
        await message.answer(
            "⚠️ Envie a quantidade de dias em número inteiro (ex: <code>30</code>) ou /cancel.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act="v").pack())]
            ]),
        )
        return

    raw = message.text.strip()
    try:
        new_days = int(raw)
        async with AsyncSessionLocal() as session:
            cur_price, cur_days = await save_pricing_settings(session, days=new_days)
    except ValueError as exc:
        await message.answer(
            f"⚠️ Número inválido ({q(exc)}). Envie um inteiro entre 1 e 3650.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="❌ Cancelar", callback_data=AdminCfgCB(act="v").pack())]
            ]),
        )
        return

    await state.clear()
    await _render_settings_screen(message, cur_price, cur_days, toast="✅ Ciclo salvo no banco!")


@admin_router.message(AdminSettingsStates.waiting_pushinpay_token)
async def handle_admin_input_pp_token(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_gateway_settings(db, payment_gateway=settings.PAYMENT_GATEWAY, pushinpay_token=v),
        _render_gateway_screen,
        "gw",
        True,
        "✅ Token PushinPay criptografado e salvo!",
    )


@admin_router.message(AdminSettingsStates.waiting_pushinpay_secret)
async def handle_admin_input_pp_secret(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_gateway_settings(db, payment_gateway=settings.PAYMENT_GATEWAY, pushinpay_webhook_secret=v),
        _render_gateway_screen,
        "gw",
        True,
        "✅ Webhook Secret PushinPay salvo!",
    )


@admin_router.message(AdminSettingsStates.waiting_mp_token)
async def handle_admin_input_mp_token(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_gateway_settings(db, payment_gateway=settings.PAYMENT_GATEWAY, mercado_pago_access_token=v),
        _render_gateway_screen,
        "gw",
        True,
        "✅ Token Mercado Pago criptografado e salvo!",
    )


@admin_router.message(AdminSettingsStates.waiting_mp_secret)
async def handle_admin_input_mp_secret(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_gateway_settings(db, payment_gateway=settings.PAYMENT_GATEWAY, mercado_pago_webhook_secret=v),
        _render_gateway_screen,
        "gw",
        True,
        "✅ Webhook Secret Mercado Pago salvo!",
    )


@admin_router.message(AdminSettingsStates.waiting_waha_url)
async def handle_admin_input_waha_url(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_integrations_settings(db, waha_api_url=v),
        _render_integrations_screen,
        "int",
        False,
        "✅ URL WAHA atualizada!",
    )


@admin_router.message(AdminSettingsStates.waiting_waha_key)
async def handle_admin_input_waha_key(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_integrations_settings(db, waha_api_key=v),
        _render_integrations_screen,
        "int",
        True,
        "✅ WAHA API Key criptografada e salva!",
    )


@admin_router.message(AdminSettingsStates.waiting_5sim_key)
async def handle_admin_input_5sim_key(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_integrations_settings(db, fivesim_api_key=v),
        _render_integrations_screen,
        "int",
        True,
        "✅ 5sim API Key criptografada e salva!",
    )


@admin_router.message(AdminSettingsStates.waiting_base_url)
async def handle_admin_input_base_url(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_system_runtime_settings(db, base_public_url=v),
        _render_system_screen,
        "sys",
        False,
        "✅ URL Pública atualizada!",
    )


@admin_router.message(AdminSettingsStates.waiting_edenai_key)
async def handle_admin_input_edenai_key(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_edenai_settings(db, edenai_api_key=v),
        _render_edenai_screen,
        "edai",
        True,
        "✅ Chave Eden AI criptografada e salva!",
    )


@admin_router.message(AdminSettingsStates.waiting_edenai_model)
async def handle_admin_input_edenai_model(message: Message, state: FSMContext):
    await _handle_fsm_setting_text(
        message,
        state,
        lambda db, v: save_edenai_settings(db, edenai_default_model=v),
        _render_edenai_screen,
        "edai",
        False,
        "✅ Modelo padrão Eden AI atualizado!",
    )


async def _render_edenai_screen(
    event: Message | CallbackQuery,
    toast: str | None = None,
) -> None:
    cfg = get_masked_admin_settings()
    async with AsyncSessionLocal() as session:
        usage_rows = await AdminService(session).get_edenai_usage_summary(limit=5)

    key_st = q(cfg["edenai_api_key_masked"], "Não configurada") if cfg["edenai_api_key_set"] else "Não configurada ⚠️"
    lines = [
        "⚡ <b>Eden AI (Plataforma) &amp; Consumo</b>",
        DIVIDER,
        f"• <b>Chave:</b> <code>{key_st}</code>",
        f"• <b>Modelo Fallback:</b> <code>{q(cfg['edenai_default_model'])}</code>",
        f"• <b>Limites/ciclo:</b> 1 Bot = {cfg['edenai_limit_single']} | 2 Bots = {cfg['edenai_limit_duo']}",
        f"• <b>Modelos:</b> <code>{q(', '.join(cfg['edenai_allowed_models_list'][:3]))}</code>",
    ]
    if usage_rows:
        lines.append("\n📊 <b>Top Consumo no Ciclo:</b>")
        for u in usage_rows:
            lines.append(f"• {q(u['tenant_name'])}: <b>{u['requests_count']}/{u['limit']}</b> ({u['pct']}%)")
    else:
        lines.append("\n<i>Nenhum consumo Eden AI registrado no ciclo atual.</i>")

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔑 Key EdenAI", callback_data=AdminCfgCB(act="eedk").pack()),
            InlineKeyboardButton(text="🤖 Mod. Padrão", callback_data=AdminCfgCB(act="eedm").pack()),
        ],
        [
            InlineKeyboardButton(text="⬅️ Configs", callback_data=AdminCfgCB(act="v").pack()),
        ],
    ])
    await _safe_render(event, "\n".join(lines), kb, toast=toast)


async def _render_gateway_screen(
    event: Message | CallbackQuery,
    pix_health: dict[str, Any] | None = None,
    toast: str | None = None,
) -> None:
    cfg = get_masked_admin_settings()
    active_gw = "PushinPay PIX" if cfg["payment_gateway"] == "pushinpay" else "Mercado Pago PIX"
    pp_mode = "Sandbox ⚠️" if cfg["pushinpay_sandbox"] else "Produção ✅"
    mp_mode = "Sandbox ⚠️" if cfg["mercado_pago_sandbox"] else "Produção ✅"

    lines = [
        "💳 <b>Configuração do Gateway PIX</b>",
        DIVIDER,
        f"• <b>Ativo:</b> <b>{active_gw}</b>",
        f"• <b>PushinPay:</b> {pp_mode} | Token: <code>{q(cfg['pushinpay_token_masked'])}</code>",
        f"• <b>PP Secret:</b> <code>{q(cfg['pushinpay_webhook_secret_masked'], 'Desativado')}</code>",
        f"• <b>Mercado Pago:</b> {mp_mode} | Token: <code>{q(cfg['mercado_pago_token_masked'])}</code>",
        f"• <b>MP Secret:</b> <code>{q(cfg['mercado_pago_webhook_secret_masked'], 'Desativado')}</code>",
    ]
    if pix_health:
        reach = "🟢 Acessível" if pix_health["reachable"] else f"🔴 Falha ({q(pix_health.get('error'))})"
        lines.append(f"\n🧪 <b>Teste Conexão:</b> {reach} ({pix_health['latency_ms']}ms)")

    pp_btn = "✅ PushinPay" if cfg["payment_gateway"] == "pushinpay" else "PushinPay"
    mp_btn = "✅ MercadoPago" if cfg["payment_gateway"] == "mercadopago" else "Mercado Pago"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=pp_btn, callback_data=AdminCfgCB(act="sgw", val=0).pack()),
            InlineKeyboardButton(text=mp_btn, callback_data=AdminCfgCB(act="sgw", val=1).pack()),
        ],
        [
            InlineKeyboardButton(text="🔑 Token PP", callback_data=AdminCfgCB(act="eppt").pack()),
            InlineKeyboardButton(text="🔐 Secret PP", callback_data=AdminCfgCB(act="epps").pack()),
        ],
        [
            InlineKeyboardButton(text="🔑 Token MP", callback_data=AdminCfgCB(act="empt").pack()),
            InlineKeyboardButton(text="🔐 Secret MP", callback_data=AdminCfgCB(act="emps").pack()),
        ],
        [
            InlineKeyboardButton(text="💳 Testar PIX", callback_data=AdminCfgCB(act="tpix").pack()),
            InlineKeyboardButton(text="⬅️ Configs", callback_data=AdminCfgCB(act="v").pack()),
        ],
    ])
    await _safe_render(event, "\n".join(lines), kb, toast=toast)


async def _render_integrations_screen(
    event: Message | CallbackQuery,
    toast: str | None = None,
) -> None:
    cfg = get_masked_admin_settings()
    fivesim_st = "Sandbox/Mock ⚠️" if cfg["fivesim_sandbox"] else q(cfg["fivesim_api_key_masked"])
    text = (
        f"🔌 <b>Integrações WAHA &amp; 5sim (Beta)</b>\n"
        f"{DIVIDER}\n"
        f"• <b>WAHA URL:</b> <code>{q(cfg['waha_api_url'])}</code>\n"
        f"• <b>WAHA Key:</b> <code>{q(cfg['waha_api_key_masked'], 'Sem API Key')}</code>\n"
        f"• <b>WAHA HMAC Secret:</b> <code>{q(cfg['waha_webhook_secret_masked'])}</code>\n"
        f"• <b>5sim Key:</b> <code>{fivesim_st}</code>\n"
        f"• <b>5sim Padrão:</b> <code>{q(cfg['fivesim_country'])}/{q(cfg['fivesim_operator'])}</code>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🌐 URL WAHA", callback_data=AdminCfgCB(act="ewu").pack()),
            InlineKeyboardButton(text="🔑 Key WAHA", callback_data=AdminCfgCB(act="ewk").pack()),
        ],
        [
            InlineKeyboardButton(text="🔑 Key 5sim", callback_data=AdminCfgCB(act="efk").pack()),
            InlineKeyboardButton(text="⬅️ Configs", callback_data=AdminCfgCB(act="v").pack()),
        ],
    ])
    await _safe_render(event, text, kb, toast=toast)


async def _render_system_screen(
    event: Message | CallbackQuery,
    toast: str | None = None,
) -> None:
    cfg = get_masked_admin_settings()
    ka_st = "🟢 Ativo" if cfg["keepalive_enabled"] else "🔴 Pausado"
    text = (
        f"🛡️ <b>Sistema, URL &amp; Keep-Alive</b>\n"
        f"{DIVIDER}\n"
        f"• <b>URL Pública:</b> <code>{q(cfg['base_public_url'])}</code>\n"
        f"• <b>Keep-Alive:</b> {ka_st} ({cfg['keepalive_interval_seconds']}s)\n"
        f"• <b>Ping Público:</b> {'Sim' if cfg['keepalive_ping_public_url'] else 'Não'}\n"
        f"• <b>Modo Telegram:</b> <code>{q(cfg['telegram_mode'])}</code>\n"
        f"• <b>Admin TG ID:</b> <code>{cfg['admin_telegram_id']}</code>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔄 Toggle KA", callback_data=AdminCfgCB(act="ka_t").pack()),
            InlineKeyboardButton(text="🌐 URL Pública", callback_data=AdminCfgCB(act="eburl").pack()),
        ],
        [
            InlineKeyboardButton(text="⏱️ 60s", callback_data=AdminCfgCB(act="ka_i", val=60).pack()),
            InlineKeyboardButton(text="⏱️ 180s", callback_data=AdminCfgCB(act="ka_i", val=180).pack()),
            InlineKeyboardButton(text="⏱️ 300s", callback_data=AdminCfgCB(act="ka_i", val=300).pack()),
        ],
        [
            InlineKeyboardButton(text="⬅️ Configs", callback_data=AdminCfgCB(act="v").pack()),
        ],
    ])
    await _safe_render(event, text, kb, toast=toast)


async def _render_settings_screen(
    event: Message | CallbackQuery,
    price_brl: float,
    days: int,
    toast: str | None = None,
) -> None:
    cfg = get_masked_admin_settings()
    gw_name = "PushinPay" if cfg["payment_gateway"] == "pushinpay" else "Mercado Pago"
    ka_name = f"ON ({cfg['keepalive_interval_seconds']}s)" if cfg["keepalive_enabled"] else "OFF"
    text = (
        f"⚙️ <b>Configurações Master do SaaS</b>\n"
        f"{DIVIDER}\n"
        f"• <b>Assinatura:</b> <b>R$ {price_brl:.2f}</b> / <b>{days} dias</b>\n"
        f"• <b>Gateway PIX:</b> <b>{gw_name}</b>\n"
        f"• <b>Keep-Alive:</b> <code>{ka_name}</code>\n\n"
        f"<i>Todas as alterações são criptografadas (quando sensíveis), salvas no banco e aplicadas em tempo real.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="- R$ 5", callback_data=AdminCfgCB(act="dp", val=-5).pack()),
            InlineKeyboardButton(text="+ R$ 5", callback_data=AdminCfgCB(act="dp", val=5).pack()),
            InlineKeyboardButton(text="✏️ Preço", callback_data=AdminCfgCB(act="ep").pack()),
        ],
        [
            InlineKeyboardButton(text="15 Dias", callback_data=AdminCfgCB(act="dd", val=15).pack()),
            InlineKeyboardButton(text="30 Dias", callback_data=AdminCfgCB(act="dd", val=30).pack()),
            InlineKeyboardButton(text="90 Dias", callback_data=AdminCfgCB(act="dd", val=90).pack()),
        ],
        [
            InlineKeyboardButton(text="✏️ Dias", callback_data=AdminCfgCB(act="ed").pack()),
            InlineKeyboardButton(text="💳 Gateway PIX", callback_data=AdminCfgCB(act="gw").pack()),
        ],
        [
            InlineKeyboardButton(text="🔌 WAHA & 5sim", callback_data=AdminCfgCB(act="int").pack()),
            InlineKeyboardButton(text="🛡️ Sistema", callback_data=AdminCfgCB(act="sys").pack()),
        ],
        [
            InlineKeyboardButton(text="⚡ Eden AI", callback_data=AdminCfgCB(act="edai").pack()),
            InlineKeyboardButton(text="⬅️ Admin", callback_data="admin:refresh"),
        ],
    ])
    await _safe_render(event, text, kb, toast=toast)


@admin_router.callback_query(F.data == "admin:noop")
async def handle_admin_noop(callback: CallbackQuery):
    """Responde a cliques no indicador numérico de página sem alterar mensagem."""
    await callback.answer()
