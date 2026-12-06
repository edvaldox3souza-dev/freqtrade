from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.text_decorations import html_decoration

from bot.callbacks import MenuCb
from bot.config import settings
from bot.database import get_session
from bot.services.iptv_service import get_or_create_user
from bot.ui import back_home_keyboard, main_menu_keyboard, safe_edit_or_send

router = Router(name="start_router")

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
async def cb_players(query: CallbackQuery) -> None:
    await safe_edit_or_send(query, PLAYERS_GUIDE_TEXT, back_home_keyboard())


@router.callback_query(MenuCb.filter(F.action == "support"))
async def cb_support(query: CallbackQuery) -> None:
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
