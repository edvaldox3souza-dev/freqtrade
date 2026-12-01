"""
Servidor Web Oficial e PWA — Brazil SmS
Exibe os itens e estoques 100% reais do bot e fornece instalação PWA automática.
"""

import os
import json
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
import uvicorn

app = FastAPI(title="Brazil SmS Web App", version="1.0.0")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
WA_PATH = os.path.join(BASE_DIR, "5sim_whatsapp_countries.json")
BR_PATH = os.path.join(BASE_DIR, "5sim_brazil_services.json")

# Servir arquivos estáticos
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/health")
async def get_health():
    return {
        "status": "ok",
        "service": "brazil-sms-store",
        "bot_username": "BrazilSmSOfficialBot",
        "support_username": "BrazilSmSSuporteBot",
    }

@app.get("/")
async def get_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    return FileResponse(index_file)

@app.get("/manifest.json")
async def get_manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.json"))

@app.get("/sw.js")
async def get_sw():
    return FileResponse(os.path.join(STATIC_DIR, "sw.js"))

@app.get("/api/whatsapp")
async def get_whatsapp_catalog():
    """Retorna os 132 países do WhatsApp com preços e estoques 100% reais."""
    if os.path.exists(WA_PATH):
        try:
            with open(WA_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return JSONResponse(content=data)
        except Exception as e:
            return JSONResponse(status_code=500, content={"error": str(e)})
    return JSONResponse(content=[])

@app.get("/api/services")
async def get_services_catalog():
    """Retorna os serviços do Brasil com preços e estoques 100% reais."""
    if os.path.exists(BR_PATH):
        try:
            with open(BR_PATH, "r", encoding="utf-8") as f:
                raw_dict = json.load(f)
            # Transformar em lista formatada com nomes amigáveis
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
                "facebook": ("Facebook", "👥")
            }
            items = []
            for slug, info in raw_dict.items():
                name, icon = friendly_names.get(slug, (slug.capitalize(), "📱"))
                items.append({
                    "code": slug,
                    "name": name,
                    "icon": icon,
                    "cost_usd": info.get("cost_usd", 0.0),
                    "cost_brl_supplier": info.get("cost_brl_supplier", 0.0),
                    "stock": info.get("stock", 0)
                })
            # Ordenar primeiro os mais populares, depois por estoque
            popular_keys = list(friendly_names.keys())
            items.sort(key=lambda x: (
                0 if x["code"] in popular_keys else 1,
                popular_keys.index(x["code"]) if x["code"] in popular_keys else 0,
                -x["stock"]
            ))
            return JSONResponse(content=items)
        except Exception as e:
            return JSONResponse(status_code=500, content={"error": str(e)})
    return JSONResponse(content=[])

@app.get("/api/stats")
async def get_stats():
    return {
        "name": "Brazil SmS",
        "bot_username": "BrazilSmSOfficialBot",
        "support_username": "BrazilSmSSuporteBot",
        "channel_username": "BrazilSmSAlerts",
        "status": "online"
    }

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port, reload=False)
