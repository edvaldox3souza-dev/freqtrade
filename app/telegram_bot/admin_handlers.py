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
from app.services.admin_service import PAID_STATUSES, AdminService
from app.services.health_service import check_pix_gateway_health, collect_system_health
from app.services.payment_service import PaymentService
from app.services.settings_service import load_runtime_settings, save_pricing_settings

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
    act: str  # "v" | "x" | "xc" | "t" | "tc" | "pw" | "pwc" | "pwe" | "em" | "bot" | "ws" | "wx" | "del" | "delc"
    tid: str
    p: int = 0


class AdminPayCB(CallbackData, prefix="ay"):
    act: str  # "v" | "chk"
    pid: str
    flt: str = "a"
    p: int = 0


class AdminCfgCB(CallbackData, prefix="ac"):
    act: str  # "v" | "dp" | "dd" | "ep" | "ed"
    val: int = 0


class AdminSettingsStates(StatesGroup):
    waiting_price = State()
    waiting_days = State()
    waiting_tenant_email = State()
    waiting_tenant_password = State()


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
        [InlineKeyboardButton(text="🔄 Atualizar Métricas", callback_data="admin:refresh")],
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
    await _render_tenants_page(callback, page=callback_data.p)


async def _render_tenants_page(callback: CallbackQuery, page: int) -> None:
    if not is_admin(callback.from_user.id):
        await _deny_access(callback)
        return

    async with AsyncSessionLocal() as session:
        tenants, total, safe_page, total_pages = await AdminService(session).list_tenants_paginated(
            page=page, per_page=5
        )

    lines = [
        f"👥 <b>Clientes ({total}) • Pág. {safe_page + 1}/{total_pages}</b>",
        DIVIDER,
    ]
    rows: list[list[InlineKeyboardButton]] = []

    if not tenants:
        lines.append("<i>Nenhum cliente cadastrado ainda.</i>")
    else:
        for idx, t in enumerate(tenants, start=safe_page * 5 + 1):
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
            lines.append(f"{idx}. {ico} <b>{q(t.name)}</b> ({tg_ref}) • {status_txt}")

            btn_label = f"{ico} {(t.name or 'Cliente')[:18]}".strip()[:25]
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
                    callback_data=AdminPageCB(sec="t", flt="a", p=safe_page - 1).pack(),
                )
            )
        nav_row.append(
            InlineKeyboardButton(text=f"📄 {safe_page + 1}/{total_pages}", callback_data="admin:noop")
        )
        if safe_page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="Próx. ➡️",
                    callback_data=AdminPageCB(sec="t", flt="a", p=safe_page + 1).pack(),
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
            "Exemplos: <code>/buscar joao</code>, <code>/buscar @usuario</code>, <code>/buscar 1560345442</code>"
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

    await state.clear()
    new_password_msg: str | None = None
    waha_feedback: str | None = None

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

    if not detail:
        await callback.answer("Cliente não encontrado!", show_alert=True)
        return

    tenant = detail["tenant"]
    assistant = tenant.assistant
    users = tenant.users or []
    owner_email = users[0].email if users else "Sem login web"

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

    if act in ("bot", "ws", "wx"):
        if not assistant:
            await _safe_render(
                callback,
                f"🤖 <b>Assistente de {q(tenant.name)}</b>\n\n<i>Sem assistente configurado.</i>",
                InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="⬅️ Ficha", callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack())]
                ]),
            )
            return

        key_state = "✅ Configurada" if assistant.encrypted_api_key else "⚠️ Vazia"
        hrs_state = (
            f"{assistant.business_hours_start}–{assistant.business_hours_end}"
            if assistant.business_hours_enabled
            else "24h"
        )
        bot_text = (
            f"🤖 <b>Bot & WAHA • {q(tenant.name)}</b>\n"
            f"{DIVIDER}\n"
            f"• <b>Bot:</b> {q(assistant.bot_name)}\n"
            f"• <b>Modelo:</b> {q(assistant.llm_provider)} / <code>{q(assistant.llm_model)}</code>\n"
            f"• <b>API Key LLM:</b> {key_state}\n"
            f"• <b>Horário:</b> {hrs_state}\n"
            f"• <b>Sessão WAHA:</b> <code>{q(assistant.waha_session_name)}</code>\n"
            f"• <b>Status WAHA:</b> <b>{q(assistant.waha_status)}</b>\n"
            f"• <b>Prompt:</b> <i>{q((assistant.system_prompt or '')[:140])}...</i>"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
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
            [
                InlineKeyboardButton(
                    text="⬅️ Ficha",
                    callback_data=AdminTenantCB(act="v", tid=tid, p=page).pack(),
                ),
                InlineKeyboardButton(text="🏠 Admin", callback_data="admin:refresh"),
            ],
        ])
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
        f"• <b>ID:</b> <code>{q(tenant.id[:12])}...</code>\n"
        f"• <b>Status:</b> {status_label}\n"
        f"• <b>Validade:</b> {exp_str}\n"
        f"• <b>Telegram:</b> {tg_info}\n"
        f"• <b>Login:</b> <code>{q(owner_email)}</code>\n"
        f"• <b>WAHA:</b> {waha_info}\n"
        f"• <b>WhatsApp:</b> {waha_phone}\n"
        f"• <b>Total Pago:</b> R$ {detail['total_spent']:.2f} ({detail['paid_count']} PIX)\n\n"
        f"<i>Para editar prompt ou entrar na conta web, use o Painel Web Master.</i>"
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
    await _safe_render(callback, text, kb)


@admin_router.message(Command("cancel"))
async def handle_admin_cancel_fsm(message: Message, state: FSMContext):
    """Permite cancelar qualquer fluxo FSM do administrador via /cancel."""
    if not is_admin(message.from_user.id if message.from_user else None):
        return
    await state.clear()
    await message.answer("❌ Operação cancelada. Use /admin para abrir o painel.")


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
# 5. Configuração Persistente de Preço & Ciclo pelo Bot
# --------------------------------------------------------------------------

@admin_router.callback_query(AdminCfgCB.filter())
async def handle_admin_settings_cb(
    callback: CallbackQuery, callback_data: AdminCfgCB, state: FSMContext
):
    """Gerencia preço e duração da assinatura diretamente pelo bot com persistência no banco."""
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

    await _render_settings_screen(callback, cur_price, cur_days, toast=toast)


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


async def _render_settings_screen(
    event: Message | CallbackQuery,
    price_brl: float,
    days: int,
    toast: str | None = None,
) -> None:
    text = (
        f"⚙️ <b>Configurações da Assinatura</b>\n"
        f"{DIVIDER}\n"
        f"• <b>Valor Atual:</b> <b>R$ {price_brl:.2f}</b>\n"
        f"• <b>Ciclo de Validade:</b> <b>{days} dias</b>\n\n"
        f"<i>Alterações são persistidas no banco e valem imediatamente no Bot e no Painel Web.</i>"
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
            InlineKeyboardButton(text="⬅️ Admin", callback_data="admin:refresh"),
        ],
    ])
    await _safe_render(event, text, kb, toast=toast)


@admin_router.callback_query(F.data == "admin:noop")
async def handle_admin_noop(callback: CallbackQuery):
    """Responde a cliques no indicador numérico de página sem alterar mensagem."""
    await callback.answer()
