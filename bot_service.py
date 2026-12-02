import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asyncio
import html
import io
import logging
import sqlite3
import json
import string
import random
import hmac
import hashlib
import time
from datetime import datetime
from typing import Dict, Any, List, Optional
import httpx
import qrcode

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton, BotCommand, WebAppInfo,
    BufferedInputFile
)

from fastrecvsms.providers.fivesim import FiveSimProvider

# Configurações do Bot e Tokens (carregados via variáveis de ambiente)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "BrazilSmSOfficialBot")
SUPPORT_BOT_USERNAME = os.getenv("SUPPORT_BOT_USERNAME", "BrazilSmSSuporteBot")
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "BrazilSmSAlerts")
WEBSITE_URL = (os.getenv("WEBSITE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "https://brazil-sms-store.onrender.com").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "1560345442"))
FIVESIM_KEY = os.getenv("FIVESIM_KEY", "").strip()

DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "brazilsms_users.db"))
COUNTRIES_JSON_PATH = os.path.join(BASE_DIR, "5sim_whatsapp_countries.json")
SERVICES_JSON_PATH = os.path.join(BASE_DIR, "5sim_all_services.json")
BRAZIL_SERVICES_JSON_PATH = os.path.join(BASE_DIR, "5sim_brazil_services.json")

def load_brazil_services() -> Dict[str, Any]:
    if os.path.exists(BRAZIL_SERVICES_JSON_PATH):
        try:
            with open(BRAZIL_SERVICES_JSON_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def get_supplier_profile() -> Dict[str, Any]:
    """Consulta os dados e saldo reais do fornecedor (5sim.net)."""
    try:
        headers = {
            "Authorization": f"Bearer {FIVESIM_KEY}",
            "Accept": "application/json"
        }
        with httpx.Client(timeout=10.0) as client:
            resp = client.get("https://5sim.net/v1/user/profile", headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                bal_rub = float(data.get("balance", 0.0))
                bal_brl = bal_rub * 0.061
                return {
                    "success": True,
                    "balance_rub": bal_rub,
                    "balance_brl": bal_brl,
                    "email": data.get("email", ""),
                    "rating": data.get("rating", 0),
                    "id": data.get("id", ""),
                    "active_orders": data.get("total_active_orders", 0)
                }
            else:
                logging.warning(f"5sim get_profile HTTP {resp.status_code}: {resp.text}")
    except Exception as e:
        logging.warning(f"Erro ao buscar saldo fornecedor 5sim: {e}")
    return {"success": False, "balance_rub": 0.0, "balance_brl": 0.0, "email": "", "rating": 0}

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# --- CARREGAMENTO DE CATÁLOGOS COMPLETOS (5SIM.NET) ---

def load_whatsapp_countries() -> List[Dict[str, Any]]:
    if os.path.exists(COUNTRIES_JSON_PATH):
        try:
            with open(COUNTRIES_JSON_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list) and len(data) > 0:
                    return data
                elif isinstance(data, dict) and "countries" in data:
                    res = []
                    for c in data["countries"]:
                        res.append({
                            "code": c["code"],
                            "name": c.get("name_pt", c["code"].capitalize()),
                            "flag": c.get("flag", "🌐"),
                            "cost_rub": c.get("avg_cost_rub_equiv", 20.0),
                            "default_price": c.get("recommended_price_brl", 4.50)
                        })
                    return res
        except Exception as e:
            logging.error(f"Erro ao carregar países do WhatsApp: {e}")
    return [
        {"code": "brazil", "name": "Brasil", "flag": "🇧🇷", "cost_rub": 20.0, "default_price": 5.00},
        {"code": "usa", "name": "Estados Unidos", "flag": "🇺🇸", "cost_rub": 15.0, "default_price": 4.50},
        {"code": "canada", "name": "Canadá", "flag": "🇨🇦", "cost_rub": 12.0, "default_price": 3.50},
        {"code": "england", "name": "Reino Unido", "flag": "🇬🇧", "cost_rub": 18.0, "default_price": 4.50},
        {"code": "portugal", "name": "Portugal", "flag": "🇵🇹", "cost_rub": 25.0, "default_price": 6.00},
        {"code": "argentina", "name": "Argentina", "flag": "🇦🇷", "cost_rub": 10.0, "default_price": 2.50}
    ]

def load_all_services() -> List[Dict[str, Any]]:
    if os.path.exists(SERVICES_JSON_PATH):
        try:
            with open(SERVICES_JSON_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list) and len(data) > 0:
                    return data
        except Exception as e:
            logging.error(f"Erro ao carregar serviços: {e}")
    return [
        {"code": "telegram", "name": "Telegram", "icon": "✈️", "category": "Mensagens", "cost_rub": 5.0, "default_price": 3.00},
        {"code": "instagram", "name": "Instagram", "icon": "📸", "category": "Redes Sociais", "cost_rub": 4.0, "default_price": 2.50},
        {"code": "shopee", "name": "Shopee", "icon": "🛍️", "category": "Compras", "cost_rub": 2.0, "default_price": 2.00},
        {"code": "uber", "name": "Uber & 99", "icon": "🚗", "category": "Transporte", "cost_rub": 3.0, "default_price": 2.00},
        {"code": "tiktok", "name": "TikTok & Kwai", "icon": "🎵", "category": "Redes Sociais", "cost_rub": 1.0, "default_price": 1.50},
        {"code": "openai", "name": "OpenAI / ChatGPT", "icon": "🤖", "category": "IA", "cost_rub": 5.0, "default_price": 2.50},
        {"code": "google", "name": "Google / Gmail", "icon": "🔍", "category": "Contas", "cost_rub": 4.0, "default_price": 2.00},
        {"code": "mercado", "name": "Mercado Pago", "icon": "💳", "category": "Finanças", "cost_rub": 8.0, "default_price": 4.00},
        {"code": "picpay", "name": "PicPay", "icon": "🏦", "category": "Finanças", "cost_rub": 10.0, "default_price": 5.00}
    ]

WHATSAPP_COUNTRIES = load_whatsapp_countries()
ALL_SERVICES_CATALOG = load_all_services()
BRAZIL_SERVICES = load_brazil_services()
logging.info(f"Catálogos carregados com sucesso: {len(WHATSAPP_COUNTRIES)} países no WhatsApp, {len(ALL_SERVICES_CATALOG)} serviços totais.")

# --- CLIENTES DE PAGAMENTO ---

class PushinPayClient:
    def __init__(self, token: str, base_url: str = "https://api.pushinpay.com.br/api") -> None:
        self.token = token.strip()
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        }

    async def create_pix_charge(self, value_brl: float, webhook_url: Optional[str] = None) -> dict[str, Any]:
        if not self.token:
            return {"ok": False, "error": "Token da PushinPay não configurado no painel admin."}
        url = f"{self.base_url}/pix/cashIn"
        value_cents = int(round(value_brl * 100))
        payload: dict[str, Any] = {"value": value_cents}
        if webhook_url:
            payload["webhook_url"] = webhook_url

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, json=payload, headers=self.headers)
                data = resp.json()
                if resp.status_code in (200, 201) and data.get("id"):
                    return {
                        "ok": True,
                        "pix_id": str(data.get("id")),
                        "copia_e_cola": str(data.get("qr_code")),
                        "qr_code_base64": data.get("qr_code_base64", "")
                    }
                return {"ok": False, "error": data.get("message", f"HTTP {resp.status_code}")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def check_pix_status(self, pix_id: str) -> dict[str, Any]:
        if not self.token:
            return {"status": "PENDING", "paid_cents": 0}
        url = f"{self.base_url}/transactions/{pix_id}"
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.get(url, headers=self.headers)
                if resp.status_code == 200:
                    data = resp.json()
                    status = str(data.get("status", "")).lower()
                    paid_cents = int(data.get("value") or data.get("paid_value") or data.get("amount") or 0)
                    if status in ("paid", "approved", "completed"):
                        return {"status": "PAID", "paid_cents": paid_cents}
                return {"status": "PENDING", "paid_cents": 0}
        except Exception:
            return {"status": "PENDING", "paid_cents": 0}

class OasyfyClient:
    def __init__(self, public_key: str, secret_key: str, base_url: str = "https://app.oasyfy.com/api/v1") -> None:
        self.public_key = public_key.strip()
        self.secret_key = secret_key.strip()
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "x-public-key": self.public_key,
            "x-secret-key": self.secret_key,
            "Authorization": f"Bearer {self.secret_key}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        }

    async def create_pix_charge(self, value_brl: float, identifier: str) -> dict[str, Any]:
        if not self.secret_key and not self.public_key:
            return {"ok": False, "error": "Credenciais Oasyfy não configuradas."}
        url = f"{self.base_url}/gateway/pix/deposit"
        payload = {"amount": float(value_brl), "identifier": identifier}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, json=payload, headers=self.headers)
                data = resp.json()
                if resp.status_code in (200, 201):
                    pix_code = data.get("qr_code") or data.get("pix_code") or data.get("emv") or data.get("copia_e_cola") or ""
                    tx_id = str(data.get("transactionId") or data.get("id") or identifier)
                    if pix_code:
                        return {"ok": True, "pix_id": tx_id, "copia_e_cola": pix_code}
                return {"ok": False, "error": data.get("message", f"HTTP {resp.status_code}")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def check_pix_status(self, pix_id: str) -> dict[str, Any]:
        if not self.secret_key:
            return {"status": "PENDING"}
        url = f"{self.base_url}/gateway/pix/status/{pix_id}"
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.get(url, headers=self.headers)
                if resp.status_code == 200:
                    data = resp.json()
                    status = str(data.get("status", "")).lower()
                    if status in ("paid", "completed", "approved", "liquidated"):
                        return {"status": "PAID"}
                return {"status": "PENDING"}
        except Exception:
            return {"status": "PENDING"}

class BinancePayClient:
    def __init__(self, api_key: str, secret_key: str, base_url: str = "https://bpay.binanceapi.com") -> None:
        self.api_key = api_key.strip()
        self.secret_key = secret_key.strip()
        self.base_url = base_url.rstrip("/")

    def _sign(self, timestamp: str, nonce: str, body: str) -> str:
        payload = f"{timestamp}\n{nonce}\n{body}\n"
        return hmac.new(self.secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha512).hexdigest().upper()

    async def create_order(self, amount_brl: float, user_id: int, item_name: str = "Ativação SMS") -> dict[str, Any]:
        if not self.api_key or not self.secret_key:
            return {"ok": False, "error": "Credenciais Binance Pay não configuradas."}
        amount_usdt = round(amount_brl / 5.80, 2)
        if amount_usdt < 0.10:
            amount_usdt = 0.10
        endpoint = "/binancepay/openapi/v2/order"
        url = f"{self.base_url}{endpoint}"
        nonce = "".join(random.choices(string.ascii_letters + string.digits, k=32))
        timestamp = str(int(time.time() * 1000))
        merchant_order_no = f"BSMS_{user_id}_{int(time.time())}"

        body_dict = {
            "env": {"terminalType": "MINI_PROGRAM"},
            "merchantTradeNo": merchant_order_no,
            "orderAmount": f"{amount_usdt:.2f}",
            "currency": "USDT",
            "goods": {
                "goodsType": "02",
                "goodsCategory": "6000",
                "referenceGoodsId": "brazilsms_item",
                "goodsName": f"{item_name} - R$ {amount_brl:.2f}",
                "goodsDetail": "Ativacao de numero SMS"
            }
        }
        body_str = json.dumps(body_dict)
        signature = self._sign(timestamp, nonce, body_str)
        headers = {
            "Content-Type": "application/json",
            "BinancePay-Timestamp": timestamp,
            "BinancePay-Nonce": nonce,
            "BinancePay-Certificate-SN": self.api_key,
            "BinancePay-Signature": signature
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, data=body_str, headers=headers)
                data = resp.json()
                if data.get("status") == "SUCCESS":
                    res_data = data.get("data", {})
                    return {
                        "ok": True,
                        "order_id": res_data.get("prepayId"),
                        "checkout_url": res_data.get("checkoutUrl"),
                        "qr_code_url": res_data.get("qrContent"),
                        "amount_usdt": amount_usdt
                    }
                return {"ok": False, "error": data.get("errorMessage", "Erro Binance Pay")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def query_order(self, prepay_id: str) -> dict[str, Any]:
        if not self.api_key:
            return {"status": "PENDING"}
        endpoint = "/binancepay/openapi/v2/order/query"
        url = f"{self.base_url}{endpoint}"
        nonce = "".join(random.choices(string.ascii_letters + string.digits, k=32))
        timestamp = str(int(time.time() * 1000))
        body_dict = {"prepayId": prepay_id}
        body_str = json.dumps(body_dict)
        signature = self._sign(timestamp, nonce, body_str)
        headers = {
            "Content-Type": "application/json",
            "BinancePay-Timestamp": timestamp,
            "BinancePay-Nonce": nonce,
            "BinancePay-Certificate-SN": self.api_key,
            "BinancePay-Signature": signature
        }
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(url, data=body_str, headers=headers)
                data = resp.json()
                if data.get("status") == "SUCCESS":
                    order_status = data.get("data", {}).get("status")
                    if order_status == "PAID":
                        return {"status": "PAID"}
                return {"status": "PENDING"}
        except Exception:
            return {"status": "PENDING"}

# --- BANCO DE DADOS E PERSISTÊNCIA ---

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance REAL DEFAULT 0.0,
            total_spent REAL DEFAULT 0.0,
            orders_count INTEGER DEFAULT 0,
            created_at TEXT,
            language TEXT DEFAULT 'pt-BR'
        )
    """)
    try:
        cur.execute("ALTER TABLE users ADD COLUMN language TEXT DEFAULT 'pt-BR'")
    except Exception:
        pass
    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS custom_prices (
            service TEXT PRIMARY KEY,
            price REAL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            user_id INTEGER,
            service TEXT,
            phone TEXT,
            price REAL,
            status TEXT,
            created_at TEXT
        )
    """)
    defaults = {
        'pricing_mode': os.getenv('PRICING_MODE', 'auto'),
        'global_margin_pct': os.getenv('GLOBAL_MARGIN_PCT', '140'),
        'default_pix_gateway': os.getenv('DEFAULT_PIX_GATEWAY', 'pushinpay'),
        'gateway_pushinpay_active': '1',
        'gateway_oasyfy_active': '1',
        'gateway_mercadopago_active': '1',
        'gateway_binance_active': '1',
        'pushinpay_token': os.getenv('PUSHINPAY_TOKEN', ''),
        'pushinpay_base_url': 'https://api.pushinpay.com.br/api',
        'oasyfy_public_key': os.getenv('OASYFY_PUBLIC_KEY', ''),
        'oasyfy_secret_key': os.getenv('OASYFY_SECRET_KEY', ''),
        'oasyfy_base_url': 'https://app.oasyfy.com/api/v1',
        'binance_api_key': os.getenv('BINANCE_API_KEY', ''),
        'binance_secret_key': os.getenv('BINANCE_SECRET_KEY', ''),
        'mercadopago_token': os.getenv('MERCADOPAGO_TOKEN', ''),
        'min_topup_amount': os.getenv('MIN_TOPUP_AMOUNT', '5.0'),
        'usd_to_brl_rate': os.getenv('USD_TO_BRL_RATE', '5.80'),
        'alert_recharges': '1',
        'alert_new_users': '1',
        'alert_sales': '1'
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    # Se variáveis de ambiente estiverem preenchidas, aplica seed inicial caso valor no banco esteja vazio
    seed_json = os.getenv("SETTINGS_SEED_JSON", "").strip()
    if seed_json:
        try:
            for sk, sv in json.loads(seed_json).items():
                cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (str(sk), str(sv)))
        except Exception as _se:
            logging.warning(f"Aviso ao aplicar SETTINGS_SEED_JSON: {_se}")

    users_seed_json = os.getenv("USERS_SEED_JSON", "").strip()
    if users_seed_json:
        try:
            for u_row in json.loads(users_seed_json):
                cur.execute(
                    "INSERT OR IGNORE INTO users (user_id, username, balance, total_spent, orders_count, created_at, language) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(u_row["user_id"]),
                        str(u_row.get("username", "")),
                        float(u_row.get("balance", 0.0)),
                        float(u_row.get("total_spent", 0.0)),
                        int(u_row.get("orders_count", 0)),
                        str(u_row.get("created_at") or datetime.now().isoformat()),
                        str(u_row.get("language", "pt-BR")),
                    ),
                )
        except Exception as _ue:
            logging.warning(f"Aviso ao aplicar USERS_SEED_JSON: {_ue}")

    default_prices = {
        'whatsapp': 5.00,
        'telegram': 3.00,
        'instagram': 2.50,
        'shopee': 2.00,
        'uber': 2.00,
        'tiktok': 1.50,
        'openai': 2.50,
        'google': 2.00,
        'mercado': 4.00,
        'picpay': 5.00,
        'other': 3.00
    }
    for svc, pr in default_prices.items():
        cur.execute("INSERT OR IGNORE INTO custom_prices (service, price) VALUES (?, ?)", (svc, pr))

    conn.commit()
    conn.close()

init_db()

def get_setting(key: str, default: str = "") -> str:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else default

def set_setting(key: str, value: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
    conn.commit()
    conn.close()

def get_all_prices():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT service, price FROM custom_prices")
    res = dict(cur.fetchall())
    conn.close()
    return res

def set_item_price(service: str, price: float):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("INSERT OR REPLACE INTO custom_prices (service, price) VALUES (?, ?)", (service, float(price)))
    conn.commit()
    conn.close()

def get_usd_rate() -> float:
    """Retorna a taxa cambial do Dólar (USD -> BRL) configurada no sistema (padrão R$ 5.80)."""
    try:
        return float(get_setting("usd_to_brl_rate", "5.80"))
    except Exception:
        return 5.80

def calculate_service_price(service: str, base_usd: float) -> float:
    """
    Calcula o preço final em Reais (BRL) baseado no custo oficial em Dólares (USD) da 5sim.
    No modo 'supplier_cost', retorna o preço exato de custo do fornecedor já com taxas de câmbio.
    """
    mode = get_setting("pricing_mode", "margin_pct")
    custom_prices = get_all_prices()
    if service in custom_prices and mode == "manual":
        return custom_prices[service]

    usd_rate = get_usd_rate()
    cost_usd = max(0.0001, float(base_usd))
    cost_brl = cost_usd * usd_rate

    if mode == "supplier_cost":
        # Preço de custo fiel do fornecedor convertido para BRL com a cotação cambial (2 casas decimais)
        return round(cost_brl, 2)

    if mode in ("direct_500", "usd_500"):
        margin_mult = 6.0  # +500% de margem real (Custo * 6.0)
    else:
        try:
            margin_pct = float(get_setting("global_margin_pct", "500"))
        except Exception:
            margin_pct = 500.0
        margin_mult = 1.0 + (margin_pct / 100.0)

    calculated_price = cost_brl * margin_mult
    return round(calculated_price, 2)

def calculate_wa_country_price(country_info: Dict[str, Any]) -> float:
    """
    Calcula o preço do país no WhatsApp convertendo o custo oficial em USD da 5sim
    pela taxa do Dólar. No modo 'supplier_cost', retorna o preço fiel com câmbio.
    """
    mode = get_setting("pricing_mode", "margin_pct")
    custom_key = f"wa_{country_info['code']}"
    custom_prices = get_all_prices()
    if custom_key in custom_prices and mode == "manual":
        return custom_prices[custom_key]

    cost_usd = float(country_info.get("cost_usd", country_info.get("cost_rub", 0.50)))
    usd_rate = get_usd_rate()
    cost_brl = cost_usd * usd_rate

    if mode == "supplier_cost":
        return round(cost_brl, 2)

    if mode in ("direct_500", "usd_500"):
        margin_mult = 6.0  # +500% de margem
    else:
        try:
            margin_pct = float(get_setting("global_margin_pct", "500"))
        except Exception:
            margin_pct = 500.0
        margin_mult = 1.0 + (margin_pct / 100.0)

    calculated_price = cost_brl * margin_mult
    return round(calculated_price, 2)



def get_user_or_create(user_id: int, username: str = ""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT user_id, balance, orders_count FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    is_new = False
    if not row:
        cur.execute("INSERT INTO users (user_id, username, balance, created_at, language) VALUES (?, ?, 0.0, ?, 'pt-BR')",
                    (user_id, username, 0.0, datetime.now().isoformat()))
        conn.commit()
        res = (user_id, 0.0, 0)
        is_new = True
    else:
        res = row
    conn.close()
    return res, is_new

def get_user_profile_data(user_id: int):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        row = cur.execute("SELECT user_id, balance, total_spent, orders_count, created_at, language FROM users WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()
        if row:
            return row
    except Exception as e:
        logging.error(f"Erro em get_user_profile_data: {e}")
    return (user_id, 0.0, 0.0, 0, datetime.now().isoformat(), "pt-BR")

def get_user_language(user_id: int) -> str:
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        row = cur.execute("SELECT language FROM users WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()
        if row and row[0]:
            return row[0]
    except Exception:
        pass
    return "pt-BR"

def set_user_language(user_id: int, lang: str):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("UPDATE users SET language = ? WHERE user_id = ?", (lang, user_id))
        conn.commit()
        conn.close()
    except Exception as e:
        logging.error(f"Erro ao salvar idioma do usuário: {e}")

def add_balance(user_id: int, amount: float):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
    cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.commit()
    conn.close()
    return row[0] if row else amount

def deduct_balance(user_id: int, amount: float):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("UPDATE users SET balance = MAX(0.0, balance - ?), total_spent = total_spent + ?, orders_count = orders_count + 1 WHERE user_id = ?", (amount, amount, user_id))
    conn.commit()
    conn.close()

def get_stats():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*), SUM(balance) FROM users")
    total_users, total_balance = cur.fetchone()
    cur.execute("SELECT COUNT(*), SUM(price) FROM orders WHERE status = 'COMPLETED'")
    total_orders, total_revenue = cur.fetchone()
    cur.execute("SELECT COUNT(DISTINCT user_id) FROM orders")
    unique_buyers = cur.fetchone()[0]
    conn.close()
    return {
        "users": total_users or 0,
        "balance": total_balance or 0.0,
        "orders": total_orders or 0,
        "revenue": total_revenue or 0.0,
        "unique_buyers": unique_buyers or 0
    }

def anonymize_user(user_id: int, username: str = None, full_name: str = None) -> str:
    if username:
        if len(username) > 4:
            return f"@{username[:2]}***{username[-2:]}"
        return f"@{username}"
    sid = str(user_id)
    return f"Cliente ***{sid[-4:]}"

async def post_to_feed(text: str, alert_type: str = "general"):
    if alert_type == "recharge" and get_setting("alert_recharges", "1") != "1":
        return
    if alert_type == "new_user" and get_setting("alert_new_users", "1") != "1":
        return
    if alert_type == "sale" and get_setting("alert_sales", "1") != "1":
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Acessar Bot Oficial", url=f"https://t.me/{BOT_USERNAME}")]
    ])
    try:
        await bot.send_message(chat_id=f"@{CHANNEL_USERNAME}", text=text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logging.error(f"Erro ao postar no feed do canal: {e}")

# FSM States
class AdminStates(StatesGroup):
    waiting_add_balance = State()
    waiting_sub_balance = State()
    waiting_announcement = State()
    waiting_broadcast = State()
    waiting_edit_item = State()
    waiting_margin_pct = State()
    waiting_pushinpay_token = State()
    waiting_oasyfy_keys = State()
    waiting_binance_keys = State()
    waiting_mercadopago_token = State()
    waiting_min_amount = State()

class TopUpState(StatesGroup):
    waiting_amount = State()

class SearchState(StatesGroup):
    waiting_query = State()

bot = Bot(token=TOKEN)
dp = Dispatcher()

# --- KEYBOARDS COM SISTEMA VISUAL DE CORES & BACKGROUNDS SOTA ---

def format_stock_badge(stock: int) -> tuple[str, str]:
    """Retorna (emoji_cor, texto_badge) para o layout de cores dos botões"""
    if stock > 10:
        if stock >= 1_000_000:
            s_str = f"{stock // 1_000_000}M"
        elif stock >= 10_000:
            s_str = f"{stock // 1_000}k"
        elif stock >= 1_000:
            s_str = f"{stock / 1_000:.1f}k".replace(".0k", "k")
        else:
            s_str = f"{stock}"
        return "🟢", f"({s_str})"
    elif 1 <= stock <= 10:
        return "🟡", f"({stock})"
    else:
        return "🔴", "(Esg)"

def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    u_lang = get_user_language(user_id)
    if u_lang == "en-US":
        rows = [
            [
                InlineKeyboardButton(text="🛍️ Number Store", callback_data="shop", style="success"),
                InlineKeyboardButton(text="💰 My Wallet", callback_data="balance", style="primary")
            ],
            [
                InlineKeyboardButton(text="🌐 Access Web Store", url=WEBSITE_URL),
                InlineKeyboardButton(text="🔑 Licenses & Key", url="https://t.me/BrazilKeyStoreBot")
            ],
            [
                InlineKeyboardButton(text="👤 My Profile", callback_data="profile"),
                InlineKeyboardButton(text="📜 Rules & Terms", callback_data="rules")
            ],
            [
                InlineKeyboardButton(text="💬 Official Support", url=f"https://t.me/{SUPPORT_BOT_USERNAME}", style="danger"),
                InlineKeyboardButton(text="📢 Official Channel", url=f"https://t.me/{CHANNEL_USERNAME}")
            ]
        ]
        if user_id == ADMIN_ID:
            rows.append([InlineKeyboardButton(text="🎛️ Admin Panel SOTA", callback_data="admin_panel")])
        rows.append([InlineKeyboardButton(text="🌐 Language: 🇺🇸 English (US)", callback_data="toggle_lang")])
    else:
        rows = [
            [
                InlineKeyboardButton(text="🛍️ Loja de Números", callback_data="shop", style="success"),
                InlineKeyboardButton(text="💰 Minha Carteira", callback_data="balance", style="primary")
            ],
            [
                InlineKeyboardButton(text="🌐 Acessar Loja Web", url=WEBSITE_URL),
                InlineKeyboardButton(text="🔑 Licenças & Key", url="https://t.me/BrazilKeyStoreBot")
            ],
            [
                InlineKeyboardButton(text="👤 Meu Perfil", callback_data="profile"),
                InlineKeyboardButton(text="📜 Regras & Termos", callback_data="rules")
            ],
            [
                InlineKeyboardButton(text="💬 Suporte Oficial", url=f"https://t.me/{SUPPORT_BOT_USERNAME}", style="danger"),
                InlineKeyboardButton(text="📢 Canal Oficial", url=f"https://t.me/{CHANNEL_USERNAME}")
            ]
        ]
        if user_id == ADMIN_ID:
            rows.append([InlineKeyboardButton(text="🎛️ Painel Admin SOTA", callback_data="admin_panel")])
        rows.append([InlineKeyboardButton(text="🌐 Idioma: 🇧🇷 Português (Brasil)", callback_data="toggle_lang")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def persistent_menu_kb(user_id: int) -> ReplyKeyboardMarkup:
    """Retorna o teclado fixado permanentemente no rodapé da conversa (is_persistent=True)."""
    u_lang = get_user_language(user_id)
    web_btn_kw = {"web_app": WebAppInfo(url=WEBSITE_URL)} if WEBSITE_URL.startswith("https://") else {}
    if u_lang == "en-US":
        keyboard = [
            [KeyboardButton(text="🛍️ Number Store"), KeyboardButton(text="💰 My Wallet")],
            [KeyboardButton(text="🌐 Access Web Store", **web_btn_kw), KeyboardButton(text="🔑 Licenses & Key")],
            [KeyboardButton(text="👤 My Profile"), KeyboardButton(text="💬 Official Support")],
            [KeyboardButton(text="📜 Rules & Terms"), KeyboardButton(text="📢 Official Channel")]
        ]
        placeholder = "Choose an option in the menu below..."
    else:
        keyboard = [
            [KeyboardButton(text="🛍️ Loja de Números"), KeyboardButton(text="💰 Minha Carteira")],
            [KeyboardButton(text="🌐 Acessar Loja Web", **web_btn_kw), KeyboardButton(text="🔑 Licenças & Key")],
            [KeyboardButton(text="👤 Meu Perfil"), KeyboardButton(text="💬 Suporte Oficial")],
            [KeyboardButton(text="📜 Regras & Termos"), KeyboardButton(text="📢 Canal Oficial")]
        ]
        placeholder = "Escolha uma opção no menu abaixo..."

    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        is_persistent=True,
        one_time_keyboard=False,
        input_field_placeholder=placeholder
    )


def balance_kb() -> InlineKeyboardMarkup:
    """Teclado inline reutilizável de recarga da carteira."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🟢 R$ 5,00", callback_data="topup:5"),
            InlineKeyboardButton(text="🔵 R$ 10,00", callback_data="topup:10"),
            InlineKeyboardButton(text="🟣 R$ 20,00", callback_data="topup:20")
        ],
        [
            InlineKeyboardButton(text="🟠 R$ 50,00", callback_data="topup:50"),
            InlineKeyboardButton(text="💎 R$ 100,00", callback_data="topup:100"),
            InlineKeyboardButton(text="✏️ Outro Valor", callback_data="topup_custom")
        ],
        [InlineKeyboardButton(text="« Voltar ao Menu", callback_data="back_to_menu")]
    ])

def shop_kb() -> InlineKeyboardMarkup:
    def get_svc_info(code: str, default_usd: float) -> tuple[float, str]:
        info = BRAZIL_SERVICES.get(code, {})
        cost = info.get("cost_usd", default_usd)
        stock = info.get("stock", 0)
        if stock >= 1_000_000:
            st_str = f"{stock // 1_000_000}M"
        elif stock >= 10_000:
            st_str = f"{stock // 1_000}k"
        elif stock > 0:
            st_str = f"{stock}"
        else:
            st_str = "Esg"
        return cost, st_str

    c_tg, st_tg = get_svc_info("telegram", 0.68)
    p_tg = calculate_service_price("telegram", c_tg)

    c_ig, st_ig = get_svc_info("instagram", 0.0915)
    p_ig = calculate_service_price("instagram", c_ig)

    c_sh, st_sh = get_svc_info("shopee", 0.10)
    p_sh = calculate_service_price("shopee", c_sh)

    c_ub, st_ub = get_svc_info("uber", 0.1603)
    p_ub = calculate_service_price("uber", c_ub)

    c_tt, st_tt = get_svc_info("tiktok", 0.1134)
    p_tt = calculate_service_price("tiktok", c_tt)

    c_ai, st_ai = get_svc_info("openai", 0.11)
    p_ai = calculate_service_price("openai", c_ai)

    c_go, st_go = get_svc_info("google", 0.20)
    p_go = calculate_service_price("google", c_go)

    c_ml, st_ml = get_svc_info("mercado", 0.03)
    p_ml = calculate_service_price("mercado", c_ml)

    c_pc, st_pc = get_svc_info("picpay", 0.04)
    p_pc = calculate_service_price("picpay", c_pc)

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💬 WhatsApp Mundial ({len(WHATSAPP_COUNTRIES)} Países) »", callback_data="shop_whatsapp:0", style="success")],
        [InlineKeyboardButton(text=f"✈️ Telegram Brasil · R$ {p_tg:.2f} ({st_tg})", callback_data=f"buy:telegram:{p_tg:.2f}", style="success")],
        [InlineKeyboardButton(text=f"📸 Instagram Brasil · R$ {p_ig:.2f} ({st_ig})", callback_data=f"buy:instagram:{p_ig:.2f}", style="success")],
        [InlineKeyboardButton(text=f"🛍️ Shopee Brasil · R$ {p_sh:.2f} ({st_sh})", callback_data=f"buy:shopee:{p_sh:.2f}", style="success")],
        [InlineKeyboardButton(text=f"🚗 Uber & 99 App · R$ {p_ub:.2f} ({st_ub})", callback_data=f"buy:uber:{p_ub:.2f}", style="success")],
        [InlineKeyboardButton(text=f"🎵 TikTok & Kwai · R$ {p_tt:.2f} ({st_tt})", callback_data=f"buy:tiktok:{p_tt:.2f}", style="success")],
        [InlineKeyboardButton(text=f"🤖 OpenAI / ChatGPT · R$ {p_ai:.2f} ({st_ai})", callback_data=f"buy:openai:{p_ai:.2f}", style="success")],
        [InlineKeyboardButton(text=f"🔍 Google & Gmail · R$ {p_go:.2f} ({st_go})", callback_data=f"buy:google:{p_go:.2f}", style="success")],
        [InlineKeyboardButton(text=f"💳 Mercado Livre · R$ {p_ml:.2f} ({st_ml})", callback_data=f"buy:mercado:{p_ml:.2f}", style="success")],
        [InlineKeyboardButton(text=f"🏦 PicPay & Bancos · R$ {p_pc:.2f} ({st_pc})", callback_data=f"buy:picpay:{p_pc:.2f}", style="success")],
        [InlineKeyboardButton(text="🔍 ⚡ Pesquisar Serviço Instantâneo", callback_data="search_service")],
        [InlineKeyboardButton(text=f"📦 🌐 Mais Serviços ({len(ALL_SERVICES_CATALOG)} Apps) »", callback_data="more_services:0", style="primary")],
        [
            InlineKeyboardButton(text="« Voltar", callback_data="back_to_menu", style="danger"),
            InlineKeyboardButton(text="🔄 Atualizar", callback_data="shop")
        ]
    ])

def whatsapp_countries_kb(page: int = 0, per_page: int = 6) -> InlineKeyboardMarkup:
    total_countries = len(WHATSAPP_COUNTRIES)
    total_pages = (total_countries + per_page - 1) // per_page
    page = max(0, min(page, total_pages - 1))

    start_idx = page * per_page
    end_idx = min(start_idx + per_page, total_countries)
    page_countries = WHATSAPP_COUNTRIES[start_idx:end_idx]

    rows = []
    for c in page_countries:
        price = calculate_wa_country_price(c)
        stock = c.get("stock", 0)
        if stock > 10:
            btn_style = "success"  # Fundo VERDE nativo
            if stock >= 1_000_000:
                s_str = f"{stock // 1_000_000}M"
            elif stock >= 10_000:
                s_str = f"{stock // 1_000}k"
            elif stock >= 1_000:
                s_str = f"{stock / 1_000:.1f}k".replace(".0k", "k")
            else:
                s_str = f"{stock}"
            badge = f"({s_str})"
        elif 1 <= stock <= 10:
            btn_style = None  # Estoque acabando
            badge = f"({stock})"
        else:
            btn_style = "danger"  # Fundo VERMELHO nativo (Esgotado)
            badge = "(Esg)"

        btn_text = f"{c['flag']} {c['name'][:14]} · R$ {price:.2f} {badge}"
        rows.append([InlineKeyboardButton(text=btn_text, callback_data=f"buy_wa:{c['code']}:{price:.2f}", style=btn_style)])

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀️ Anterior", callback_data=f"shop_whatsapp:{page - 1}"))
    nav_row.append(InlineKeyboardButton(text=f"📄 {page + 1}/{total_pages}", callback_data="dummy_page"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="Próximo ▶️", callback_data=f"shop_whatsapp:{page + 1}"))

    rows.append(nav_row)
    rows.append([InlineKeyboardButton(text="« Voltar para Loja", callback_data="shop", style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def more_services_kb(page: int = 0, per_page: int = 6) -> InlineKeyboardMarkup:
    total_services = len(ALL_SERVICES_CATALOG)
    total_pages = (total_services + per_page - 1) // per_page
    page = max(0, min(page, total_pages - 1))

    start_idx = page * per_page
    end_idx = min(start_idx + per_page, total_services)
    page_services = ALL_SERVICES_CATALOG[start_idx:end_idx]

    rows = []
    for s in page_services:
        pr = calculate_service_price(s["code"], s.get("cost_usd", s.get("cost_rub", 0.05)))
        stock = s.get("stock", s.get("qty", 0))
        if stock > 10:
            btn_style = "success"  # Fundo VERDE nativo
            if stock >= 1_000_000:
                s_str = f"{stock // 1_000_000}M"
            elif stock >= 10_000:
                s_str = f"{stock // 1_000}k"
            elif stock >= 1_000:
                s_str = f"{stock / 1_000:.1f}k".replace(".0k", "k")
            else:
                s_str = f"{stock}"
            badge = f"({s_str})"
        elif 1 <= stock <= 10:
            btn_style = None  # Estoque acabando
            badge = f"({stock})"
        else:
            btn_style = "danger"  # Fundo VERMELHO nativo (Esgotado)
            badge = "(Esg)"

        btn_text = f"{s.get('icon', '📱')} {s['name'][:14]} · R$ {pr:.2f} {badge}"
        rows.append([InlineKeyboardButton(text=btn_text, callback_data=f"buy:{s['code']}:{pr:.2f}", style=btn_style)])

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀️ Anterior", callback_data=f"more_services:{page - 1}"))
    nav_row.append(InlineKeyboardButton(text=f"📄 {page + 1}/{total_pages}", callback_data="dummy_page"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="Próximo ▶️", callback_data=f"more_services:{page + 1}"))

    rows.append(nav_row)
    rows.append([
        InlineKeyboardButton(text="🔍 Pesquisar", callback_data="search_service"),
        InlineKeyboardButton(text="« Voltar à Loja", callback_data="shop", style="danger")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def payment_options_kb(service_type: str, item_id: str, price: float, user_balance: float) -> InlineKeyboardMarkup:
    rows = []
    # 1. Opção Saldo em Conta (Fundo Verde style="success")
    rows.append([InlineKeyboardButton(text=f"💰 Saldo em Carteira (R$ {user_balance:.2f})", callback_data=f"pay_order:balance:{service_type}:{item_id}:{price:.2f}", style="success")])

    # 2. Gateways Ativos (Fundo Azul style="primary")
    if get_setting("gateway_pushinpay_active", "1") == "1":
        rows.append([InlineKeyboardButton(text="💠 PIX Instantâneo (PushinPay)", callback_data=f"pay_order:pushinpay:{service_type}:{item_id}:{price:.2f}", style="primary")])
    if get_setting("gateway_oasyfy_active", "0") == "1":
        rows.append([InlineKeyboardButton(text="⚡ PIX Instantâneo (Oasyfy)", callback_data=f"pay_order:oasyfy:{service_type}:{item_id}:{price:.2f}", style="primary")])
    if get_setting("gateway_mercadopago_active", "0") == "1":
        rows.append([InlineKeyboardButton(text="💳 PIX Mercado Pago", callback_data=f"pay_order:mercadopago:{service_type}:{item_id}:{price:.2f}", style="primary")])
    if get_setting("gateway_binance_active", "0") == "1":
        rows.append([InlineKeyboardButton(text="💎 Binance Pay (USDT)", callback_data=f"pay_order:binance:{service_type}:{item_id}:{price:.2f}", style="primary")])

    back_cb = "shop_whatsapp:0" if service_type == "whatsapp" else "shop"
    rows.append([InlineKeyboardButton(text="« Voltar", callback_data=back_cb, style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💰 🔄 Atualizar Saldo Fornecedor", callback_data="adm_refresh_supplier_balance")
        ],
        [
            InlineKeyboardButton(text="🟢 💰 Adicionar Saldo", callback_data="adm_add_balance"),
            InlineKeyboardButton(text="🔴 💸 Remover Saldo", callback_data="adm_sub_balance")
        ],
        [
            InlineKeyboardButton(text="🔵 👥 Usuários Cadastrados", callback_data="adm_list_users"),
            InlineKeyboardButton(text="🟣 📊 Relatório de Vendas", callback_data="adm_list_buyers")
        ],
        [
            InlineKeyboardButton(text="⚙️ 🛠️ Margem Global %", callback_data="adm_set_margin_pct"),
            InlineKeyboardButton(text="✏️ 🏷️ Alterar Preço 1 Item", callback_data="adm_edit_one")
        ],
        [
            InlineKeyboardButton(text="5️⃣ ⚡ +500% Direto", callback_data="adm_plus_500_direct"),
            InlineKeyboardButton(text="💵 💲 +500% USD", callback_data="adm_plus_500_usd")
        ],
        [
            InlineKeyboardButton(text="🔄 🏷️ Restaurar Preço Fornecedor (Custo + Taxas)", callback_data="adm_reset_supplier_price")
        ],
        [
            InlineKeyboardButton(text="💳 💠 Gateways de Pagamento", callback_data="adm_gateways_menu"),
            InlineKeyboardButton(text="🔔 📡 Notificações do Canal", callback_data="adm_alerts_menu")
        ],
        [
            InlineKeyboardButton(text="📢 📨 Transmissão em Massa", callback_data="adm_broadcast"),
            InlineKeyboardButton(text="📢 📢 Postar no Canal", callback_data="adm_announcement")
        ],
        [
            InlineKeyboardButton(text="🤖 📢 Agente Divulgação IA (Eden AI)", callback_data="adm_marketing_agent")
        ],
        [
            InlineKeyboardButton(text="🔄 🌐 Sincronizar & Saldo 5sim", callback_data="adm_sync_api")
        ],
        [InlineKeyboardButton(text="⬅️ 🏠 Voltar ao Menu Principal", callback_data="back_to_menu")]
    ])

def admin_gateways_kb() -> InlineKeyboardMarkup:
    p_act = "🟩 ATIVO" if get_setting("gateway_pushinpay_active", "1") == "1" else "⚪ INATIVO"
    o_act = "🟩 ATIVO" if get_setting("gateway_oasyfy_active", "1") == "1" else "⚪ INATIVO"
    m_act = "🟩 ATIVO" if get_setting("gateway_mercadopago_active", "1") == "1" else "⚪ INATIVO"
    b_act = "🟩 ATIVO" if get_setting("gateway_binance_active", "1") == "1" else "⚪ INATIVO"

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"PushinPay PIX · {p_act}", callback_data="adm_toggle_gw:pushinpay")],
        [InlineKeyboardButton(text=f"Oasyfy PIX · {o_act}", callback_data="adm_toggle_gw:oasyfy")],
        [InlineKeyboardButton(text=f"Mercado Pago PIX · {m_act}", callback_data="adm_toggle_gw:mercadopago")],
        [InlineKeyboardButton(text=f"Binance Pay USDT · {b_act}", callback_data="adm_toggle_gw:binance")],
        [
            InlineKeyboardButton(text="✏️ Chaves PushinPay", callback_data="adm_cfg_pushinpay"),
            InlineKeyboardButton(text="✏️ Chaves Oasyfy", callback_data="adm_cfg_oasyfy")
        ],
        [
            InlineKeyboardButton(text="✏️ Chaves Mercado Pago", callback_data="adm_cfg_mercadopago"),
            InlineKeyboardButton(text="✏️ Chaves Binance", callback_data="adm_cfg_binance")
        ],
        [InlineKeyboardButton(text="💰 Valor Mínimo Recarga", callback_data="adm_cfg_min_amount")],
        [InlineKeyboardButton(text="⬅️ Voltar ao Painel Admin", callback_data="admin_panel")]
    ])

def admin_alerts_kb() -> InlineKeyboardMarkup:
    a_rec = "🟩 ATIVADO" if get_setting("alert_recharges", "1") == "1" else "⚪ DESATIVADO"
    a_usr = "🟩 ATIVADO" if get_setting("alert_new_users", "1") == "1" else "⚪ DESATIVADO"
    a_sal = "🟩 ATIVADO" if get_setting("alert_sales", "1") == "1" else "⚪ DESATIVADO"

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Alertas de Recarga · {a_rec}", callback_data="adm_toggle_alert:recharges")],
        [InlineKeyboardButton(text=f"Alertas de Novo Cliente · {a_usr}", callback_data="adm_toggle_alert:new_users")],
        [InlineKeyboardButton(text=f"Alertas de Compras · {a_sal}", callback_data="adm_toggle_alert:sales")],
        [InlineKeyboardButton(text="⬅️ Voltar ao Painel Admin", callback_data="admin_panel")]
    ])

def payment_choice_kb(amount: float) -> InlineKeyboardMarkup:
    rows = []
    if get_setting("gateway_pushinpay_active", "1") == "1":
        rows.append([InlineKeyboardButton(text="🟦 💠 PIX Instantâneo (PushinPay)", callback_data=f"topup_api:pix:{amount}")])
    elif get_setting("gateway_oasyfy_active", "1") == "1":
        rows.append([InlineKeyboardButton(text="🟪 💠 PIX Instantâneo (Oasyfy)", callback_data=f"topup_api:pix:{amount}")])

    if get_setting("gateway_binance_active", "1") == "1":
        rows.append([InlineKeyboardButton(text="🟨 💎 Binance Pay (USDT Cripto)", callback_data=f"topup_api:binance:{amount}")])

    rows.append([InlineKeyboardButton(text="⬅️ Escolher Outro Valor", callback_data="balance")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# --- HANDLERS PRINCIPAIS ---

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    user_info, is_new = get_user_or_create(message.from_user.id, message.from_user.username or "")
    first_name = message.from_user.first_name or "Cliente"
    u_lang = get_user_language(message.from_user.id)

    if u_lang == "en-US":
        welcome_text = (
            f"🇺🇸 Hello, <b>{first_name}</b>! Welcome to <b>Brazil SmS Bot</b>.\n\n"
            f"💰 <b>Your Wallet Balance:</b> R$ {user_info[1]:.2f}\n\n"
            "⚡ <b>Instant Automated Delivery:</b>\n"
            "Select a service below to activate your virtual number via PIX or Balance:\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        )
    else:
        welcome_text = (
            f"🇧🇷 Olá, <b>{first_name}</b>! Bem-vindo ao <b>Brazil SmS Bot</b>.\n\n"
            f"💰 <b>Seu Saldo em Carteira:</b> R$ {user_info[1]:.2f}\n\n"
            "⚡ <b>Entrega Automática Imediata:</b>\n"
            "Escolha abaixo o serviço desejado para ativar seu número via PIX ou Saldo:\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        )
    # 1. Fixar permanentemente o teclado no rodapé da conversa
    pinned_hint = (
        "⛩️ <b>Menu Principal Fixado:</b> Os botões de navegação rápida estão fixados no rodapé da conversa abaixo para você acessar a qualquer momento."
        if u_lang != "en-US"
        else "⛩️ <b>Main Menu Pinned:</b> Quick navigation buttons are pinned at the bottom of your conversation below for instant access."
    )
    await message.answer(pinned_hint, parse_mode="HTML", reply_markup=persistent_menu_kb(message.from_user.id))

    # 2. Enviar o painel visual interativo com os botões da loja
    await message.answer(welcome_text, parse_mode="HTML", reply_markup=main_menu_kb(message.from_user.id))

    if is_new:
        user_label = anonymize_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
        new_user_feed = (
            "👋 <b>NOVO CLIENTE NA LOJA!</b>\n\n"
            f"👤 <b>Usuário:</b> {user_label}\n"
            "🎉 Seja muito bem-vindo à <b>Brazil SmS Store</b>!\n\n"
            f"<i>Ativações de números virtuais com entrega imediata para WhatsApp ({len(WHATSAPP_COUNTRIES)} países) e +1.300 serviços!</i>"
        )
        asyncio.create_task(post_to_feed(new_user_feed, alert_type="new_user"))

@dp.callback_query(F.data == "back_to_menu")
async def cb_back_to_menu(query: CallbackQuery, state: FSMContext):
    await state.clear()
    u, _ = get_user_or_create(query.from_user.id)
    first_name = query.from_user.first_name or "Cliente"
    u_lang = get_user_language(query.from_user.id)

    if u_lang == "en-US":
        welcome_text = (
            f"🇺🇸 Hello, <b>{first_name}</b>! Welcome to <b>Brazil SmS Bot</b>.\n\n"
            f"💰 <b>Your Wallet Balance:</b> R$ {u[1]:.2f}\n\n"
            "⚡ <b>Instant Automated Delivery:</b>\n"
            "Select a service below to activate your virtual number via PIX or Balance:\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        )
    else:
        welcome_text = (
            f"🇧🇷 Olá, <b>{first_name}</b>! Bem-vindo ao <b>Brazil SmS Bot</b>.\n\n"
            f"💰 <b>Seu Saldo em Carteira:</b> R$ {u[1]:.2f}\n\n"
            "⚡ <b>Entrega Automática Imediata:</b>\n"
            "Escolha abaixo o serviço desejado para ativar seu número via PIX ou Saldo:\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        )
    await query.message.edit_text(welcome_text, parse_mode="HTML", reply_markup=main_menu_kb(query.from_user.id))
    await query.answer()

@dp.callback_query(F.data == "toggle_lang")
async def cb_toggle_lang(query: CallbackQuery, state: FSMContext):
    curr = get_user_language(query.from_user.id)
    new_lang = "en-US" if curr == "pt-BR" else "pt-BR"
    set_user_language(query.from_user.id, new_lang)
    if new_lang == "en-US":
        await query.answer("Language changed to English (US)! 🇺🇸", show_alert=True)
        await query.message.answer("🌐 Language updated to English (US).", reply_markup=persistent_menu_kb(query.from_user.id))
    else:
        await query.answer("Idioma alterado para Português (Brasil)! 🇧🇷", show_alert=True)
        await query.message.answer("🌐 Idioma atualizado para Português (Brasil).", reply_markup=persistent_menu_kb(query.from_user.id))
    await cb_back_to_menu(query, state)

# --- HANDLERS DO MENU FIXADO NA CONVERSA (PERSISTENT KEYBOARD) ---

@dp.message(F.text.in_(["🛍️ Loja de Números", "🛍️ Number Store", "/loja", "/shop", "loja", "Loja"]), StateFilter("*"))
async def msg_shop_fixed(message: types.Message, state: FSMContext = None):
    if state: await state.clear()
    u_lang = get_user_language(message.from_user.id)
    title = (
        "🛍️ <b>Catálogo de Serviços Disponíveis — Brazil SmS Store</b>\n\nSelecione um serviço para receber SMS com entrega instantânea:"
        if u_lang != "en-US"
        else "🛍️ <b>Available Services Catalog — Brazil SmS Store</b>\n\nSelect a service to receive SMS with instant delivery:"
    )
    await message.answer(title, parse_mode="HTML", reply_markup=shop_kb())

@dp.message(F.text.in_(["💰 Minha Carteira", "💰 My Wallet", "/saldo", "/carteira", "/balance", "saldo", "Saldo"]), StateFilter("*"))
async def msg_wallet_fixed(message: types.Message, state: FSMContext = None):
    if state: await state.clear()
    get_user_or_create(message.from_user.id, message.from_user.username or "")
    u = get_user_profile_data(message.from_user.id)
    u_lang = get_user_language(message.from_user.id)
    title = (
        "💰 <b>Sua Carteira — Brazil SmS Store</b>\n\n"
        f"💵 <b>Saldo Disponível:</b> <code>R$ {u[1]:.2f}</code>\n"
        f"📦 <b>Ativações Realizadas:</b> <code>{u[3]} compras</code>\n"
        f"💳 <b>Total Investido:</b> <code>R$ {u[2]:.2f}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "<i>Escolha um valor abaixo para recarregar instantaneamente via PIX ou Cripto:</i>"
        if u_lang != "en-US"
        else
        "💰 <b>Your Wallet — Brazil SmS Store</b>\n\n"
        f"💵 <b>Available Balance:</b> <code>R$ {u[1]:.2f}</code>\n"
        f"📦 <b>Completed Activations:</b> <code>{u[3]} orders</code>\n"
        f"💳 <b>Total Spent:</b> <code>R$ {u[2]:.2f}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "<i>Choose an amount below to top up instantly via PIX or Crypto:</i>"
    )
    await message.answer(title, parse_mode="HTML", reply_markup=balance_kb())

@dp.message(F.text.in_(["🌐 Acessar Loja Web", "🌐 Access Web Store"]), StateFilter("*"))
async def msg_webstore_fixed(message: types.Message, state: FSMContext = None):
    if state: await state.clear()
    await cmd_site(message)

@dp.message(F.text.in_(["🔑 Licenças & Key", "🔑 Licenses & Key"]), StateFilter("*"))
async def msg_licenses_fixed(message: types.Message, state: FSMContext = None):
    if state: await state.clear()
    u_lang = get_user_language(message.from_user.id)
    title = (
        "🔑 <b>Loja de Licenças & Keys Digitais — Brazil Key</b>\n\n"
        "Ativações oficiais para Windows, Office, Antivírus, VPNs e Streaming:\n\n"
        "👉 Clique no botão abaixo para acessar o bot oficial de chaves digitais!"
        if u_lang != "en-US"
        else
        "🔑 <b>Digital Licenses & Keys Store — Brazil Key</b>\n\n"
        "Official activations for Windows, Office, Antivirus, VPNs & Streaming:\n\n"
        "👉 Click the button below to access our official digital keys bot!"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔑 Acessar @BrazilKeyStoreBot", url="https://t.me/BrazilKeyStoreBot")]
    ])
    await message.answer(title, parse_mode="HTML", reply_markup=kb)

@dp.message(F.text.in_(["👤 Meu Perfil", "👤 My Profile", "/perfil", "perfil", "Perfil"]), StateFilter("*"))
async def msg_profile_fixed(message: types.Message, state: FSMContext = None):
    if state: await state.clear()
    get_user_or_create(message.from_user.id, message.from_user.username or "")
    u = get_user_profile_data(message.from_user.id)
    u_lang = get_user_language(message.from_user.id)
    created_fmt = "Recente"
    try:
        if u[4]:
            dt = datetime.fromisoformat(u[4])
            created_fmt = dt.strftime("%d/%m/%Y às %H:%M")
    except Exception:
        pass

    title = (
        "👤 <b>Perfil do Cliente — Brazil SmS Store</b>\n\n"
        f"🆔 <b>Seu ID Telegram:</b> <code>{u[0]}</code>\n"
        f"👤 <b>Usuário:</b> @{message.from_user.username or 'Sem username'}\n"
        f"💰 <b>Saldo em Conta:</b> <code>R$ {u[1]:.2f}</code>\n"
        f"📦 <b>Total de Compras:</b> <code>{u[3]} pedidos</code>\n"
        f"💵 <b>Total Recarregado:</b> <code>R$ {u[2]:.2f}</code>\n"
        f"📅 <b>Membro desde:</b> <code>{created_fmt}</code>\n"
        f"🌐 <b>Idioma do Bot:</b> <code>{u_lang}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
        if u_lang != "en-US"
        else
        "👤 <b>Customer Profile — Brazil SmS Store</b>\n\n"
        f"🆔 <b>Your Telegram ID:</b> <code>{u[0]}</code>\n"
        f"👤 <b>Username:</b> @{message.from_user.username or 'No username'}\n"
        f"💰 <b>Wallet Balance:</b> <code>R$ {u[1]:.2f}</code>\n"
        f"📦 <b>Total Orders:</b> <code>{u[3]} orders</code>\n"
        f"💵 <b>Total Top-up:</b> <code>R$ {u[2]:.2f}</code>\n"
        f"📅 <b>Member Since:</b> <code>{created_fmt}</code>\n"
        f"🌐 <b>Bot Language:</b> <code>{u_lang}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await message.answer(title, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Voltar", callback_data="back_to_menu")]
    ]))

@dp.message(F.text.in_(["💬 Suporte Oficial", "💬 Official Support", "/suporte", "suporte", "Suporte"]), StateFilter("*"))
async def msg_support_fixed(message: types.Message, state: FSMContext = None):
    if state: await state.clear()
    u_lang = get_user_language(message.from_user.id)
    title = (
        "💬 <b>Central de Suporte Oficial com Inteligência Artificial</b>\n\n"
        "Precisa de ajuda com saldo, ativações ou dúvidas?\n"
        "Nosso atendente com IA está disponível 24h por dia para te responder na hora!\n\n"
        f"👉 <b>Atendente IA:</b> @{SUPPORT_BOT_USERNAME}"
        if u_lang != "en-US"
        else
        "💬 <b>Official AI Support Center</b>\n\n"
        "Need help with balance, activations or general questions?\n"
        "Our AI agent is available 24/7 to assist you instantly!\n\n"
        f"👉 <b>AI Agent:</b> @{SUPPORT_BOT_USERNAME}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💬 Falar com Suporte Agora", url=f"https://t.me/{SUPPORT_BOT_USERNAME}")]
    ])
    await message.answer(title, parse_mode="HTML", reply_markup=kb)

@dp.message(F.text.in_(["📜 Regras & Termos", "📜 Rules & Terms", "/regras", "/rules"]), StateFilter("*"))
async def msg_rules_fixed(message: types.Message, state: FSMContext = None):
    if state: await state.clear()
    u_lang = get_user_language(message.from_user.id)
    txt = (
        "📜 <b>Regras e Termos de Uso — Brazil SmS</b>\n\n"
        "1. Todos os números virtuais são entregues instantaneamente de forma automatizada.\n"
        "2. Caso o SMS não chegue no tempo determinado, você pode cancelar a ordem e seu saldo é devolvido na íntegra de forma 100% automática.\n"
        "3. É estritamente proibido o uso dos números para atividades ilícitas.\n"
        "4. Pagamentos via PIX possuem liberação imediata em menos de 5 segundos."
        if u_lang != "en-US"
        else
        "📜 <b>Rules & Terms of Use — Brazil SmS</b>\n\n"
        "1. All virtual numbers are delivered instantly and automatically.\n"
        "2. If SMS does not arrive within the timeout, you can cancel the order and your balance will be 100% refunded.\n"
        "3. Using numbers for illegal activities is strictly prohibited.\n"
        "4. PIX and Crypto payments are processed automatically in seconds."
    )
    await message.answer(txt, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Voltar", callback_data="back_to_menu")]
    ]))

@dp.message(F.text.in_(["📢 Canal Oficial", "📢 Official Channel", "/canal", "/channel"]), StateFilter("*"))
async def msg_channel_fixed(message: types.Message, state: FSMContext = None):
    if state: await state.clear()
    u_lang = get_user_language(message.from_user.id)
    title = (
        "📢 <b>Canal Oficial de Alertas & Novidades — Brazil SmS</b>\n\n"
        "Fique por dentro de reposições de estoque, promoções exclusivas e cupons de recarga!\n\n"
        f"👉 <b>Canal Oficial:</b> @{CHANNEL_USERNAME}"
        if u_lang != "en-US"
        else
        "📢 <b>Official Alerts & News Channel — Brazil SmS</b>\n\n"
        "Stay updated on stock restocks, exclusive promos, and top-up discounts!\n\n"
        f"👉 <b>Official Channel:</b> @{CHANNEL_USERNAME}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Entrar no Canal Oficial", url=f"https://t.me/{CHANNEL_USERNAME}")]
    ])
    await message.answer(title, parse_mode="HTML", reply_markup=kb)

# Website e App Oficial do Brazil SmS

@dp.message(F.text.in_(["/site", "/app", "/website"]))
async def cmd_site(message: types.Message):
    u_lang = get_user_language(message.from_user.id)
    if u_lang == "en-US":
        text = (
            "🌐 <b>Official Website & Web App — Brazil SmS</b>\n\n"
            "<i>Access our complete catalog of virtual numbers directly in your browser or install the App on your device!</i>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <b>Website Features:</b>\n"
            f"• 💬 <b>WhatsApp Worldwide:</b> {len(WHATSAPP_COUNTRIES)} countries with live stock & prices\n"
            f"• 📱 <b>Popular Apps:</b> {len(BRAZIL_SERVICES)} services with instant search bar\n"
            "• 📲 <b>One-Tap PWA Install:</b> Install directly to your Home Screen!\n\n"
            f"🔗 <b>Access Link:</b>\n{WEBSITE_URL}\n\n"
            "👇 <i>Tap below to view how to install the App or return:</i>"
        )
        kb_rows = []
        if WEBSITE_URL.startswith("https://") or (WEBSITE_URL.startswith("http://") and "localhost" not in WEBSITE_URL):
            kb_rows.append([InlineKeyboardButton(text="🌐 Open Web App", url=WEBSITE_URL)])
        kb_rows.append([InlineKeyboardButton(text="📲 How to Install App", callback_data="help_install_pwa")])
        kb_rows.append([InlineKeyboardButton(text="⬅️ Back to Menu", callback_data="back_to_menu")])
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    else:
        text = (
            "🌐 <b>Website Oficial & Aplicativo — Brazil SmS</b>\n\n"
            "<i>Acesse todo o nosso catálogo de números virtuais direto no navegador ou instale o App no seu celular/computador!</i>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <b>Recursos do Website:</b>\n"
            f"• 💬 <b>WhatsApp Mundial:</b> {len(WHATSAPP_COUNTRIES)} países com estoque e preços ao vivo\n"
            f"• 📱 <b>Serviços no Brasil:</b> {len(BRAZIL_SERVICES)} aplicativos com busca instantânea\n"
            "• 📲 <b>Instalação PWA:</b> Instale com 1 toque na sua tela inicial!\n\n"
            f"🔗 <b>Link Direto de Acesso:</b>\n{WEBSITE_URL}\n\n"
            "👇 <i>Clique no botão abaixo para ver o passo a passo de instalação:</i>"
        )
        kb_rows = []
        if WEBSITE_URL.startswith("https://") or (WEBSITE_URL.startswith("http://") and "localhost" not in WEBSITE_URL):
            kb_rows.append([InlineKeyboardButton(text="🌐 Abrir Web App", url=WEBSITE_URL)])
        kb_rows.append([InlineKeyboardButton(text="📲 Como Instalar o App", callback_data="help_install_pwa")])
        kb_rows.append([InlineKeyboardButton(text="⬅️ Voltar ao Menu", callback_data="back_to_menu")])
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)

@dp.callback_query(F.data == "open_website")
async def cb_open_website(query: CallbackQuery):
    u_lang = get_user_language(query.from_user.id)
    if u_lang == "en-US":
        text = (
            "🌐 <b>Official Website & Web App — Brazil SmS</b>\n\n"
            "<i>Access our complete catalog of virtual numbers directly in your browser or install the App on your device!</i>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <b>Website Features:</b>\n"
            f"• 💬 <b>WhatsApp Worldwide:</b> {len(WHATSAPP_COUNTRIES)} countries with live stock & prices\n"
            f"• 📱 <b>Popular Apps:</b> {len(BRAZIL_SERVICES)} services with instant search bar\n"
            "• 📲 <b>One-Tap PWA Install:</b> Install directly to your Home Screen!\n\n"
            f"🔗 <b>Access Link:</b>\n{WEBSITE_URL}\n\n"
            "👇 <i>Tap below to view how to install the App or return:</i>"
        )
        kb_rows = []
        if WEBSITE_URL.startswith("https://") or (WEBSITE_URL.startswith("http://") and "localhost" not in WEBSITE_URL):
            kb_rows.append([InlineKeyboardButton(text="🌐 Open Web App", url=WEBSITE_URL)])
        kb_rows.append([InlineKeyboardButton(text="📲 How to Install App", callback_data="help_install_pwa")])
        kb_rows.append([InlineKeyboardButton(text="⬅️ Back to Menu", callback_data="back_to_menu")])
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    else:
        text = (
            "🌐 <b>Website Oficial & Aplicativo — Brazil SmS</b>\n\n"
            "<i>Acesse todo o nosso catálogo de números virtuais direto no navegador ou instale o App no seu celular/computador!</i>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <b>Recursos do Website:</b>\n"
            f"• 💬 <b>WhatsApp Mundial:</b> {len(WHATSAPP_COUNTRIES)} países com estoque e preços ao vivo\n"
            f"• 📱 <b>Serviços no Brasil:</b> {len(BRAZIL_SERVICES)} aplicativos com busca instantânea\n"
            "• 📲 <b>Instalação PWA:</b> Instale com 1 toque na sua tela inicial!\n\n"
            f"🔗 <b>Link Direto de Acesso:</b>\n{WEBSITE_URL}\n\n"
            "👇 <i>Clique no botão abaixo para ver o passo a passo de instalação:</i>"
        )
        kb_rows = []
        if WEBSITE_URL.startswith("https://") or (WEBSITE_URL.startswith("http://") and "localhost" not in WEBSITE_URL):
            kb_rows.append([InlineKeyboardButton(text="🌐 Abrir Web App", url=WEBSITE_URL)])
        kb_rows.append([InlineKeyboardButton(text="📲 Como Instalar o App", callback_data="help_install_pwa")])
        kb_rows.append([InlineKeyboardButton(text="⬅️ Voltar ao Menu", callback_data="back_to_menu")])
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.callback_query(F.data == "help_install_pwa")
async def cb_help_install_pwa(query: CallbackQuery):
    u_lang = get_user_language(query.from_user.id)
    if u_lang == "en-US":
        text = (
            "📲 <b>How to Install the Brazil SmS App</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>On Mobile (Android / Chrome):</b>\n"
            f"1. Open {WEBSITE_URL} in your mobile browser.\n"
            "2. The install prompt will automatically appear! Tap <b>\"Install App\"</b>.\n"
            "3. If not, tap the 3 dots menu and choose <b>\"Install App\"</b> or <b>\"Add to Home screen\"</b>.\n\n"
            "<b>On iPhone (iOS / Safari):</b>\n"
            f"1. Open {WEBSITE_URL} in Safari.\n"
            "2. Tap the <b>Share</b> button (square with an up arrow).\n"
            "3. Scroll down and tap <b>\"Add to Home Screen\"</b>.\n\n"
            "<b>On PC / Mac (Chrome / Edge):</b>\n"
            f"1. Open {WEBSITE_URL}.\n"
            "2. Click the install icon in the address bar or the <b>\"Install App\"</b> button on the top right."
        )
        kb_rows = []
        if WEBSITE_URL.startswith("https://") or (WEBSITE_URL.startswith("http://") and "localhost" not in WEBSITE_URL):
            kb_rows.append([InlineKeyboardButton(text="🌐 Open Web App", url=WEBSITE_URL)])
        kb_rows.append([InlineKeyboardButton(text="⬅️ Back", callback_data="open_website")])
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    else:
        text = (
            "📲 <b>Como Instalar o Aplicativo Brazil SmS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "<b>No Celular (Android / Chrome):</b>\n"
            f"1. Abra {WEBSITE_URL} no navegador do celular.\n"
            "2. O aviso de instalação aparecerá automaticamente! Clique em <b>\"Instalar App\"</b>.\n"
            "3. Se não aparecer, toque nos 3 pontinhos do Chrome e escolha <b>\"Instalar Aplicativo\"</b> ou <b>\"Adicionar à tela inicial\"</b>.\n\n"
            "<b>No iPhone (iOS / Safari):</b>\n"
            f"1. Abra {WEBSITE_URL} no Safari.\n"
            "2. Toque no botão de <b>Compartilhar</b> (ícone do quadrado com seta para cima).\n"
            "3. Role para baixo e selecione <b>\"Adicionar à Tela de Início\"</b>.\n\n"
            "<b>No Computador (Chrome / Edge):</b>\n"
            f"1. Abra {WEBSITE_URL} no navegador.\n"
            "2. Clique no ícone de instalação na barra de endereço ou no botão <b>\"Instalar App\"</b> no topo da página."
        )
        kb_rows = []
        if WEBSITE_URL.startswith("https://") or (WEBSITE_URL.startswith("http://") and "localhost" not in WEBSITE_URL):
            kb_rows.append([InlineKeyboardButton(text="🌐 Abrir Web App", url=WEBSITE_URL)])
        kb_rows.append([InlineKeyboardButton(text="⬅️ Voltar", callback_data="open_website")])
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

async def _safe_replace_or_answer(
    message: types.Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Edita texto se possível; se a mensagem for foto (ex: QR PIX), remove a foto e envia nova mensagem."""
    if getattr(message, "photo", None) or getattr(message, "document", None):
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        return
    try:
        await message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
    except Exception:
        await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)


async def send_pix_qr_photo(
    query: CallbackQuery,
    amount: float,
    pix_code: str,
    pix_id: str,
    gateway_label: str,
    verify_cb: str,
    cancel_cb: str,
    item_title: str = "",
) -> None:
    """Gera imagem PNG do QR Code PIX (padrão Brazil Key) e envia com Copia e Cola na legenda."""
    buf = io.BytesIO()
    qrcode.make(str(pix_code)).save(buf, format="PNG")
    item_line = f"📦 <b>Produto:</b> {html.escape(str(item_title))}\n" if item_title else ""
    verify_lbl = "🔄 Já Paguei / Ativar Número" if item_title else "🔄 Já Paguei / Verificar"
    cancel_lbl = "« Cancelar Pedido" if item_title else "« Cancelar Recarga"
    caption = (
        f"💠 <b>PIX {html.escape(gateway_label)} — R$ {amount:.2f}</b>\n"
        f"{item_line}"
        f"🆔 <b>ID da Cobrança:</b> <code>{html.escape(str(pix_id))}</code>\n\n"
        f"📋 <b>PIX Copia e Cola:</b>\n"
        f"<code>{html.escape(str(pix_code))}</code>\n\n"
        "<i>(Escaneie o QR Code acima ou toque no código para copiar e pagar no app do seu banco!)</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=verify_lbl, callback_data=verify_cb)],
        [InlineKeyboardButton(text=cancel_lbl, callback_data=cancel_cb)],
    ])
    try:
        await query.message.delete()
    except Exception:
        pass
    await query.message.answer_photo(
        photo=BufferedInputFile(buf.getvalue(), filename="pix.png"),
        caption=caption,
        parse_mode="HTML",
        reply_markup=kb,
    )
    await query.answer()


@dp.callback_query(F.data == "shop")
async def cb_shop(query: CallbackQuery, state: FSMContext):
    await state.clear()
    text = (
        "🛍️ <b>Catálogo de Serviços Disponíveis — Brazil SmS Store</b>\n\n"
        "Selecione um serviço para receber SMS com entrega instantânea:\n"
        f"• 🟢 <b>WhatsApp Mundial:</b> Cobertura de <b>{len(WHATSAPP_COUNTRIES)} países</b> com estoque ativo!\n"
        f"• 📦 <b>Mais Serviços:</b> Catálogo completo com <b>{len(ALL_SERVICES_CATALOG)} aplicativos</b> integrados via API.\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await _safe_replace_or_answer(query.message, text, reply_markup=shop_kb())
    await query.answer()

# --- CATÁLOGO MUNDIAL DO WHATSAPP (132 PAÍSES) ---

@dp.callback_query(F.data.startswith("shop_whatsapp:"))
async def cb_shop_whatsapp(query: CallbackQuery):
    page = int(query.data.split(":")[1])
    text = (
        f"💬 <b>WhatsApp Mundial — Escolha o País Desejado ({len(WHATSAPP_COUNTRIES)} Países)</b>\n\n"
        "Selecione o país do número para receber o código SMS no seu WhatsApp:\n"
        "<i>(Todos com estoque ativo e verificação garantida 🟢)</i>\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=whatsapp_countries_kb(page))
    await query.answer()

@dp.callback_query(F.data == "dummy_page")
async def cb_dummy_page(query: CallbackQuery):
    await query.answer()

# --- CATÁLOGO DE MAIS SERVIÇOS & PESQUISA ---

@dp.callback_query(F.data.startswith("more_services:"))
async def cb_more_services(query: CallbackQuery):
    page = int(query.data.split(":")[1])
    text = (
        f"📦 <b>Catálogo de Mais Serviços Digitais ({len(ALL_SERVICES_CATALOG)} Serviços)</b>\n\n"
        "Escolha a plataforma para a qual deseja receber SMS de ativação ou use a <b>🔍 Pesquisa</b> para achar qualquer aplicativo na hora:\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=more_services_kb(page))
    await query.answer()

@dp.callback_query(F.data == "search_service")
async def cb_search_service(query: CallbackQuery, state: FSMContext):
    await state.set_state(SearchState.waiting_query)
    text = (
        "🔍 <b>Pesquisar Serviço no Catálogo Completo (1.353 Apps)</b>\n\n"
        "Envie o nome do aplicativo ou plataforma que você procura:\n"
        "<i>(Exemplos: <code>netflix</code>, <code>steam</code>, <code>discord</code>, <code>tinder</code>, <code>nubank</code>, <code>uber</code>, <code>binance</code>)</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="« Voltar para Loja", callback_data="shop")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(SearchState.waiting_query)
async def process_search_query(message: types.Message, state: FSMContext):
    query_text = message.text.strip().lower()
    if query_text.startswith("/"):
        await state.clear()
        return

    matches = [
        s for s in ALL_SERVICES_CATALOG
        if query_text in s["code"].lower() or query_text in s["name"].lower()
    ][:10]

    if not matches:
        await message.answer(
            f"❌ Nenhum serviço encontrado para <code>{query_text}</code>.\n\n"
            "Tente digitar outra palavra-chave:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📦 Ver Todos os Serviços", callback_data="more_services:0")],
                [InlineKeyboardButton(text="« Voltar à Loja", callback_data="shop")]
            ])
        )
        return

    rows = []
    for s in matches:
        pr = calculate_service_price(s["code"], s.get("cost_usd", s.get("cost_rub", 0.05)))
        stock = s.get("stock", s.get("qty", 0))
        btn_style = "success" if stock > 10 else ("danger" if stock == 0 else None)
        badge = f"({stock})" if stock > 0 else "(Esg)"
        btn_text = f"{s.get('icon', '📱')} {s['name'][:14]} · R$ {pr:.2f} {badge}"
        rows.append([InlineKeyboardButton(text=btn_text, callback_data=f"buy:{s['code']}:{pr:.2f}", style=btn_style)])

    rows.append([
        InlineKeyboardButton(text="🔍 Nova Busca", callback_data="search_service"),
        InlineKeyboardButton(text="« Voltar à Loja", callback_data="shop")
    ])

    await state.clear()
    await message.answer(
        f"🔍 <b>Resultados encontrados para:</b> <code>{query_text}</code> ({len(matches)} serviços):\n\n"
        "Clique no serviço para prosseguir para o pagamento:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )

# --- FLUXO DE COMPRA: SELEÇÃO DA FORMA DE PAGAMENTO (SALDO OU GATEWAY ATIVO) ---

@dp.callback_query(F.data.startswith("buy_wa:"))
async def cb_buy_whatsapp_select_payment(query: CallbackQuery):
    parts = query.data.split(":")
    country_code = parts[1]
    price = float(parts[2])

    country_info = next((c for c in WHATSAPP_COUNTRIES if c["code"] == country_code), None)
    if country_info and country_info.get("stock", 1) == 0:
        await query.answer("🔴 Este país está temporariamente esgotado (sem estoque)! Selecione um país com indicador verde 🟢.", show_alert=True)
        return
    c_name = country_info["name"] if country_info else country_code.upper()
    c_flag = country_info["flag"] if country_info else "🌐"

    u, _ = get_user_or_create(query.from_user.id)
    text = (
        "🛒 <b>Confirmação do Pedido — Brazil SmS Store</b>\n\n"
        f"📱 <b>Serviço:</b> WhatsApp {c_flag} {c_name}\n"
        f"💵 <b>Valor da Ativação:</b> R$ {price:.2f}\n"
        f"💰 <b>Seu Saldo em Conta:</b> R$ {u[1]:.2f}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Selecione como deseja realizar o pagamento:"
    )
    await query.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=payment_options_kb("whatsapp", country_code, price, u[1])
    )
    await query.answer()

@dp.callback_query(F.data.startswith("buy:"))
async def cb_buy_item_select_payment(query: CallbackQuery):
    parts = query.data.split(":")
    service = parts[1]
    price = float(parts[2])

    svc_item = next((s for s in ALL_SERVICES_CATALOG if s["code"] == service), None)
    s_name = svc_item["name"] if svc_item else service.capitalize()
    s_icon = svc_item.get("icon", "📱") if svc_item else "📱"

    u, _ = get_user_or_create(query.from_user.id)
    text = (
        "🛒 <b>Confirmação do Pedido — Brazil SmS Store</b>\n\n"
        f"📱 <b>Serviço:</b> {s_icon} {s_name} (Brasil 🇧🇷)\n"
        f"💵 <b>Valor da Ativação:</b> R$ {price:.2f}\n"
        f"💰 <b>Seu Saldo em Conta:</b> R$ {u[1]:.2f}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Selecione como deseja realizar o pagamento:"
    )
    await query.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=payment_options_kb(service, service, price, u[1])
    )
    await query.answer()

# --- PROCESSAMENTO DO PAGAMENTO (SALDO OU GATEWAY) ---

@dp.callback_query(F.data.startswith("pay_order:"))
async def cb_process_order_payment(query: CallbackQuery):
    parts = query.data.split(":")
    gateway = parts[1]
    service_type = parts[2]
    item_id = parts[3]
    price = float(parts[4])

    if service_type == "whatsapp":
        country_info = next((c for c in WHATSAPP_COUNTRIES if c["code"] == item_id), None)
        item_title = f"WhatsApp {country_info['flag'] if country_info else '🌐'} {country_info['name'] if country_info else item_id.upper()}"
        api_service = "whatsapp"
        api_country = item_id
    else:
        svc_item = next((s for s in ALL_SERVICES_CATALOG if s["code"] == item_id), None)
        item_title = f"{svc_item.get('icon', '📱') if svc_item else '📱'} {svc_item['name'] if svc_item else item_id.capitalize()}"
        api_service = item_id
        api_country = "brazil"

    u, _ = get_user_or_create(query.from_user.id)

    # 1. Pagamento com Saldo em Conta
    if gateway == "balance":
        if u[1] < price:
            await query.message.edit_text(
                f"⚠️ <b>Saldo Insuficiente na Carteira!</b>\n\n"
                f"🛒 <b>Produto:</b> {item_title}\n"
                f"💵 <b>Preço:</b> R$ {price:.2f}\n"
                f"💰 <b>Seu Saldo:</b> R$ {u[1]:.2f}\n\n"
                "Escolha um dos métodos de pagamento instantâneo abaixo para concluir:",
                parse_mode="HTML",
                reply_markup=payment_options_kb(service_type, item_id, price, u[1])
            )
            await query.answer()
            return

        try:
            p = FiveSimProvider(api_key=FIVESIM_KEY)
            order = p.buy_number(service=api_service, country=api_country, operator="any")
            deduct_balance(query.from_user.id, price)
            u_new, _ = get_user_or_create(query.from_user.id)

            conn = sqlite3.connect(DB_PATH)
            cur = conn.cursor()
            cur.execute("INSERT OR REPLACE INTO orders (order_id, user_id, service, phone, price, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (str(order.id), query.from_user.id, f"{api_service}_{api_country}", order.phone, price, "PENDING", datetime.now().isoformat()))
            conn.commit()
            conn.close()

            await query.message.edit_text(
                f"🎉 <b>Número Adquirido com Sucesso!</b>\n\n"
                f"📱 <b>Número:</b> <code>{order.phone}</code>\n"
                f"🏷️ <b>Serviço:</b> {item_title}\n"
                f"🆔 <b>ID do Pedido:</b> <code>{order.id}</code>\n"
                f"💰 <b>Saldo Restante:</b> R$ {u_new[1]:.2f}\n\n"
                "⏳ <b>Aguardando SMS:</b> Insira o número no aplicativo. Assim que o código chegar, ele aparecerá aqui automaticamente.\n"
                "<i>(Tempo máximo de tolerância: 15 minutos)</i>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🔄 Checar SMS", callback_data=f"check_order:{order.id}:{api_service}_{api_country}")],
                    [InlineKeyboardButton(text="❌ Cancelar e Estornar", callback_data=f"cancel_order:{order.id}:{price}")],
                    [InlineKeyboardButton(text="« Voltar à Loja", callback_data="shop")]
                ])
            )
            user_lbl = anonymize_user(query.from_user.id, query.from_user.username, query.from_user.full_name)
            sale_feed = (
                "🔥 <b>NOVA COMPRA REALIZADA!</b>\n\n"
                f"👤 <b>Comprador:</b> {user_lbl}\n"
                f"📱 <b>Produto:</b> [SMS] {item_title.upper()}\n"
                f"💵 <b>Valor:</b> R$ {price:.2f}\n"
                "✅ <b>Status:</b> Número entregue e aguardando SMS!\n\n"
                "<i>Compre ativações com entrega imediata em nossa loja!</i>"
            )
            asyncio.create_task(post_to_feed(sale_feed, alert_type="sale"))
        except Exception as e:
            err_msg = str(e)
            if "not enough" in err_msg.lower() or "balance" in err_msg.lower():
                reason = "A conta da API da 5sim.net está temporariamente sem saldo suficiente (0.00 RUB) para ativar este número no atacado."
            elif "no free" in err_msg.lower():
                reason = f"Estoque temporariamente esgotado para {item_title}. Escolha outro país/serviço."
            else:
                reason = f"Aviso do fornecedor: {err_msg}"

            await query.message.edit_text(
                f"⚠️ <b>Não foi possível ativar o número agora!</b>\n\n"
                f"🛒 <b>Serviço:</b> {item_title}\n"
                f"📌 <b>Motivo:</b> {reason}\n\n"
                f"💡 <b>Fique tranquilo:</b> Nenhum centavo foi debitado da sua carteira (Seu saldo: <code>R$ {u[1]:.2f}</code>).",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="« Voltar à Loja", callback_data="shop")],
                    [InlineKeyboardButton(text="💬 Suporte Oficial", url=f"https://t.me/{SUPPORT_BOT_USERNAME}")]
                ])
            )
            await query.answer()

    # 2. Pagamento via PushinPay PIX Direto
    elif gateway == "pushinpay":
        token = get_setting("pushinpay_token", "")
        base_url = get_setting("pushinpay_base_url", "https://api.pushinpay.com.br/api")
        client = PushinPayClient(token, base_url)
        charge = await client.create_pix_charge(price)
        if not charge.get("ok"):
            await query.answer(f"Erro PushinPay: {charge.get('error')}", show_alert=True)
            return

        pix_id = charge.get("pix_id")
        pix_code = charge.get("copia_e_cola")
        await send_pix_qr_photo(
            query=query,
            amount=price,
            pix_code=pix_code,
            pix_id=pix_id,
            gateway_label="PushinPay",
            verify_cb=f"chk_direct:pushinpay:{pix_id}:{service_type}:{item_id}:{price:.2f}",
            cancel_cb="shop",
            item_title=item_title,
        )

    # 3. Pagamento via Oasyfy PIX Direto
    elif gateway == "oasyfy":
        pub_key = get_setting("oasyfy_public_key", "")
        sec_key = get_setting("oasyfy_secret_key", "")
        base_url = get_setting("oasyfy_base_url", "https://app.oasyfy.com/api/v1")
        client = OasyfyClient(pub_key, sec_key, base_url)
        identifier = f"BSMS_ORD_{query.from_user.id}_{int(time.time())}"
        charge = await client.create_pix_charge(price, identifier)
        if not charge.get("ok"):
            await query.answer(f"Erro Oasyfy: {charge.get('error')}", show_alert=True)
            return

        pix_id = charge.get("pix_id")
        pix_code = charge.get("copia_e_cola")
        await send_pix_qr_photo(
            query=query,
            amount=price,
            pix_code=pix_code,
            pix_id=pix_id,
            gateway_label="Oasyfy",
            verify_cb=f"chk_direct:oasyfy:{pix_id}:{service_type}:{item_id}:{price:.2f}",
            cancel_cb="shop",
            item_title=item_title,
        )

    # 4. Pagamento via Binance Pay USDT
    elif gateway == "binance":
        api_key = get_setting("binance_api_key", "")
        sec_key = get_setting("binance_secret_key", "")
        client = BinancePayClient(api_key, sec_key)
        order = await client.create_order(price, query.from_user.id, item_title)
        if not order.get("ok"):
            await query.answer(f"Erro Binance: {order.get('error')}", show_alert=True)
            return

        order_id = order.get("order_id")
        checkout_url = order.get("checkout_url")
        usdt_amt = order.get("amount_usdt")
        text = (
            "💎 <b>Binance Pay (Cripto USDT) — Ativação de Número</b>\n\n"
            f"🛒 <b>Produto:</b> {item_title}\n"
            f"💵 <b>Valor:</b> R$ {price:.2f} (~ <code>{usdt_amt:.2f} USDT</code>)\n"
            f"🆔 <b>Ordem:</b> <code>{order_id}</code>\n\n"
            "Clique no botão abaixo para pagar com o App da Binance e depois confirme a liberação do número:"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Pagar com Binance App", url=checkout_url)],
            [InlineKeyboardButton(text="🔄 Já Paguei / Ativar Número", callback_data=f"chk_direct:binance:{order_id}:{service_type}:{item_id}:{price:.2f}")],
            [InlineKeyboardButton(text="« Cancelar Pedido", callback_data="shop")]
        ])
        await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await query.answer()

    # 5. Pagamento via Mercado Pago
    elif gateway == "mercadopago":
        await query.answer("Gateways Mercado Pago em manutenção. Por favor, selecione PushinPay ou Saldo.", show_alert=True)

# --- VERIFICAÇÃO DE PAGAMENTO DIRETO POR GATEWAY & LIBERAÇÃO DO NÚMERO ---

@dp.callback_query(F.data.startswith("chk_direct:"))
async def cb_chk_direct_payment(query: CallbackQuery):
    parts = query.data.split(":")
    gw = parts[1]
    payment_id = parts[2]
    service_type = parts[3]
    item_id = parts[4]
    price = float(parts[5])

    await query.answer("🔍 Verificando liquidação do pagamento...", show_alert=False)

    is_paid = False
    if gw == "pushinpay":
        token = get_setting("pushinpay_token", "")
        base_url = get_setting("pushinpay_base_url", "https://api.pushinpay.com.br/api")
        client = PushinPayClient(token, base_url)
        st = await client.check_pix_status(payment_id)
        is_paid = (st.get("status") == "PAID")
    elif gw == "oasyfy":
        pub_key = get_setting("oasyfy_public_key", "")
        sec_key = get_setting("oasyfy_secret_key", "")
        base_url = get_setting("oasyfy_base_url", "https://app.oasyfy.com/api/v1")
        client = OasyfyClient(pub_key, sec_key, base_url)
        st = await client.check_pix_status(payment_id)
        is_paid = (st.get("status") == "PAID")
    elif gw == "binance":
        api_key = get_setting("binance_api_key", "")
        sec_key = get_setting("binance_secret_key", "")
        client = BinancePayClient(api_key, sec_key)
        st = await client.query_order(payment_id)
        is_paid = (st.get("status") == "PAID")

    if not is_paid:
        await query.answer("⏳ Pagamento ainda não confirmado. Aguarde alguns instantes e tente novamente.", show_alert=True)
        return

    # Pagamento confirmado! Tentar ativar o número
    if service_type == "whatsapp":
        country_info = next((c for c in WHATSAPP_COUNTRIES if c["code"] == item_id), None)
        item_title = f"WhatsApp {country_info['flag'] if country_info else '🌐'} {country_info['name'] if country_info else item_id.upper()}"
        api_service = "whatsapp"
        api_country = item_id
    else:
        svc_item = next((s for s in ALL_SERVICES_CATALOG if s["code"] == item_id), None)
        item_title = f"{svc_item.get('icon', '📱') if svc_item else '📱'} {svc_item['name'] if svc_item else item_id.capitalize()}"
        api_service = item_id
        api_country = "brazil"

    try:
        p = FiveSimProvider(api_key=FIVESIM_KEY)
        order = p.buy_number(service=api_service, country=api_country, operator="any")

        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO orders (order_id, user_id, service, phone, price, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (str(order.id), query.from_user.id, f"{api_service}_{api_country}", order.phone, price, "PENDING", datetime.now().isoformat()))
        conn.commit()
        conn.close()

        await _safe_replace_or_answer(
            query.message,
            f"✅ <b>Pagamento Confirmado & Número Liberado!</b>\n\n"
            f"📱 <b>Número:</b> <code>{order.phone}</code>\n"
            f"🏷️ <b>Serviço:</b> {item_title}\n"
            f"🆔 <b>ID do Pedido:</b> <code>{order.id}</code>\n\n"
            "⏳ <b>Aguardando SMS:</b> Insira o número no app. Assim que o código SMS chegar, ele aparecerá aqui automaticamente.\n"
            "<i>(Tempo de espera: até 15 minutos)</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Checar SMS", callback_data=f"check_order:{order.id}:{api_service}_{api_country}")],
                [InlineKeyboardButton(text="❌ Cancelar e Estornar", callback_data=f"cancel_order:{order.id}:{price}")],
                [InlineKeyboardButton(text="« Voltar à Loja", callback_data="shop")]
            ])
        )
        user_lbl = anonymize_user(query.from_user.id, query.from_user.username, query.from_user.full_name)
        sale_feed = (
            "🔥 <b>NOVA COMPRA REALIZADA!</b>\n\n"
            f"👤 <b>Comprador:</b> {user_lbl}\n"
            f"📱 <b>Produto:</b> [SMS] {item_title.upper()}\n"
            f"💵 <b>Valor:</b> R$ {price:.2f}\n"
            f"💠 <b>Método:</b> {gw.upper()}\n"
            "✅ <b>Status:</b> Pago e número entregue!\n\n"
            "<i>Compre ativações com entrega imediata em nossa loja!</i>"
        )
        asyncio.create_task(post_to_feed(sale_feed, alert_type="sale"))

    except Exception as e:
        new_bal = add_balance(query.from_user.id, price)
        await _safe_replace_or_answer(
            query.message,
            f"✅ <b>Pagamento de R$ {price:.2f} Confirmado com Sucesso!</b>\n\n"
            "⚠️ <b>Aviso de Ativação:</b> A API de atacado da 5sim.net está temporariamente sem saldo suficiente (0.00 RUB) para entrega imediata do número.\n\n"
            f"💡 <b>Seu dinheiro está 100% seguro:</b> O valor de <b>R$ {price:.2f}</b> foi creditado na sua carteira (Seu saldo: <code>R$ {new_bal:.2f}</code>).\n\n"
            "Você pode utilizar seu saldo a qualquer momento ou acionar nosso suporte:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🛍️ Ir para Loja", callback_data="shop")],
                [InlineKeyboardButton(text="💬 Suporte Oficial", url=f"https://t.me/{SUPPORT_BOT_USERNAME}")]
            ])
        )

@dp.callback_query(F.data.startswith("check_order:"))
async def cb_check_order(query: CallbackQuery):
    parts = query.data.split(":")
    order_id = parts[1]
    svc = parts[2]
    await query.answer("🔍 Consultando SMS na operadora...", show_alert=False)
    try:
        p = FiveSimProvider(api_key=FIVESIM_KEY)
        info = p.check_order(order_id)
        if info.sms and len(info.sms) > 0:
            sms_text = info.sms[0].text
            code = info.sms[0].code or sms_text

            conn = sqlite3.connect(DB_PATH)
            cur = conn.cursor()
            cur.execute("UPDATE orders SET status = 'COMPLETED' WHERE order_id = ?", (order_id,))
            conn.commit()
            conn.close()

            await query.message.edit_text(
                f"🎉 <b>SMS RECEBIDO COM SUCESSO!</b>\n\n"
                f"🔑 <b>Código de Ativação:</b> <code>{code}</code>\n"
                f"📩 <b>Mensagem Completa:</b>\n<code>{sms_text}</code>\n\n"
                "✅ Sua ativação foi concluída com sucesso! Obrigado por comprar na <b>Brazil SmS Store</b>.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🛍️ Comprar Outro Número", callback_data="shop")],
                    [InlineKeyboardButton(text="« Menu Principal", callback_data="back_to_menu")]
                ])
            )
            sms_feed = (
                "⚡ <b>SMS RECEBIDO COM SUCESSO!</b>\n\n"
                f"📱 <b>Serviço:</b> {svc.upper()}\n"
                "🔑 <b>Código Entregue:</b> <i>Recebido com sucesso pelo cliente!</i>\n"
                "✅ <b>Status:</b> Ativação 100% verificada e concluída!\n\n"
                "<i>Adquira ativações instantâneas na Brazil SmS Store!</i>"
            )
            asyncio.create_task(post_to_feed(sms_feed, alert_type="sale"))
        else:
            await query.answer("⏳ Nenhum SMS detectado ainda. Envie o código pelo app e tente novamente.", show_alert=True)
    except Exception as e:
        await query.answer(f"Status: Aguardando recebimento de SMS ({e})", show_alert=True)

@dp.callback_query(F.data.startswith("cancel_order:"))
async def cb_cancel_order(query: CallbackQuery):
    parts = query.data.split(":")
    order_id = parts[1]
    price = float(parts[2])
    try:
        p = FiveSimProvider(api_key=FIVESIM_KEY)
        p.cancel_order(order_id)
    except Exception:
        pass

    new_bal = add_balance(query.from_user.id, price)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("UPDATE orders SET status = 'CANCELLED' WHERE order_id = ?", (order_id,))
    conn.commit()
    conn.close()

    await query.message.edit_text(
        f"❌ <b>Pedido Cancelado e Saldo Estornado!</b>\n\n"
        f"💵 <b>Valor Reembolsado:</b> <code>R$ {price:.2f}</code>\n"
        f"💰 <b>Novo Saldo:</b> <code>R$ {new_bal:.2f}</code>\n\n"
        "O saldo já está disponível na sua carteira para outra compra.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🛍️ Ir para Loja", callback_data="shop")],
            [InlineKeyboardButton(text="« Menu Principal", callback_data="back_to_menu")]
        ])
    )
    await query.answer()

# --- CARTEIRA E RECARGAS ---

@dp.callback_query(F.data == "balance")
async def cb_balance(query: CallbackQuery):
    u, _ = get_user_or_create(query.from_user.id)
    min_amt = get_setting("min_topup_amount", "5.0")
    text = (
        "💰 <b>Sua Carteira — Brazil SmS Store</b>\n\n"
        f"💵 <b>Saldo Disponível:</b> <code>R$ {u[1]:.2f}</code>\n"
        f"📦 <b>Ativações Realizadas:</b> <code>{u[2]}</code>\n\n"
        "💳 <b>Recarga Instantânea via PIX ou Cripto:</b>\n"
        f"<i>(Depósito mínimo: R$ {min_amt})</i>\n\n"
        "Selecione um valor abaixo ou escolha outro valor:"
    )
    await _safe_replace_or_answer(query.message, text, reply_markup=balance_kb())
    await query.answer()

@dp.callback_query(F.data == "profile")
async def cb_profile(query: CallbackQuery):
    u, _ = get_user_or_create(query.from_user.id)
    text = (
        "👤 <b>Seu Perfil — Brazil SmS Store</b>\n\n"
        f"🆔 <b>ID Telegram:</b> <code>{u[0]}</code>\n"
        f"👤 <b>Usuário:</b> @{query.from_user.username or 'Sem @'}\n"
        f"💰 <b>Saldo Atual:</b> <code>R$ {u[1]:.2f}</code>\n"
        f"📦 <b>Total de Compras:</b> <code>{u[2]}</code> pedidos concluídos\n\n"
        "🔒 <i>Ambiente 100% seguro com criptografia ponta a ponta.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💰 Recarregar Saldo", callback_data="balance")],
        [InlineKeyboardButton(text="« Voltar", callback_data="back_to_menu")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.callback_query(F.data == "rules")
async def cb_rules(query: CallbackQuery):
    text = (
        "📜 <b>Termos de Uso e Regras — Brazil SmS Store</b>\n\n"
        "1. <b>Tempo de Espera:</b> Cada número adquirido possui até 15 minutos para recepção do código SMS.\n"
        "2. <b>Garantia de Entrega:</b> Se nenhum SMS for recebido dentro do prazo, você pode cancelar com 1 clique e seu saldo é 100% reembolsado na mesma hora.\n"
        "3. <b>Uso dos Números:</b> Números virtuais para ativação legítima em redes sociais, mensagens e compras digitais.\n"
        "4. <b>Saldo Não Expira:</b> Seus créditos na carteira são permanentes e podem ser utilizados quando quiser.\n"
        "5. <b>Suporte:</b> Atendimento via Inteligência Artificial integrada e equipe humana no @BrazilSmSSuporteBot."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="« Voltar", callback_data="back_to_menu")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.callback_query(F.data.startswith("topup:"))
async def cb_topup_preset(query: CallbackQuery):
    amount = float(query.data.split(":")[1])
    text = (
        f"💳 <b>Recarga de Saldo — R$ {amount:.2f}</b>\n\n"
        "Escolha a sua forma de pagamento oficial:"
    )
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=payment_choice_kb(amount))
    await query.answer()

@dp.callback_query(F.data == "topup_custom")
async def cb_topup_custom(query: CallbackQuery, state: FSMContext):
    await state.set_state(TopUpState.waiting_amount)
    min_amt = get_setting("min_topup_amount", "5.0")
    text = (
        "✏️ <b>Digite o valor desejado para recarga:</b>\n\n"
        f"<i>(Mínimo: R$ {min_amt}. Exemplo: <code>15.00</code> ou <code>35</code>)</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="balance")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(TopUpState.waiting_amount)
async def process_custom_amount(message: types.Message, state: FSMContext):
    try:
        val = float(message.text.replace(",", ".").strip())
        min_amt = float(get_setting("min_topup_amount", "5.0"))
        if val < min_amt:
            await message.answer(f"⚠️ O valor mínimo de recarga é de R$ {min_amt:.2f}. Tente novamente:")
            return
        await state.clear()
        text = (
            f"💳 <b>Recarga de Saldo — R$ {val:.2f}</b>\n\n"
            "Escolha a sua forma de pagamento oficial:"
        )
        await message.answer(text, parse_mode="HTML", reply_markup=payment_choice_kb(val))
    except ValueError:
        await message.answer("⚠️ Por favor, envie um número válido (ex: <code>15.00</code>).")

@dp.callback_query(F.data.startswith("topup_api:"))
async def cb_process_topup_api(query: CallbackQuery):
    parts = query.data.split(":")
    method = parts[1]
    amount = float(parts[2])

    if method == "pix":
        default_pix = get_setting("default_pix_gateway", "pushinpay")
        if default_pix == "pushinpay":
            token = get_setting("pushinpay_token", "")
            base_url = get_setting("pushinpay_base_url", "https://api.pushinpay.com.br/api")
            client = PushinPayClient(token, base_url)
            charge = await client.create_pix_charge(amount)
            if not charge.get("ok"):
                await query.answer(f"Erro PushinPay: {charge.get('error')}", show_alert=True)
                return

            pix_id = charge.get("pix_id")
            pix_code = charge.get("copia_e_cola")
            await send_pix_qr_photo(
                query=query,
                amount=amount,
                pix_code=pix_code,
                pix_id=pix_id,
                gateway_label="PushinPay",
                verify_cb=f"chk_pushin:{pix_id}:{amount}",
                cancel_cb="balance",
            )

        elif default_pix == "oasyfy":
            pub_key = get_setting("oasyfy_public_key", "")
            sec_key = get_setting("oasyfy_secret_key", "")
            base_url = get_setting("oasyfy_base_url", "https://app.oasyfy.com/api/v1")
            client = OasyfyClient(pub_key, sec_key, base_url)
            identifier = f"BSMS_{query.from_user.id}_{int(time.time())}"
            charge = await client.create_pix_charge(amount, identifier)
            if not charge.get("ok"):
                await query.answer(f"Erro Oasyfy: {charge.get('error')}", show_alert=True)
                return

            pix_id = charge.get("pix_id")
            pix_code = charge.get("copia_e_cola")
            await send_pix_qr_photo(
                query=query,
                amount=amount,
                pix_code=pix_code,
                pix_id=pix_id,
                gateway_label="Oasyfy",
                verify_cb=f"chk_oasyfy:{pix_id}:{amount}",
                cancel_cb="balance",
            )

    elif method == "binance":
        api_key = get_setting("binance_api_key", "")
        sec_key = get_setting("binance_secret_key", "")
        client = BinancePayClient(api_key, sec_key)
        order = await client.create_order(amount, query.from_user.id, "Recarga de Saldo")
        if not order.get("ok"):
            await query.answer(f"Erro Binance: {order.get('error')}", show_alert=True)
            return

        order_id = order.get("order_id")
        checkout_url = order.get("checkout_url")
        usdt_amt = order.get("amount_usdt")

        text = (
            "💎 <b>Binance Pay (Cripto USDT)</b>\n\n"
            f"💵 <b>Valor:</b> R$ {amount:.2f} (~ <code>{usdt_amt:.2f} USDT</code>)\n"
            f"🆔 <b>Ordem:</b> <code>{order_id}</code>\n\n"
            "Clique no botão abaixo para pagar direto pelo aplicativo da Binance:"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Pagar com Binance App", url=checkout_url)],
            [InlineKeyboardButton(text="🔄 Já Paguei / Verificar", callback_data=f"chk_binance:{order_id}:{amount}")],
            [InlineKeyboardButton(text="« Cancelar", callback_data="balance")]
        ])
        await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await query.answer()

@dp.callback_query(F.data.startswith("chk_pushin:"))
async def cb_chk_pushin(query: CallbackQuery):
    parts = query.data.split(":")
    pix_id = parts[1]
    amount = float(parts[2])
    token = get_setting("pushinpay_token", "")
    base_url = get_setting("pushinpay_base_url", "https://api.pushinpay.com.br/api")
    client = PushinPayClient(token, base_url)

    await query.answer("🔍 Verificando liquidação na PushinPay...", show_alert=False)
    status_data = await client.check_pix_status(pix_id)
    if status_data.get("status") == "PAID":
        new_bal = add_balance(query.from_user.id, amount)
        await _safe_replace_or_answer(
            query.message,
            f"✅ <b>Pagamento Confirmado na PushinPay!</b>\n\n"
            f"💵 <b>Valor Creditado:</b> R$ {amount:.2f}\n"
            f"💰 <b>Novo Saldo:</b> R$ {new_bal:.2f}\n\n"
            "Acesse a <b>🛍️ Loja</b> e adquira seus números SMS!",
            reply_markup=main_menu_kb(query.from_user.id)
        )
        user_lbl = anonymize_user(query.from_user.id, query.from_user.username, query.from_user.full_name)
        recharge_feed = (
            "💳 <b>RECARGA DE CARTEIRA CONFIRMADA!</b>\n\n"
            f"👤 <b>Usuário:</b> {user_lbl}\n"
            f"💵 <b>Valor Creditado:</b> R$ {amount:.2f}\n"
            "💠 <b>Método:</b> PIX Instantâneo (PushinPay)\n"
            "✅ <b>Status:</b> Saldo disponível na conta para compras imediatas!\n\n"
            "<i>Recarregue sua carteira e compre no bot com 1 clique!</i>"
        )
        asyncio.create_task(post_to_feed(recharge_feed, alert_type="recharge"))
    else:
        await query.answer("⏳ Pagamento ainda não detectado na PushinPay. Tente em alguns segundos.", show_alert=True)

@dp.callback_query(F.data.startswith("chk_oasyfy:"))
async def cb_chk_oasyfy(query: CallbackQuery):
    parts = query.data.split(":")
    pix_id = parts[1]
    amount = float(parts[2])
    pub_key = get_setting("oasyfy_public_key", "")
    sec_key = get_setting("oasyfy_secret_key", "")
    base_url = get_setting("oasyfy_base_url", "https://app.oasyfy.com/api/v1")
    client = OasyfyClient(pub_key, sec_key, base_url)

    await query.answer("🔍 Verificando liquidação na Oasyfy...", show_alert=False)
    status_data = await client.check_pix_status(pix_id)
    if status_data.get("status") == "PAID":
        new_bal = add_balance(query.from_user.id, amount)
        await _safe_replace_or_answer(
            query.message,
            f"✅ <b>Pagamento Confirmado na Oasyfy!</b>\n\n"
            f"💵 <b>Valor Creditado:</b> R$ {amount:.2f}\n"
            f"💰 <b>Novo Saldo:</b> R$ {new_bal:.2f}\n\n"
            "Seus créditos já estão disponíveis!",
            reply_markup=main_menu_kb(query.from_user.id)
        )
        user_lbl = anonymize_user(query.from_user.id, query.from_user.username, query.from_user.full_name)
        recharge_feed = (
            "💳 <b>RECARGA DE CARTEIRA CONFIRMADA!</b>\n\n"
            f"👤 <b>Usuário:</b> {user_lbl}\n"
            f"💵 <b>Valor Creditado:</b> R$ {amount:.2f}\n"
            "💠 <b>Método:</b> PIX Instantâneo (Oasyfy)\n"
            "✅ <b>Status:</b> Saldo disponível na conta para compras imediatas!\n\n"
            "<i>Recarregue sua carteira e compre no bot com 1 clique!</i>"
        )
        asyncio.create_task(post_to_feed(recharge_feed, alert_type="recharge"))
    else:
        await query.answer("⏳ Pagamento ainda não detectado na Oasyfy. Tente em alguns segundos.", show_alert=True)

@dp.callback_query(F.data.startswith("chk_binance:"))
async def cb_chk_binance(query: CallbackQuery):
    parts = query.data.split(":")
    order_id = parts[1]
    amount = float(parts[2])
    api_key = get_setting("binance_api_key", "")
    sec_key = get_setting("binance_secret_key", "")
    client = BinancePayClient(api_key, sec_key)

    await query.answer("🔍 Verificando liquidação na Binance Pay...", show_alert=False)
    status_data = await client.query_order(order_id)
    if status_data.get("status") == "PAID":
        new_bal = add_balance(query.from_user.id, amount)
        await query.message.edit_text(
            f"✅ <b>Pagamento Confirmado na Binance Pay!</b>\n\n"
            f"💵 <b>Valor Creditado:</b> R$ {amount:.2f}\n"
            f"💰 <b>Novo Saldo:</b> R$ {new_bal:.2f}\n\n"
            "Seus créditos já estão disponíveis!",
            parse_mode="HTML",
            reply_markup=main_menu_kb(query.from_user.id)
        )
        user_lbl = anonymize_user(query.from_user.id, query.from_user.username, query.from_user.full_name)
        recharge_feed = (
            "💎 <b>RECARGA CRIPTO CONFIRMADA (BINANCE PAY)!</b>\n\n"
            f"👤 <b>Usuário:</b> {user_lbl}\n"
            f"💵 <b>Valor Creditado:</b> R$ {amount:.2f}\n"
            "✅ <b>Status:</b> Saldo liberado com sucesso!"
        )
        asyncio.create_task(post_to_feed(recharge_feed, alert_type="recharge"))
    else:
        await query.answer("⏳ Ordem ainda pendente na Binance. Tente após a confirmação.", show_alert=True)

# --- PAINEL DO ADMIN AVANÇADO ---

def build_admin_panel_text() -> str:
    mode = get_setting("pricing_mode", "manual")
    margin_pct = get_setting("global_margin_pct", "150")
    usd_rate_str = get_setting("usd_to_brl_rate", "5.80")
    mode_label = f"{mode.upper()} (Margem: +{margin_pct}%)" if mode != "supplier_cost" else "PREÇO FORNECEDOR (Custo + Taxas USD)"

    # Consultar saldo e perfil real do fornecedor 5sim
    sup = get_supplier_profile()
    if sup.get("success"):
        bal_rub = sup["balance_rub"]
        bal_brl = sup["balance_brl"]
        supplier_status = f"{bal_rub:.2f} RUB (~R$ {bal_brl:.2f})"
        email_status = f"{sup.get('email')} (ID: {sup.get('id')})"
        rating_status = f"{sup.get('rating')} pts"
    else:
        supplier_status = "0.00 RUB ⚠️ (Erro de Conexão)"
        email_status = "N/A"
        rating_status = "N/A"

    return (
        "⚙️ <b>Painel Administrativo Avançado — Brazil SmS Store</b>\n\n"
        f"💰 <b>Saldo no Fornecedor (5sim):</b> <code>{supplier_status}</code>\n"
        f"👤 <b>Conta Fornecedor:</b> <code>{email_status}</code>\n"
        f"⭐ <b>Reputação Fornecedor:</b> <code>{rating_status}</code>\n"
        "──────────────────────\n"
        f"⚙️ <b>Modo de Preço:</b> <code>{mode_label}</code>\n"
        f"💵 <b>Cotação Câmbio USD:</b> <code>R$ {usd_rate_str} / USD</code>\n"
        f"🌐 <b>WhatsApp:</b> <code>{len(WHATSAPP_COUNTRIES)} Países</code> | <b>Serviços:</b> <code>{len(ALL_SERVICES_CATALOG)} Apps</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Selecione uma ação gerencial abaixo:"
    )

@dp.message(F.text.in_(["/admin", "admin", "Admin"]))
async def cmd_admin(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    text = build_admin_panel_text()
    await message.answer(text, parse_mode="HTML", reply_markup=admin_panel_kb())

@dp.callback_query(F.data == "admin_panel")
async def cb_admin_panel(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        await query.answer("Acesso restrito ao Administrador.", show_alert=True)
        return
    await state.clear()
    text = build_admin_panel_text()
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=admin_panel_kb())
    await query.answer()

@dp.callback_query(F.data == "adm_refresh_supplier_balance")
async def cb_adm_refresh_supplier_balance(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    sup = get_supplier_profile()
    if sup.get("success"):
        msg = f"💰 Saldo Fornecedor: {sup['balance_rub']:.2f} RUB (~R$ {sup['balance_brl']:.2f})\nConta: {sup.get('email')}"
    else:
        msg = "❌ Erro ao consultar fornecedor."
    await query.answer(msg, show_alert=True)
    text = build_admin_panel_text()
    try:
        await query.message.edit_text(text, parse_mode="HTML", reply_markup=admin_panel_kb())
    except Exception:
        pass

@dp.callback_query(F.data == "adm_gateways_menu")
async def cb_adm_gateways_menu(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.clear()
    p_act = "Ativo ✅" if get_setting("gateway_pushinpay_active", "1") == "1" else "Desativado ⚪"
    o_act = "Ativo ✅" if get_setting("gateway_oasyfy_active", "1") == "1" else "Desativado ⚪"
    m_act = "Ativo ✅" if get_setting("gateway_mercadopago_active", "1") == "1" else "Desativado ⚪"
    b_act = "Ativo ✅" if get_setting("gateway_binance_active", "1") == "1" else "Desativado ⚪"
    min_amt = get_setting("min_topup_amount", "5.0")

    text = (
        "💳 <b>Gerenciamento de Formas de Pagamento & Gateways</b>\n\n"
        "<i>(Clique no botão do gateway para Ativar ou Desativar na hora)</i>\n\n"
        f"🔹 <b>PushinPay PIX:</b> <code>{p_act}</code>\n"
        f"🔹 <b>Oasyfy PIX:</b> <code>{o_act}</code>\n"
        f"🔹 <b>Mercado Pago PIX:</b> <code>{m_act}</code>\n"
        f"🔹 <b>Binance Pay USDT:</b> <code>{b_act}</code>\n"
        f"💰 <b>Valor Mínimo Recarga:</b> <code>R$ {min_amt}</code>\n\n"
        "Selecione para alternar o status ou configurar as chaves:"
    )
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=admin_gateways_kb())
    await query.answer()

@dp.callback_query(F.data.startswith("adm_toggle_gw:"))
async def cb_adm_toggle_gw(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    gw_name = query.data.split(":")[1]
    key = f"gateway_{gw_name}_active"
    curr = get_setting(key, "1")
    new_val = "0" if curr == "1" else "1"
    set_setting(key, new_val)
    status_str = "ativado ✅" if new_val == "1" else "desativado ⚪"
    await query.answer(f"Gateway {gw_name.upper()} {status_str} com sucesso!", show_alert=False)
    await cb_adm_gateways_menu(query, FSMContext(storage=dp.storage, key=query.message.chat.id))

@dp.callback_query(F.data == "adm_cfg_pushinpay")
async def cb_adm_cfg_pushinpay(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_pushinpay_token)
    text = (
        "✏️ <b>Configurar Token PushinPay API</b>\n\n"
        "Envie o seu <b>Bearer Token</b> da PushinPay (obtido no painel de lojista):\n\n"
        "Para cancelar, envie <code>/cancel</code>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="adm_gateways_menu")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_pushinpay_token)
async def process_adm_pushinpay_token(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    tok = message.text.strip()
    if tok == "/cancel":
        await state.clear()
        await message.answer("Operação cancelada.", reply_markup=admin_panel_kb())
        return
    set_setting("pushinpay_token", tok)
    await state.clear()
    await message.answer("✅ <b>Token da PushinPay salvo com sucesso!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())

@dp.callback_query(F.data == "adm_cfg_oasyfy")
async def cb_adm_cfg_oasyfy(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_oasyfy_keys)
    text = (
        "✏️ <b>Configurar Chaves da Oasyfy API</b>\n\n"
        "Envie a <b>Chave Pública</b> e a <b>Chave Secreta</b> separadas por espaço:\n"
        "Exemplo: <code>pub_key_123 sec_key_456</code>\n\n"
        "Para cancelar, envie <code>/cancel</code>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="adm_gateways_menu")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_oasyfy_keys)
async def process_adm_oasyfy_keys(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text.strip()
    if text == "/cancel":
        await state.clear()
        await message.answer("Operação cancelada.", reply_markup=admin_panel_kb())
        return
    parts = text.split()
    if len(parts) != 2:
        await message.answer("⚠️ Envie a Chave Pública e a Chave Secreta separadas por espaço.")
        return
    set_setting("oasyfy_public_key", parts[0])
    set_setting("oasyfy_secret_key", parts[1])
    await state.clear()
    await message.answer("✅ <b>Credenciais da Oasyfy salvas com sucesso!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())

@dp.callback_query(F.data == "adm_cfg_mercadopago")
async def cb_adm_cfg_mercadopago(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_mercadopago_token)
    text = (
        "✏️ <b>Configurar Access Token do Mercado Pago</b>\n\n"
        "Envie o seu <b>Access Token de Produção</b> do Mercado Pago (inicia com <code>APP_USR-...</code>):\n\n"
        "Para cancelar, envie <code>/cancel</code>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="adm_gateways_menu")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_mercadopago_token)
async def process_adm_mp_token(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    tok = message.text.strip()
    if tok == "/cancel":
        await state.clear()
        await message.answer("Operação cancelada.", reply_markup=admin_panel_kb())
        return
    set_setting("mercadopago_token", tok)
    await state.clear()
    await message.answer("✅ <b>Token do Mercado Pago salvo com sucesso!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())

@dp.callback_query(F.data == "adm_cfg_binance")
async def cb_adm_cfg_binance(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_binance_keys)
    text = (
        "✏️ <b>Configurar Chaves da Binance Pay API</b>\n\n"
        "Envie a <b>API Key (Certificate SN)</b> e a <b>Secret Key</b> separadas por espaço:\n"
        "Exemplo: <code>binance_api_key_xxx binance_secret_key_yyy</code>\n\n"
        "Para cancelar, envie <code>/cancel</code>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="adm_gateways_menu")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_binance_keys)
async def process_adm_binance_keys(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text.strip()
    if text == "/cancel":
        await state.clear()
        await message.answer("Operação cancelada.", reply_markup=admin_panel_kb())
        return
    parts = text.split()
    if len(parts) != 2:
        await message.answer("⚠️ Envie a API Key e a Secret Key separadas por espaço.")
        return
    set_setting("binance_api_key", parts[0])
    set_setting("binance_secret_key", parts[1])
    await state.clear()
    await message.answer("✅ <b>Credenciais Binance Pay salvas com sucesso!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())

@dp.callback_query(F.data == "adm_cfg_min_amount")
async def cb_adm_cfg_min_amount(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_min_amount)
    curr = get_setting("min_topup_amount", "5.0")
    text = (
        "💰 <b>Configurar Valor Mínimo de Recarga</b>\n\n"
        f"Valor mínimo atual: <code>R$ {curr}</code>\n\n"
        "Envie o novo valor mínimo em R$ (ex: <code>1.00</code>, <code>5.00</code>, <code>10.00</code>):\n"
        "Para cancelar, envie <code>/cancel</code>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="adm_gateways_menu")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_min_amount)
async def process_adm_min_amount(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    val = message.text.strip()
    if val == "/cancel":
        await state.clear()
        await message.answer("Operação cancelada.", reply_markup=admin_panel_kb())
        return
    try:
        amt = float(val.replace(",", "."))
        set_setting("min_topup_amount", str(amt))
        await state.clear()
        await message.answer(f"✅ <b>Valor mínimo de recarga atualizado para R$ {amt:.2f}!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())
    except ValueError:
        await message.answer("⚠️ Valor inválido. Digite um número como <code>5.00</code>.")

@dp.callback_query(F.data == "adm_add_balance")
async def cb_adm_add_balance(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_add_balance)
    text = (
        "💰 <b>Adicionar Saldo a Usuário</b>\n\n"
        "Envie o <b>ID numérico do Telegram</b> do usuário e o <b>valor em R$</b> separados por espaço.\n\n"
        "Exemplo: <code>1560345442 50.00</code>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="admin_panel")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_add_balance)
async def process_adm_add_balance(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 2:
        await message.answer("⚠️ Formato inválido. Use: <code>123456789 50.00</code>")
        return
    try:
        target_id = int(parts[0])
        amount = float(parts[1].replace(",", "."))
    except ValueError:
        await message.answer("⚠️ ID ou valor inválido.")
        return

    new_bal = add_balance(target_id, amount)
    await state.clear()
    await message.answer(
        f"✅ <b>Saldo creditado com sucesso!</b>\n\n"
        f"👤 <b>Usuário:</b> <code>{target_id}</code>\n"
        f"💵 <b>Valor Adicionado:</b> R$ {amount:.2f}\n"
        f"💰 <b>Novo Saldo:</b> R$ {new_bal:.2f}",
        parse_mode="HTML",
        reply_markup=admin_panel_kb()
    )
    try:
        await bot.send_message(
            chat_id=target_id,
            text=f"🎉 <b>Saldo Adicionado à sua Carteira!</b>\n\n"
                 f"O administrador creditou <b>R$ {amount:.2f}</b> na sua conta.\n"
                 f"💰 <b>Seu saldo atual:</b> R$ {new_bal:.2f}\n\n"
                 "Você já pode usar este saldo na <b>🛍️ Loja</b>!",
            parse_mode="HTML"
        )
    except Exception:
        pass

@dp.callback_query(F.data == "adm_sub_balance")
async def cb_adm_sub_balance(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_sub_balance)
    text = (
        "💸 <b>Remover / Estornar Saldo de Usuário</b>\n\n"
        "Envie o <b>ID numérico do Telegram</b> do usuário e o <b>valor em R$</b> a ser deduzido separados por espaço.\n\n"
        "Exemplo: <code>1560345442 20.00</code>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="admin_panel")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_sub_balance)
async def process_adm_sub_balance(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 2:
        await message.answer("⚠️ Formato: <code>ID VALOR</code> (ex: <code>1560345442 20.00</code>)")
        return
    try:
        target_id = int(parts[0])
        amount = float(parts[1].replace(",", "."))
    except ValueError:
        await message.answer("⚠️ ID ou valor inválido.")
        return

    deduct_balance(target_id, amount)
    u_info, _ = get_user_or_create(target_id)
    await state.clear()
    await message.answer(
        f"✅ <b>Saldo deduzido com sucesso!</b>\n\n"
        f"👤 <b>Usuário:</b> <code>{target_id}</code>\n"
        f"💸 <b>Valor Removido:</b> R$ {amount:.2f}\n"
        f"💰 <b>Saldo Restante:</b> R$ {u_info[1]:.2f}",
        parse_mode="HTML",
        reply_markup=admin_panel_kb()
    )

@dp.callback_query(F.data == "adm_list_users")
async def cb_adm_list_users(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users")
    total = cur.fetchone()[0]
    cur.execute("SELECT user_id, username, balance, created_at FROM users ORDER BY user_id DESC LIMIT 10")
    users = cur.fetchall()
    conn.close()

    lines = [f"👥 <b>Usuários Registrados (Total: {total})</b>\n"]
    for u in users:
        uname = f"@{u[1]}" if u[1] else "Sem @"
        dt = (u[3] or "").split("T")[0]
        lines.append(f"• 🆔 <code>{u[0]}</code> ({uname}) | 💰 R$ {u[2]:.2f} | 🕒 {dt}")

    lines.append("\n💡 <i>Para creditar/deduzir saldo, use os botões correspondentes no painel.</i>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Voltar ao Painel", callback_data="admin_panel")]
    ])
    await query.message.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.callback_query(F.data == "adm_list_buyers")
async def cb_adm_list_buyers(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    st = get_stats()
    text = (
        "📊 <b>Relatório Consolidado de Compradores & Vendas</b>\n\n"
        f"💰 <b>Faturamento Total:</b> R$ {st['revenue']:.2f}\n"
        f"📦 <b>Ativações Realizadas:</b> {st['orders']}\n"
        f"👤 <b>Compradores Únicos:</b> {st['unique_buyers']}\n"
        f"👥 <b>Base Total de Clientes:</b> {st['users']} usuários\n"
        f"🏦 <b>Saldo em Custódia:</b> R$ {st['balance']:.2f}\n\n"
        "<i>(Dados integrados em tempo real com o banco de dados local SQLite)</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Voltar ao Painel", callback_data="admin_panel")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.callback_query(F.data == "adm_set_margin_pct")
async def cb_adm_set_margin_pct(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_margin_pct)
    curr = get_setting("global_margin_pct", "150")
    text = (
        "⚙️ <b>Definir Margem de Lucro Global (%)</b>\n\n"
        f"Margem atual: <code>+{curr}%</code> sobre o custo base da 5sim.\n\n"
        "Envie o novo valor percentual (ex: <code>100</code>, <code>200</code>, <code>500</code>):\n"
        "Para cancelar, envie <code>/cancel</code>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="admin_panel")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_margin_pct)
async def process_adm_margin_pct(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    val = message.text.strip().replace("%", "")
    if val == "/cancel":
        await state.clear()
        await message.answer("Operação cancelada.", reply_markup=admin_panel_kb())
        return
    try:
        pct = float(val)
        set_setting("global_margin_pct", str(pct))
        set_setting("pricing_mode", "margin_pct")
        await state.clear()
        await message.answer(f"✅ <b>Margem Global definida para +{pct:.0f}% em todo o catálogo!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())
    except ValueError:
        await message.answer("⚠️ Valor inválido. Digite apenas o número (ex: <code>150</code>).")

@dp.callback_query(F.data == "adm_reset_supplier_price")
async def cb_adm_reset_supplier_price(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    set_setting("pricing_mode", "supplier_cost")
    set_setting("global_margin_pct", "0")
    usd_rate = get_usd_rate()
    await query.answer(f"🔄 Catálogo restaurado para o preço exato do fornecedor (Custo USD x Cotação R$ {usd_rate:.2f})!", show_alert=True)
    await cb_admin_panel(query, state)

@dp.callback_query(F.data.in_(["adm_plus_500_direct", "adm_plus_1000_direct"]))
async def cb_adm_plus_500_direct(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    set_setting("pricing_mode", "direct_500")
    set_setting("global_margin_pct", "500")
    await query.answer("5️⃣ Margem de +500% Direto aplicada a todos os 132 países e 1.353 serviços!", show_alert=True)
    await cb_admin_panel(query, state)

@dp.callback_query(F.data.in_(["adm_plus_500_usd", "adm_plus_1000_usd"]))
async def cb_adm_plus_500_usd(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    set_setting("pricing_mode", "usd_500")
    set_setting("global_margin_pct", "500")
    usd = get_setting("usd_to_brl_rate", "5.80")
    await query.answer(f"💵 Margem de +500% com cotação USD (R$ {usd}) aplicada a todo o catálogo!", show_alert=True)
    await cb_admin_panel(query, state)

@dp.callback_query(F.data == "adm_plus_1000_usd")
async def cb_adm_plus_1000_usd(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    set_setting("pricing_mode", "usd_1000")
    usd = get_setting("usd_to_brl_rate", "5.80")
    await query.answer(f"💵 Margem de +1000% com cotação USD (R$ {usd}) aplicada!", show_alert=True)
    await cb_admin_panel(query, FSMContext(storage=dp.storage, key=query.message.chat.id))

@dp.callback_query(F.data == "adm_edit_one")
async def cb_adm_edit_one(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_edit_item)
    text = (
        "✏️ <b>Alterar Preço de 1 Item (Manual)</b>\n\n"
        "Envie o nome do serviço e o novo preço em R$:\n\n"
        "Exemplos:\n"
        "• <code>whatsapp 5.00</code>\n"
        "• <code>wa_usa 4.50</code>\n"
        "• <code>telegram 3.00</code>\n"
        "• <code>shopee 2.00</code>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="admin_panel")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_edit_item)
async def process_adm_edit_item(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2:
        await message.answer("Uso: <code>&lt;serviço&gt; &lt;preço&gt;</code> (ex: <code>whatsapp 5.00</code>)")
        return
    svc = parts[0].strip().lower()
    try:
        pr = float(parts[1].replace(",", ".").strip())
        set_item_price(svc, pr)
        set_setting("pricing_mode", "manual")
        await state.clear()
        await message.answer(f"✅ <b>Preço de {svc.upper()} atualizado para R$ {pr:.2f}!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())
    except ValueError:
        await message.answer("⚠️ Preço inválido. Tente novamente:")

@dp.callback_query(F.data == "adm_sync_api")
async def cb_adm_sync_api(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    await query.answer("🔄 Sincronizando catálogo completo com a API oficial da 5sim...", show_alert=False)
    try:
        global WHATSAPP_COUNTRIES, ALL_SERVICES_CATALOG, BRAZIL_SERVICES
        sup = get_supplier_profile()
        bal_text = f"{sup['balance_rub']:.2f} RUB (~R$ {sup['balance_brl']:.2f}) [Conta: {sup.get('email', 'N/A')}]" if sup.get("success") else "N/A"

        # Recarregar arquivos JSON sincronizados
        WHATSAPP_COUNTRIES = load_whatsapp_countries()
        ALL_SERVICES_CATALOG = load_all_services()
        BRAZIL_SERVICES = load_brazil_services()

        sync_report = (
            "✅ <b>Sincronização 5sim Concluída!</b>\n\n"
            f"🌐 <b>WhatsApp:</b> <code>{len(WHATSAPP_COUNTRIES)} Países</code> atualizados com custos em USD ao vivo.\n"
            f"📦 <b>Serviços Gerais:</b> <code>{len(ALL_SERVICES_CATALOG)} Apps</code> atualizados.\n"
            f"🇧🇷 <b>Serviços Brasil:</b> <code>{len(BRAZIL_SERVICES)} Apps</code> com estoque e preço oficial.\n"
            f"💵 <b>Saldo 5sim:</b> <code>{bal_text}</code>"
        )
        await query.message.answer(
            sync_report,
            parse_mode="HTML",
            reply_markup=admin_panel_kb()
        )
    except Exception as e:
        await query.answer(f"Erro ao sincronizar: {e}", show_alert=True)

@dp.callback_query(F.data == "adm_broadcast")
async def cb_adm_broadcast(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_broadcast)
    text = (
        "📢 <b>Transmissão em Massa para TODOS os Usuários (Broadcast)</b>\n\n"
        "Envie o texto da mensagem que será disparada individualmente no privado de cada usuário cadastrado.\n\n"
        "Para cancelar, envie <code>/cancel</code>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="admin_panel")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_broadcast)
async def process_adm_broadcast(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text.strip()
    if text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Transmissão cancelada.", reply_markup=admin_panel_kb())
        return

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM users")
    user_rows = cur.fetchall()
    conn.close()

    sent = 0
    failed = 0
    kb_broadcast = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍️ Acessar Loja de Números", callback_data="shop", style="success")],
        [InlineKeyboardButton(text="💬 Suporte Oficial", url=f"https://t.me/{SUPPORT_BOT_USERNAME}")]
    ])
    for row in user_rows:
        uid = row[0]
        try:
            await bot.send_message(
                chat_id=uid,
                text=f"📢 <b>AVISO OFICIAL — BRAZIL SMS STORE</b>\n\n{text}\n\n━━━━━━━━━━━━━━━━━━━━━━\n👉 <i>Clique no botão abaixo para acessar o bot:</i>",
                parse_mode="HTML",
                reply_markup=kb_broadcast
            )
            sent += 1
            await asyncio.sleep(0.04)
        except Exception:
            failed += 1

    await state.clear()
    await message.answer(
        f"✅ <b>Transmissão Concluída!</b>\n\n"
        f"📨 <b>Enviadas com Sucesso:</b> {sent}\n"
        f"⚠️ <b>Falhas (bot bloqueado):</b> {failed}",
        parse_mode="HTML",
        reply_markup=admin_panel_kb()
    )

@dp.callback_query(F.data == "adm_announcement")
async def cb_adm_announcement(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    await state.set_state(AdminStates.waiting_announcement)
    text = (
        "📢 <b>Postar Anúncio Oficial no Canal</b>\n\n"
        "Envie o texto do comunicado ou promoção que deseja publicar no canal oficial @BrazilSmSAlerts.\n\n"
        "Para cancelar, envie <code>/cancel</code>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="admin_panel")]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.message(AdminStates.waiting_announcement)
async def process_adm_announcement(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    text = message.text.strip()
    if text.startswith("/cancel"):
        await state.clear()
        await message.answer("❌ Envio cancelado.", reply_markup=admin_panel_kb())
        return

    body = (
        "📢 <b>COMUNICADO OFICIAL — BRAZIL SMS STORE</b>\n\n"
        f"{text}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "⚡ <i>Ativações automáticas 24/7 com PIX instantâneo e entrega imediata!</i>"
    )
    kb_post = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍️ Ativar Número Imediato", url=f"https://t.me/{BOT_USERNAME}")],
        [InlineKeyboardButton(text="💬 Suporte Oficial", url=f"https://t.me/{SUPPORT_BOT_USERNAME}")]
    ])
    try:
        await bot.send_message(chat_id=f"@{CHANNEL_USERNAME}", text=body, parse_mode="HTML", reply_markup=kb_post)
        await state.clear()
        await message.answer("✅ <b>Anúncio publicado com sucesso no canal oficial!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())
    except Exception as e:
        await message.answer(f"⚠️ Erro ao postar no canal: {e}")

@dp.callback_query(F.data == "adm_alerts_menu")
async def cb_adm_alerts_menu(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    text = (
        "🔔 <b>Configurar Notificações do Canal Oficial (@BrazilSmSAlerts)</b>\n\n"
        "Ligue ou desligue as notificações automáticas enviadas para o canal:\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=admin_alerts_kb())
    await query.answer()

@dp.callback_query(F.data.startswith("adm_toggle_alert:"))
async def cb_adm_toggle_alert(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    alert_name = query.data.split(":")[1]
    key = f"alert_{alert_name}"
    curr = get_setting(key, "1")
    new_val = "0" if curr == "1" else "1"
    set_setting(key, new_val)
    await cb_adm_alerts_menu(query)

# --- AGENTE DE MARKETING & DIVULGAÇÃO (EDEN AI) ---
sys.path.append(BASE_DIR)
try:
    from marketing_agent_service import MarketingAgent, load_marketing_config, save_marketing_config
    mkt_agent = MarketingAgent()
except Exception as _e:
    logging.warning(f"Erro ao importar MarketingAgent: {_e}")
    mkt_agent = None

@dp.callback_query(F.data == "adm_marketing_agent")
async def cb_adm_marketing_agent(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    cfg = load_marketing_config() if mkt_agent else {}
    auto_status = "🟩 ATIVO (Postando nos Horários Nobres)" if cfg.get("auto_enabled", True) else "🔴 PAUSADO"
    total_posts = cfg.get("total_posts", 0)
    last_post = cfg.get("last_post_timestamp", "Nenhum disparo ainda")
    if last_post != "Nenhum disparo ainda":
        try:
            dt = datetime.fromisoformat(last_post)
            last_post = dt.strftime("%d/%m/%Y às %H:%M")
        except Exception:
            pass

    text = (
        "🤖 <b>Agente Autônomo de Marketing & Divulgação — Brazil Key</b>\n"
        "<i>Motor de IA: Eden AI v3 · Modelos Oficiais Gratuitos (Gemma & Mistral)</i>\n\n"
        f"📡 <b>Status Operacional:</b> <code>ONLINE (Conectado à API Eden AI)</code>\n"
        f"⚙️ <b>Disparo em Horários Nobres:</b> <code>{auto_status}</code>\n"
        f"⏰ <b>Horários de Pico (Brasília):</b> <code>11h15 · 15h00 · 19h30</code>\n"
        f"📊 <b>Total de Anúncios Gerados:</b> <code>{total_posts}</code>\n"
        f"🕒 <b>Último Disparo:</b> <code>{last_post}</code>\n"
        f"🌐 <b>Canal Oficial:</b> @{CHANNEL_USERNAME}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "O agente fala no idioma nativo do usuário (<b>🇧🇷 PT-BR</b> ou <b>🇺🇸 EN-US</b>), lê os preços e estoques 100% reais da 5sim e constrói anúncios persuasivos de alta conversão com emoticons elegantes.\n\n"
        "Selecione uma ação:"
    )

    toggle_btn_text = "⏸️ Pausar Auto-Post" if cfg.get("auto_enabled", True) else "▶️ Ativar Auto-Post"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⚡ 🇧🇷 Postar no Canal (PT-BR)", callback_data="adm_mkt_post:pt-BR"),
            InlineKeyboardButton(text="⚡ 🇺🇸 Postar no Canal (EN-US)", callback_data="adm_mkt_post:en-US")
        ],
        [
            InlineKeyboardButton(text="⚡ 🌐 Postar no Canal (Bilíngue)", callback_data="adm_mkt_post:bilingual")
        ],
        [
            InlineKeyboardButton(text="📨 🚀 Transmissão Multilíngue (Broadcast IA)", callback_data="adm_mkt_broadcast_now")
        ],
        [
            InlineKeyboardButton(text="👁️ 🇧🇷 Prévia PT-BR", callback_data="adm_mkt_preview:pt-BR"),
            InlineKeyboardButton(text="👁️ 🇺🇸 Prévia EN-US", callback_data="adm_mkt_preview:en-US")
        ],
        [
            InlineKeyboardButton(text=f"🔄 ⏱️ {toggle_btn_text}", callback_data="adm_mkt_toggle_auto")
        ],
        [
            InlineKeyboardButton(text="⬅️ ⚙️ Voltar ao Painel Admin", callback_data="admin_panel")
        ]
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()

@dp.callback_query(F.data == "adm_mkt_toggle_auto")
async def cb_adm_mkt_toggle_auto(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    cfg = load_marketing_config()
    cfg["auto_enabled"] = not cfg.get("auto_enabled", True)
    save_marketing_config(cfg)
    st = "ativado" if cfg["auto_enabled"] else "pausado"
    await query.answer(f"Auto-post em horários nobres {st}!", show_alert=True)
    await cb_adm_marketing_agent(query)

@dp.callback_query(F.data.startswith("adm_mkt_post:"))
async def cb_adm_mkt_post_lang(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    target_lang = query.data.split(":")[1]
    lang_labels = {"pt-BR": "Português", "en-US": "Inglês", "bilingual": "Bilíngue"}
    lbl = lang_labels.get(target_lang, target_lang)
    await query.answer(f"⏳ Agente gerando anúncio em {lbl}...", show_alert=False)
    msg_wait = await query.message.reply(f"🤖 <i>Gerando anúncio visual em <b>{lbl}</b> com dados reais da 5sim e publicando no canal @{CHANNEL_USERNAME}...</i>", parse_mode="HTML")
    try:
        ok = await mkt_agent.post_to_channel(campaign_type="reabastecimento", lang=target_lang)
        if ok:
            await msg_wait.edit_text(f"✅ <b>Sucesso!</b> O anúncio em {lbl} foi gerado pela IA da Eden AI e publicado com sucesso no canal @{CHANNEL_USERNAME}!", parse_mode="HTML")
        else:
            await msg_wait.edit_text("❌ Falha ao publicar anúncio no canal. Verifique os logs.", parse_mode="HTML")
    except Exception as e:
        await msg_wait.edit_text(f"❌ Erro na execução do agente: {e}", parse_mode="HTML")
    await cb_adm_marketing_agent(query)

@dp.callback_query(F.data == "adm_mkt_broadcast_now")
async def cb_adm_mkt_broadcast_now(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    await query.answer("⏳ Agente iniciando transmissão multilíngue...", show_alert=False)
    msg_wait = await query.message.reply("🤖 <i>Gerando cópias em PT-BR e EN-US com Eden AI e transmitindo no privado de cada usuário conforme seu idioma...</i>", parse_mode="HTML")
    try:
        count = await mkt_agent.send_broadcast(campaign_type="urgencia")
        await msg_wait.edit_text(f"✅ <b>Transmissão Multilíngue Concluída!</b> Mensagens entregues no idioma de cada cliente para <code>{count}</code> usuário(s).", parse_mode="HTML")
    except Exception as e:
        await msg_wait.edit_text(f"❌ Erro na transmissão: {e}", parse_mode="HTML")
    await cb_adm_marketing_agent(query)

@dp.callback_query(F.data.startswith("adm_mkt_preview:"))
async def cb_adm_mkt_preview_lang(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    target_lang = query.data.split(":")[1]
    lang_labels = {"pt-BR": "Português (pt-BR)", "en-US": "English (en-US)", "bilingual": "Bilíngue"}
    lbl = lang_labels.get(target_lang, target_lang)
    await query.answer(f"⏳ Gerando prévia em {lbl}...", show_alert=False)
    msg_wait = await query.message.reply(f"🤖 <i>Gerando prévia em {lbl} com IA da Eden AI e dados reais...</i>", parse_mode="HTML")
    try:
        copy = await mkt_agent.generate_copy_async("reabastecimento", lang=target_lang)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Publicar Este Anúncio no Canal", callback_data="adm_mkt_publish_preview")],
            [InlineKeyboardButton(text="⬅️ Voltar ao Agente", callback_data="adm_marketing_agent")]
        ])
        await msg_wait.edit_text(
            f"👁️ <b>Prévia do Anúncio ({lbl}):</b>\n━━━━━━━━━━━━━━━━━━━━━━\n\n" + copy,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True
        )
    except Exception as e:
        await msg_wait.edit_text(f"❌ Erro ao gerar prévia: {e}", parse_mode="HTML")

@dp.callback_query(F.data == "adm_mkt_publish_preview")
async def cb_adm_mkt_publish_preview(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    html_full = getattr(query.message, "html_text", None) or query.message.text or ""
    divider = "━━━━━━━━━━━━━━━━━━━━━━\n\n"
    if "Prévia do Anúncio" in html_full and divider in html_full:
        copy_text = html_full.split(divider, 1)[1].strip()
    else:
        copy_text = html_full
    ok = await mkt_agent.post_to_channel(text=copy_text)
    if ok:
        await query.answer("✅ Publicado no canal @BrazilSmSAlerts com sucesso!", show_alert=True)
        try:
            await query.message.delete()
        except Exception:
            pass
    else:
        await query.answer("❌ Erro ao publicar. Verifique permissões.", show_alert=True)

async def main():
    logging.info("🚀 Iniciando Brazil SmS Official Bot com Sistema Completo de Cores e Estética Brazil Key...")
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Menu Principal & Início"),
            BotCommand(command="loja", description="Loja de Números Virtuais"),
            BotCommand(command="saldo", description="Minha Carteira & Recargas"),
            BotCommand(command="site", description="Website Oficial & App PWA"),
            BotCommand(command="perfil", description="Meu Perfil de Cliente"),
            BotCommand(command="suporte", description="Suporte com IA 24h"),
            BotCommand(command="regras", description="Termos de Uso e Garantia"),
        ])
    except Exception as e:
        logging.warning(f"Aviso ao registrar comandos: {e}")

    mkt_task = None
    if mkt_agent:
        mkt_task = asyncio.create_task(mkt_agent.run_autonomous_loop())
        def _log_mkt_done(t: asyncio.Task) -> None:
            if not t.cancelled() and t.exception():
                logging.error(f"Agente de Marketing encerrou com erro: {t.exception()}")
        mkt_task.add_done_callback(_log_mkt_done)

    try:
        try:
            from keep_alive_engine import resilient_start_polling
        except ImportError:
            from FastRecvSMS.keep_alive_engine import resilient_start_polling
        await resilient_start_polling(bot, dp, heartbeat_interval=60)
    except Exception as e:
        logging.error(f"Erro no resilient_start_polling, fallback: {e}")
        await dp.start_polling(bot)
    finally:
        if mkt_task and not mkt_task.done():
            mkt_task.cancel()

if __name__ == "__main__":
    asyncio.run(main())
