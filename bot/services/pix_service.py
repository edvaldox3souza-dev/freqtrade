import base64
import binascii
import io
import logging
import re
import unicodedata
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
    ascii_val = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9 ]", "", ascii_val).strip().upper()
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


async def create_pix_charge(
    amount_cents: int,
    external_ref: str,
    pushinpay_token: str | None = None,
    pushinpay_api_url: str | None = None,
    pix_key: str | None = None,
    pix_receiver_name: str | None = None,
    pix_city: str | None = None,
    webhook_url: str | None = None,
) -> PixChargeResult:
    """Cria cobrança PIX via PushinPay ou fallback EMV estático/manual."""
    token = (pushinpay_token if pushinpay_token is not None else settings.PUSHINPAY_TOKEN).strip()
    api_url = (
        pushinpay_api_url if pushinpay_api_url is not None else settings.PUSHINPAY_API_URL
    ).strip()
    if token and not token.startswith("pushinpay_token_placeholder"):
        endpoint = f"{api_url.rstrip('/')}/api/pix/cashIn"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload: dict[str, object] = {"value": max(int(amount_cents), 50), "split_rules": []}
        if webhook_url and webhook_url.startswith("https://"):
            payload["webhook_url"] = webhook_url
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(endpoint, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
            qr_text = str(data.get("qr_code") or "").strip()
            ext_id = str(data.get("id") or "").strip()
            if not qr_text or not ext_id:
                raise ValueError("Resposta PushinPay sem id ou qr_code")
            png = build_pix_qr_png(qr_text, data.get("qr_code_base64"))
            return PixChargeResult(
                provider="PUSHINPAY",
                external_id=ext_id,
                pix_code=qr_text,
                qr_png_bytes=png,
                mode="PUSHINPAY",
            )
        except Exception as exc:
            logger.warning("Falha ao criar PIX na PushinPay (%s). Usando fallback.", exc)

    eff_pix_key = (pix_key if pix_key is not None else settings.PIX_KEY).strip()
    eff_receiver = (
        pix_receiver_name if pix_receiver_name is not None else settings.PIX_RECEIVER_NAME
    ).strip()
    eff_city = (pix_city if pix_city is not None else settings.PIX_CITY).strip()
    if eff_pix_key:
        code = build_static_pix_payload(
            pix_key=eff_pix_key,
            amount_cents=amount_cents,
            receiver_name=eff_receiver or "Brazil IPTV",
            city=eff_city or "SAO PAULO",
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


async def check_pushinpay_payment_details(
    payment_id: str,
    pushinpay_token: str | None = None,
    pushinpay_api_url: str | None = None,
) -> tuple[str, int | None]:
    """Consulta status e valor (em centavos) da transação diretamente na PushinPay."""
    token = (pushinpay_token if pushinpay_token is not None else settings.PUSHINPAY_TOKEN).strip()
    api_url = (
        pushinpay_api_url if pushinpay_api_url is not None else settings.PUSHINPAY_API_URL
    ).strip()
    if not token or token.startswith("pushinpay_token_placeholder"):
        return "unknown", None
    endpoint = f"{api_url.rstrip('/')}/api/transactions/{payment_id}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(endpoint, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        if not isinstance(data, dict):
            return "unknown", None
        status = str(data.get("status", "unknown")).lower()
        raw_val = data.get("value")
        val_cents: int | None = None
        if raw_val is not None and not isinstance(raw_val, bool):
            try:
                val_cents = int(float(str(raw_val).strip()))
            except (TypeError, ValueError):
                val_cents = None
        return status, val_cents
    except Exception as exc:
        logger.warning(
            "Erro ao consultar transação %s na PushinPay: %s", payment_id, type(exc).__name__
        )
        return "unknown", None


async def check_pushinpay_payment(
    payment_id: str,
    pushinpay_token: str | None = None,
    pushinpay_api_url: str | None = None,
) -> str:
    """Consulta pontualmente o status da transação na PushinPay (sob demanda)."""
    status, _ = await check_pushinpay_payment_details(
        payment_id,
        pushinpay_token=pushinpay_token,
        pushinpay_api_url=pushinpay_api_url,
    )
    return status


async def test_pushinpay_connection(
    pushinpay_token: str,
    pushinpay_api_url: str = "https://api.pushinpay.com.br",
) -> tuple[bool, str]:
    """Valida se o Bearer Token da PushinPay é aceito sem criar cobrança real."""
    clean = (pushinpay_token or "").strip()
    if not clean:
        return False, "Token PushinPay não configurado."
    endpoint = (
        f"{pushinpay_api_url.rstrip('/')}/api/transactions/00000000-0000-0000-0000-000000000000"
    )
    headers = {"Authorization": f"Bearer {clean}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.get(endpoint, headers=headers)
        if resp.status_code in (401, 403):
            return False, f"Token rejeitado pela PushinPay (HTTP {resp.status_code})."
        if resp.status_code in (200, 422):
            return True, f"Conexão autenticada na PushinPay (HTTP {resp.status_code})."
        if resp.status_code == 404:
            content_type = resp.headers.get("content-type", "").lower()
            if "json" in content_type:
                return True, "Conexão autenticada na PushinPay (HTTP 404)."
            return False, "URL retornou 404 não-JSON (verifique PUSHINPAY_API_URL)."
        return False, f"Resposta inesperada da PushinPay (HTTP {resp.status_code})."
    except Exception as exc:
        return False, f"Erro ao contatar PushinPay: {exc}"
