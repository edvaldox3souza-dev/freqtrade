import base64
import binascii
import io
import logging
import re
from dataclasses import dataclass

import httpx
import segno

from bot.config import settings

logger = logging.getLogger("brazil_iptv.pix")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@dataclass(slots=True)
class PixChargeResult:
    provider: str
    external_id: str
    pix_code: str
    qr_png_bytes: bytes
    mode: str  # "PUSHINPAY" | "STATIC_PIX" | "MANUAL_ONLY"


def _tlv(tag: str, value: str) -> str:
    return f"{tag}{len(value):02d}{value}"


def crc16_ccitt(payload: str) -> str:
    """Calcula CRC16/CCITT-FALSE (polinômio 0x1021, inicial 0xFFFF) para BR Code PIX."""
    crc = 0xFFFF
    for ch in payload.encode("utf-8"):
        crc ^= ch << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def _sanitize_ascii(value: str, fallback: str, max_len: int) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 ]", "", value or "").strip().upper()
    return (cleaned or fallback)[:max_len]


def build_static_pix_payload(
    pix_key: str,
    amount_cents: int,
    receiver_name: str = "Brazil IPTV",
    city: str = "SAO PAULO",
    txid: str = "***",
) -> str:
    """Monta payload EMVCo BR Code válido para cobrança PIX estática."""
    key = pix_key.strip()
    merchant_info = _tlv("00", "br.gov.bcb.pix") + _tlv("01", key)
    amount_str = f"{amount_cents / 100:.2f}"
    safe_name = _sanitize_ascii(receiver_name, "BRAZIL IPTV", 25)
    safe_city = _sanitize_ascii(city, "SAO PAULO", 15)
    safe_txid = re.sub(r"[^A-Za-z0-9]", "", txid or "")[:25] or "***"

    body = (
        _tlv("00", "01")
        + _tlv("26", merchant_info)
        + _tlv("52", "0000")
        + _tlv("53", "986")
        + _tlv("54", amount_str)
        + _tlv("58", "BR")
        + _tlv("59", safe_name)
        + _tlv("60", safe_city)
        + _tlv("62", _tlv("05", safe_txid))
        + "6304"
    )
    return body + crc16_ccitt(body)


def build_pix_qr_png(pix_code: str | None, qr_code_base64: str | None = None) -> bytes:
    """Retorna bytes PNG válidos de um QR Code PIX via base64 ou geração segno."""
    raw_b64 = (qr_code_base64 or "").strip()
    if raw_b64:
        if "," in raw_b64 and raw_b64.lower().startswith("data:image"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
            if decoded.startswith(_PNG_MAGIC) and len(decoded) > 150:
                return decoded
        except (binascii.Error, ValueError):
            logger.debug("QR base64 inválido, gerando PNG localmente.")

    clean_text = (pix_code or "").strip()
    if not clean_text:
        return b""

    buf = io.BytesIO()
    qr = segno.make(clean_text, error="m")
    qr.save(buf, kind="png", scale=8, border=4, dark="#000000", light="#ffffff")
    return buf.getvalue()


async def create_pix_charge(amount_cents: int, external_ref: str) -> PixChargeResult:
    """Cria cobrança PIX via PushinPay ou fallback EMV estático/manual."""
    token = settings.PUSHINPAY_TOKEN.strip()
    if token and not token.startswith("pushinpay_token_placeholder"):
        endpoint = f"{settings.PUSHINPAY_API_URL.rstrip('/')}/api/pix/cashIn"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = {"value": max(int(amount_cents), 50), "split_rules": []}
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(endpoint, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
            qr_text = data.get("qr_code", "")
            png = build_pix_qr_png(qr_text, data.get("qr_code_base64"))
            return PixChargeResult(
                provider="PUSHINPAY",
                external_id=str(data.get("id", external_ref)),
                pix_code=qr_text,
                qr_png_bytes=png,
                mode="PUSHINPAY",
            )
        except Exception as exc:
            logger.warning("Falha ao criar PIX na PushinPay (%s). Usando fallback.", exc)

    pix_key = settings.PIX_KEY.strip()
    if pix_key:
        code = build_static_pix_payload(
            pix_key=pix_key,
            amount_cents=amount_cents,
            receiver_name=settings.PIX_RECEIVER_NAME,
            city=settings.PIX_CITY,
            txid=f"IPTV{external_ref}",
        )
        return PixChargeResult(
            provider="PIX_MANUAL",
            external_id=f"pix_{external_ref}",
            pix_code=code,
            qr_png_bytes=build_pix_qr_png(code),
            mode="STATIC_PIX",
        )

    return PixChargeResult(
        provider="PIX_MANUAL",
        external_id=f"manual_{external_ref}",
        pix_code="",
        qr_png_bytes=b"",
        mode="MANUAL_ONLY",
    )


async def check_pushinpay_payment(payment_id: str) -> str:
    """Consulta pontualmente o status da transação na PushinPay (sob demanda)."""
    token = settings.PUSHINPAY_TOKEN.strip()
    if not token:
        return "unknown"
    endpoint = f"{settings.PUSHINPAY_API_URL.rstrip('/')}/api/transactions/{payment_id}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(endpoint, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    return str(data.get("status", "unknown")).lower()
