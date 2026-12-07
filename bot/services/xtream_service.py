import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

logger = logging.getLogger("brazil_iptv.xtream")


@dataclass(slots=True)
class XtreamUserStatus:
    auth_ok: bool
    status: str
    active_cons: str
    max_connections: str
    expires_label: str
    formats: list[str]


async def get_player_status(host: str, username: str, password: str) -> XtreamUserStatus | None:
    """
    Consulta /player_api.php seguindo a especificação oficial da Xtream Codes API
    para retornar status em tempo real, conexões ativas e expiração.
    """
    clean_host = (host or "").strip().rstrip("/")
    if not clean_host.startswith(("http://", "https://")):
        return None

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{clean_host}/player_api.php",
                params={"username": username, "password": password},
            )
            if resp.status_code >= 400:
                return None
            data = resp.json()
            if not isinstance(data, dict):
                return None
    except Exception as exc:
        logger.warning("Erro ao consultar player_api.php (%s): %s", clean_host, type(exc).__name__)
        return None

    try:
        info = data.get("user_info") or {}
        if not isinstance(info, dict) or not info:
            return None

        exp_raw = info.get("exp_date")
        if exp_raw and str(exp_raw).isdecimal():
            exp_dt = datetime.fromtimestamp(int(exp_raw), tz=UTC)
            exp_label = exp_dt.strftime("%d/%m/%Y %H:%M UTC")
        else:
            exp_label = "Sem expiração definida"

        raw_auth = info.get("auth", 0)
        auth_ok = str(raw_auth).strip() == "1" or (isinstance(raw_auth, bool) and raw_auth)
        formats_raw = info.get("allowed_output_formats") or []
        formats = [str(f) for f in formats_raw] if isinstance(formats_raw, list) else []

        return XtreamUserStatus(
            auth_ok=auth_ok,
            status=str(info.get("status", "Unknown")),
            active_cons=str(info.get("active_cons", "0")),
            max_connections=str(info.get("max_connections", "1")),
            expires_label=exp_label,
            formats=formats,
        )
    except Exception as exc:
        logger.warning("Payload inválido de player_api.php (%s): %s", clean_host, exc)
        return None
