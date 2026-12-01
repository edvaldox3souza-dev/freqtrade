from app.telegram_bot.admin_handlers import admin_router
from app.telegram_bot.bot import bot, dp
from app.telegram_bot.handlers import router
from app.telegram_bot.supervisor import BotStatus, TelegramBotSupervisor

if dp:
    dp.include_router(admin_router)
    dp.include_router(router)

__all__ = ["bot", "dp", "TelegramBotSupervisor", "BotStatus"]
