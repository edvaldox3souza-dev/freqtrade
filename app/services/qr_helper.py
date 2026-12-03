import base64
import binascii
import io
import logging

import segno

logger = logging.getLogger("app.services.qr_helper")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def build_pix_qr_png_bytes(qr_code_text: str | None, qr_code_base64: str | None = None) -> bytes:
    """
    Retorna bytes PNG válidos para um QR Code PIX:
    - Reutiliza `qr_code_base64` quando já é uma imagem PNG real (>150 bytes);
    - Caso contrário (ou em modo sandbox 1x1), gera QR Code escaneável em PNG a partir de `qr_code_text`.
    """
    raw_b64 = (qr_code_base64 or "").strip()
    if raw_b64:
        if "," in raw_b64 and raw_b64.lower().startswith("data:image"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
            if decoded.startswith(_PNG_MAGIC) and len(decoded) > 150:
                return decoded
        except (binascii.Error, ValueError) as exc:
            logger.debug("qr_code_base64 inválido, gerando PNG via segno: %s", exc)

    clean_text = (qr_code_text or "").strip()
    if not clean_text:
        return b""

    buf = io.BytesIO()
    qr = segno.make(clean_text, error="m")
    qr.save(buf, kind="png", scale=8, border=4, dark="#000000", light="#ffffff")
    return buf.getvalue()


def build_pix_qr_data_uri(qr_code_text: str | None, qr_code_base64: str | None = None) -> str:
    """Retorna Data URI PNG pronto para exibição em `<img src='...'>`."""
    png_bytes = build_pix_qr_png_bytes(qr_code_text, qr_code_base64)
    if not png_bytes:
        return ""
    encoded = base64.b64encode(png_bytes).decode("ascii")
    return f"data:image/png;base64,{encoded}"
