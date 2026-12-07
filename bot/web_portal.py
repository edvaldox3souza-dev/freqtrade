import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from aiogram import Bot
from aiogram.utils.text_decorations import html_decoration
from aiohttp import web
from sqlalchemy import select

from bot.config import settings
from bot.database import get_session
from bot.models import IPTVAccount, Order, Plan, ResellerPackage, User
from bot.services.auth_service import (
    PortalRole,
    authenticate_portal_user,
    sign_session_token,
    verify_session_token,
)
from bot.services.iptv_service import generate_reseller_access, renew_reseller_access
from bot.services.order_service import confirm_order_payment, format_account_card
from bot.services.pix_service import check_pushinpay_payment_details
from bot.services.settings_service import get_effective_pix_config
from bot.services.xtream_service import get_player_status
from bot.ui import back_home_keyboard

logger = logging.getLogger("brazil_iptv.web")
STATIC_INDEX = Path(__file__).resolve().parent / "web_static" / "index.html"
STATIC_RESELLER = Path(__file__).resolve().parent / "web_static" / "reseller.html"
SESSION_COOKIE = "brazil_iptv_session"
_PAID_STATUSES = {"paid", "approved", "completed", "settled"}
_LOGIN_WINDOW_SEC = 300.0
_LOGIN_MAX_ATTEMPTS = 10
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}


def reset_login_rate_limiter() -> None:
    """Limpa o histórico em memória de tentativas de login (útil para testes)."""
    _LOGIN_ATTEMPTS.clear()


def _client_ip(request: web.Request) -> str:
    xff = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if xff:
        return xff
    return request.remote or "unknown"


def _prune_attempts(key: str, now: float) -> list[float]:
    cutoff = now - _LOGIN_WINDOW_SEC
    recent = [ts for ts in _LOGIN_ATTEMPTS.get(key, []) if ts >= cutoff]
    if recent:
        _LOGIN_ATTEMPTS[key] = recent
    else:
        _LOGIN_ATTEMPTS.pop(key, None)
    return recent


@web.middleware
async def web_security_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Aplica proteção CSRF básica em POST /api/* e headers de segurança HTTP."""
    if request.method == "POST" and request.path.startswith("/api/"):
        sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_fetch_site == "cross-site":
            return web.json_response(
                {"ok": False, "error": "Requisição cross-site não autorizada."}, status=403
            )
        origin = request.headers.get("Origin", "").strip()
        if origin and request.host:
            origin_host = urlparse(origin).netloc.lower()
            if origin_host and origin_host != request.host.lower():
                return web.json_response(
                    {"ok": False, "error": "Origem não autorizada."}, status=403
                )

    resp = await handler(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return resp


async def _get_authenticated_context(request: web.Request) -> tuple[User, PortalRole] | None:
    token = request.cookies.get(SESSION_COOKIE)
    parsed = verify_session_token(token)
    if not parsed:
        return None
    uid, role = parsed
    async with get_session() as session:
        user = (await session.execute(select(User).where(User.id == uid))).scalar_one_or_none()
    if user is None or user.is_blocked:
        return None
    if role == "reseller" and not user.is_reseller and user.reseller_credits <= 0:
        return None
    return user, role


def _iso_utc(dt: datetime | None) -> str | None:
    """Normaliza datetimes naive (SQLite) ou aware (Postgres) para ISO-8601 UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _serialize_account(acc: IPTVAccount) -> dict:
    return {
        "id": acc.id,
        "host": acc.host,
        "username": acc.username,
        "password": acc.password,
        "m3u_url": acc.m3u_url or "",
        "epg_url": acc.epg_url or "",
        "max_connections": acc.max_connections,
        "is_trial": acc.is_trial,
        "client_label": acc.client_label or "",
        "expires_at": _iso_utc(acc.expires_at),
        "created_at": _iso_utc(acc.created_at),
    }


async def portal_index_handler(request: web.Request) -> web.Response:
    """Serve o WebPainel exclusivo do Cliente (/)."""
    if STATIC_INDEX.exists():
        return web.FileResponse(STATIC_INDEX)
    return web.Response(text="Brazil IPTV WebPainel", content_type="text/html")


async def portal_reseller_handler(request: web.Request) -> web.Response:
    """Serve o PortalRevenda exclusivo (/revenda)."""
    if STATIC_RESELLER.exists():
        return web.FileResponse(STATIC_RESELLER)
    return web.Response(text="Brazil IPTV Portal Revenda", content_type="text/html")


async def public_info_handler(request: web.Request) -> web.Response:
    """Retorna planos, pacotes e metadados públicos do portal."""
    async with get_session() as session:
        plans = list(
            (
                await session.execute(
                    select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.sort_order.asc())
                )
            ).scalars()
        )
        packs = list(
            (
                await session.execute(
                    select(ResellerPackage)
                    .where(ResellerPackage.is_active.is_(True))
                    .order_by(ResellerPackage.sort_order.asc())
                )
            ).scalars()
        )
    return web.json_response(
        {
            "bot_username": settings.BOT_USERNAME,
            "bot_name": settings.BOT_NAME,
            "support_username": settings.SUPPORT_USERNAME,
            "plans": [
                {
                    "id": p.id,
                    "name": p.name,
                    "description": p.description,
                    "duration_days": p.duration_days,
                    "screens": p.screens,
                    "price_cents": p.price_cents,
                }
                for p in plans
            ],
            "reseller_packages": [
                {
                    "id": pk.id,
                    "name": pk.name,
                    "credits": pk.credits,
                    "bonus_credits": pk.bonus_credits,
                    "price_cents": pk.price_cents,
                }
                for pk in packs
            ],
        }
    )


async def login_handler(request: web.Request) -> web.Response:
    """Autentica Usuário Comum ou Revendedor e grava cookie HttpOnly assinado."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Requisição JSON inválida."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload JSON inválido."}, status=400)

    portal = str(data.get("portal", "user")).strip().lower()
    if portal not in ("user", "reseller"):
        return web.json_response({"ok": False, "error": "Tipo de portal inválido."}, status=400)
    login = str(data.get("login", "")).strip()
    password = str(data.get("password", ""))

    rate_key = f"{_client_ip(request)}:{login.lower()}"
    now_ts = time.monotonic()
    if len(_prune_attempts(rate_key, now_ts)) >= _LOGIN_MAX_ATTEMPTS:
        return web.json_response(
            {
                "ok": False,
                "error": "Muitas tentativas de login. Aguarde alguns minutos e tente novamente.",
            },
            status=429,
        )

    async with get_session() as session:
        ok, msg, user = await authenticate_portal_user(
            session,
            portal_type=portal,  # type: ignore[arg-type]
            raw_login=login,
            raw_password=password,
        )

    if not ok or user is None:
        recent = _prune_attempts(rate_key, now_ts)
        recent.append(now_ts)
        _LOGIN_ATTEMPTS[rate_key] = recent
        status_code = 403 if ("Revendedor" in msg or "bloqueada" in msg) else 401
        return web.json_response({"ok": False, "error": msg}, status=status_code)

    _LOGIN_ATTEMPTS.pop(rate_key, None)

    token = sign_session_token(user.id, portal)  # type: ignore[arg-type]
    resp = web.json_response({"ok": True, "role": portal, "message": msg})
    is_https = request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=86400 * 7,
        httponly=True,
        samesite="Lax",
        secure=is_https,
        path="/",
    )
    return resp


async def logout_handler(request: web.Request) -> web.Response:
    resp = web.json_response({"ok": True})
    is_https = request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    resp.del_cookie(SESSION_COOKIE, path="/", secure=is_https)
    return resp


async def session_handler(request: web.Request) -> web.Response:
    """Verifica sessão atual sem gerar 401 no console para visitantes deslogados."""
    ctx = await _get_authenticated_context(request)
    if not ctx:
        return web.json_response({"ok": True, "authenticated": False})
    resp = await me_handler(request)
    return resp


async def me_handler(request: web.Request) -> web.Response:
    """Retorna os dados do Usuário Comum ou Revendedor autenticado."""
    ctx = await _get_authenticated_context(request)
    if not ctx:
        return web.json_response({"ok": False, "error": "Não autenticado."}, status=401)
    user, role = ctx

    async with get_session() as session:
        if role == "reseller":
            acct_query = (
                select(IPTVAccount)
                .where(
                    IPTVAccount.assigned_user_id == user.id,
                    IPTVAccount.client_label.is_not(None),
                    IPTVAccount.assigned_order_id.is_(None),
                )
                .order_by(IPTVAccount.id.desc())
                .limit(50)
            )
        else:
            acct_query = (
                select(IPTVAccount)
                .where(
                    IPTVAccount.assigned_user_id == user.id,
                    (
                        IPTVAccount.client_label.is_(None)
                        | IPTVAccount.assigned_order_id.is_not(None)
                    ),
                )
                .order_by(IPTVAccount.id.desc())
                .limit(50)
            )
        accounts = list((await session.execute(acct_query)).scalars())
        orders = list(
            (
                await session.execute(
                    select(Order)
                    .where(Order.user_id == user.id)
                    .order_by(Order.id.desc())
                    .limit(20)
                )
            ).scalars()
        )

    if role == "reseller":
        reseller_clients = [_serialize_account(a) for a in accounts]
        return web.json_response(
            {
                "ok": True,
                "authenticated": True,
                "role": "reseller",
                "user": {
                    "id": user.id,
                    "telegram_id": user.telegram_id,
                    "full_name": user.full_name,
                    "username": user.username,
                    "web_login": user.web_login,
                    "is_reseller": user.is_reseller,
                    "reseller_credits": user.reseller_credits,
                },
                "clients": reseller_clients,
                "orders": [
                    {
                        "id": o.id,
                        "order_type": o.order_type,
                        "amount_cents": o.amount_cents,
                        "status": o.status,
                        "delivered_summary": o.delivered_summary or "",
                        "created_at": _iso_utc(o.created_at),
                    }
                    for o in orders
                ],
            }
        )

    return web.json_response(
        {
            "ok": True,
            "authenticated": True,
            "role": "user",
            "user": {
                "id": user.id,
                "telegram_id": user.telegram_id,
                "full_name": user.full_name,
                "username": user.username,
                "web_login": user.web_login,
                "is_reseller": user.is_reseller,
                "reseller_credits": user.reseller_credits,
            },
            "accounts": [_serialize_account(a) for a in accounts],
            "orders": [
                {
                    "id": o.id,
                    "order_type": o.order_type,
                    "amount_cents": o.amount_cents,
                    "status": o.status,
                    "delivered_summary": o.delivered_summary or "",
                    "created_at": _iso_utc(o.created_at),
                }
                for o in orders
            ],
        }
    )


async def account_status_handler(request: web.Request) -> web.Response:
    """Consulta player_api.php em tempo real apenas para acesso pertencente ao usuário."""
    ctx = await _get_authenticated_context(request)
    if not ctx:
        return web.json_response({"ok": False, "error": "Não autenticado."}, status=401)
    user, role = ctx
    raw_id = request.match_info.get("account_id", "")
    if not (raw_id.isascii() and raw_id.isdecimal()):
        return web.json_response({"ok": False, "error": "ID inválido."}, status=400)
    account_id = int(raw_id)

    async with get_session() as session:
        query = select(IPTVAccount).where(
            IPTVAccount.id == account_id,
            IPTVAccount.assigned_user_id == user.id,
        )
        if role == "user":
            query = query.where(
                IPTVAccount.client_label.is_(None) | IPTVAccount.assigned_order_id.is_not(None)
            )
        acc = (await session.execute(query)).scalar_one_or_none()
    if not acc:
        return web.json_response({"ok": False, "error": "Acesso não encontrado."}, status=404)

    try:
        st = await get_player_status(acc.host, acc.username, acc.password)
    except Exception as exc:
        logger.warning(
            "Erro ao consultar player_api para conta #%s: %s", account_id, type(exc).__name__
        )
        st = None
    if not st:
        return web.json_response(
            {"ok": False, "error": "Servidor IPTV não respondeu ao player_api.php agora."},
            status=502,
        )
    return web.json_response(
        {
            "ok": True,
            "auth_ok": st.auth_ok,
            "status": st.status,
            "active_cons": st.active_cons,
            "max_connections": st.max_connections,
            "expires_label": st.expires_label,
            "formats": st.formats,
        }
    )


async def reseller_generate_handler(request: web.Request) -> web.Response:
    """Gera acesso IPTV real para cliente usando 1 crédito do revendedor autenticado."""
    ctx = await _get_authenticated_context(request)
    if not ctx:
        return web.json_response({"ok": False, "error": "Não autenticado."}, status=401)
    user, role = ctx
    if role != "reseller":
        return web.json_response(
            {"ok": False, "error": "Área exclusiva para revendedores."}, status=403
        )

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload JSON inválido."}, status=400)

    client_label = str(data.get("client_label", "")).strip()
    if len(client_label) < 2:
        return web.json_response(
            {"ok": False, "error": "Informe o nome do cliente (mínimo 2 letras)."}, status=400
        )

    async with get_session() as session:
        db_user = (await session.execute(select(User).where(User.id == user.id))).scalar_one()
        ok, msg, account = await generate_reseller_access(
            session, reseller=db_user, client_label=client_label[:64], duration_days=30
        )
        credits_left = db_user.reseller_credits

    if not ok or account is None:
        return web.json_response({"ok": False, "error": msg, "credits": credits_left}, status=400)

    return web.json_response(
        {
            "ok": True,
            "message": msg,
            "credits": credits_left,
            "account": _serialize_account(account),
        }
    )


async def reseller_renew_handler(request: web.Request) -> web.Response:
    """Renova um acesso de cliente do revendedor por +30 dias consumindo 1 crédito."""
    ctx = await _get_authenticated_context(request)
    if not ctx:
        return web.json_response({"ok": False, "error": "Não autenticado."}, status=401)
    user, role = ctx
    if role != "reseller":
        return web.json_response(
            {"ok": False, "error": "Área exclusiva para revendedores."}, status=403
        )

    raw_id = request.match_info.get("account_id", "")
    try:
        account_id = int(raw_id)
    except ValueError:
        return web.json_response({"ok": False, "error": "ID de conta inválido."}, status=400)
    if account_id <= 0:
        return web.json_response({"ok": False, "error": "ID de conta inválido."}, status=400)

    async with get_session() as session:
        db_user = (await session.execute(select(User).where(User.id == user.id))).scalar_one()
        ok, msg, account = await renew_reseller_access(
            session, reseller=db_user, account_id=account_id, duration_days=30
        )
        credits_left = db_user.reseller_credits

    if not ok or account is None:
        return web.json_response({"ok": False, "error": msg, "credits": credits_left}, status=400)

    return web.json_response(
        {
            "ok": True,
            "message": msg,
            "credits": credits_left,
            "account": _serialize_account(account),
        }
    )


async def pushinpay_webhook_handler(request: web.Request) -> web.Response:
    """Recebe notificação da PushinPay, valida status direto na API e libera o pedido."""
    try:
        body = await request.json()
    except Exception:
        post_data = await request.post()
        body = dict(post_data)
    if not isinstance(body, dict):
        return web.json_response({"ok": True, "ignored": "invalid_payload"})

    nested = body.get("data") if isinstance(body.get("data"), dict) else {}
    payment_id = str(
        body.get("id")
        or body.get("transactionId")
        or body.get("transaction_id")
        or nested.get("id")
        or nested.get("transactionId")
        or ""
    ).strip()
    if not payment_id:
        return web.json_response({"ok": True, "ignored": "missing_payment_id"})

    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(
                    Order.external_payment_id == payment_id,
                    Order.payment_provider == "PUSHINPAY",
                )
            )
        ).scalar_one_or_none()
        if not order:
            return web.json_response({"ok": True, "ignored": "order_not_found"})
        if order.status == "PAID":
            return web.json_response({"ok": True, "outcome": "already_paid"})

        cfg = await get_effective_pix_config(session)
        try:
            live_status, api_value_cents = await check_pushinpay_payment_details(
                payment_id,
                pushinpay_token=cfg.pushinpay_token,
                pushinpay_api_url=cfg.pushinpay_api_url,
            )
        except Exception as exc:
            logger.warning(
                "Erro ao validar webhook PushinPay %s: %s", payment_id, type(exc).__name__
            )
            return web.json_response({"ok": False, "error": "pushinpay_check_failed"}, status=502)

        if live_status not in _PAID_STATUSES:
            return web.json_response({"ok": True, "ignored": f"status_{live_status}"})

        raw_value = body.get("value") if body.get("value") is not None else nested.get("value")
        payload_cents = (
            int(str(raw_value).strip())
            if raw_value is not None and str(raw_value).strip().isdecimal()
            else None
        )
        paid_cents = api_value_cents if api_value_cents is not None else payload_cents
        if paid_cents is not None and paid_cents < order.amount_cents:
            logger.warning(
                "Webhook PushinPay %s com valor divergente (pago=%s, esperado=%s).",
                payment_id,
                paid_cents,
                order.amount_cents,
            )
            return web.json_response(
                {"ok": False, "error": "amount_mismatch"},
                status=400,
            )

        ok, confirmed_order, account, msg = await confirm_order_payment(session, order.id)
        buyer_tg_id = None
        if confirmed_order:
            buyer = (
                await session.execute(select(User).where(User.id == confirmed_order.user_id))
            ).scalar_one_or_none()
            buyer_tg_id = buyer.telegram_id if buyer else None

    bot: Bot | None = request.app.get("telegram_bot")
    if ok and confirmed_order and buyer_tg_id and bot is not None:
        try:
            if account:
                await bot.send_message(
                    buyer_tg_id,
                    format_account_card(
                        account, title=f"PIX Confirmado — Pedido #{confirmed_order.id}"
                    ),
                    reply_markup=back_home_keyboard(),
                )
            else:
                await bot.send_message(
                    buyer_tg_id,
                    f"✅ <b>PIX Confirmado — Pedido #{confirmed_order.id}!</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"{html_decoration.quote(msg)}",
                    reply_markup=back_home_keyboard(),
                )
                if confirmed_order.order_type == "PLAN" and settings.ADMIN_TELEGRAM_ID:
                    try:
                        await bot.send_message(
                            settings.ADMIN_TELEGRAM_ID,
                            f"📦 <b>PIX Pago (Webhook) com Estoque Zerado</b>\n"
                            f"Pedido #{confirmed_order.id} aguardando entrega manual.\n"
                            f"Use:\n<code>/entregar {confirmed_order.id} host|usuario|senha</code>",
                        )
                    except Exception as admin_exc:
                        logger.warning(
                            "Erro ao notificar admin sobre delivery_pending #%s: %s",
                            confirmed_order.id,
                            admin_exc,
                        )
        except Exception as exc:
            logger.warning("Erro ao notificar usuário %s após webhook PIX: %s", buyer_tg_id, exc)

    if not ok:
        return web.json_response({"ok": False, "confirmed": False, "message": msg}, status=409)
    return web.json_response({"ok": True, "confirmed": True, "message": msg})


def register_portal_routes(app: web.Application) -> None:
    """Registra rotas do WebPainel (/), PortalRevenda (/revenda) e Webhook PushinPay."""
    if web_security_middleware not in app.middlewares:
        app.middlewares.append(web_security_middleware)
    app.router.add_get("/", portal_index_handler)
    app.router.add_get("/revenda", portal_reseller_handler)
    app.router.add_get("/api/public/info", public_info_handler)
    app.router.add_post("/api/login", login_handler)
    app.router.add_post("/api/logout", logout_handler)
    app.router.add_get("/api/session", session_handler)
    app.router.add_get("/api/me", me_handler)
    app.router.add_get("/api/accounts/{account_id}/status", account_status_handler)
    app.router.add_post("/api/reseller/generate", reseller_generate_handler)
    app.router.add_post("/api/reseller/accounts/{account_id}/renew", reseller_renew_handler)
    app.router.add_post("/webhook/pushinpay", pushinpay_webhook_handler)
