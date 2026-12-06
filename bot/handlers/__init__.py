from aiogram import Router

from bot.handlers.admin import router as admin_router
from bot.handlers.catalog import router as catalog_router
from bot.handlers.payments import router as payments_router
from bot.handlers.reseller import router as reseller_router
from bot.handlers.start import router as start_router


def setup_routers() -> Router:
    root = Router(name="brazil_iptv_root")
    root.include_router(start_router)
    root.include_router(catalog_router)
    root.include_router(reseller_router)
    root.include_router(payments_router)
    root.include_router(admin_router)
    return root
