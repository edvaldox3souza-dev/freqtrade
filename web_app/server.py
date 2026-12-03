"""
Servidor Web Oficial, PWA & Gateway Webhook Unificado — Brazil SmS Store
Executa em um único processo assíncrono resiliente no Render:
  - Loja Web PWA + Catálogo ao Vivo 5sim (/ , /api/whatsapp, /api/services)
  - Webhook Oficial @BrazilSmSOfficialBot (/webhook/main)
  - Webhook Suporte IA @BrazilSmSSuporteBot (/webhook/support)
  - Agente Autônomo de Marketing + Keep-Alive & Webhook Guard 24/7
"""

import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import logging
import os
import shutil
import sys
from pathlib import Path

from aiogram.types import BotCommand, MenuButtonCommands, Update
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx
import uvicorn

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
for cfg_name in ("marketing_config.json", "marketing_history.json"):
    src = BASE_DIR / cfg_name
    dst = DATA_DIR / cfg_name
    if src.exists() and not dst.exists():
        shutil.copy2(src, dst)

import bot_service  # noqa: E402
import support_service  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("brazil_sms_unified")

STATIC_DIR = Path(__file__).resolve().parent / "static"
WA_PATH = BASE_DIR / "5sim_whatsapp_countries.json"
BR_PATH = BASE_DIR / "5sim_brazil_services.json"

WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "brazilsms_webhook_guard_2026_secret").strip()


def _public_base_url() -> str:
    return (
        os.getenv("WEBSITE_URL")
        or os.getenv("RENDER_EXTERNAL_URL")
        or bot_service.WEBSITE_URL
        or "https://brazil-sms-store.onrender.com"
    ).strip().rstrip("/")


async def _register_webhooks_and_commands() -> None:
    base_url = _public_base_url()
    if not base_url.startswith("https://"):
        logger.warning(f"URL pública não HTTPS ({base_url}); webhooks não registrados.")
        return

    main_wh = f"{base_url}/webhook/main"
    sup_wh = f"{base_url}/webhook/support"

    try:
        await bot_service.bot.set_my_commands([
            BotCommand(command="start", description="Menu Principal & Início"),
            BotCommand(command="loja", description="Loja de Números Virtuais"),
            BotCommand(command="saldo", description="Minha Carteira & Recargas"),
            BotCommand(command="site", description="Website Oficial & App PWA"),
            BotCommand(command="perfil", description="Meu Perfil de Cliente"),
            BotCommand(command="suporte", description="Suporte com IA 24h"),
            BotCommand(command="regras", description="Termos de Uso e Garantia"),
        ])
    except Exception as e:
        logger.warning(f"Aviso ao registrar comandos do bot principal: {e}")

    try:
        await bot_service.bot.set_chat_menu_button(
            menu_button=MenuButtonCommands()
        )
        logger.info("✅ Botão oficial ☰ Menu (comandos) configurado na conversa.")
    except Exception as e:
        logger.warning(f"Aviso ao configurar MenuButtonCommands: {e}")

    await bot_service.bot.set_webhook(
        url=main_wh,
        secret_token=WEBHOOK_SECRET,
        drop_pending_updates=True,
        allowed_updates=["message", "callback_query"],
    )
    logger.info(f"✅ Webhook principal registrado em: {main_wh}")

    await support_service.bot.set_webhook(
        url=sup_wh,
        secret_token=WEBHOOK_SECRET,
        drop_pending_updates=True,
        allowed_updates=["message"],
    )
    logger.info(f"✅ Webhook suporte IA registrado em: {sup_wh}")


async def _keepalive_and_webhook_guard(stop_ev: asyncio.Event) -> None:
    """Mantém o serviço Render ativo e garante integridade contínua dos webhooks."""
    await asyncio.sleep(20)
    port = os.getenv("PORT", "8080")
    base_url = _public_base_url()
    health_targets = [f"{base_url}/health", f"http://127.0.0.1:{port}/health"]

    while not stop_ev.is_set():
        async with httpx.AsyncClient(timeout=10.0) as client:
            for url in health_targets:
                try:
                    r = await client.get(url)
                    if r.status_code == 200:
                        logger.info(f"💓 [KEEP-ALIVE OK] {url} -> 200")
                        break
                except Exception as exc:
                    logger.debug(f"Keep-alive erro em {url}: {exc}")

        try:
            wh1 = await bot_service.bot.get_webhook_info()
            wh2 = await support_service.bot.get_webhook_info()
            if not wh1.url.startswith(base_url) or not wh2.url.startswith(base_url):
                logger.warning("⚠️ Webhook alterado externamente! Reaplicando webhooks oficiais...")
                await _register_webhooks_and_commands()
        except Exception as exc:
            logger.warning(f"Aviso no Webhook Guard: {exc}")

        try:
            await asyncio.wait_for(stop_ev.wait(), timeout=150.0)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    stop_ev = asyncio.Event()
    tasks: list[asyncio.Task] = []

    if bot_service.TOKEN and support_service.SUPPORT_TOKEN:
        try:
            await _register_webhooks_and_commands()
        except Exception as exc:
            logger.error(f"Erro ao configurar webhooks no startup: {exc}")

        if bot_service.mkt_agent:
            tasks.append(asyncio.create_task(bot_service.mkt_agent.run_autonomous_loop()))

        try:
            await bot_service.resume_pending_order_pollers()
        except Exception as exc:
            logger.warning(f"Aviso ao retomar pollers pendentes: {exc}")

        async def _initial_sync():
            try:
                await bot_service.sync_catalog_from_5sim_api()
            except Exception as exc:
                logger.warning(f"Sync inicial 5sim ignorado: {exc}")

        tasks.append(asyncio.create_task(_initial_sync()))
        tasks.append(asyncio.create_task(_keepalive_and_webhook_guard(stop_ev)))

    yield

    stop_ev.set()
    for t in tasks:
        if not t.done():
            t.cancel()
    for b in (bot_service.bot, support_service.bot):
        try:
            if b.session:
                await b.session.close()
        except Exception:
            pass


app = FastAPI(title="Brazil SmS Web App & Bots", version="2.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _verify_telegram_secret(header_val: str | None) -> None:
    if not header_val or not hmac.compare_digest(header_val, WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Invalid Telegram webhook secret")


@app.post("/webhook/main")
async def telegram_webhook_main(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(None, alias="X-Telegram-Bot-Api-Secret-Token"),
):
    _verify_telegram_secret(x_telegram_bot_api_secret_token)
    body = await request.json()
    update = Update(**body)
    await bot_service.dp.feed_webhook_update(bot_service.bot, update)
    return {"ok": True}


@app.post("/webhook/support")
async def telegram_webhook_support(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(None, alias="X-Telegram-Bot-Api-Secret-Token"),
):
    _verify_telegram_secret(x_telegram_bot_api_secret_token)
    body = await request.json()
    update = Update(**body)
    await support_service.dp.feed_webhook_update(support_service.bot, update)
    return {"ok": True}


async def _handle_pix_webhook(gateway: str, request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        form = await request.form()
        body = dict(form)
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    payment_id = str(
        body.get("id")
        or body.get("transactionId")
        or data.get("id")
        or data.get("transactionId")
        or ""
    ).strip()
    if not payment_id:
        return {"ok": True, "ignored": "missing_id"}
    pp = bot_service.get_pending_payment_by_gateway_id(gateway, payment_id)
    if not pp:
        return {"ok": True, "ignored": "unknown_payment"}
    outcome = await bot_service.fulfill_pending_payment(pp, query=None)
    return {"ok": True, "outcome": outcome}


@app.post("/webhook/pushinpay")
async def webhook_pushinpay(request: Request):
    return await _handle_pix_webhook("pushinpay", request)


@app.post("/webhook/oasyfy")
async def webhook_oasyfy(request: Request):
    return await _handle_pix_webhook("oasyfy", request)


@app.get("/health")
async def get_health():
    return {
        "status": "ok",
        "service": "brazil-sms-store",
        "mode": "webhook",
        "database": bot_service.db_label(),
        "website_url": _public_base_url(),
        "bot_username": "BrazilSmSOfficialBot",
        "support_username": "BrazilSmSSuporteBot",
    }


@app.get("/")
async def get_index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/manifest.json")
async def get_manifest():
    return FileResponse(str(STATIC_DIR / "manifest.json"))


@app.get("/sw.js")
async def get_sw():
    return FileResponse(str(STATIC_DIR / "sw.js"))


@app.get("/api/whatsapp")
async def get_whatsapp_catalog():
    try:
        enriched = []
        for item in bot_service.WHATSAPP_COUNTRIES:
            row = dict(item)
            row["price_brl"] = bot_service.calculate_wa_country_price(row)
            enriched.append(row)
        return JSONResponse(content=enriched)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/api/services")
async def get_services_catalog():
    try:
        raw_dict = bot_service.BRAZIL_SERVICES or {}
        if not raw_dict and BR_PATH.exists():
            with open(BR_PATH, "r", encoding="utf-8") as f:
                raw_dict = json.load(f)
        friendly_names = {
            "telegram": ("Telegram", "✈️"),
            "instagram": ("Instagram", "📸"),
            "openai": ("OpenAI / ChatGPT", "🤖"),
            "shopee": ("Shopee", "🛍️"),
            "uber": ("Uber & 99", "🚗"),
            "google": ("Google / Gmail", "📧"),
            "tiktok": ("TikTok", "🎵"),
            "netflix": ("Netflix", "🎬"),
            "whatsapp": ("WhatsApp", "💬"),
            "discord": ("Discord", "🎮"),
            "twitter": ("Twitter / X", "🐦"),
            "facebook": ("Facebook", "👥"),
        }
        items = []
        for slug, info in raw_dict.items():
            name, icon = friendly_names.get(slug, (slug.capitalize(), "📱"))
            cost_usd = float(info.get("cost_usd", 0.0) or 0.0)
            items.append({
                "code": slug,
                "name": name,
                "icon": icon,
                "cost_usd": cost_usd,
                "cost_brl_supplier": info.get("cost_brl_supplier", 0.0),
                "price_brl": bot_service.calculate_service_price(slug, cost_usd),
                "stock": info.get("stock", 0),
            })
        popular_keys = list(friendly_names.keys())
        items.sort(key=lambda x: (
            0 if x["code"] in popular_keys else 1,
            popular_keys.index(x["code"]) if x["code"] in popular_keys else 0,
            -x["stock"],
        ))
        return JSONResponse(content=items)
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.get("/api/stats")
async def get_stats():
    return {
        "name": "Brazil SmS",
        "bot_username": "BrazilSmSOfficialBot",
        "support_username": "BrazilSmSSuporteBot",
        "channel_username": "BrazilSmSAlerts",
        "status": "online",
    }


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port, reload=False)
