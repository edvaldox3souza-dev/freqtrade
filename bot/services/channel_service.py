import asyncio
import hashlib
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.models import ChannelItem

logger = logging.getLogger("brazil_iptv.channels")

_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
_ALLOWED_CATEGORIES = {"Canais", "Filmes", "Séries"}
_MAX_M3U_BYTES = 100 * 1024 * 1024  # 100 MB teto de stream
_MAX_IMPORT_ITEMS = 5000
_IMPORT_LOCK = asyncio.Lock()


@dataclass(slots=True)
class ParsedChannel:
    title: str
    category: str
    group_title: str
    stream_url: str
    logo_url: str | None = None
    epg_id: str | None = None


def normalize_category(raw: str | None, group_title: str = "", stream_url: str = "") -> str:
    """Normaliza categoria para Canais, Filmes ou Séries."""
    val = (raw or "").strip().lower()
    grp = (group_title or "").strip().lower()
    url_l = (stream_url or "").strip().lower()

    if val in ("filme", "filmes", "movie", "movies", "vod"):
        return "Filmes"
    if val in ("serie", "series", "séries", "tvshow"):
        return "Séries"
    if val in ("canal", "canais", "live", "tv", "channel", "channels"):
        return "Canais"

    if "/movie/" in url_l or url_l.endswith((".mp4", ".mkv", ".avi")):
        return "Filmes"
    if "/series/" in url_l:
        return "Séries"
    channel_hints = (
        "canal",
        "canais",
        "ao vivo",
        "24h",
        "24 horas",
        "tv ",
        "iptv",
        "esporte",
        "notícia",
        "noticia",
        "aberto",
        "abertos",
        "telecine",
        "hbo",
    )
    if any(k in grp for k in channel_hints):
        return "Canais"
    if any(k in grp for k in ("filme", "movie", "vod", "cinema", "lançamento", "lancamento")):
        return "Filmes"
    if any(k in grp for k in ("serie", "série", "series", "novela", "anime", "temporada")):
        return "Séries"
    return "Canais"


def _is_valid_stream_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


async def _is_safe_public_url(url: str) -> tuple[bool, str]:
    """Valida esquema HTTP(S) e bloqueia alvos internos/privados contra SSRF sem travar loop."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "URL inválida. Use http:// ou https://"
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False, "Host interno não permitido."
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError:
        return False, "Não foi possível resolver o host da URL informada."
    for info in infos:
        ip_str = info[4][0].split("%")[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return False, "Endereço IP inválido."
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            return False, "Endereços de rede privada/local não são permitidos."
    return True, ""


def parse_m3u_content(raw_text: str, default_category: str = "Canais") -> list[ParsedChannel]:
    """
    Faz parsing de listas M3U (#EXTM3U / #EXTINF) ou linhas simples:
    - M3U padrão: #EXTINF:-1 tvg-id="..." tvg-logo="..." group-title="...",Título\nhttp://...
    - Linha simples: Título | Categoria | URL | Logo (opcional)
    """
    items: list[ParsedChannel] = []
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]

    pending_meta: dict[str, str] | None = None
    for line in lines:
        if line.startswith("#EXTM3U"):
            continue
        if line.startswith("#EXTINF"):
            attrs = dict(_ATTR_RE.findall(line))
            comma_idx = line.rfind(",")
            title = line[comma_idx + 1 :].strip() if comma_idx != -1 else ""
            pending_meta = {
                "title": title or attrs.get("tvg-name", "").strip() or "Sem Título",
                "group": attrs.get("group-title", "").strip() or "Geral",
                "logo": attrs.get("tvg-logo", "").strip(),
                "epg_id": attrs.get("tvg-id", "").strip(),
            }
            continue
        if line.startswith("#"):
            continue

        # Formato pipe: Nome | Categoria | URL | Logo
        if "|" in line and not line.startswith(("http://", "https://", "rtmp://", "rtsp://")):
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3 and _is_valid_stream_url(parts[2]):
                cat = normalize_category(parts[1], stream_url=parts[2])
                items.append(
                    ParsedChannel(
                        title=parts[0][:180] or "Sem Título",
                        category=cat,
                        group_title=(parts[1] or "Geral")[:128],
                        stream_url=parts[2],
                        logo_url=parts[3] if len(parts) >= 4 and parts[3] else None,
                    )
                )
            pending_meta = None
            continue

        if _is_valid_stream_url(line):
            meta = pending_meta or {}
            group_title = (meta.get("group") or "Geral")[:128]
            cat = normalize_category(None, group_title=group_title, stream_url=line)
            if cat == "Canais" and default_category in _ALLOWED_CATEGORIES:
                cat = default_category
            title = (meta.get("title") or line.rsplit("/", 1)[-1] or "Canal")[:180]
            items.append(
                ParsedChannel(
                    title=title,
                    category=cat,
                    group_title=group_title,
                    stream_url=line,
                    logo_url=meta.get("logo") or None,
                    epg_id=(meta.get("epg_id") or "")[:128] or None,
                )
            )
            pending_meta = None
        else:
            pending_meta = None

    return items


async def _persist_parsed_channels(
    session: AsyncSession,
    parsed: list[ParsedChannel],
    replace_existing: bool = False,
) -> tuple[int, dict[str, int]]:
    if not parsed:
        return 0, {"Canais": 0, "Filmes": 0, "Séries": 0}

    counts = {"Canais": 0, "Filmes": 0, "Séries": 0}
    rows: list[dict] = []
    for idx, ch in enumerate(parsed):
        cat = ch.category if ch.category in _ALLOWED_CATEGORIES else "Canais"
        counts[cat] = counts.get(cat, 0) + 1
        rows.append(
            {
                "title": ch.title,
                "category": cat,
                "group_title": ch.group_title,
                "stream_url": ch.stream_url,
                "logo_url": ch.logo_url,
                "epg_id": ch.epg_id,
                "is_active": True,
                "sort_order": idx,
            }
        )

    async with _IMPORT_LOCK:
        if replace_existing:
            await session.execute(delete(ChannelItem))
        for start in range(0, len(rows), 500):
            await session.execute(insert(ChannelItem), rows[start : start + 500])
        await session.commit()
    return len(rows), counts


async def import_channels_from_text(
    session: AsyncSession,
    raw_text: str,
    replace_existing: bool = False,
    default_category: str = "Canais",
) -> tuple[int, dict[str, int]]:
    """Importa canais/filmes/séries para o banco de dados a partir de M3U ou texto."""
    parsed = parse_m3u_content(raw_text, default_category=default_category)[:_MAX_IMPORT_ITEMS]
    return await _persist_parsed_channels(session, parsed, replace_existing=replace_existing)


async def import_channels_from_url(
    session: AsyncSession,
    m3u_url: str,
    replace_existing: bool = False,
) -> tuple[bool, str, int, dict[str, int]]:
    """Baixa uma playlist M3U remota em streaming com proteção SSRF e limite de itens."""
    clean_url = (m3u_url or "").strip()
    safe_ok, safe_err = await _is_safe_public_url(clean_url)
    if not safe_ok:
        return False, safe_err, 0, {}

    try:
        collected_lines: list[str] = []
        total_bytes = 0
        url_count = 0
        async with (
            httpx.AsyncClient(timeout=25.0, follow_redirects=False) as client,
            client.stream("GET", clean_url) as resp,
        ):
            if 300 <= resp.status_code < 400:
                return False, "Redirecionamentos externos não são permitidos na URL M3U.", 0, {}
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                total_bytes += len(line.encode("utf-8", errors="ignore")) + 1
                if total_bytes > _MAX_M3U_BYTES:
                    break
                s_line = line.strip()
                if not s_line:
                    continue
                collected_lines.append(s_line)
                if not s_line.startswith("#"):
                    url_count += 1
                    if url_count >= _MAX_IMPORT_ITEMS:
                        break
        text_body = "\n".join(collected_lines)
    except Exception as exc:
        logger.warning("Erro ao baixar lista M3U %s: %s", clean_url, exc)
        return False, "Falha ao baixar a playlist M3U. Verifique a URL e tente novamente.", 0, {}

    total, counts = await import_channels_from_text(
        session, text_body, replace_existing=replace_existing
    )
    if total == 0:
        return False, "Nenhum canal ou filme válido encontrado na lista M3U.", 0, counts
    return True, f"{total} itens importados com sucesso.", total, counts


async def add_single_channel(
    session: AsyncSession,
    title: str,
    category: str,
    group_title: str,
    stream_url: str,
    logo_url: str | None = None,
    epg_id: str | None = None,
) -> tuple[bool, str, ChannelItem | None]:
    """Adiciona um único canal, filme ou série ao catálogo."""
    clean_title = (title or "").strip()[:180]
    clean_url = (stream_url or "").strip()
    if not clean_title:
        return False, "Título é obrigatório.", None
    if not _is_valid_stream_url(clean_url):
        return False, "URL do stream inválida (use http:// ou https://).", None

    norm_cat = normalize_category(category, group_title=group_title, stream_url=clean_url)
    item = ChannelItem(
        title=clean_title,
        category=norm_cat,
        group_title=(group_title or "Geral").strip()[:128] or "Geral",
        stream_url=clean_url,
        logo_url=(logo_url or "").strip() or None,
        epg_id=(epg_id or "").strip()[:128] or None,
        is_active=True,
    )
    session.add(item)
    await session.commit()
    await session.refresh(item)
    return True, "Item adicionado ao catálogo.", item


async def list_channels(
    session: AsyncSession,
    only_active: bool = True,
    category: str | None = None,
    group_title: str | None = None,
    search: str | None = None,
    limit: int = 1000,
) -> list[ChannelItem]:
    """Lista canais/filmes/séries ordenados por categoria, grupo e título."""
    stmt = select(ChannelItem)
    if only_active:
        stmt = stmt.where(ChannelItem.is_active.is_(True))
    if category and category in _ALLOWED_CATEGORIES:
        stmt = stmt.where(ChannelItem.category == category)
    if group_title and group_title.strip():
        stmt = stmt.where(ChannelItem.group_title == group_title.strip())
    if search and search.strip():
        clean_s = search.strip()[:80].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        q = f"%{clean_s}%"
        stmt = stmt.where(
            ChannelItem.title.ilike(q, escape="\\") | ChannelItem.group_title.ilike(q, escape="\\")
        )
    safe_limit = max(1, min(int(limit), 2000))
    stmt = stmt.order_by(
        ChannelItem.category.asc(),
        ChannelItem.sort_order.asc(),
        ChannelItem.id.asc(),
    ).limit(safe_limit)
    rows = list((await session.execute(stmt)).scalars().all())
    # Prioriza itens com capa (logo_url) e grupos de Lançamentos para manter o catálogo atrativo
    rows.sort(
        key=lambda r: (
            0
            if ("lançamento" in r.group_title.lower() or "lancamento" in r.group_title.lower())
            else 1,
            0 if (r.logo_url or "").strip() else 1,
            r.group_title.lower(),
            r.title.lower(),
        )
    )
    return rows


async def list_balanced_catalog(
    session: AsyncSession,
    category: str | None = None,
    per_group: int = 12,
    max_total: int = 900,
) -> list[ChannelItem]:
    """Retorna amostra balanceada de todos os grupos da categoria para a Home do app."""
    from sqlalchemy import case

    has_logo = case(
        (ChannelItem.logo_url.isnot(None) & (ChannelItem.logo_url != ""), 0),
        else_=1,
    )
    rn = (
        func.row_number()
        .over(
            partition_by=ChannelItem.group_title,
            order_by=[has_logo.asc(), ChannelItem.sort_order.asc(), ChannelItem.id.asc()],
        )
        .label("rn")
    )
    subq = select(ChannelItem.id.label("cid"), rn).where(ChannelItem.is_active.is_(True))
    if category and category in _ALLOWED_CATEGORIES:
        subq = subq.where(ChannelItem.category == category)
    sub = subq.subquery()

    stmt = (
        select(ChannelItem)
        .join(sub, ChannelItem.id == sub.c.cid)
        .where(sub.c.rn <= max(1, per_group))
        .limit(max_total)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    rows.sort(
        key=lambda r: (
            0
            if (
                "lançamento" in r.group_title.lower()
                or "lancamento" in r.group_title.lower()
                or "2026" in r.group_title
                or "2025" in r.group_title
            )
            else 1,
            0 if (r.logo_url or "").strip() else 1,
            r.group_title.lower(),
            r.title.lower(),
        )
    )
    return rows


async def list_channel_groups(
    session: AsyncSession,
    category: str | None = None,
) -> list[str]:
    """Retorna os grupos distintos ativos ordenados alfabeticamente."""
    stmt = select(ChannelItem.group_title).where(ChannelItem.is_active.is_(True)).distinct()
    if category and category in _ALLOWED_CATEGORIES:
        stmt = stmt.where(ChannelItem.category == category)
    stmt = stmt.order_by(ChannelItem.group_title.asc()).limit(100)
    return [str(g) for g in (await session.execute(stmt)).scalars().all() if g]


async def get_catalog_summary(session: AsyncSession) -> dict:
    """Retorna contagens por categoria e versão do catálogo para sincronização."""
    total_active = int(
        (
            await session.execute(
                select(func.count(ChannelItem.id)).where(ChannelItem.is_active.is_(True))
            )
        ).scalar_one()
        or 0
    )
    rows = (
        await session.execute(
            select(ChannelItem.category, func.count(ChannelItem.id))
            .where(ChannelItem.is_active.is_(True))
            .group_by(ChannelItem.category)
        )
    ).all()
    by_cat = {"Canais": 0, "Filmes": 0, "Séries": 0}
    for cat, cnt in rows:
        by_cat[str(cat)] = int(cnt)

    max_updated = (
        await session.execute(select(func.max(ChannelItem.updated_at)))
    ).scalar_one_or_none()
    ver_seed = f"{total_active}:{max_updated.isoformat() if max_updated else 'empty'}"
    catalog_version = hashlib.sha256(ver_seed.encode("utf-8")).hexdigest()[:12]
    return {
        "total_active": total_active,
        "by_category": by_cat,
        "catalog_version": catalog_version,
    }


def serialize_channel(ch: ChannelItem) -> dict:
    """Serializa ChannelItem para JSON consumido pelo App Android e Painel Admin."""
    return {
        "id": ch.id,
        "title": ch.title,
        "category": ch.category,
        "group_title": ch.group_title,
        "stream_url": ch.stream_url,
        "logo_url": ch.logo_url or "",
        "epg_id": ch.epg_id or "",
        "is_active": ch.is_active,
        "sort_order": ch.sort_order,
    }
