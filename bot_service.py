import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import asyncio
import html
import io
import logging
import secrets
import threading
import json
import string
import hmac
import hashlib
import time
from datetime import datetime
from typing import Dict, Any, List, Optional
import httpx
import qrcode

from db_backend import DB_PATH, IS_POSTGRES, db_connect, db_label

from aiogram import Bot, Dispatcher, types, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton, BotCommand, WebAppInfo,
    BufferedInputFile
)

from fastrecvsms.models import OrderStatus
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
                bal_usd = float(data.get("balance", 0.0))
                try:
                    rate = get_usd_rate()
                except Exception:
                    rate = 5.80
                bal_brl = bal_usd * rate
                return {
                    "success": True,
                    "balance_usd": bal_usd,
                    "balance_rub": bal_usd,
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
    return {"success": False, "balance_usd": 0.0, "balance_rub": 0.0, "balance_brl": 0.0, "email": "", "rating": 0}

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
        if value_cents < 50:
            return {"ok": False, "error": "Valor mínimo do PIX PushinPay é R$ 0,50. Recarregue saldo pela carteira para comprar itens abaixo de R$ 0,50."}
        payload: dict[str, Any] = {"value": value_cents}
        eff_wh = webhook_url
        if eff_wh is None and WEBSITE_URL.startswith("https://"):
            eff_wh = f"{WEBSITE_URL.rstrip('/')}/webhook/pushinpay"
        if eff_wh:
            payload["webhook_url"] = eff_wh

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
        nonce = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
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
        nonce = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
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

_db_connect = db_connect


def init_db():
    conn = _db_connect()
    cur = conn.cursor()
    if not IS_POSTGRES:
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
                created_at TEXT,
                country TEXT DEFAULT '',
                service_code TEXT DEFAULT '',
                sms_code TEXT DEFAULT '',
                sms_text TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                chat_id INTEGER DEFAULT 0,
                message_id INTEGER DEFAULT 0
            )
        """)
        for alter_sql in (
            "ALTER TABLE orders ADD COLUMN country TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN service_code TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN sms_code TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN sms_text TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN updated_at TEXT DEFAULT ''",
            "ALTER TABLE orders ADD COLUMN chat_id INTEGER DEFAULT 0",
            "ALTER TABLE orders ADD COLUMN message_id INTEGER DEFAULT 0",
        ):
            try:
                cur.execute(alter_sql)
            except Exception:
                pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS pending_payments (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                gateway TEXT NOT NULL,
                payment_id TEXT NOT NULL,
                service_type TEXT DEFAULT '',
                item_id TEXT DEFAULT '',
                amount REAL NOT NULL,
                status TEXT DEFAULT 'PENDING',
                chat_id INTEGER DEFAULT 0,
                message_id INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_pending_gw_pid ON pending_payments (gateway, payment_id)"
        )
        cur.execute("""
            CREATE TABLE IF NOT EXISTS processed_payments (
                payment_key TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                amount REAL NOT NULL,
                order_id TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
    defaults = {
        'pricing_mode': os.getenv('PRICING_MODE', 'auto'),
        'global_margin_pct': os.getenv('GLOBAL_MARGIN_PCT', '140'),
        'default_pix_gateway': os.getenv('DEFAULT_PIX_GATEWAY', 'pushinpay'),
        'gateway_pushinpay_active': '1',
        'gateway_oasyfy_active': '0',
        'gateway_mercadopago_active': '0',
        'gateway_binance_active': '0',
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
        cur.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
            (k, v),
        )

    # Se variáveis de ambiente estiverem preenchidas, aplica seed inicial caso valor no banco esteja vazio
    seed_json = os.getenv("SETTINGS_SEED_JSON", "").strip()
    if seed_json:
        try:
            for sk, sv in json.loads(seed_json).items():
                cur.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                    (str(sk), str(sv)),
                )
        except Exception as _se:
            logging.warning(f"Aviso ao aplicar SETTINGS_SEED_JSON: {_se}")

    users_seed_json = os.getenv("USERS_SEED_JSON", "").strip()
    if users_seed_json:
        try:
            for u_row in json.loads(users_seed_json):
                cur.execute(
                    "INSERT INTO users (user_id, username, balance, total_spent, orders_count, created_at, language) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id) DO NOTHING",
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
        cur.execute(
            "INSERT INTO custom_prices (service, price) VALUES (?, ?) ON CONFLICT (service) DO NOTHING",
            (svc, pr),
        )

    cur.execute("SELECT key, value FROM settings")
    _settings_rows = dict(cur.fetchall())
    cur.execute("SELECT service, price FROM custom_prices")
    _prices_rows = {k: float(v) for k, v in cur.fetchall()}
    conn.commit()
    conn.close()
    return _settings_rows, _prices_rows

_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 15.0
_SETTINGS_CACHE: Dict[str, str] = {}
_SETTINGS_TS: float = 0.0
_PRICES_CACHE: Dict[str, float] = {}
_PRICES_TS: float = 0.0

_init_s, _init_p = init_db()
_SETTINGS_CACHE.update(_init_s)
_SETTINGS_TS = time.monotonic()
_PRICES_CACHE.update(_init_p)
_PRICES_TS = time.monotonic()

def _refresh_settings_cache() -> Dict[str, str]:
    global _SETTINGS_CACHE, _SETTINGS_TS
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("SELECT key, value FROM settings")
    rows = dict(cur.fetchall())
    conn.rollback()
    conn.close()
    _SETTINGS_CACHE = rows
    _SETTINGS_TS = time.monotonic()
    return rows

def get_setting(key: str, default: str = "") -> str:
    now = time.monotonic()
    if (now - _SETTINGS_TS) > _CACHE_TTL or not _SETTINGS_CACHE:
        with _CACHE_LOCK:
            if (time.monotonic() - _SETTINGS_TS) > _CACHE_TTL or not _SETTINGS_CACHE:
                _refresh_settings_cache()
    return _SETTINGS_CACHE.get(key, default)

def set_setting(key: str, value: str):
    global _SETTINGS_TS
    val_str = str(value)
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (key, val_str),
    )
    conn.commit()
    conn.close()
    with _CACHE_LOCK:
        _SETTINGS_CACHE[key] = val_str
        _SETTINGS_TS = time.monotonic()

def get_all_prices() -> Dict[str, float]:
    global _PRICES_CACHE, _PRICES_TS
    now = time.monotonic()
    if (now - _PRICES_TS) > _CACHE_TTL:
        with _CACHE_LOCK:
            if (time.monotonic() - _PRICES_TS) > _CACHE_TTL:
                conn = _db_connect()
                cur = conn.cursor()
                cur.execute("SELECT service, price FROM custom_prices")
                rows = {k: float(v) for k, v in cur.fetchall()}
                conn.rollback()
                conn.close()
                _PRICES_CACHE = rows
                _PRICES_TS = time.monotonic()
    return dict(_PRICES_CACHE)

def set_item_price(service: str, price: float):
    global _PRICES_TS
    p_val = float(price)
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO custom_prices (service, price) VALUES (?, ?) ON CONFLICT (service) DO UPDATE SET price = EXCLUDED.price",
        (service, p_val),
    )
    conn.commit()
    conn.close()
    with _CACHE_LOCK:
        _PRICES_CACHE[service] = p_val
        _PRICES_TS = time.monotonic()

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
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("SELECT user_id, balance, orders_count FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    is_new = False
    if not row:
        cur.execute(
            "INSERT INTO users (user_id, username, balance, created_at, language) VALUES (?, ?, 0.0, ?, 'pt-BR')",
            (user_id, username or "", datetime.now().isoformat()),
        )
        conn.commit()
        res = (user_id, 0.0, 0)
        is_new = True
    else:
        res = row
    conn.close()
    return res, is_new

def get_user_profile_data(user_id: int):
    try:
        conn = _db_connect()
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
        conn = _db_connect()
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
        conn = _db_connect()
        cur = conn.cursor()
        cur.execute("UPDATE users SET language = ? WHERE user_id = ?", (lang, user_id))
        conn.commit()
        conn.close()
    except Exception as e:
        logging.error(f"Erro ao salvar idioma do usuário: {e}")

def add_balance(user_id: int, amount: float) -> float:
    get_user_or_create(user_id)
    amt = round(float(amount), 2)
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")
    cur.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amt, user_id))
    cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.commit()
    conn.close()
    return round(float(row[0]), 2) if row else amt

def deduct_balance(user_id: int, amount: float, count_as_order: bool = True) -> None:
    amt = round(float(amount), 2)
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")
    if count_as_order:
        cur.execute(
            "UPDATE users SET balance = CASE WHEN balance - ? > 0.0 THEN balance - ? ELSE 0.0 END, "
            "total_spent = total_spent + ?, orders_count = orders_count + 1 WHERE user_id = ?",
            (amt, amt, amt, user_id),
        )
    else:
        cur.execute(
            "UPDATE users SET balance = CASE WHEN balance - ? > 0.0 THEN balance - ? ELSE 0.0 END WHERE user_id = ?",
            (amt, amt, user_id),
        )
    conn.commit()
    conn.close()

def deduct_balance_atomic(user_id: int, amount: float) -> tuple[bool, float]:
    """Debita saldo atomicamente somente se balance >= amount. Retorna (ok, saldo_atual)."""
    get_user_or_create(user_id)
    amt = round(float(amount), 2)
    conn = _db_connect()
    cur = conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "UPDATE users SET balance = balance - ?, total_spent = total_spent + ?, orders_count = orders_count + 1 "
            "WHERE user_id = ? AND balance + 1e-6 >= ?",
            (amt, amt, user_id, amt),
        )
        ok = cur.rowcount == 1
        cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        conn.commit()
        return ok, (round(float(row[0]), 2) if row else 0.0)
    finally:
        conn.close()

def save_pending_payment(
    user_id: int,
    kind: str,
    gateway: str,
    payment_id: str,
    amount: float,
    service_type: str = "",
    item_id: str = "",
) -> str:
    token = secrets.token_hex(6)
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO pending_payments (token, user_id, kind, gateway, payment_id, service_type, item_id, amount, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)",
        (token, int(user_id), kind, gateway, str(payment_id), service_type, item_id, round(float(amount), 2), datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()
    return token

def attach_pending_payment_msg(token: str, chat_id: int, message_id: int) -> None:
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute(
        "UPDATE pending_payments SET chat_id = ?, message_id = ? WHERE token = ?",
        (int(chat_id), int(message_id), token),
    )
    conn.commit()
    conn.close()

def get_pending_payment(token: str) -> Optional[Dict[str, Any]]:
    conn = _db_connect()
    cur = conn.cursor()
    row = cur.execute(
        "SELECT token, user_id, kind, gateway, payment_id, service_type, item_id, amount, status, chat_id, message_id, created_at "
        "FROM pending_payments WHERE token = ?",
        (token,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "token": row[0],
        "user_id": int(row[1]),
        "kind": row[2],
        "gateway": row[3],
        "payment_id": row[4],
        "service_type": row[5],
        "item_id": row[6],
        "amount": float(row[7]),
        "status": row[8],
        "chat_id": int(row[9] or 0),
        "message_id": int(row[10] or 0),
        "created_at": row[11],
    }

def get_pending_payment_by_gateway_id(gateway: str, payment_id: str) -> Optional[Dict[str, Any]]:
    conn = _db_connect()
    cur = conn.cursor()
    row = cur.execute(
        "SELECT token, user_id, kind, gateway, payment_id, service_type, item_id, amount, status, chat_id, message_id, created_at "
        "FROM pending_payments WHERE gateway = ? AND payment_id = ? ORDER BY created_at DESC LIMIT 1",
        (gateway, str(payment_id)),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "token": row[0],
        "user_id": int(row[1]),
        "kind": row[2],
        "gateway": row[3],
        "payment_id": row[4],
        "service_type": row[5],
        "item_id": row[6],
        "amount": float(row[7]),
        "status": row[8],
        "chat_id": int(row[9] or 0),
        "message_id": int(row[10] or 0),
        "created_at": row[11],
    }

def claim_payment_atomic(
    gateway: str,
    payment_id: str,
    user_id: int,
    kind: str,
    amount: float,
    order_id: str = "",
    token: str = "",
) -> bool:
    """Garante processamento idempotente exato de um pagamento (1 única vez)."""
    payment_key = f"{gateway}:{payment_id}"
    conn = _db_connect()
    cur = conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "INSERT INTO processed_payments (payment_key, user_id, kind, amount, order_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (payment_key) DO NOTHING",
            (payment_key, int(user_id), kind, round(float(amount), 2), str(order_id), datetime.now().isoformat()),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        if token:
            cur.execute("UPDATE pending_payments SET status = 'PAID' WHERE token = ?", (token,))
        else:
            cur.execute(
                "UPDATE pending_payments SET status = 'PAID' WHERE gateway = ? AND payment_id = ?",
                (gateway, str(payment_id)),
            )
        conn.commit()
        return True
    finally:
        conn.close()

def save_order_record(
    order_id: str,
    user_id: int,
    service_label: str,
    phone: str,
    price: float,
    country: str = "",
    service_code: str = "",
    chat_id: int = 0,
    message_id: int = 0,
) -> None:
    now_iso = datetime.now().isoformat()
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO orders (order_id, user_id, service, phone, price, status, created_at, country, service_code, updated_at, chat_id, message_id) "
        "VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (order_id) DO UPDATE SET user_id = EXCLUDED.user_id, service = EXCLUDED.service, phone = EXCLUDED.phone, "
        "price = EXCLUDED.price, status = EXCLUDED.status, country = EXCLUDED.country, service_code = EXCLUDED.service_code, "
        "updated_at = EXCLUDED.updated_at, chat_id = EXCLUDED.chat_id, message_id = EXCLUDED.message_id",
        (str(order_id), int(user_id), service_label, phone, round(float(price), 2), now_iso, country, service_code, now_iso, int(chat_id), int(message_id)),
    )
    conn.commit()
    conn.close()

def get_order_record(order_id: str) -> Optional[Dict[str, Any]]:
    conn = _db_connect()
    cur = conn.cursor()
    row = cur.execute(
        "SELECT order_id, user_id, service, phone, price, status, created_at, country, service_code, sms_code, sms_text, chat_id, message_id "
        "FROM orders WHERE order_id = ?",
        (str(order_id),),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "order_id": row[0],
        "user_id": int(row[1]),
        "service": row[2],
        "phone": row[3],
        "price": float(row[4]),
        "status": row[5],
        "created_at": row[6],
        "country": row[7] or "",
        "service_code": row[8] or "",
        "sms_code": row[9] or "",
        "sms_text": row[10] or "",
        "chat_id": int(row[11] or 0),
        "message_id": int(row[12] or 0),
    }

def update_order_completed(order_id: str, sms_code: str, sms_text: str) -> bool:
    conn = _db_connect()
    cur = conn.cursor()
    cur.execute("BEGIN IMMEDIATE")
    cur.execute(
        "UPDATE orders SET status = 'COMPLETED', sms_code = ?, sms_text = ?, updated_at = ? WHERE order_id = ? AND status = 'PENDING'",
        (sms_code or "", sms_text or "", datetime.now().isoformat(), str(order_id)),
    )
    changed = cur.rowcount == 1
    conn.commit()
    conn.close()
    return changed

def claim_order_refund_atomic(order_id: str, user_id: int) -> Optional[tuple[float, float]]:
    """Marca ordem PENDING -> CANCELLED e credita estorno uma única vez. Retorna (refund, novo_saldo) ou None."""
    conn = _db_connect()
    cur = conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "SELECT price FROM orders WHERE order_id = ? AND user_id = ? AND status = 'PENDING'",
            (str(order_id), int(user_id)),
        )
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return None
        refund = round(float(row[0]), 2)
        cur.execute(
            "UPDATE orders SET status = 'CANCELLED', updated_at = ? WHERE order_id = ? AND user_id = ? AND status = 'PENDING'",
            (datetime.now().isoformat(), str(order_id), int(user_id)),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return None
        cur.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (refund, int(user_id)))
        cur.execute("SELECT balance FROM users WHERE user_id = ?", (int(user_id),))
        bal_row = cur.fetchone()
        conn.commit()
        return refund, (round(float(bal_row[0]), 2) if bal_row else refund)
    finally:
        conn.close()

def get_recent_pending_orders(max_age_seconds: int = 960) -> List[Dict[str, Any]]:
    conn = _db_connect()
    cur = conn.cursor()
    rows = cur.execute(
        "SELECT order_id, user_id, service, phone, price, created_at, chat_id, message_id FROM orders WHERE status = 'PENDING'"
    ).fetchall()
    conn.close()
    now_ts = time.time()
    out = []
    for r in rows:
        try:
            age = now_ts - datetime.fromisoformat(r[5]).timestamp()
        except Exception:
            age = 0.0
        if age <= max_age_seconds:
            out.append({
                "order_id": r[0],
                "user_id": int(r[1]),
                "service": r[2],
                "phone": r[3],
                "price": float(r[4]),
                "created_at": r[5],
                "chat_id": int(r[6] or r[1]),
                "message_id": int(r[7] or 0),
            })
    return out

def get_stats():
    conn = _db_connect()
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
    """Teclado inline reutilizável de recarga da carteira respeitando o mínimo configurado."""
    try:
        min_amt = float(get_setting("min_topup_amount", "5.0"))
    except Exception:
        min_amt = 5.0
    presets = [
        (5, "🟢 R$ 5,00"),
        (10, "🔵 R$ 10,00"),
        (20, "🟣 R$ 20,00"),
        (50, "🟠 R$ 50,00"),
        (100, "💎 R$ 100,00"),
    ]
    btns = [
        InlineKeyboardButton(text=lbl, callback_data=f"topup:{val}")
        for val, lbl in presets
        if val + 1e-6 >= min_amt
    ]
    btns.append(InlineKeyboardButton(text="✏️ Outro Valor", callback_data="topup_custom"))
    rows = [btns[i:i + 3] for i in range(0, len(btns), 3)]
    rows.append([InlineKeyboardButton(text="« Voltar ao Menu", callback_data="back_to_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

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

def _resolve_item_spec(service_type: str, item_id: str) -> tuple[str, str, str, float]:
    """Retorna (item_title, api_service, api_country, official_price_brl)."""
    if service_type == "whatsapp":
        country_info = next((c for c in WHATSAPP_COUNTRIES if c["code"] == item_id), None)
        title = (
            f"WhatsApp {country_info['flag']} {country_info['name']}"
            if country_info
            else f"WhatsApp 🌐 {item_id.upper()}"
        )
        price = (
            calculate_wa_country_price(country_info)
            if country_info
            else calculate_wa_country_price({"code": item_id, "cost_usd": 0.50})
        )
        return title, "whatsapp", item_id, price

    svc_item = next((s for s in ALL_SERVICES_CATALOG if s["code"] == item_id), None)
    if svc_item:
        title = f"{svc_item.get('icon', '📱')} {svc_item['name']}"
        base_usd = float(svc_item.get("cost_usd", svc_item.get("cost_rub", 0.05)))
    else:
        br_info = BRAZIL_SERVICES.get(item_id, {})
        title = f"📱 {item_id.capitalize()}"
        base_usd = float(br_info.get("cost_usd", 0.10))
    price = calculate_service_price(item_id, base_usd)
    return title, item_id, "brazil", price


def payment_options_kb(service_type: str, item_id: str, price: float, user_balance: float) -> InlineKeyboardMarkup:
    st_char = "w" if service_type == "whatsapp" else "s"
    rows = []
    # 1. Opção Saldo em Conta (Fundo Verde style="success")
    rows.append([InlineKeyboardButton(text=f"💰 Saldo em Carteira (R$ {user_balance:.2f})", callback_data=f"po:b:{st_char}:{item_id}", style="success")])

    # 2. Gateways Ativos e Configurados (callback_data compacto <= 40 bytes)
    if get_setting("gateway_pushinpay_active", "1") == "1" and get_setting("pushinpay_token", "").strip():
        rows.append([InlineKeyboardButton(text="💠 PIX Instantâneo (PushinPay)", callback_data=f"po:p:{st_char}:{item_id}", style="primary")])
    if get_setting("gateway_oasyfy_active", "0") == "1" and get_setting("oasyfy_secret_key", "").strip():
        rows.append([InlineKeyboardButton(text="⚡ PIX Instantâneo (Oasyfy)", callback_data=f"po:o:{st_char}:{item_id}", style="primary")])
    if get_setting("gateway_binance_active", "0") == "1" and get_setting("binance_api_key", "").strip() and get_setting("binance_secret_key", "").strip():
        rows.append([InlineKeyboardButton(text="💎 Binance Pay (USDT)", callback_data=f"po:n:{st_char}:{item_id}", style="primary")])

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
    if get_setting("gateway_pushinpay_active", "1") == "1" and get_setting("pushinpay_token", "").strip():
        rows.append([InlineKeyboardButton(text="🟦 💠 PIX Instantâneo (PushinPay)", callback_data=f"topup_api:pushinpay:{amount:.2f}")])
    if get_setting("gateway_oasyfy_active", "0") == "1" and get_setting("oasyfy_secret_key", "").strip():
        rows.append([InlineKeyboardButton(text="🟪 💠 PIX Instantâneo (Oasyfy)", callback_data=f"topup_api:oasyfy:{amount:.2f}")])
    if get_setting("gateway_binance_active", "0") == "1" and get_setting("binance_api_key", "").strip() and get_setting("binance_secret_key", "").strip():
        rows.append([InlineKeyboardButton(text="🟨 💎 Binance Pay (USDT Cripto)", callback_data=f"topup_api:binance:{amount:.2f}")])

    rows.append([InlineKeyboardButton(text="⬅️ Escolher Outro Valor", callback_data="balance")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# --- HANDLERS PRINCIPAIS ---

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    user_info, is_new = get_user_or_create(message.from_user.id, message.from_user.username or "")
    first_name = html.escape(message.from_user.first_name or "Cliente")
    u_lang = get_user_language(message.from_user.id)

    # Parse opcional de deep link vindo do Website PWA (ex: /start wa_brazil ou /start svc_telegram)
    parts = (message.text or "").strip().split(maxsplit=1)
    start_arg = parts[1].strip() if len(parts) > 1 else ""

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

    # 2. Se houver deep link de item específico vindo do Website, abrir o item direto
    if start_arg.startswith("wa_") or start_arg.startswith("svc_"):
        svc_type = "whatsapp" if start_arg.startswith("wa_") else "service"
        item_id = start_arg.split("_", 1)[1].strip().lower()
        if item_id:
            item_title, _, _, item_price = _resolve_item_spec(svc_type, item_id)
            item_text = (
                "🛒 <b>Confirmação do Pedido — Brazil SmS Store</b>\n\n"
                f"📱 <b>Serviço:</b> {html.escape(item_title)}\n"
                f"💵 <b>Valor da Ativação:</b> R$ {item_price:.2f}\n"
                f"💰 <b>Seu Saldo em Conta:</b> R$ {user_info[1]:.2f}\n\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "Selecione como deseja realizar o pagamento:"
            )
            await message.answer(
                item_text,
                parse_mode="HTML",
                reply_markup=payment_options_kb(svc_type, item_id, item_price, user_info[1]),
            )
            return

    # 3. Enviar o painel visual interativo com os botões da loja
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
) -> types.Message:
    """Edita texto se possível (ignorando 'message is not modified'); se for foto, apaga e reenvia."""
    if getattr(message, "photo", None) or getattr(message, "document", None):
        try:
            await message.delete()
        except Exception:
            pass
        return await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
    try:
        edited = await message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
        return edited if isinstance(edited, types.Message) else message
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return message
        return await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
    except Exception:
        return await message.answer(text, parse_mode="HTML", reply_markup=reply_markup)


async def send_pix_qr_photo(
    query: CallbackQuery,
    amount: float,
    pix_code: str,
    pix_id: str,
    gateway_label: str,
    verify_cb: str,
    cancel_cb: str,
    item_title: str = "",
) -> types.Message:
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
        "<i>(Escaneie o QR Code acima ou toque no código para copiar e pagar no app do seu banco! Liberação automática após pagamento.)</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=verify_lbl, callback_data=verify_cb)],
        [InlineKeyboardButton(text=cancel_lbl, callback_data=cancel_cb)],
    ])
    try:
        await query.message.delete()
    except Exception:
        pass
    sent = await query.message.answer_photo(
        photo=BufferedInputFile(buf.getvalue(), filename="pix.png"),
        caption=caption,
        parse_mode="HTML",
        reply_markup=kb,
    )
    await query.answer()
    return sent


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
    await _safe_replace_or_answer(query.message, text, reply_markup=whatsapp_countries_kb(page))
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
    await _safe_replace_or_answer(query.message, text, reply_markup=more_services_kb(page))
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

    country_info = next((c for c in WHATSAPP_COUNTRIES if c["code"] == country_code), None)
    if country_info and country_info.get("stock", 1) == 0:
        await query.answer("🔴 Este país está temporariamente esgotado (sem estoque)! Selecione um país com indicador verde 🟢.", show_alert=True)
        return
    item_title, _, _, price = _resolve_item_spec("whatsapp", country_code)

    u, _ = get_user_or_create(query.from_user.id, query.from_user.username or "")
    text = (
        "🛒 <b>Confirmação do Pedido — Brazil SmS Store</b>\n\n"
        f"📱 <b>Serviço:</b> {html.escape(item_title)}\n"
        f"💵 <b>Valor da Ativação:</b> R$ {price:.2f}\n"
        f"💰 <b>Seu Saldo em Conta:</b> R$ {u[1]:.2f}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Selecione como deseja realizar o pagamento:"
    )
    await _safe_replace_or_answer(
        query.message,
        text,
        reply_markup=payment_options_kb("whatsapp", country_code, price, u[1]),
    )
    await query.answer()

@dp.callback_query(F.data.startswith("buy:"))
async def cb_buy_item_select_payment(query: CallbackQuery):
    parts = query.data.split(":")
    service = parts[1]
    item_title, _, _, price = _resolve_item_spec("service", service)

    u, _ = get_user_or_create(query.from_user.id, query.from_user.username or "")
    text = (
        "🛒 <b>Confirmação do Pedido — Brazil SmS Store</b>\n\n"
        f"📱 <b>Serviço:</b> {html.escape(item_title)} (Brasil 🇧🇷)\n"
        f"💵 <b>Valor da Ativação:</b> R$ {price:.2f}\n"
        f"💰 <b>Seu Saldo em Conta:</b> R$ {u[1]:.2f}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Selecione como deseja realizar o pagamento:"
    )
    await _safe_replace_or_answer(
        query.message,
        text,
        reply_markup=payment_options_kb("service", service, price, u[1]),
    )
    await query.answer()

# --- INTEGRAÇÃO ASSÍNCRONA 5SIM, POLLING AUTOMÁTICO & ENTREGA SMS ---

_ACTIVE_ORDER_POLLERS: Dict[str, asyncio.Task] = {}

def _5sim_buy_sync(api_service: str, api_country: str):
    with FiveSimProvider(api_key=FIVESIM_KEY) as p:
        return p.buy_number(service=api_service, country=api_country, operator="any")

def _5sim_check_sync(order_id: str):
    with FiveSimProvider(api_key=FIVESIM_KEY) as p:
        return p.check_order(order_id)

def _5sim_cancel_sync(order_id: str) -> bool:
    with FiveSimProvider(api_key=FIVESIM_KEY) as p:
        return p.cancel_order(order_id)

def _5sim_finish_sync(order_id: str) -> bool:
    with FiveSimProvider(api_key=FIVESIM_KEY) as p:
        return p.finish_order(order_id)

def _format_supplier_error(err: Exception, item_title: str) -> str:
    err_msg = str(err)
    low = err_msg.lower()
    if "not enough" in low or "balance" in low:
        return "Saldo insuficiente temporariamente na conta do fornecedor (5sim.net) para ativar este número."
    if "no free" in low or "no numbers" in low:
        return f"Estoque temporariamente esgotado para {item_title} no momento. Tente outro país ou serviço."
    if "invalid 5sim api key" in low or "401" in low:
        return "Credencial da API do fornecedor inválida ou expirada."
    return f"Indisponibilidade temporária do fornecedor: {err_msg[:180]}"

def _build_waiting_sms_kb(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Checar SMS", callback_data=f"co:{order_id}")],
        [InlineKeyboardButton(text="❌ Cancelar e Estornar", callback_data=f"xo:{order_id}")],
        [InlineKeyboardButton(text="« Voltar à Loja", callback_data="shop")],
    ])

async def _deliver_sms_to_user(
    order_id: str,
    svc_label: str,
    sms_code: str,
    sms_text: str,
    edit_message: Optional[types.Message] = None,
    chat_id: int = 0,
) -> bool:
    """Conclui pedido atomicamente e entrega o código SMS recebido ao cliente."""
    changed = update_order_completed(order_id, sms_code, sms_text)
    if not changed:
        return False

    try:
        await asyncio.to_thread(_5sim_finish_sync, order_id)
    except Exception as exc:
        logging.debug(f"Aviso ao finalizar ordem {order_id} na 5sim: {exc}")

    code_val = sms_code or sms_text or "Código recebido"
    full_msg = sms_text or code_val
    delivered_text = (
        f"🎉 <b>SMS RECEBIDO COM SUCESSO!</b>\n\n"
        f"🆔 <b>Pedido:</b> <code>{html.escape(str(order_id))}</code>\n"
        f"🔑 <b>Código de Ativação:</b> <code>{html.escape(str(code_val))}</code>\n"
        f"📩 <b>Mensagem Completa:</b>\n<code>{html.escape(str(full_msg))}</code>\n\n"
        "✅ Sua ativação foi concluída com sucesso! Obrigado por comprar na <b>Brazil SmS Store</b>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍️ Comprar Outro Número", callback_data="shop")],
        [InlineKeyboardButton(text="« Menu Principal", callback_data="back_to_menu")],
    ])
    try:
        if edit_message is not None:
            await _safe_replace_or_answer(edit_message, delivered_text, reply_markup=kb)
        elif chat_id:
            await bot.send_message(chat_id=chat_id, text=delivered_text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:
        logging.error(f"Erro ao entregar mensagem SMS ao chat {chat_id}: {exc}")

    sms_feed = (
        "⚡ <b>SMS RECEBIDO COM SUCESSO!</b>\n\n"
        f"📱 <b>Serviço:</b> {html.escape(svc_label.upper())}\n"
        "🔑 <b>Código Entregue:</b> <i>Recebido com sucesso pelo cliente!</i>\n"
        "✅ <b>Status:</b> Ativação 100% verificada e concluída!\n\n"
        "<i>Adquira ativações instantâneas na Brazil SmS Store!</i>"
    )
    asyncio.create_task(post_to_feed(sms_feed, alert_type="sale"))
    return True

async def _refund_expired_order_and_notify(order_id: str, user_id: int, chat_id: int, reason: str) -> None:
    res = claim_order_refund_atomic(order_id, user_id)
    if not res:
        return
    refund_amt, new_bal = res
    if not chat_id:
        return
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"⏰ <b>Pedido Cancelado & Saldo Estornado</b>\n\n"
                f"🆔 <b>Pedido:</b> <code>{html.escape(str(order_id))}</code>\n"
                f"📌 <b>Motivo:</b> {html.escape(reason)}\n"
                f"💵 <b>Valor Reembolsado:</b> <code>R$ {refund_amt:.2f}</code>\n"
                f"💰 <b>Novo Saldo:</b> <code>R$ {new_bal:.2f}</code>"
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🛍️ Ir para Loja", callback_data="shop")],
                [InlineKeyboardButton(text="« Menu Principal", callback_data="back_to_menu")],
            ]),
        )
    except Exception as exc:
        logging.error(f"Erro ao notificar estorno automático da ordem {order_id}: {exc}")

def _has_delivered_sms(info: Any) -> bool:
    """Na 5sim, status RECEIVED indica número alocado aguardando SMS; só há SMS entregue quando code/text existem."""
    return bool((getattr(info, "sms_code", None) or "").strip() or (getattr(info, "sms_text", None) or "").strip())

async def _poll_order_sms_loop(order_id: str, user_id: int, chat_id: int, svc_label: str) -> None:
    """Monitora o pedido na 5sim em background e entrega o SMS ou estorna em timeout (15 min)."""
    started = time.time()
    max_wait = 900.0
    try:
        while (time.time() - started) < max_wait:
            delay = 6.0 if (time.time() - started) < 120.0 else 12.0
            await asyncio.sleep(delay)

            rec = get_order_record(order_id)
            if not rec or rec["status"] != "PENDING":
                return

            try:
                info = await asyncio.to_thread(_5sim_check_sync, order_id)
            except Exception as exc:
                logging.debug(f"Polling 5sim ordem {order_id}: {exc}")
                continue

            if _has_delivered_sms(info):
                await _deliver_sms_to_user(
                    order_id=order_id,
                    svc_label=svc_label,
                    sms_code=info.sms_code or "",
                    sms_text=info.sms_text or "",
                    chat_id=chat_id or user_id,
                )
                return

            if info.status in (OrderStatus.CANCELED, OrderStatus.TIMEOUT, OrderStatus.BANNED):
                await _refund_expired_order_and_notify(
                    order_id=order_id,
                    user_id=user_id,
                    chat_id=chat_id or user_id,
                    reason=f"Ordem encerrada pela operadora ({info.status.value}) sem SMS.",
                )
                return

        # Expirou o prazo de 15 min sem SMS -> tentar cancelar na 5sim e estornar
        rec = get_order_record(order_id)
        if not rec or rec["status"] != "PENDING":
            return
        try:
            info = await asyncio.to_thread(_5sim_check_sync, order_id)
            if _has_delivered_sms(info):
                await _deliver_sms_to_user(
                    order_id=order_id,
                    svc_label=svc_label,
                    sms_code=info.sms_code or "",
                    sms_text=info.sms_text or "",
                    chat_id=chat_id or user_id,
                )
                return
            cancelled = await asyncio.to_thread(_5sim_cancel_sync, order_id)
            if cancelled or info.status in (OrderStatus.CANCELED, OrderStatus.TIMEOUT):
                await _refund_expired_order_and_notify(
                    order_id=order_id,
                    user_id=user_id,
                    chat_id=chat_id or user_id,
                    reason="Tempo limite de 15 minutos excedido sem recebimento do SMS.",
                )
        except Exception as exc:
            logging.warning(f"Falha ao expirar/cancelar ordem {order_id}: {exc}")
    finally:
        _ACTIVE_ORDER_POLLERS.pop(str(order_id), None)

def schedule_order_poller(order_id: str, user_id: int, chat_id: int, svc_label: str) -> None:
    oid = str(order_id)
    existing = _ACTIVE_ORDER_POLLERS.get(oid)
    if existing and not existing.done():
        return
    try:
        _ACTIVE_ORDER_POLLERS[oid] = asyncio.create_task(
            _poll_order_sms_loop(oid, int(user_id), int(chat_id or user_id), svc_label)
        )
    except RuntimeError:
        pass

async def resume_pending_order_pollers() -> None:
    """Reagenda polling automático para ordens PENDING recentes após restart do servidor."""
    for rec in get_recent_pending_orders():
        schedule_order_poller(
            order_id=rec["order_id"],
            user_id=rec["user_id"],
            chat_id=rec["chat_id"] or rec["user_id"],
            svc_label=rec["service"],
        )

async def _execute_order_purchase_and_reply(
    user_id: int,
    chat_id: int,
    service_type: str,
    item_id: str,
    price: float,
    gw_label: str,
    target_message: Optional[types.Message] = None,
    paid_via_balance: bool = False,
) -> tuple[bool, Optional[str]]:
    """Compra número na 5sim sem bloquear o event loop, grava pedido e inicia polling automático."""
    item_title, api_service, api_country, _ = _resolve_item_spec(service_type, item_id)
    svc_label = f"{api_service}_{api_country}"
    order = await asyncio.to_thread(_5sim_buy_sync, api_service, api_country)
    oid = str(order.id)

    save_order_record(
        order_id=oid,
        user_id=user_id,
        service_label=svc_label,
        phone=order.phone,
        price=price,
        country=api_country,
        service_code=api_service,
        chat_id=chat_id,
        message_id=target_message.message_id if target_message else 0,
    )

    _, bal_after, _ = get_user_or_create(user_id)[0]
    bal_line = f"💰 <b>Saldo Restante:</b> R$ {bal_after:.2f}\n\n" if paid_via_balance else "\n"
    header = "🎉 <b>Número Adquirido com Sucesso!</b>" if paid_via_balance else "✅ <b>Pagamento Confirmado & Número Liberado!</b>"
    order_msg = (
        f"{header}\n\n"
        f"📱 <b>Número:</b> <code>{html.escape(str(order.phone))}</code>\n"
        f"🏷️ <b>Serviço:</b> {html.escape(item_title)}\n"
        f"🆔 <b>ID do Pedido:</b> <code>{html.escape(oid)}</code>\n"
        f"{bal_line}"
        "⏳ <b>Aguardando SMS:</b> Insira o número no aplicativo. Assim que o código chegar, ele aparecerá aqui automaticamente.\n"
        "<i>(Tempo máximo de espera: 15 minutos)</i>"
    )
    kb = _build_waiting_sms_kb(oid)
    if target_message is not None:
        await _safe_replace_or_answer(target_message, order_msg, reply_markup=kb)
    else:
        await bot.send_message(chat_id=chat_id, text=order_msg, parse_mode="HTML", reply_markup=kb)

    schedule_order_poller(oid, user_id, chat_id, svc_label)

    user_lbl = anonymize_user(user_id)
    sale_feed = (
        "🔥 <b>NOVA COMPRA REALIZADA!</b>\n\n"
        f"👤 <b>Comprador:</b> {user_lbl}\n"
        f"📱 <b>Produto:</b> [SMS] {html.escape(item_title.upper())}\n"
        f"💵 <b>Valor:</b> R$ {price:.2f}\n"
        f"💠 <b>Método:</b> {html.escape(gw_label.upper())}\n"
        "✅ <b>Status:</b> Número entregue e aguardando SMS!\n\n"
        "<i>Compre ativações com entrega imediata em nossa loja!</i>"
    )
    asyncio.create_task(post_to_feed(sale_feed, alert_type="sale"))
    return True, oid

# --- PROCESSAMENTO UNIFICADO E IDEMPOTENTE DE PAGAMENTOS (BOTÃO & WEBHOOK) ---

async def _check_gateway_paid(gateway: str, payment_id: str, expected_amount: float) -> bool:
    if gateway == "pushinpay":
        token = get_setting("pushinpay_token", "")
        base_url = get_setting("pushinpay_base_url", "https://api.pushinpay.com.br/api")
        st = await PushinPayClient(token, base_url).check_pix_status(payment_id)
        if st.get("status") != "PAID":
            return False
        paid_cents = int(st.get("paid_cents", 0) or 0)
        expected_cents = int(round(expected_amount * 100))
        return paid_cents == 0 or (paid_cents + 1 >= expected_cents)
    if gateway == "oasyfy":
        pub_key = get_setting("oasyfy_public_key", "")
        sec_key = get_setting("oasyfy_secret_key", "")
        base_url = get_setting("oasyfy_base_url", "https://app.oasyfy.com/api/v1")
        st = await OasyfyClient(pub_key, sec_key, base_url).check_pix_status(payment_id)
        return st.get("status") == "PAID"
    if gateway == "binance":
        api_key = get_setting("binance_api_key", "")
        sec_key = get_setting("binance_secret_key", "")
        st = await BinancePayClient(api_key, sec_key).query_order(payment_id)
        return st.get("status") == "PAID"
    return False

async def fulfill_pending_payment(
    pp: Dict[str, Any],
    query: Optional[CallbackQuery] = None,
) -> str:
    """Verifica gateway e processa recarga ou compra direta exatamente 1 vez."""
    gw = pp["gateway"]
    payment_id = pp["payment_id"]
    amount = float(pp["amount"])
    user_id = int(pp["user_id"])
    kind = pp["kind"]
    token = pp.get("token", "")
    chat_id = int(pp.get("chat_id") or user_id)
    target_msg = query.message if query else None

    is_paid = await _check_gateway_paid(gw, payment_id, amount)
    if not is_paid:
        return "PENDING"

    if not claim_payment_atomic(gw, payment_id, user_id, kind, amount, token=token):
        return "ALREADY_PROCESSED"

    if kind == "topup":
        new_bal = add_balance(user_id, amount)
        gw_name = {"pushinpay": "PushinPay", "oasyfy": "Oasyfy", "binance": "Binance Pay"}.get(gw, gw.upper())
        msg_text = (
            f"✅ <b>Pagamento Confirmado na {gw_name}!</b>\n\n"
            f"💵 <b>Valor Creditado:</b> R$ {amount:.2f}\n"
            f"💰 <b>Novo Saldo:</b> R$ {new_bal:.2f}\n\n"
            "Acesse a <b>🛍️ Loja</b> e adquira seus números SMS!"
        )
        if target_msg is not None:
            await _safe_replace_or_answer(target_msg, msg_text, reply_markup=main_menu_kb(user_id))
        else:
            await bot.send_message(chat_id=chat_id, text=msg_text, parse_mode="HTML", reply_markup=main_menu_kb(user_id))

        user_lbl = anonymize_user(user_id)
        recharge_feed = (
            f"💳 <b>RECARGA DE CARTEIRA CONFIRMADA!</b>\n\n"
            f"👤 <b>Usuário:</b> {user_lbl}\n"
            f"💵 <b>Valor Creditado:</b> R$ {amount:.2f}\n"
            f"💠 <b>Método:</b> {gw_name}\n"
            "✅ <b>Status:</b> Saldo disponível na conta para compras imediatas!\n\n"
            "<i>Recarregue sua carteira e compre no bot com 1 clique!</i>"
        )
        asyncio.create_task(post_to_feed(recharge_feed, alert_type="recharge"))
        return "FULFILLED"

    # Compra direta: tentar ativar número na 5sim; se falhar, creditar saldo integral
    service_type = pp.get("service_type", "service")
    item_id = pp.get("item_id", "")
    item_title, _, _, _ = _resolve_item_spec(service_type, item_id)
    try:
        await _execute_order_purchase_and_reply(
            user_id=user_id,
            chat_id=chat_id,
            service_type=service_type,
            item_id=item_id,
            price=amount,
            gw_label=gw,
            target_message=target_msg,
            paid_via_balance=False,
        )
        return "FULFILLED"
    except Exception as exc:
        new_bal = add_balance(user_id, amount)
        reason = _format_supplier_error(exc, item_title)
        err_text = (
            f"✅ <b>Pagamento de R$ {amount:.2f} Confirmado com Sucesso!</b>\n\n"
            f"⚠️ <b>Aviso de Ativação ({html.escape(item_title)}):</b> {html.escape(reason)}\n\n"
            f"💡 <b>Seu dinheiro está 100% seguro:</b> O valor de <b>R$ {amount:.2f}</b> foi creditado na sua carteira "
            f"(Seu saldo: <code>R$ {new_bal:.2f}</code>).\n\n"
            "Você pode usar seu saldo na hora para outro país/serviço ou falar com o suporte:"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🛍️ Ir para Loja", callback_data="shop")],
            [InlineKeyboardButton(text="💬 Suporte Oficial", url=f"https://t.me/{SUPPORT_BOT_USERNAME}")],
        ])
        if target_msg is not None:
            await _safe_replace_or_answer(target_msg, err_text, reply_markup=kb)
        else:
            await bot.send_message(chat_id=chat_id, text=err_text, parse_mode="HTML", reply_markup=kb)
        return "CREDITED_FALLBACK"

# --- PROCESSAMENTO DO PAGAMENTO DE PEDIDO (SALDO OU GATEWAY) ---

_GW_CHAR_MAP = {"b": "balance", "p": "pushinpay", "o": "oasyfy", "m": "mercadopago", "n": "binance"}
_ST_CHAR_MAP = {"w": "whatsapp", "s": "service"}

async def _handle_order_payment(query: CallbackQuery, gateway: str, service_type: str, item_id: str) -> None:
    item_title, _, _, price = _resolve_item_spec(service_type, item_id)
    u, _ = get_user_or_create(query.from_user.id, query.from_user.username or "")

    # 1. Pagamento com Saldo em Conta (débito atômico após compra na 5sim, ou reserva atômica com estorno se falhar)
    if gateway == "balance":
        ok_bal, current_bal = deduct_balance_atomic(query.from_user.id, price)
        if not ok_bal:
            await _safe_replace_or_answer(
                query.message,
                f"⚠️ <b>Saldo Insuficiente na Carteira!</b>\n\n"
                f"🛒 <b>Produto:</b> {html.escape(item_title)}\n"
                f"💵 <b>Preço:</b> R$ {price:.2f}\n"
                f"💰 <b>Seu Saldo:</b> R$ {current_bal:.2f}\n\n"
                "Escolha um dos métodos de pagamento instantâneo abaixo para concluir:",
                reply_markup=payment_options_kb(service_type, item_id, price, current_bal),
            )
            await query.answer()
            return

        try:
            await _execute_order_purchase_and_reply(
                user_id=query.from_user.id,
                chat_id=query.message.chat.id,
                service_type=service_type,
                item_id=item_id,
                price=price,
                gw_label="Saldo",
                target_message=query.message,
                paid_via_balance=True,
            )
            await query.answer()
        except Exception as e:
            # Devolve saldo reservado caso a 5sim falhe
            p_amt = round(float(price), 2)
            conn = _db_connect()
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "UPDATE users SET balance = balance + ?, "
                "total_spent = CASE WHEN total_spent - ? > 0.0 THEN total_spent - ? ELSE 0.0 END, "
                "orders_count = CASE WHEN orders_count > 0 THEN orders_count - 1 ELSE 0 END WHERE user_id = ?",
                (p_amt, p_amt, p_amt, query.from_user.id),
            )
            row_b = cur.execute("SELECT balance FROM users WHERE user_id = ?", (query.from_user.id,)).fetchone()
            conn.commit()
            conn.close()
            restored = round(float(row_b[0]), 2) if row_b else current_bal

            reason = _format_supplier_error(e, item_title)
            await _safe_replace_or_answer(
                query.message,
                f"⚠️ <b>Não foi possível ativar o número agora!</b>\n\n"
                f"🛒 <b>Serviço:</b> {html.escape(item_title)}\n"
                f"📌 <b>Motivo:</b> {html.escape(reason)}\n\n"
                f"💡 <b>Fique tranquilo:</b> Nenhum centavo foi debitado da sua carteira (Seu saldo: <code>R$ {restored:.2f}</code>).",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="« Voltar à Loja", callback_data="shop")],
                    [InlineKeyboardButton(text="💬 Suporte Oficial", url=f"https://t.me/{SUPPORT_BOT_USERNAME}")],
                ]),
            )
            await query.answer()
        return

    # 2. PushinPay PIX Direto (token curto cp:<token> <= 15 bytes)
    if gateway == "pushinpay":
        token = get_setting("pushinpay_token", "")
        base_url = get_setting("pushinpay_base_url", "https://api.pushinpay.com.br/api")
        charge = await PushinPayClient(token, base_url).create_pix_charge(price)
        if not charge.get("ok"):
            await query.answer(f"Erro PushinPay: {charge.get('error')}", show_alert=True)
            return

        pix_id = charge.get("pix_id")
        pix_code = charge.get("copia_e_cola")
        pay_token = save_pending_payment(
            user_id=query.from_user.id,
            kind="direct",
            gateway="pushinpay",
            payment_id=pix_id,
            amount=price,
            service_type=service_type,
            item_id=item_id,
        )
        sent = await send_pix_qr_photo(
            query=query,
            amount=price,
            pix_code=pix_code,
            pix_id=pix_id,
            gateway_label="PushinPay",
            verify_cb=f"cp:{pay_token}",
            cancel_cb="shop",
            item_title=item_title,
        )
        attach_pending_payment_msg(pay_token, sent.chat.id, sent.message_id)
        return

    # 3. Oasyfy PIX Direto
    if gateway == "oasyfy":
        pub_key = get_setting("oasyfy_public_key", "")
        sec_key = get_setting("oasyfy_secret_key", "")
        base_url = get_setting("oasyfy_base_url", "https://app.oasyfy.com/api/v1")
        identifier = f"BSMS_ORD_{query.from_user.id}_{int(time.time())}"
        charge = await OasyfyClient(pub_key, sec_key, base_url).create_pix_charge(price, identifier)
        if not charge.get("ok"):
            await query.answer(f"Erro Oasyfy: {charge.get('error')}", show_alert=True)
            return

        pix_id = charge.get("pix_id")
        pix_code = charge.get("copia_e_cola")
        pay_token = save_pending_payment(
            user_id=query.from_user.id,
            kind="direct",
            gateway="oasyfy",
            payment_id=pix_id,
            amount=price,
            service_type=service_type,
            item_id=item_id,
        )
        sent = await send_pix_qr_photo(
            query=query,
            amount=price,
            pix_code=pix_code,
            pix_id=pix_id,
            gateway_label="Oasyfy",
            verify_cb=f"cp:{pay_token}",
            cancel_cb="shop",
            item_title=item_title,
        )
        attach_pending_payment_msg(pay_token, sent.chat.id, sent.message_id)
        return

    # 4. Binance Pay USDT
    if gateway == "binance":
        api_key = get_setting("binance_api_key", "")
        sec_key = get_setting("binance_secret_key", "")
        order = await BinancePayClient(api_key, sec_key).create_order(price, query.from_user.id, item_title)
        if not order.get("ok"):
            await query.answer(f"Erro Binance: {order.get('error')}", show_alert=True)
            return

        order_id = order.get("order_id")
        checkout_url = order.get("checkout_url")
        usdt_amt = order.get("amount_usdt")
        pay_token = save_pending_payment(
            user_id=query.from_user.id,
            kind="direct",
            gateway="binance",
            payment_id=order_id,
            amount=price,
            service_type=service_type,
            item_id=item_id,
        )
        text = (
            "💎 <b>Binance Pay (Cripto USDT) — Ativação de Número</b>\n\n"
            f"🛒 <b>Produto:</b> {html.escape(item_title)}\n"
            f"💵 <b>Valor:</b> R$ {price:.2f} (~ <code>{usdt_amt:.2f} USDT</code>)\n"
            f"🆔 <b>Ordem:</b> <code>{html.escape(str(order_id))}</code>\n\n"
            "Clique no botão abaixo para pagar com o App da Binance e depois confirme a liberação do número:"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Pagar com Binance App", url=checkout_url)],
            [InlineKeyboardButton(text="🔄 Já Paguei / Ativar Número", callback_data=f"cp:{pay_token}")],
            [InlineKeyboardButton(text="« Cancelar Pedido", callback_data="shop")],
        ])
        await _safe_replace_or_answer(query.message, text, reply_markup=kb)
        await query.answer()
        return

    await query.answer("Gateway selecionado indisponível no momento. Use PushinPay ou Saldo.", show_alert=True)

@dp.callback_query(F.data.startswith("po:"))
async def cb_process_order_compact(query: CallbackQuery):
    parts = query.data.split(":", 3)
    gw = _GW_CHAR_MAP.get(parts[1], parts[1])
    svc_type = _ST_CHAR_MAP.get(parts[2], "service")
    item_id = parts[3]
    await _handle_order_payment(query, gw, svc_type, item_id)

@dp.callback_query(F.data.startswith("pay_order:"))
async def cb_process_order_payment(query: CallbackQuery):
    parts = query.data.split(":")
    await _handle_order_payment(query, parts[1], parts[2], parts[3])

# --- VERIFICAÇÃO UNIFICADA DE PAGAMENTO (TOKEN CURTO & COMPATIBILIDADE) ---

@dp.callback_query(F.data.startswith("cp:"))
async def cb_check_pending_payment(query: CallbackQuery):
    token = query.data.split(":", 1)[1]
    pp = get_pending_payment(token)
    if not pp:
        await query.answer("⚠️ Cobrança não encontrada ou expirada.", show_alert=True)
        return
    if pp["user_id"] != query.from_user.id:
        await query.answer("⚠️ Esta cobrança pertence a outro usuário.", show_alert=True)
        return
    await query.answer("🔍 Verificando liquidação do pagamento...", show_alert=False)
    res = await fulfill_pending_payment(pp, query=query)
    if res == "PENDING":
        await query.answer("⏳ Pagamento ainda não confirmado. Aguarde alguns segundos e tente novamente.", show_alert=True)
    elif res == "ALREADY_PROCESSED":
        await query.answer("✅ Este pagamento já foi processado anteriormente!", show_alert=True)

@dp.callback_query(F.data.startswith("chk_direct:"))
async def cb_chk_direct_payment(query: CallbackQuery):
    parts = query.data.split(":")
    pp = {
        "token": "",
        "user_id": query.from_user.id,
        "kind": "direct",
        "gateway": parts[1],
        "payment_id": parts[2],
        "service_type": parts[3],
        "item_id": parts[4],
        "amount": float(parts[5]),
        "chat_id": query.message.chat.id,
    }
    await query.answer("🔍 Verificando liquidação do pagamento...", show_alert=False)
    res = await fulfill_pending_payment(pp, query=query)
    if res == "PENDING":
        await query.answer("⏳ Pagamento ainda não confirmado. Aguarde alguns instantes e tente novamente.", show_alert=True)
    elif res == "ALREADY_PROCESSED":
        await query.answer("✅ Este pagamento já foi processado anteriormente!", show_alert=True)

# --- CHECAR SMS & CANCELAR/ESTORNAR COM TRAVA ATÔMICA ---

async def _handle_check_order(query: CallbackQuery, order_id: str, svc_fallback: str = "") -> None:
    rec = get_order_record(order_id)
    if rec and rec["user_id"] != query.from_user.id:
        await query.answer("⚠️ Este pedido pertence a outro usuário.", show_alert=True)
        return
    if rec and rec["status"] == "COMPLETED":
        await query.answer("✅ Este pedido já foi concluído e o SMS já foi entregue!", show_alert=True)
        return
    if rec and rec["status"] == "CANCELLED":
        await query.answer("❌ Este pedido já foi cancelado e estornado.", show_alert=True)
        return

    await query.answer("🔍 Consultando SMS na operadora...", show_alert=False)
    try:
        info = await asyncio.to_thread(_5sim_check_sync, order_id)
        svc_label = rec["service"] if rec else (svc_fallback or info.service or "SMS")
        if _has_delivered_sms(info):
            await _deliver_sms_to_user(
                order_id=order_id,
                svc_label=svc_label,
                sms_code=info.sms_code or "",
                sms_text=info.sms_text or "",
                edit_message=query.message,
                chat_id=query.message.chat.id,
            )
            return

        if info.status in (OrderStatus.CANCELED, OrderStatus.TIMEOUT, OrderStatus.BANNED):
            res = claim_order_refund_atomic(order_id, query.from_user.id)
            if res:
                refund_amt, new_bal = res
                await _safe_replace_or_answer(
                    query.message,
                    f"⏰ <b>Pedido Encerrado ({html.escape(info.status.value)}) & Estornado!</b>\n\n"
                    f"💵 <b>Valor Reembolsado:</b> <code>R$ {refund_amt:.2f}</code>\n"
                    f"💰 <b>Novo Saldo:</b> <code>R$ {new_bal:.2f}</code>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="🛍️ Ir para Loja", callback_data="shop")],
                        [InlineKeyboardButton(text="« Menu Principal", callback_data="back_to_menu")],
                    ]),
                )
            else:
                await query.answer("⏳ Pedido expirado/cancelado sem SMS.", show_alert=True)
            return

        await query.answer("⏳ Nenhum SMS detectado ainda. Envie o código pelo app — também entregaremos automaticamente assim que chegar!", show_alert=True)
    except Exception as e:
        await query.answer(f"Status: Aguardando recebimento de SMS ({str(e)[:120]})", show_alert=True)

@dp.callback_query(F.data.startswith("co:"))
async def cb_check_order_compact(query: CallbackQuery):
    await _handle_check_order(query, query.data.split(":", 1)[1])

@dp.callback_query(F.data.startswith("check_order:"))
async def cb_check_order(query: CallbackQuery):
    parts = query.data.split(":")
    await _handle_check_order(query, parts[1], parts[2] if len(parts) > 2 else "")

async def _handle_cancel_order(query: CallbackQuery, order_id: str) -> None:
    rec = get_order_record(order_id)
    if not rec:
        await query.answer("⚠️ Pedido não encontrado para estorno.", show_alert=True)
        return
    if rec["user_id"] != query.from_user.id:
        await query.answer("⚠️ Este pedido pertence a outro usuário.", show_alert=True)
        return
    if rec["status"] != "PENDING":
        await query.answer(f"⚠️ Pedido já está finalizado com status {rec['status']}.", show_alert=True)
        return

    # Antes de cancelar, confirma na 5sim se o SMS já chegou!
    try:
        info = await asyncio.to_thread(_5sim_check_sync, order_id)
        if _has_delivered_sms(info):
            await _deliver_sms_to_user(
                order_id=order_id,
                svc_label=rec["service"],
                sms_code=info.sms_code or "",
                sms_text=info.sms_text or "",
                edit_message=query.message,
                chat_id=query.message.chat.id,
            )
            await query.answer("🎉 O SMS acabou de chegar e foi entregue!", show_alert=True)
            return
        already_dead = info.status in (OrderStatus.CANCELED, OrderStatus.TIMEOUT)
    except Exception as exc:
        logging.warning(f"Erro ao checar ordem {order_id} antes do cancelamento: {exc}")
        already_dead = False

    cancelled_on_supplier = already_dead
    if not cancelled_on_supplier:
        try:
            cancelled_on_supplier = await asyncio.to_thread(_5sim_cancel_sync, order_id)
        except Exception as exc:
            logging.warning(f"Erro ao cancelar ordem {order_id} na 5sim: {exc}")
            cancelled_on_supplier = False

    if not cancelled_on_supplier:
        await query.answer(
            "⚠️ A operadora 5sim não permitiu o cancelamento agora (SMS em trânsito ou ordem já processada). Clique em 'Checar SMS'.",
            show_alert=True,
        )
        return

    res = claim_order_refund_atomic(order_id, query.from_user.id)
    if not res:
        await query.answer("⚠️ Este pedido já foi cancelado ou concluído anteriormente.", show_alert=True)
        return

    refund_amt, new_bal = res
    await _safe_replace_or_answer(
        query.message,
        f"❌ <b>Pedido Cancelado e Saldo Estornado!</b>\n\n"
        f"💵 <b>Valor Reembolsado:</b> <code>R$ {refund_amt:.2f}</code>\n"
        f"💰 <b>Novo Saldo:</b> <code>R$ {new_bal:.2f}</code>\n\n"
        "O saldo já está disponível na sua carteira para outra compra.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🛍️ Ir para Loja", callback_data="shop")],
            [InlineKeyboardButton(text="« Menu Principal", callback_data="back_to_menu")],
        ]),
    )
    await query.answer()

@dp.callback_query(F.data.startswith("xo:"))
async def cb_cancel_order_compact(query: CallbackQuery):
    await _handle_cancel_order(query, query.data.split(":", 1)[1])

@dp.callback_query(F.data.startswith("cancel_order:"))
async def cb_cancel_order(query: CallbackQuery):
    await _handle_cancel_order(query, query.data.split(":")[1])

# --- CARTEIRA E RECARGAS ---

@dp.callback_query(F.data == "balance")
async def cb_balance(query: CallbackQuery):
    get_user_or_create(query.from_user.id, query.from_user.username or "")
    u = get_user_profile_data(query.from_user.id)
    min_amt = get_setting("min_topup_amount", "5.0")
    text = (
        "💰 <b>Sua Carteira — Brazil SmS Store</b>\n\n"
        f"💵 <b>Saldo Disponível:</b> <code>R$ {u[1]:.2f}</code>\n"
        f"📦 <b>Ativações Realizadas:</b> <code>{u[3]}</code>\n\n"
        "💳 <b>Recarga Instantânea via PIX ou Cripto:</b>\n"
        f"<i>(Depósito mínimo: R$ {min_amt})</i>\n\n"
        "Selecione um valor abaixo ou escolha outro valor:"
    )
    await _safe_replace_or_answer(query.message, text, reply_markup=balance_kb())
    await query.answer()

@dp.callback_query(F.data == "profile")
async def cb_profile(query: CallbackQuery):
    u, _ = get_user_or_create(query.from_user.id, query.from_user.username or "")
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
        [InlineKeyboardButton(text="« Voltar", callback_data="back_to_menu")],
    ])
    await _safe_replace_or_answer(query.message, text, reply_markup=kb)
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
        [InlineKeyboardButton(text="« Voltar", callback_data="back_to_menu")],
    ])
    await _safe_replace_or_answer(query.message, text, reply_markup=kb)
    await query.answer()

@dp.callback_query(F.data.startswith("topup:"))
async def cb_topup_preset(query: CallbackQuery):
    amount = float(query.data.split(":")[1])
    try:
        min_amt = float(get_setting("min_topup_amount", "5.0"))
    except Exception:
        min_amt = 5.0
    if amount < min_amt:
        await query.answer(f"⚠️ O depósito mínimo configurado é R$ {min_amt:.2f}. Escolha outro valor ou digite em 'Outro Valor'.", show_alert=True)
        return
    text = (
        f"💳 <b>Recarga de Saldo — R$ {amount:.2f}</b>\n\n"
        "Escolha a sua forma de pagamento oficial:"
    )
    await _safe_replace_or_answer(query.message, text, reply_markup=payment_choice_kb(amount))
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
        [InlineKeyboardButton(text="⬅️ Cancelar", callback_data="balance")],
    ])
    await _safe_replace_or_answer(query.message, text, reply_markup=kb)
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

    gw = get_setting("default_pix_gateway", "pushinpay") if method == "pix" else method

    if gw == "pushinpay":
        token = get_setting("pushinpay_token", "")
        base_url = get_setting("pushinpay_base_url", "https://api.pushinpay.com.br/api")
        charge = await PushinPayClient(token, base_url).create_pix_charge(amount)
        if not charge.get("ok"):
            await query.answer(f"Erro PushinPay: {charge.get('error')}", show_alert=True)
            return

        pix_id = charge.get("pix_id")
        pix_code = charge.get("copia_e_cola")
        pay_token = save_pending_payment(
            user_id=query.from_user.id,
            kind="topup",
            gateway="pushinpay",
            payment_id=pix_id,
            amount=amount,
        )
        sent = await send_pix_qr_photo(
            query=query,
            amount=amount,
            pix_code=pix_code,
            pix_id=pix_id,
            gateway_label="PushinPay",
            verify_cb=f"cp:{pay_token}",
            cancel_cb="balance",
        )
        attach_pending_payment_msg(pay_token, sent.chat.id, sent.message_id)
        return

    if gw == "oasyfy":
        pub_key = get_setting("oasyfy_public_key", "")
        sec_key = get_setting("oasyfy_secret_key", "")
        base_url = get_setting("oasyfy_base_url", "https://app.oasyfy.com/api/v1")
        identifier = f"BSMS_{query.from_user.id}_{int(time.time())}"
        charge = await OasyfyClient(pub_key, sec_key, base_url).create_pix_charge(amount, identifier)
        if not charge.get("ok"):
            await query.answer(f"Erro Oasyfy: {charge.get('error')}", show_alert=True)
            return

        pix_id = charge.get("pix_id")
        pix_code = charge.get("copia_e_cola")
        pay_token = save_pending_payment(
            user_id=query.from_user.id,
            kind="topup",
            gateway="oasyfy",
            payment_id=pix_id,
            amount=amount,
        )
        sent = await send_pix_qr_photo(
            query=query,
            amount=amount,
            pix_code=pix_code,
            pix_id=pix_id,
            gateway_label="Oasyfy",
            verify_cb=f"cp:{pay_token}",
            cancel_cb="balance",
        )
        attach_pending_payment_msg(pay_token, sent.chat.id, sent.message_id)
        return

    if gw == "binance":
        api_key = get_setting("binance_api_key", "")
        sec_key = get_setting("binance_secret_key", "")
        order = await BinancePayClient(api_key, sec_key).create_order(amount, query.from_user.id, "Recarga de Saldo")
        if not order.get("ok"):
            await query.answer(f"Erro Binance: {order.get('error')}", show_alert=True)
            return

        order_id = order.get("order_id")
        checkout_url = order.get("checkout_url")
        usdt_amt = order.get("amount_usdt")
        pay_token = save_pending_payment(
            user_id=query.from_user.id,
            kind="topup",
            gateway="binance",
            payment_id=order_id,
            amount=amount,
        )
        text = (
            "💎 <b>Binance Pay (Cripto USDT)</b>\n\n"
            f"💵 <b>Valor:</b> R$ {amount:.2f} (~ <code>{usdt_amt:.2f} USDT</code>)\n"
            f"🆔 <b>Ordem:</b> <code>{html.escape(str(order_id))}</code>\n\n"
            "Clique no botão abaixo para pagar direto pelo aplicativo da Binance:"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Pagar com Binance App", url=checkout_url)],
            [InlineKeyboardButton(text="🔄 Já Paguei / Verificar", callback_data=f"cp:{pay_token}")],
            [InlineKeyboardButton(text="« Cancelar", callback_data="balance")],
        ])
        await _safe_replace_or_answer(query.message, text, reply_markup=kb)
        await query.answer()

@dp.callback_query(F.data.startswith("chk_pushin:"))
async def cb_chk_pushin(query: CallbackQuery):
    parts = query.data.split(":")
    pp = {
        "token": "",
        "user_id": query.from_user.id,
        "kind": "topup",
        "gateway": "pushinpay",
        "payment_id": parts[1],
        "amount": float(parts[2]),
        "chat_id": query.message.chat.id,
    }
    await query.answer("🔍 Verificando liquidação na PushinPay...", show_alert=False)
    res = await fulfill_pending_payment(pp, query=query)
    if res == "PENDING":
        await query.answer("⏳ Pagamento ainda não detectado na PushinPay. Tente em alguns segundos.", show_alert=True)
    elif res == "ALREADY_PROCESSED":
        await query.answer("✅ Esta recarga já foi creditada anteriormente!", show_alert=True)

@dp.callback_query(F.data.startswith("chk_oasyfy:"))
async def cb_chk_oasyfy(query: CallbackQuery):
    parts = query.data.split(":")
    pp = {
        "token": "",
        "user_id": query.from_user.id,
        "kind": "topup",
        "gateway": "oasyfy",
        "payment_id": parts[1],
        "amount": float(parts[2]),
        "chat_id": query.message.chat.id,
    }
    await query.answer("🔍 Verificando liquidação na Oasyfy...", show_alert=False)
    res = await fulfill_pending_payment(pp, query=query)
    if res == "PENDING":
        await query.answer("⏳ Pagamento ainda não detectado na Oasyfy. Tente em alguns segundos.", show_alert=True)
    elif res == "ALREADY_PROCESSED":
        await query.answer("✅ Esta recarga já foi creditada anteriormente!", show_alert=True)

@dp.callback_query(F.data.startswith("chk_binance:"))
async def cb_chk_binance(query: CallbackQuery):
    parts = query.data.split(":")
    pp = {
        "token": "",
        "user_id": query.from_user.id,
        "kind": "topup",
        "gateway": "binance",
        "payment_id": parts[1],
        "amount": float(parts[2]),
        "chat_id": query.message.chat.id,
    }
    await query.answer("🔍 Verificando liquidação na Binance Pay...", show_alert=False)
    res = await fulfill_pending_payment(pp, query=query)
    if res == "PENDING":
        await query.answer("⏳ Ordem ainda pendente na Binance. Tente após a confirmação.", show_alert=True)
    elif res == "ALREADY_PROCESSED":
        await query.answer("✅ Esta recarga já foi creditada anteriormente!", show_alert=True)

# --- PAINEL DO ADMIN AVANÇADO ---

def build_admin_panel_text() -> str:
    mode = get_setting("pricing_mode", "manual")
    margin_pct = get_setting("global_margin_pct", "150")
    usd_rate_str = get_setting("usd_to_brl_rate", "5.80")
    mode_label = f"{mode.upper()} (Margem: +{margin_pct}%)" if mode != "supplier_cost" else "PREÇO FORNECEDOR (Custo + Taxas USD)"

    # Consultar saldo e perfil real do fornecedor 5sim
    sup = get_supplier_profile()
    if sup.get("success"):
        bal_usd = sup.get("balance_usd", sup["balance_rub"])
        bal_brl = sup["balance_brl"]
        supplier_status = f"$ {bal_usd:.2f} USD (~R$ {bal_brl:.2f})"
        email_status = f"{sup.get('email')} (ID: {sup.get('id')})"
        rating_status = f"{sup.get('rating')} pts"
    else:
        supplier_status = "$ 0.00 USD ⚠️ (Erro de Conexão)"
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
        msg = f"💰 Saldo Fornecedor: $ {sup.get('balance_usd', sup['balance_rub']):.2f} USD (~R$ {sup['balance_brl']:.2f})\nConta: {sup.get('email')}"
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

    deduct_balance(target_id, amount, count_as_order=False)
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
    conn = _db_connect()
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
        f"<i>(Dados integrados em tempo real com {db_label()})</i>"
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
async def cb_adm_plus_1000_usd(query: CallbackQuery, state: FSMContext):
    if query.from_user.id != ADMIN_ID:
        return
    set_setting("pricing_mode", "usd_1000")
    usd = get_setting("usd_to_brl_rate", "5.80")
    await query.answer(f"💵 Margem de +1000% com cotação USD (R$ {usd}) aplicada!", show_alert=True)
    await cb_admin_panel(query, state)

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

async def sync_catalog_from_5sim_api() -> dict[str, int]:
    """Sincroniza preços USD e estoques reais da API pública 5sim para os catálogos em memória."""
    global WHATSAPP_COUNTRIES, ALL_SERVICES_CATALOG, BRAZIL_SERVICES
    usd_rate = get_usd_rate()
    updated_br = 0
    updated_wa = 0

    async with httpx.AsyncClient(timeout=15.0) as client:
        r_br = await client.get("https://5sim.net/v1/guest/products/brazil/any")
        if r_br.status_code == 200:
            br_live = r_br.json()
            if isinstance(br_live, dict):
                for slug, info in br_live.items():
                    if not isinstance(info, dict):
                        continue
                    qty = int(info.get("Qty", info.get("qty", 0)) or 0)
                    price = float(info.get("Price", info.get("price", 0.0)) or 0.0)
                    if price > 0:
                        BRAZIL_SERVICES[slug] = {
                            "cost_usd": price,
                            "cost_brl_supplier": round(price * usd_rate, 2),
                            "stock": qty,
                        }
                        updated_br += 1
                for item in ALL_SERVICES_CATALOG:
                    live = BRAZIL_SERVICES.get(item.get("code", ""))
                    if live:
                        item["cost_usd"] = live["cost_usd"]
                        item["cost_brl_supplier"] = live["cost_brl_supplier"]
                        item["stock"] = live["stock"]

        r_wa = await client.get("https://5sim.net/v1/guest/prices", params={"product": "whatsapp"})
        if r_wa.status_code == 200:
            wa_live = r_wa.json()
            if isinstance(wa_live, dict):
                for c in WHATSAPP_COUNTRIES:
                    c_data = wa_live.get(c["code"], {})
                    wa_ops = c_data.get("whatsapp", {}) if isinstance(c_data, dict) else {}
                    if isinstance(wa_ops, dict) and wa_ops:
                        tot_stock = 0
                        min_cost = None
                        for op_stats in wa_ops.values():
                            if not isinstance(op_stats, dict):
                                continue
                            cnt = int(op_stats.get("count", 0) or 0)
                            cst = float(op_stats.get("cost", 0.0) or 0.0)
                            tot_stock += cnt
                            if cnt > 0 and cst > 0 and (min_cost is None or cst < min_cost):
                                min_cost = cst
                        c["stock"] = tot_stock
                        if min_cost is not None:
                            c["cost_usd"] = min_cost
                            c["cost_brl_supplier"] = round(min_cost * usd_rate, 2)
                        updated_wa += 1

    return {"updated_br": updated_br, "updated_wa": updated_wa}

@dp.callback_query(F.data == "adm_sync_api")
async def cb_adm_sync_api(query: CallbackQuery):
    if query.from_user.id != ADMIN_ID:
        return
    await query.answer("🔄 Sincronizando catálogo ao vivo com a API 5sim...", show_alert=False)
    try:
        sup = await asyncio.to_thread(get_supplier_profile)
        bal_text = f"$ {sup.get('balance_usd', sup['balance_rub']):.2f} USD (~R$ {sup['balance_brl']:.2f}) [Conta: {sup.get('email', 'N/A')}]" if sup.get("success") else "N/A"
        stats = await sync_catalog_from_5sim_api()

        sync_report = (
            "✅ <b>Sincronização 5sim Ao Vivo Concluída!</b>\n\n"
            f"🌐 <b>WhatsApp:</b> <code>{stats['updated_wa']}/{len(WHATSAPP_COUNTRIES)} Países</code> atualizados da API 5sim.\n"
            f"🇧🇷 <b>Serviços Brasil:</b> <code>{stats['updated_br']} Apps</code> atualizados da API 5sim.\n"
            f"📦 <b>Catálogo Geral:</b> <code>{len(ALL_SERVICES_CATALOG)} Apps</code> sincronizados.\n"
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

    conn = _db_connect()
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
