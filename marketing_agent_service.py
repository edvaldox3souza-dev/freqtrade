"""
Agente Autônomo de Marketing e Divulgação — Brazil Key / Brazil SmS
Motor de IA: Groq (Llama/GPT-OSS/Qwen) + Eden AI v3 (Fallback Gratuito)
Suporte Multilíngue Completo: Português (pt-BR), English (en-US) e Bilíngue
"""

import os
import re
import json
import html as html_lib
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Any
import httpx
from openai import OpenAI
from db_backend import DB_PATH, db_connect, db_exists

# Configuração de Logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s"
)
logger = logging.getLogger("MarketingAgent")

# Configurações de IA (Groq Primária + Eden AI Fallback)
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
]

EDEN_API_KEY = os.getenv("EDEN_API_KEY", "").strip()
EDEN_BASE_URL = "https://api.edenai.run/v3"
FREE_MODELS = [
    "google/gemma-4-26b-a4b-it",
    "cohere/command-a-reasoning-08-2025",
    "cloudflare/@cf/mistral/mistral-7b-instruct-v0.2-lora",
]

# Configurações do Telegram
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SUPPORT_TOKEN = os.getenv("SUPPORT_TOKEN", "").strip()
CHANNEL_ID = os.getenv("CHANNEL_ID", "@BrazilSmSAlerts")
BOT_USERNAME = os.getenv("BOT_USERNAME", "BrazilSmSOfficialBot")
SUPPORT_BOT_USERNAME = os.getenv("SUPPORT_BOT_USERNAME", "BrazilSmSSuporteBot")
WEBSITE_URL = (
    os.getenv("WEBSITE_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or "https://brazil-sms-store.onrender.com"
).strip().rstrip("/")

# Caminhos de Arquivos e Banco
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "brazilsms_users.db"))
WA_COUNTRIES_PATH = os.path.join(BASE_DIR, "5sim_whatsapp_countries.json")
BR_SERVICES_PATH = os.path.join(BASE_DIR, "5sim_brazil_services.json")
HISTORY_PATH = os.path.join(DATA_DIR, "marketing_history.json")
CONFIG_PATH = os.path.join(DATA_DIR, "marketing_config.json")

# Intervalo padrão de divulgação automática no canal (em minutos)
DEFAULT_INTERVAL_MINUTES = 30
# Horários nobres mantidos apenas para compatibilidade legada caso intervalo >= 60 min
BEST_HOURS_BRT = [11, 15, 19]


def get_brt_time() -> datetime:
    """Retorna o horário atual no fuso de Brasília (UTC-3)."""
    return datetime.now(timezone(timedelta(hours=-3)))


def _db_get_json(setting_key: str) -> Any:
    if not db_exists():
        return None
    try:
        conn = db_connect()
        cur = conn.cursor()
        row = cur.execute("SELECT value FROM settings WHERE key = ?", (setting_key,)).fetchone()
        conn.rollback()
        conn.close()
        if row and row[0]:
            return json.loads(row[0])
    except Exception as e:
        logger.debug(f"Falha ao ler {setting_key} no banco: {e}")
    return None


def _db_set_json(setting_key: str, data: Any) -> None:
    if not db_exists():
        return
    try:
        conn = db_connect()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (setting_key, json.dumps(data, ensure_ascii=False)),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"Erro ao persistir {setting_key} no banco: {e}")


def load_marketing_config() -> dict:
    """Carrega ou inicializa a configuração do agente (priorizando banco Supabase/SQLite)."""
    default_cfg = {
        "auto_enabled": True,
        "channel_lang": "pt-BR",
        "interval_minutes": DEFAULT_INTERVAL_MINUTES,
        "interval_hours": 0.5,
        "publisher_bot": SUPPORT_BOT_USERNAME,
        "last_post_timestamp": None,
        "last_post_date": None,
        "last_post_hour": None,
        "total_posts": 0,
        "active_model": GROQ_MODELS[0],
    }
    db_loaded = _db_get_json("marketing_agent_config_json")
    if isinstance(db_loaded, dict):
        for k, v in default_cfg.items():
            db_loaded.setdefault(k, v)
        return db_loaded

    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            for k, v in default_cfg.items():
                loaded.setdefault(k, v)
            _db_set_json("marketing_agent_config_json", loaded)
            return loaded
        except Exception as exc:
            logger.debug(f"Falha ao ler CONFIG_PATH local: {exc}")

    save_marketing_config(default_cfg)
    return default_cfg


def save_marketing_config(cfg: dict) -> None:
    _db_set_json("marketing_agent_config_json", cfg)
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Erro ao salvar marketing_config: {e}")


def _load_pricing_context() -> dict:
    """Lê modo de precificação, margem, taxa USD e preços customizados do SQLite."""
    ctx = {
        "mode": "margin_pct",
        "margin_pct": 140.0,
        "usd_rate": 5.80,
        "custom_prices": {},
    }
    if not db_exists():
        return ctx
    try:
        conn = db_connect()
        cur = conn.cursor()
        rows = dict(cur.execute("SELECT key, value FROM settings").fetchall())
        ctx["mode"] = rows.get("pricing_mode", "margin_pct")
        try:
            ctx["usd_rate"] = float(rows.get("usd_to_brl_rate", "5.80"))
        except Exception:
            pass
        try:
            ctx["margin_pct"] = float(rows.get("global_margin_pct", "140.0"))
        except Exception:
            pass
        try:
            for item_key, price in cur.execute("SELECT service, price FROM custom_prices").fetchall():
                ctx["custom_prices"][item_key] = float(price)
        except Exception as exc:
            logger.debug(f"custom_prices read skipped: {exc}")
        conn.close()
    except Exception as e:
        logger.warning(f"Erro ao ler contexto de preços do banco: {e}")
    return ctx


def _calc_final_price_brl(item_key: str, cost_usd: float, pricing_ctx: dict) -> float:
    """Calcula o preço final em BRL exatamente como a loja do bot."""
    mode = pricing_ctx["mode"]
    if mode == "manual" and item_key in pricing_ctx["custom_prices"]:
        return round(pricing_ctx["custom_prices"][item_key], 2)

    cost_brl = max(0.0001, float(cost_usd)) * pricing_ctx["usd_rate"]
    if mode == "supplier_cost":
        return round(cost_brl, 2)
    if mode in ("direct_500", "usd_500"):
        return round(cost_brl * 6.0, 2)

    mult = 1.0 + (pricing_ctx["margin_pct"] / 100.0)
    return round(cost_brl * mult, 2)


def get_real_catalog_data() -> dict:
    """Lê os dados 100% reais de preços finais (com margem ativa) e estoques."""
    wa_data = []
    br_dict = {}
    pricing_ctx = _load_pricing_context()

    if os.path.exists(WA_COUNTRIES_PATH):
        try:
            with open(WA_COUNTRIES_PATH, "r", encoding="utf-8") as f:
                wa_data = json.load(f)
        except Exception as e:
            logger.error(f"Erro ao ler whatsapp countries: {e}")

    if os.path.exists(BR_SERVICES_PATH):
        try:
            with open(BR_SERVICES_PATH, "r", encoding="utf-8") as f:
                br_dict = json.load(f)
        except Exception as e:
            logger.error(f"Erro ao ler brazil services: {e}")

    highlight_wa = []
    target_wa_codes = ["brazil", "canada", "usa", "argentina", "portugal", "england"]
    for item in wa_data:
        c_code = item.get("code", "")
        if c_code in target_wa_codes:
            cost_usd = float(item.get("cost_usd", 0.0))
            final_brl = _calc_final_price_brl(f"wa_{c_code}", cost_usd, pricing_ctx)
            final_usd = round(final_brl / max(0.1, pricing_ctx["usd_rate"]), 2)
            highlight_wa.append({
                "country_pt": item.get("name", c_code.capitalize()),
                "country_en": {
                    "brazil": "Brazil",
                    "canada": "Canada",
                    "usa": "United States",
                    "argentina": "Argentina",
                    "portugal": "Portugal",
                    "england": "United Kingdom",
                }.get(c_code, c_code.capitalize()),
                "flag": item.get("flag", "🌐"),
                "price_brl": final_brl,
                "price_usd": final_usd,
                "stock": item.get("stock", 0),
            })

    service_names_pt = {
        "telegram": ("Telegram", "Telegram"),
        "instagram": ("Instagram", "Instagram"),
        "openai": ("OpenAI / ChatGPT", "OpenAI / ChatGPT"),
        "shopee": ("Shopee", "Shopee"),
        "uber": ("Uber & 99", "Uber & 99"),
        "google": ("Google / Gmail", "Google / Gmail"),
        "tiktok": ("TikTok", "TikTok"),
    }
    highlight_br = []
    for s_slug, (pt_name, en_name) in service_names_pt.items():
        if s_slug in br_dict:
            s_info = br_dict[s_slug]
            cost_usd = float(s_info.get("cost_usd", 0.0))
            final_brl = _calc_final_price_brl(s_slug, cost_usd, pricing_ctx)
            final_usd = round(final_brl / max(0.1, pricing_ctx["usd_rate"]), 2)
            highlight_br.append({
                "service_pt": pt_name,
                "service_en": en_name,
                "price_brl": final_brl,
                "price_usd": final_usd,
                "stock": s_info.get("stock", 0),
            })

    return {
        "whatsapp_countries": highlight_wa,
        "popular_services": highlight_br,
        "total_wa_countries": len(wa_data),
        "total_br_services": len(br_dict),
    }


def clean_telegram_html(text: str) -> str:
    """Higieniza e converte o HTML/Markdown para compatibilidade estrita com o Telegram."""
    # Remove blocos de raciocínio (<think>...</think>) e cercas de código
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text.strip())
    text = re.sub(r"```\s*$", "", text.strip())

    # Converte listas e quebras HTML comuns
    text = re.sub(r"</?(?:ul|ol)[^>]*>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<li[^>]*>", "• ", text, flags=re.IGNORECASE)
    text = re.sub(r"</li>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?p[^>]*>", "\n", text, flags=re.IGNORECASE)

    # Converte Markdown residual para HTML Telegram
    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"^>\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*]\s+", "• ", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>", text)

    # Preserva apenas tags permitidas pelo Telegram e escapa '<' ou '>' soltos (ex: "< 10 segundos")
    allowed = r"b|strong|i|em|u|ins|s|strike|del|a|code|pre"
    # Remove tags HTML não suportadas
    text = re.sub(rf"<(?!/?(?:{allowed})(?:\s|>))[^>]+>", "", text, flags=re.IGNORECASE)

    # Protege tags válidas com tokens temporários antes de escapar '<' e '>' soltos
    placeholders = []

    def _stash(match: re.Match) -> str:
        placeholders.append(match.group(0))
        return f"\x00TAG{len(placeholders) - 1}\x00"

    tag_pattern = re.compile(rf"</?(?:{allowed})(?:\s+href=[\"'][^\"']+[\"'])?\s*>", re.IGNORECASE)
    text = tag_pattern.sub(_stash, text)
    # Remove fragmento de tag truncada no final (ex: "<b" ou "</b")
    text = re.sub(r"</?[a-zA-Z]*$", "", text).strip()
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    for idx, tag in enumerate(placeholders):
        text = text.replace(f"\x00TAG{idx}\x00", tag)

    # Garante fechamento de tags HTML básicas (b, i, code) para evitar erro de entidade no Telegram
    for tag_name in ("b", "i", "code", "strong", "em"):
        opens = len(re.findall(rf"<{tag_name}\b[^>]*>", text, flags=re.IGNORECASE))
        closes = len(re.findall(rf"</{tag_name}>", text, flags=re.IGNORECASE))
        if opens > closes:
            text += f"</{tag_name}>" * (opens - closes)

    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def strip_all_tags(text: str) -> str:
    """Fallback extremo removendo tags caso o Telegram rejeite alguma formatação."""
    return html_lib.unescape(re.sub(r"<[^>]+>", "", text)).strip()


class MarketingAgent:
    def __init__(self):
        self.eden_client = (
            OpenAI(
                api_key=EDEN_API_KEY,
                base_url=EDEN_BASE_URL,
                timeout=25.0,
                max_retries=0,
            )
            if EDEN_API_KEY
            else None
        )

    def _call_ai_sync(self, system_prompt: str, user_prompt: str, max_tokens: int = 1600) -> tuple[str | None, str | None]:
        """Chama Groq (alta qualidade) e faz fallback para Eden AI."""
        # 1. Tenta Groq API
        if GROQ_API_KEY:
            headers = {
                "Authorization": f"Bearer {GROQ_API_KEY}",
                "Content-Type": "application/json",
            }
            for model in GROQ_MODELS:
                try:
                    logger.info(f"Gerando anúncio com Groq: {model}")
                    with httpx.Client(timeout=25.0) as client:
                        resp = client.post(
                            "https://api.groq.com/openai/v1/chat/completions",
                            headers=headers,
                            json={
                                "model": model,
                                "messages": [
                                    {"role": "system", "content": system_prompt},
                                    {"role": "user", "content": user_prompt},
                                ],
                                "max_tokens": max(1500, max_tokens),
                                "temperature": 0.65,
                            },
                        )
                    if resp.status_code == 200:
                        choice = resp.json()["choices"][0]
                        if choice.get("finish_reason") == "length":
                            logger.warning(f"Modelo Groq {model} truncou por limite de tokens, tentando próximo...")
                            continue
                        content = choice["message"]["content"]
                        cleaned = clean_telegram_html(content or "")
                        if len(cleaned) > 60:
                            logger.info(f"Copy gerada com sucesso via Groq ({model})!")
                            return cleaned, model
                except Exception as e:
                    logger.warning(f"Tentativa Groq {model} falhou: {e}")

        # 2. Fallback Eden AI v3
        if self.eden_client:
            for model in FREE_MODELS:
                try:
                    logger.info(f"Gerando anúncio com Eden AI: {model}")
                    resp = self.eden_client.chat.completions.create(
                        model=model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        max_tokens=max_tokens,
                        temperature=0.6,
                    )
                    content = resp.choices[0].message.content
                    cleaned = clean_telegram_html(content or "")
                    if len(cleaned) > 60:
                        logger.info(f"Copy gerada com sucesso via Eden AI ({model})!")
                        return cleaned, model
                except Exception as e:
                    logger.warning(f"Tentativa Eden AI {model} falhou: {e}")

        return None, None

    def generate_copy_pt(self, campaign_type: str = "reabastecimento", compact: bool = False) -> str:
        """Gera copy em Português do Brasil com design visual refinado e dados 100% reais."""
        catalog = get_real_catalog_data()

        wa_items = catalog["whatsapp_countries"][:4] if compact else catalog["whatsapp_countries"]
        br_items = catalog["popular_services"][:4] if compact else catalog["popular_services"]

        wa_text = "\n".join([
            f"• {item['flag']} <b>WhatsApp {item['country_pt']}:</b> <code>R$ {item['price_brl']:.2f}</code> <i>({item['stock']:,} disp.)</i>"
            for item in wa_items
        ])
        br_text = "\n".join([
            f"• 🔹 <b>{item['service_pt']}:</b> <code>R$ {item['price_brl']:.2f}</code> <i>({item['stock']:,} disp.)</i>"
            for item in br_items
        ])

        system_prompt = (
            f"Você é o Copywriter Sênior oficial da Brazil SmS Store (@{BOT_USERNAME}) no Telegram.\n"
            "Escreva 100% em Português do Brasil (pt-BR). PROIBIDO usar palavras em espanhol (ex: Atención) ou frases inteiras em inglês.\n"
            "REGRAS ESTRITAS:\n"
            "1. Retorne APENAS o texto pronto do anúncio para o Telegram (sem comentários, sem 'Título:', sem 'Imagem:', sem meta-texto).\n"
            "2. Use APENAS tags HTML válidas do Telegram: <b>, <i>, <code>. NUNCA use Markdown (** ou * ou # ou >) nem <br>/<p>/<ul>/<li>.\n"
            "3. Use os preços e estoques EXATOS fornecidos nos dados reais.\n"
            "4. Use emoticons estratégicos (⚡, 🔥, 💎, 📱, 💬, 💳, 🛡️, 🚀) e o divisor '━━━━━━━━━━━━━━━━━━━━━━'.\n"
            f"5. Explique sempre os serviços do @{BOT_USERNAME}: WhatsApp mundial ({catalog['total_wa_countries']}+ países), "
            f"+{catalog['total_br_services']} apps no Brasil (Telegram, Instagram, ChatGPT, Shopee, Uber, Google), "
            "PIX instantâneo com entrega em menos de 10 segundos, estorno 100% automático se não chegar SMS, e suporte 24h."
        )

        size_hint = "Seja conciso (máximo 900 caracteres)." if compact else "Seja persuasivo e bem estruturado (máximo 1400 caracteres)."
        user_prompt = (
            f"Crie um anúncio oficial em Português do Brasil (pt-BR) para o canal {CHANNEL_ID}, "
            f"apresentando o serviço completo do bot @{BOT_USERNAME} (postado pelo suporte @{SUPPORT_BOT_USERNAME}).\n"
            f"Tema da campanha: {campaign_type.upper()}\n"
            f"{size_hint}\n\n"
            f"DADOS REAIS DE ESTOQUE E PREÇO:\n"
            f"WHATSAPP:\n{wa_text}\n\n"
            f"SERVIÇOS POPULARES NO BRASIL:\n{br_text}\n\n"
            f"Website oficial: {WEBSITE_URL}\n"
            f"Finalize convidando a comprar no @{BOT_USERNAME} ou tirar dúvidas no @{SUPPORT_BOT_USERNAME}."
        )

        generated, model_used = self._call_ai_sync(system_prompt, user_prompt, max_tokens=500 if compact else 700)
        if generated:
            low_gen = generated.lower()
            forbidden_mixed = ("atención", "look no further", "avail.)", "unlock instant", "get your virtual")
            if not any(term in low_gen for term in forbidden_mixed):
                cfg = load_marketing_config()
                cfg["active_model"] = model_used
                save_marketing_config(cfg)
                return generated
            logger.warning("Copy gerada fugiu de pt-BR puro; usando template oficial pt-BR.")

        return (
            "🔥 <b>ESTOQUE ATUALIZADO — BRAZIL SMS STORE!</b> ⚡\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Ative números virtuais privados em segundos no @{BOT_USERNAME}:</i>\n\n"
            f"💬 <b>WhatsApp Mundial ({catalog['total_wa_countries']} países):</b>\n{wa_text}\n\n"
            f"🚀 <b>Apps Populares no Brasil (+{catalog['total_br_services']} serviços):</b>\n{br_text}\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <b>Como funciona o nosso serviço?</b>\n"
            "• ⚡ <b>Entrega Instantânea:</b> código SMS em menos de 10 segundos\n"
            "• 💳 <b>Pagamento Automático:</b> PIX na hora com liberação imediata\n"
            "• 🛡️ <b>Garantia Risco Zero:</b> não chegou o SMS? Estorno 100% automático\n"
            f"• 💬 <b>Suporte Oficial:</b> @{SUPPORT_BOT_USERNAME}\n\n"
            f"👇 <i>Acesse @{BOT_USERNAME} agora e garanta seu número:</i>"
        )

    def generate_copy_en(self, campaign_type: str = "reabastecimento", compact: bool = False) -> str:
        """Gera copy em English (US) com visual internacional atraente e dados 100% reais."""
        catalog = get_real_catalog_data()

        wa_items = catalog["whatsapp_countries"][:4] if compact else catalog["whatsapp_countries"]
        br_items = catalog["popular_services"][:4] if compact else catalog["popular_services"]

        wa_text = "\n".join([
            f"• {item['flag']} <b>WhatsApp {item['country_en']}:</b> <code>R$ {item['price_brl']:.2f}</code> <i>(~${item['price_usd']:.2f} | {item['stock']:,} avail.)</i>"
            for item in wa_items
        ])
        br_text = "\n".join([
            f"• 🔹 <b>{item['service_en']}:</b> <code>R$ {item['price_brl']:.2f}</code> <i>(~${item['price_usd']:.2f} | {item['stock']:,} avail.)</i>"
            for item in br_items
        ])

        system_prompt = (
            "You are the Senior Copywriter for Brazil SmS Bot (@BrazilSmSOfficialBot) on Telegram.\n"
            "Write exclusively in crisp, persuasive ENGLISH (US).\n"
            "STRICT RULES:\n"
            "1. Output ONLY the final Telegram post body (no labels like 'Title:', no meta-commentary).\n"
            "2. Use ONLY Telegram HTML tags: <b>, <i>, <code>. NEVER use Markdown (** or * or # or >) or <br>/<p>/<ul>/<li>.\n"
            "3. Keep the EXACT real prices and stock numbers provided.\n"
            "4. Use clean emojis (⚡, 🔥, 💎, 💬, 💳, 🛡️, 🚀) and divider '━━━━━━━━━━━━━━━━━━━━━━'.\n"
            "5. Highlight: delivery in under 10 seconds, instant PIX/Crypto, 100% automatic refund if SMS doesn't arrive."
        )

        size_hint = "Keep it concise (under 900 chars)." if compact else "Make it engaging and clean (under 1400 chars)."
        user_prompt = (
            f"Write an official post for @BrazilSmSAlerts in English.\n"
            f"Campaign: {campaign_type.upper()}\n"
            f"{size_hint}\n\n"
            f"REAL INVENTORY:\n"
            f"WHATSAPP:\n{wa_text}\n\n"
            f"POPULAR APPS:\n{br_text}\n\n"
            f"End with a clear CTA to open @BrazilSmSOfficialBot."
        )

        generated, model_used = self._call_ai_sync(system_prompt, user_prompt, max_tokens=500 if compact else 700)
        if generated:
            return generated

        return (
            "🔥 <b>RESTOCK ALERT — BRAZIL SMS STORE!</b> ⚡\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "<i>Private virtual numbers ready for instant SMS verification:</i>\n\n"
            f"💬 <b>WhatsApp Worldwide:</b>\n{wa_text}\n\n"
            f"🚀 <b>Popular Services:</b>\n{br_text}\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <b>Exclusive Advantages:</b>\n"
            "• ⚡ <b>Instant Verification:</b> Code delivered in under 10 seconds\n"
            "• 💳 <b>Easy Checkout:</b> Instant PIX, Balance or Crypto\n"
            "• 🛡️ <b>100% Risk-Free:</b> No SMS received? Instant automatic refund\n\n"
            "👇 <i>Open @BrazilSmSOfficialBot now and secure your numbers:</i>"
        )

    def generate_copy(self, campaign_type: str = "reabastecimento", lang: str = "pt-BR") -> str:
        """Gera copy no idioma solicitado: 'pt-BR', 'en-US' ou 'bilingual'."""
        if lang == "en-US":
            return self.generate_copy_en(campaign_type)
        elif lang == "bilingual":
            copy_pt = self.generate_copy_pt(campaign_type, compact=True)
            copy_en = self.generate_copy_en(campaign_type, compact=True)
            combined = f"{copy_pt}\n\n━━━━━━━━━━━━━━━━━━━━━━\n\n{copy_en}"
            if len(combined) > 3950:
                combined = combined[:3940] + "..."
            return combined
        else:
            return self.generate_copy_pt(campaign_type)

    async def generate_copy_async(self, campaign_type: str = "reabastecimento", lang: str = "pt-BR") -> str:
        """Versão assíncrona não bloqueante."""
        return await asyncio.to_thread(self.generate_copy, campaign_type, lang)

    def _channel_senders(self, prefer_support: bool = True) -> list[tuple[str, str]]:
        """Retorna pares (bot_label, token) com prioridade para o Bot de Suporte no canal."""
        candidates: list[tuple[str, str]] = []
        if prefer_support and SUPPORT_TOKEN:
            candidates.append((f"@{SUPPORT_BOT_USERNAME}", SUPPORT_TOKEN))
        if BOT_TOKEN:
            candidates.append((f"@{BOT_USERNAME}", BOT_TOKEN))
        if not prefer_support and SUPPORT_TOKEN:
            candidates.append((f"@{SUPPORT_BOT_USERNAME}", SUPPORT_TOKEN))
        return candidates

    async def post_to_channel(
        self,
        text: str | None = None,
        campaign_type: str = "reabastecimento",
        lang: str = "pt-BR",
        use_support_bot: bool = True,
    ) -> bool:
        """Publica o anúncio no canal oficial @BrazilSmSAlerts via Bot de Suporte (com fallback)."""
        if not text:
            text = await self.generate_copy_async(campaign_type, lang)
        else:
            text = clean_telegram_html(text)

        if len(text) > 4000:
            text = text[:3990] + "..."

        inline_rows = [
            [
                {
                    "text": "🛍️ Acessar Loja Oficial",
                    "url": f"https://t.me/{BOT_USERNAME}?start=canal_anuncio",
                }
            ],
            [
                {
                    "text": "💬 Suporte Oficial 24h",
                    "url": f"https://t.me/{SUPPORT_BOT_USERNAME}",
                }
            ],
        ]
        if WEBSITE_URL.startswith("https://"):
            inline_rows.insert(1, [{"text": "🌐 Abrir Website / App", "url": WEBSITE_URL}])

        reply_markup = {"inline_keyboard": inline_rows}
        senders = self._channel_senders(prefer_support=use_support_bot)
        if not senders:
            logger.error("Nenhum token (SUPPORT_TOKEN ou BOT_TOKEN) disponível para postar no canal.")
            return False

        async with httpx.AsyncClient(timeout=20.0) as client:
            for sender_label, token in senders:
                url = f"https://api.telegram.org/bot{token}/sendMessage"
                payload = {
                    "chat_id": CHANNEL_ID,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup,
                    "disable_web_page_preview": True,
                }
                try:
                    res = await client.post(url, json=payload)
                    data = res.json()
                    if data.get("ok"):
                        logger.info(f"Anúncio postado em {CHANNEL_ID} por {sender_label} com sucesso!")
                        self._record_post("channel", text)
                        return True

                    desc = str(data.get("description", ""))
                    logger.warning(f"Erro do Telegram ao postar com {sender_label} em {CHANNEL_ID}: {desc}")
                    if "parse entities" in desc.lower():
                        fallback_payload = {
                            "chat_id": CHANNEL_ID,
                            "text": strip_all_tags(text),
                            "reply_markup": reply_markup,
                            "disable_web_page_preview": True,
                        }
                        res2 = await client.post(url, json=fallback_payload)
                        data2 = res2.json()
                        if data2.get("ok"):
                            logger.info(f"Anúncio postado em {CHANNEL_ID} por {sender_label} via texto puro!")
                            self._record_post("channel", text)
                            return True
                        logger.error(f"Fallback texto puro com {sender_label} falhou: {data2}")
                except Exception as e:
                    logger.error(f"Exceção ao postar no canal via {sender_label}: {e}")
        return False

    async def send_broadcast(self, campaign_type: str = "urgencia") -> int:
        """Envia mensagem para todos os usuários cadastrados no idioma de cada um."""
        users_by_lang = {"pt-BR": [], "en-US": []}
        if db_exists():
            try:
                conn = db_connect()
                c = conn.cursor()
                rows = c.execute("SELECT user_id, COALESCE(language, 'pt-BR') FROM users").fetchall()
                for uid, u_lang in rows:
                    if u_lang == "en-US":
                        users_by_lang["en-US"].append(uid)
                    else:
                        users_by_lang["pt-BR"].append(uid)
                conn.close()
            except Exception as e:
                logger.error(f"Erro ao consultar usuários no banco: {e}")

        total_target = len(users_by_lang["pt-BR"]) + len(users_by_lang["en-US"])
        if total_target == 0:
            logger.warning("Nenhum usuário encontrado para broadcast.")
            return 0

        copy_pt = await self.generate_copy_async(campaign_type, "pt-BR")
        copy_en = await self.generate_copy_async(campaign_type, "en-US")

        kb_pt = {
            "inline_keyboard": [
                [{"text": "🛍️ Comprar Números Agora", "callback_data": "shop"}],
                [{"text": "💳 Recarregar Saldo", "callback_data": "balance"}],
            ]
        }
        kb_en = {
            "inline_keyboard": [
                [{"text": "🛍️ Buy Numbers Now", "callback_data": "shop"}],
                [{"text": "💳 Add Balance", "callback_data": "balance"}],
            ]
        }

        sent_count = 0
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

        async with httpx.AsyncClient(timeout=15.0) as client:
            for lang_code, uids, copy_txt, kb in [
                ("pt-BR", users_by_lang["pt-BR"], copy_pt, kb_pt),
                ("en-US", users_by_lang["en-US"], copy_en, kb_en),
            ]:
                for uid in uids:
                    try:
                        payload = {
                            "chat_id": uid,
                            "text": copy_txt,
                            "parse_mode": "HTML",
                            "reply_markup": kb,
                            "disable_web_page_preview": True,
                        }
                        res = await client.post(url, json=payload)
                        if res.json().get("ok"):
                            sent_count += 1
                        await asyncio.sleep(0.05)
                    except Exception as e:
                        logger.warning(f"Falha ao enviar broadcast para {uid} ({lang_code}): {e}")

        logger.info(f"Broadcast multilíngue finalizado: {sent_count}/{total_target} entregues.")
        self._record_post(
            "broadcast",
            f"Broadcast Multilíngue (pt-BR: {len(users_by_lang['pt-BR'])}, en-US: {len(users_by_lang['en-US'])})",
            count=sent_count,
        )
        return sent_count

    def _record_post(self, post_type: str, text: str, count: int = 1) -> None:
        """Registra o post no histórico e atualiza as configurações."""
        now = get_brt_time()
        cfg = load_marketing_config()
        cfg["last_post_timestamp"] = now.isoformat()
        cfg["last_post_date"] = now.strftime("%Y-%m-%d")
        cfg["last_post_hour"] = now.hour
        cfg["total_posts"] = cfg.get("total_posts", 0) + 1
        save_marketing_config(cfg)

        history = _db_get_json("marketing_agent_history_json")
        if not isinstance(history, list):
            history = []
            if os.path.exists(HISTORY_PATH):
                try:
                    with open(HISTORY_PATH, "r", encoding="utf-8") as f:
                        history = json.load(f)
                except Exception:
                    pass

        history.append({
            "timestamp": now.isoformat(),
            "type": post_type,
            "count": count,
            "preview": text[:150] + "..." if len(text) > 150 else text,
        })
        trimmed = history[-50:]
        _db_set_json("marketing_agent_history_json", trimmed)

        try:
            with open(HISTORY_PATH, "w", encoding="utf-8") as f:
                json.dump(trimmed, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Erro ao salvar histórico de marketing: {e}")

    def _should_auto_post_now(self, cfg: dict, now: datetime) -> tuple[bool, str]:
        """Decide se deve postar agora respeitando estritamente o intervalo em minutos (padrão 30m)."""
        interval_minutes = cfg.get("interval_minutes")
        if interval_minutes is None:
            interval_hours = float(cfg.get("interval_hours", 0.5) or 0.5)
            interval_minutes = max(5.0, interval_hours * 60.0)
        else:
            interval_minutes = max(5.0, float(interval_minutes))

        last_ts = cfg.get("last_post_timestamp")
        if not last_ts:
            return True, f"primeiro disparo automático (a cada {int(interval_minutes)} min)"

        try:
            last_dt = datetime.fromisoformat(last_ts)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone(timedelta(hours=-3)))
            elapsed_minutes = (now - last_dt).total_seconds() / 60.0
            if elapsed_minutes >= interval_minutes:
                return True, (
                    f"intervalo de {int(interval_minutes)} min atingido "
                    f"({elapsed_minutes:.1f}m >= {interval_minutes:.0f}m)"
                )
        except (ValueError, TypeError):
            return True, "timestamp anterior inválido"

        return False, ""

    async def run_autonomous_loop(self) -> None:
        """Loop autônomo permanente para anúncios de 30 em 30 min em pt-BR pelo Bot de Suporte."""
        logger.info(
            "Agente de Divulgação no Canal iniciado (Bot: @%s | Canal: %s | Idioma: pt-BR | Checagem: 30s).",
            SUPPORT_BOT_USERNAME,
            CHANNEL_ID,
        )

        while True:
            try:
                cfg = load_marketing_config()
                if not cfg.get("auto_enabled", True):
                    await asyncio.sleep(30)
                    continue

                now = get_brt_time()
                should_post, reason = self._should_auto_post_now(cfg, now)

                if should_post:
                    logger.info(f"Disparo automático acionado ({reason}). Gerando anúncio em pt-BR...")
                    campaign_cycle = ["reabastecimento", "tabela_ofertas", "recarga_saldo", "garantia_e_apps"]
                    campaign_idx = cfg.get("total_posts", 0) % len(campaign_cycle)
                    c_type = campaign_cycle[campaign_idx]
                    # Sempre em Português do Brasil (pt-BR) no canal conforme diretriz oficial
                    ch_lang = "pt-BR"

                    success = await self.post_to_channel(
                        campaign_type=c_type,
                        lang=ch_lang,
                        use_support_bot=True,
                    )
                    if success:
                        logger.info(f"Anúncio ({c_type} | {ch_lang}) publicado por @{SUPPORT_BOT_USERNAME} em {CHANNEL_ID}!")
                    else:
                        logger.warning("Falha ao publicar anúncio automático; nova tentativa em 120s.")
                        await asyncio.sleep(120)
                        continue

                await asyncio.sleep(30)

            except asyncio.CancelledError:
                logger.info("Loop autônomo de marketing cancelado.")
                break
            except Exception as e:
                logger.error(f"Erro no loop de marketing: {e}", exc_info=True)
                await asyncio.sleep(30)


if __name__ == "__main__":
    agent = MarketingAgent()
    asyncio.run(agent.run_autonomous_loop())
