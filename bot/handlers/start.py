import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.text_decorations import html_decoration

from bot.callbacks import MenuCb
from bot.config import settings
from bot.database import get_session
from bot.services.auth_service import set_user_web_credentials
from bot.services.iptv_service import get_or_create_user
from bot.services.settings_service import get_effective_apk_url, has_local_apk_file
from bot.ui import (
    _is_telegram_safe_url,
    back_home_keyboard,
    main_menu_keyboard,
    safe_edit_or_send,
    web_auth_keyboard,
)

logger = logging.getLogger("brazil_iptv.start")
router = Router(name="start_router")


class WebAuthStates(StatesGroup):
    waiting_credentials = State()


PLAYERS_GUIDE_TEXT = (
    "📱 <b>Apps Recomendados & Tutorial</b>\n"
    "━━━━━━━━━━━━━━━━━━━━━━\n"
    "<b>🤖 Android / TV Box:</b>\n"
    "• IPTV Smarters Pro (Recomendado)\n"
    "• XCIPTV Player / TiviMate\n\n"
    "<b>🍎 iOS (iPhone / iPad):</b>\n"
    "• Smarters Player Lite / GSE Smart IPTV\n\n"
    "<b>📺 Smart TV (Samsung / LG) & FireStick:</b>\n"
    "• IPTV Smarters / SmartOne / DuplexPlay\n\n"
    "<b>⚙️ Como configurar (Xtream Codes):</b>\n"
    "1️⃣ Abra o app e escolha <b>Login com Xtream Codes API</b>\n"
    "2️⃣ Preencha <b>Servidor/DNS</b>, <b>Usuário</b> e <b>Senha</b>\n"
    "3️⃣ Ou cole a <b>Lista M3U</b> + <b>EPG XMLTV</b>\n"
    "4️⃣ Aproveite canais, filmes e séries!"
)


def _home_text(first_name: str, reseller_credits: int) -> str:
    safe_name = html_decoration.quote(first_name or "Cliente")
    lines = [
        f"🇧🇷 <b>{html_decoration.quote(settings.BOT_NAME)}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"👋 Olá, <b>{safe_name}</b>! Bem-vindo à sua central de <b>IPTV & Revenda</b>.",
        "",
        "• 📺 Canais ao vivo Full HD / 4K com EPG",
        "• 🎬 Milhares de Filmes e Séries atualizados",
        "• ⚡ Ativação automática via PIX e entrega no chat",
        "• 🤝 Painel completo de créditos para revendedores",
    ]
    if reseller_credits > 0:
        lines.append(f"\n🎟️ <b>Seus créditos de revenda:</b> <code>{reseller_credits}</code>")
    lines.append("\n<i>Escolha uma opção abaixo para continuar:</i>")
    return "\n".join(lines)


@router.message(CommandStart())
@router.message(Command("menu"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    user_tg = message.from_user
    if not user_tg:
        return
    async with get_session() as session:
        user = await get_or_create_user(
            session,
            telegram_id=user_tg.id,
            username=user_tg.username,
            full_name=user_tg.full_name,
        )
    text = _home_text(user_tg.first_name or "Cliente", user.reseller_credits)
    await safe_edit_or_send(message, text, main_menu_keyboard(user_tg.id))


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext) -> None:
    await state.clear()
    support = html_decoration.quote(settings.SUPPORT_USERNAME or "@suporte")
    text = (
        "📖 <b>Ajuda — Brazil IPTV Bot</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "• <b>/start</b> — Abrir menu principal\n"
        "• <b>/planos</b> — Ver planos de assinatura\n"
        "• <b>/catalogo</b> — Ver e buscar canais, filmes e séries\n"
        "• <b>/players</b> — Apps recomendados e tutorial\n"
        "• <b>/site</b> — Website e login de acesso\n"
        "• <b>/revenda</b> — Acessar painel de revendedor\n"
        "• <b>/acessos</b> — Ver acessos IPTV e status online\n\n"
        f"💬 <b>Suporte:</b> {support}"
    )
    await safe_edit_or_send(message, text, back_home_keyboard())


@router.message(Command("players"))
async def cmd_players(message: Message, state: FSMContext) -> None:
    await state.clear()
    await safe_edit_or_send(message, PLAYERS_GUIDE_TEXT, back_home_keyboard())


@router.callback_query(MenuCb.filter(F.action == "home"))
async def cb_home(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    user_tg = query.from_user
    async with get_session() as session:
        user = await get_or_create_user(
            session,
            telegram_id=user_tg.id,
            username=user_tg.username,
            full_name=user_tg.full_name,
        )
    text = _home_text(user_tg.first_name or "Cliente", user.reseller_credits)
    await safe_edit_or_send(query, text, main_menu_keyboard(user_tg.id))


@router.callback_query(MenuCb.filter(F.action == "players"))
async def cb_players(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await safe_edit_or_send(query, PLAYERS_GUIDE_TEXT, back_home_keyboard())


@router.callback_query(MenuCb.filter(F.action == "download_apk"))
async def cb_download_apk(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    async with get_session() as session:
        ext_url = await get_effective_apk_url(session)

    if has_local_apk_file():
        dl_url = f"{settings.effective_website_url().rstrip('/')}/download/apk"
    elif ext_url:
        dl_url = ext_url
    else:
        dl_url = ""

    if not dl_url or not _is_telegram_safe_url(dl_url):
        await safe_edit_or_send(
            query,
            "📲 <b>App Android (Brazil IPTV .apk)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "⏳ O arquivo <code>.apk</code> oficial ainda não foi publicado pelo administrador.\n\n"
            "<i>Se você é o Admin, configure o link do APK no Painel Web (/admin).</i>",
            back_home_keyboard(),
        )
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬇️ Baixar APK Agora", url=dl_url)],
            [
                InlineKeyboardButton(
                    text="🏠 Menu Principal",
                    callback_data=MenuCb(action="home").pack(),
                )
            ],
        ]
    )
    await safe_edit_or_send(
        query,
        "📲 <b>App Android Oficial (Brazil IPTV)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "1️⃣ Baixe e instale o arquivo <code>.apk</code> no seu Android / TV Box.\n"
        "2️⃣ Faça login usando seu <b>usuário e senha</b> recebidos após a compra.\n"
        "3️⃣ A lista de canais e filmes sincroniza automaticamente!",
        kb,
    )


@router.callback_query(MenuCb.filter(F.action == "support"))
async def cb_support(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    support = html_decoration.quote(settings.SUPPORT_USERNAME or "@suporte")
    text = (
        "💬 <b>Central de Suporte</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Precisa de ajuda para configurar seu aplicativo "
        "(IPTV Smarters, XCIPTV, SmartOne, DuplexPlay)?\n\n"
        f"📲 <b>Atendimento:</b> {support}\n"
        f"🆔 <b>Seu ID Telegram:</b> <code>{query.from_user.id}</code>\n\n"
        "<i>Envie seu ID caso precise de verificação de pedido.</i>"
    )
    await safe_edit_or_send(query, text, back_home_keyboard())


async def _render_web_auth(
    event: Message | CallbackQuery, telegram_id: int, username: str | None, full_name: str
) -> None:
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=telegram_id, username=username, full_name=full_name
        )
    site_url = settings.effective_website_url()
    login_label = (
        f"<code>{html_decoration.quote(user.web_login)}</code>"
        if user.web_login
        else "<i>Não definido ainda</i>"
    )
    role_label = (
        "🤝 Revendedor + Usuário Comum"
        if (user.is_reseller or user.reseller_credits > 0)
        else "👤 Usuário Comum"
    )
    text = (
        "🌐 <b>WebPainel Oficial — Acesso &amp; Login</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔗 <b>WebPainel (Cliente):</b>\n<code>{html_decoration.quote(site_url)}</code>\n\n"
        f"👤 <b>Seu Login Web:</b> {login_label}\n"
        f"🏷️ <b>Perfil Liberado:</b> {role_label}\n\n"
        "• No <b>WebPainel</b> você consulta seus acessos IPTV, links M3U/EPG e status online.\n"
        "• Revendedores acessam o <b>Portal Revenda</b> dentro de <b>Área Revendedor</b>.\n"
        "• Toque em <b>Definir Login/Senha</b> abaixo para criar ou alterar seu acesso."
    )
    await safe_edit_or_send(event, text, web_auth_keyboard(site_url))


@router.message(Command("site"))
async def cmd_site(message: Message, state: FSMContext) -> None:
    await state.clear()
    u = message.from_user
    if u:
        await _render_web_auth(message, u.id, u.username, u.full_name)


@router.callback_query(MenuCb.filter(F.action == "web_auth"))
async def cb_web_auth(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    u = query.from_user
    await _render_web_auth(query, u.id, u.username, u.full_name)


@router.callback_query(MenuCb.filter(F.action == "web_set"))
async def cb_web_set_start(query: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(WebAuthStates.waiting_credentials)
    await safe_edit_or_send(
        query,
        "🔐 <b>Definir Login e Senha do Website</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Envie em uma única mensagem o <b>usuário</b> e a <b>senha</b> separados por espaço.\n\n"
        "Exemplo: <code>joaosilva MinhaSenha123</code>\n"
        "• Usuário: mínimo 3 caracteres (letras, números, ponto, hífen ou _)\n"
        "• Senha: mínimo 6 caracteres\n\n"
        "<i>Envie /cancel para cancelar.</i>",
        back_home_keyboard(),
    )


@router.message(WebAuthStates.waiting_credentials, Command("cancel"))
async def msg_web_set_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    u = message.from_user
    if u:
        await _render_web_auth(message, u.id, u.username, u.full_name)


@router.message(WebAuthStates.waiting_credentials, F.text, ~F.text.startswith("/"))
async def msg_web_set_credentials(message: Message, state: FSMContext) -> None:
    u = message.from_user
    if not u:
        return
    raw = (message.text or "").strip()

    parts = raw.split(maxsplit=1)
    if len(parts) != 2:
        await message.answer(
            "⚠️ Envie no formato: <code>usuario senha</code> (ex: <code>joao123 SenhaForte</code>)"
        )
        return

    raw_login, raw_password = parts[0].strip(), parts[1].strip()
    async with get_session() as session:
        user = await get_or_create_user(
            session, telegram_id=u.id, username=u.username, full_name=u.full_name
        )
        ok, res_msg = await set_user_web_credentials(session, user, raw_login, raw_password)

    if not ok:
        await message.answer(f"⚠️ {html_decoration.quote(res_msg)}")
        return

    await state.clear()
    try:
        await message.delete()
    except Exception:
        logger.debug("Não foi possível remover mensagem com senha do usuário.")

    site_url = settings.effective_website_url()
    await message.answer(
        "✅ <b>Acesso ao Website Salvo!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Seu Login:</b> <code>{html_decoration.quote(res_msg)}</code>\n"
        "🔒 <b>Senha:</b> definida com segurança (a mensagem foi apagada).\n\n"
        "Use seu login e senha para entrar no <b>WebPainel</b>:",
        reply_markup=web_auth_keyboard(site_url),
    )
