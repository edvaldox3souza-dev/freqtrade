import asyncio
import contextlib
import hashlib
import logging
import signal
from datetime import UTC, datetime

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, MenuButtonCommands
from aiogram.utils.text_decorations import html_decoration
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from bot.config import settings
from bot.database import AsyncSessionLocal, engine, init_db
from bot.handlers import setup_routers
from bot.middlewares import ThrottlingMiddleware
from bot.seed import ensure_seed_data
from bot.services.iptv_service import (
    fetch_expired_trials_to_notify,
    revoke_expired_paid_accounts,
)
from bot.services.keepalive import keepalive_service
from bot.ui import back_home_keyboard
from bot.web_portal import register_portal_routes

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("brazil_iptv.main")


async def configure_bot_commands(bot: Bot) -> None:
    """Registra menu de comandos fixo no Telegram mantendo o botão Menu padrão."""
    commands = [
        BotCommand(command="start", description="Abrir menu principal"),
        BotCommand(command="planos", description="Ver planos IPTV"),
        BotCommand(command="catalogo", description="Ver e buscar canais, filmes e séries"),
        BotCommand(command="players", description="Apps recomendados e tutorial"),
        BotCommand(command="site", description="WebPainel — Website e login"),
        BotCommand(command="revenda", description="Área do revendedor e créditos"),
        BotCommand(command="acessos", description="Meus acessos IPTV"),
        BotCommand(command="help", description="Ajuda e suporte"),
    ]
    await bot.set_my_commands(commands)
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def trial_expiry_watcher(bot: Bot) -> None:
    """Notifica testes 6h vencidos e revoga contas expiradas (trial e pagas)."""
    while True:
        try:
            async with AsyncSessionLocal() as session:
                expired = await fetch_expired_trials_to_notify(session)
                revoked_paid = await revoke_expired_paid_accounts(session)
                if revoked_paid:
                    logger.info("Contas pagas expiradas revogadas no Dispatcharr: %s", revoked_paid)

            for _account, tg_id, full_name in expired:
                safe_name = html_decoration.quote(full_name or "Cliente")
                try:
                    await bot.send_message(
                        tg_id,
                        f"⏰ <b>Olá, {safe_name}!</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━━━\n"
                        "Seu período de <b>Teste Grátis 6h</b> foi encerrado.\n\n"
                        "Curtiu a qualidade dos canais, filmes e séries? "
                        "Use /planos para assinar agora com ativação imediata via PIX!",
                        reply_markup=back_home_keyboard(),
                    )
                except TelegramForbiddenError:
                    logger.info("Usuário %s bloqueou o bot antes do aviso de expiração.", tg_id)
                except Exception as exc:
                    logger.warning("Erro ao enviar aviso de expiração para %s: %s", tg_id, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Erro no watcher de expiração de testes: %s", exc)

        await asyncio.sleep(settings.TRIAL_CHECK_INTERVAL_SECONDS)


def _derive_webhook_secret() -> str:
    explicit = settings.TELEGRAM_WEBHOOK_SECRET.strip()
    if explicit:
        return explicit
    return hashlib.sha256(f"brazil-iptv:{settings.TELEGRAM_BOT_TOKEN}".encode()).hexdigest()[:32]


async def health_handler(request: web.Request) -> web.Response:
    """Healthcheck HTTP exigido pelo Render e pelo Keep-Alive."""
    return web.json_response(
        {
            "status": "healthy",
            "service": "brazil-iptv-bot",
            "bot": f"@{settings.BOT_USERNAME}",
            "mode": settings.effective_mode(),
            "keepalive": keepalive_service.get_stats(),
            "timestamp": datetime.now(UTC).isoformat(),
        }
    )


def create_web_app(bot: Bot | None = None, dp: Dispatcher | None = None) -> web.Application:
    """Constrói aplicação aiohttp com Website, /health, /webhook/pushinpay e /webhook."""
    app = web.Application()
    if bot is not None:
        app["telegram_bot"] = bot
    app.router.add_get("/health", health_handler)
    register_portal_routes(app)
    if bot is not None and dp is not None and settings.effective_mode() == "webhook":
        secret = _derive_webhook_secret()
        handler = SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=secret)
        handler.register(app, path="/webhook")
        setup_application(app, dp, bot=bot)
    return app


def build_bot_and_dispatcher() -> tuple[Bot, Dispatcher]:
    bot = Bot(
        token=settings.TELEGRAM_BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    throttle = ThrottlingMiddleware()
    dp.message.outer_middleware(throttle)
    dp.callback_query.outer_middleware(throttle)
    dp.include_router(setup_routers())

    @dp.errors()
    async def _global_error_handler(event: object) -> bool:
        logger.exception("Erro não tratado no Dispatcher Telegram: %s", event)
        return True

    return bot, dp


async def run_bot() -> None:
    if not settings.TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN não configurado no .env")

    await init_db()
    async with AsyncSessionLocal() as session:
        await ensure_seed_data(session)

    bot, dp = build_bot_and_dispatcher()
    mode = settings.effective_mode()

    # Sobe servidor HTTP imediatamente após DB pronto para responder /health e /webhook
    app = create_web_app(bot=bot, dp=dp)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.HOST, port=settings.PORT)
    await site.start()

    watcher_task: asyncio.Task[None] | None = None
    try:
        try:
            await configure_bot_commands(bot)
        except Exception as exc:
            logger.warning("Falha não crítica ao registrar comandos do bot: %s", exc)
        if settings.KEEPALIVE_ENABLED:
            keepalive_service.start()

        if mode == "webhook":
            base_url = settings.effective_webhook_base_url()
            webhook_url = f"{base_url}/webhook"
            secret = _derive_webhook_secret()
            for attempt in range(1, 4):
                try:
                    await bot.set_webhook(
                        webhook_url,
                        secret_token=secret,
                        drop_pending_updates=settings.DROP_PENDING_UPDATES,
                    )
                    break
                except Exception as exc:
                    if attempt == 3:
                        raise
                    logger.warning(
                        "Tentativa %s/3 de set_webhook falhou (%s); tentando novamente...",
                        attempt,
                        type(exc).__name__,
                    )
                    await asyncio.sleep(attempt * 2)
            watcher_task = asyncio.create_task(trial_expiry_watcher(bot))
            stop_event = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, stop_event.set)
            logger.info(
                "Brazil IPTV Bot (@%s) ONLINE em modo webhook (%s) na porta %s.",
                settings.BOT_USERNAME,
                webhook_url,
                settings.PORT,
            )
            await stop_event.wait()
            return

        # Modo polling (local ou container com /health HTTP paralelo)
        await bot.delete_webhook(drop_pending_updates=settings.DROP_PENDING_UPDATES)
        watcher_task = asyncio.create_task(trial_expiry_watcher(bot))
        logger.info(
            "Brazil IPTV Bot (@%s) ONLINE em modo polling + /health na porta %s.",
            settings.BOT_USERNAME,
            settings.PORT,
        )
        await dp.start_polling(bot)
    finally:
        with contextlib.suppress(Exception):
            await keepalive_service.stop()
        if watcher_task is not None:
            watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher_task
        with contextlib.suppress(Exception):
            await runner.cleanup()
        with contextlib.suppress(Exception):
            await bot.session.close()
        with contextlib.suppress(Exception):
            await engine.dispose()
        logger.info("Recursos encerrados com segurança.")


if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        logger.info("Execução interrompida pelo usuário.")
