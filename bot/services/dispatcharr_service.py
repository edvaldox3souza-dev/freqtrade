import logging
import secrets
import time
from dataclasses import dataclass

import httpx

from bot.config import settings

logger = logging.getLogger("brazil_iptv.dispatcharr")


@dataclass(slots=True)
class DispatcharrProvisionResult:
    user_id: int
    host: str
    username: str
    password: str
    m3u_url: str
    epg_url: str
    max_connections: int


@dataclass(slots=True)
class DispatcharrCatalogStats:
    channels_count: int
    movies_count: int
    series_count: int
    sample_categories: list[str]


_stats_cache: tuple[float, DispatcharrCatalogStats] | None = None
_CACHE_TTL_SECONDS = 300.0


def _is_enabled() -> bool:
    return bool(
        settings.DISPATCHARR_ENABLED
        and settings.DISPATCHARR_URL.strip()
        and settings.DISPATCHARR_API_KEY.strip()
    )


def _headers() -> dict[str, str]:
    return {
        "X-API-Key": settings.DISPATCHARR_API_KEY.strip(),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _base_url() -> str:
    return settings.DISPATCHARR_URL.strip().rstrip("/")


async def provision_dispatcharr_user(
    prefix: str = "br",
    max_connections: int = 1,
) -> DispatcharrProvisionResult | None:
    """Cria um usuário IPTV com credencial Xtream Codes no servidor Dispatcharr."""
    if not _is_enabled():
        return None

    clean_prefix = "".join(ch for ch in prefix.lower() if ch.isalnum())[:8] or "br"
    username = f"{clean_prefix}_{secrets.token_hex(4)}"
    password = secrets.token_hex(5)
    base = _base_url()

    payload = {
        "username": username,
        "password": password,
        "user_level": 0,
        "stream_limit": max(1, int(max_connections)),
        "is_staff": False,
        "is_superuser": False,
        "custom_properties": {"xc_password": password},
    }

    try:
        async with httpx.AsyncClient(timeout=20.0, headers=_headers()) as client:
            resp = await client.post(f"{base}/api/accounts/users/", json=payload)
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        logger.error("Erro ao provisionar usuário no Dispatcharr: %s", exc)
        return None

    user_id = int(data["id"])
    m3u_url = f"{base}/get.php?username={username}&password={password}&type=m3u_plus&output=ts"
    epg_url = f"{base}/xmltv.php?username={username}&password={password}"
    return DispatcharrProvisionResult(
        user_id=user_id,
        host=base,
        username=username,
        password=password,
        m3u_url=m3u_url,
        epg_url=epg_url,
        max_connections=max(1, int(max_connections)),
    )


async def delete_dispatcharr_user(dispatcharr_user_id: int) -> bool:
    """Remove um usuário expirado ou cancelado do Dispatcharr."""
    if not _is_enabled() or not dispatcharr_user_id:
        return False
    base = _base_url()
    try:
        async with httpx.AsyncClient(timeout=15.0, headers=_headers()) as client:
            resp = await client.delete(f"{base}/api/accounts/users/{dispatcharr_user_id}/")
            return resp.status_code in (200, 204, 404)
    except Exception as exc:
        logger.warning("Erro ao remover usuário %s do Dispatcharr: %s", dispatcharr_user_id, exc)
        return False


async def get_catalog_stats(force_refresh: bool = False) -> DispatcharrCatalogStats | None:
    """Retorna totais reais de canais, filmes e séries do Dispatcharr (com cache)."""
    global _stats_cache
    if not _is_enabled():
        return None

    now = time.monotonic()
    if not force_refresh and _stats_cache and (now - _stats_cache[0]) < _CACHE_TTL_SECONDS:
        return _stats_cache[1]

    base = _base_url()
    try:
        async with httpx.AsyncClient(timeout=20.0, headers=_headers()) as client:
            r_ch = await client.get(f"{base}/api/channels/channels/summary/")
            r_mv = await client.get(f"{base}/api/vod/movies/?page_size=1")
            r_sr = await client.get(f"{base}/api/vod/series/?page_size=1")
            r_cat = await client.get(f"{base}/api/vod/categories/")
            r_ch.raise_for_status()
            r_mv.raise_for_status()
            r_sr.raise_for_status()
            r_cat.raise_for_status()

            channels_count = len(r_ch.json())
            movies_count = int(r_mv.json().get("count", 0))
            series_count = int(r_sr.json().get("count", 0))
            cats = [str(c.get("name", "")).strip() for c in r_cat.json() if c.get("name")]
            stats = DispatcharrCatalogStats(
                channels_count=channels_count,
                movies_count=movies_count,
                series_count=series_count,
                sample_categories=cats[:12],
            )
            _stats_cache = (now, stats)
            return stats
    except Exception as exc:
        logger.warning("Falha ao obter estatísticas do Dispatcharr: %s", exc)
        return _stats_cache[1] if _stats_cache else None


async def search_catalog(query: str, limit: int = 5) -> dict[str, list[str]]:
    """Pesquisa canais ao vivo, filmes e séries no servidor Dispatcharr."""
    clean_q = (query or "").strip()
    result: dict[str, list[str]] = {"channels": [], "movies": [], "series": []}
    if not clean_q or not _is_enabled():
        return result

    base = _base_url()
    q_low = clean_q.lower()
    try:
        async with httpx.AsyncClient(timeout=20.0, headers=_headers()) as client:
            r_mv = await client.get(
                f"{base}/api/vod/movies/", params={"search": clean_q, "page_size": limit}
            )
            r_sr = await client.get(
                f"{base}/api/vod/series/", params={"search": clean_q, "page_size": limit}
            )
            r_ch = await client.get(f"{base}/api/channels/channels/summary/")

            if r_mv.status_code == 200:
                result["movies"] = [
                    str(item.get("name", ""))
                    for item in r_mv.json().get("results", [])[:limit]
                    if item.get("name")
                ]
            if r_sr.status_code == 200:
                result["series"] = [
                    str(item.get("name", ""))
                    for item in r_sr.json().get("results", [])[:limit]
                    if item.get("name")
                ]
            if r_ch.status_code == 200:
                matched = [
                    str(ch.get("name", ""))
                    for ch in r_ch.json()
                    if q_low in str(ch.get("name", "")).lower()
                ]
                result["channels"] = matched[:limit]
    except Exception as exc:
        logger.warning("Erro ao buscar catálogo no Dispatcharr: %s", exc)

    return result
