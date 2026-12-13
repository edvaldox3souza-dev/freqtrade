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
from bot.models import ChannelItem, IPTVAccount, Order, Plan, ResellerPackage, User
from bot.services.auth_service import (
    PortalRole,
    authenticate_admin_web_async,
    authenticate_portal_user,
    change_admin_web_credentials,
    sign_session_token,
    verify_session_token,
)
from bot.services.channel_service import (
    add_single_channel,
    get_catalog_summary,
    import_channels_from_text,
    import_channels_from_url,
    list_balanced_catalog,
    list_channel_groups,
    list_channels,
    serialize_channel,
)
from bot.services.iptv_service import generate_reseller_access, renew_reseller_access
from bot.services.order_service import (
    confirm_order_payment,
    create_plan_order,
    format_account_card,
)
from bot.services.pix_service import (
    build_pix_qr_png,
    check_pushinpay_payment_details,
)
from bot.services.settings_service import (
    KEY_APK_DOWNLOAD_URL,
    LOCAL_APK_PATH,
    delete_m3u_preset,
    get_effective_apk_url,
    get_effective_pix_config,
    get_saved_m3u_lists,
    has_local_apk_file,
    is_valid_http_url,
    save_m3u_preset,
    set_dynamic_setting,
)
from bot.services.xtream_service import get_player_status
from bot.ui import back_home_keyboard

logger = logging.getLogger("brazil_iptv.web")
STATIC_INDEX = Path(__file__).resolve().parent / "web_static" / "index.html"
STATIC_RESELLER = Path(__file__).resolve().parent / "web_static" / "reseller.html"
STATIC_ADMIN = Path(__file__).resolve().parent / "web_static" / "admin.html"
SESSION_COOKIE = "brazil_iptv_session"
ADMIN_SESSION_COOKIE = "brazil_iptv_admin_session"
_PAID_STATUSES = {"paid", "approved", "completed", "settled"}
_LOGIN_WINDOW_SEC = 300.0
_LOGIN_MAX_ATTEMPTS = 10
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}


def reset_login_rate_limiter() -> None:
    """Limpa o histórico em memória de tentativas de login (útil para testes)."""
    _LOGIN_ATTEMPTS.clear()


def _client_ip(request: web.Request) -> str:
    remote = (request.remote or "").strip()
    # Só confia em X-Forwarded-For quando a conexão direta vem de proxy local/privado
    if remote in ("127.0.0.1", "::1") or remote.startswith(("10.", "172.", "192.168.")):
        xff = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        if xff:
            return xff
    return remote or "unknown"


def _prune_attempts(key: str, now: float) -> list[float]:
    cutoff = now - _LOGIN_WINDOW_SEC
    if len(_LOGIN_ATTEMPTS) > 5000:
        stale = [k for k, v in _LOGIN_ATTEMPTS.items() if not v or max(v) < cutoff]
        for k in stale:
            _LOGIN_ATTEMPTS.pop(k, None)
        if len(_LOGIN_ATTEMPTS) > 5000:
            _LOGIN_ATTEMPTS.clear()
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
    """Aplica proteção CSRF em métodos mutáveis /api/* e headers de segurança HTTP."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path.startswith("/api/"):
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
    if request.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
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
    if role == "admin":
        return None
    if role == "reseller" and not user.is_reseller and user.reseller_credits <= 0:
        return None
    return user, role


def _is_authenticated_admin(request: web.Request) -> bool:
    token = request.cookies.get(ADMIN_SESSION_COOKIE)
    parsed = verify_session_token(token)
    if not parsed:
        return False
    uid, role = parsed
    return uid == 0 and role == "admin"


async def _get_app_context(request: web.Request) -> tuple[User | None, bool] | None:
    auth_header = request.headers.get("Authorization", "").strip()
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header[7:].strip()
    parsed = verify_session_token(token)
    if not parsed:
        return None
    uid, role = parsed
    if uid == 0 and role == "admin":
        return None, True
    if role != "user":
        return None
    async with get_session() as session:
        user = (await session.execute(select(User).where(User.id == uid))).scalar_one_or_none()
    if user is None or user.is_blocked:
        return None
    return user, False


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
        apk_url = await get_effective_apk_url(session)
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
    apk_available = has_local_apk_file() or bool(apk_url)
    return web.json_response(
        {
            "bot_username": settings.BOT_USERNAME,
            "bot_name": settings.BOT_NAME,
            "support_username": settings.SUPPORT_USERNAME,
            "apk_available": apk_available,
            "apk_download_path": "/download/apk",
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
        if order.status == "CANCELLED":
            return web.json_response({"ok": True, "ignored": "order_cancelled"})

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

        if api_value_cents is None:
            raw_value = body.get("value") if body.get("value") is not None else nested.get("value")
            if raw_value is not None and not isinstance(raw_value, bool):
                try:
                    api_value_cents = int(float(str(raw_value).strip()))
                except (TypeError, ValueError):
                    api_value_cents = None
        if api_value_cents is not None and api_value_cents < order.amount_cents:
            logger.warning(
                "Webhook PushinPay %s com valor divergente (pago=%s, esperado=%s).",
                payment_id,
                api_value_cents,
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


@web.middleware
async def app_cors_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.Response]],
) -> web.Response:
    """Habilita CORS nas rotas /api/app/* para clientes Web / Google AI Studio."""
    if not request.path.startswith("/api/app/"):
        return await handler(request)
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
    resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


def register_portal_routes(app: web.Application) -> None:
    """Registra rotas do WebPainel (/), PortalRevenda (/revenda) e Webhook PushinPay."""
    if app_cors_middleware not in app.middlewares:
        app.middlewares.append(app_cors_middleware)
    if web_security_middleware not in app.middlewares:
        app.middlewares.append(web_security_middleware)
    app.router.add_get("/", portal_index_handler)
    app.router.add_get("/revenda", portal_reseller_handler)
    app.router.add_get("/admin", portal_admin_handler)
    app.router.add_get("/download/apk", download_apk_handler)
    app.router.add_get("/api/public/info", public_info_handler)
    app.router.add_post("/api/login", login_handler)
    app.router.add_post("/api/logout", logout_handler)
    app.router.add_get("/api/session", session_handler)
    app.router.add_get("/api/me", me_handler)
    app.router.add_get("/api/accounts/{account_id}/status", account_status_handler)
    app.router.add_post("/api/reseller/generate", reseller_generate_handler)
    app.router.add_post("/api/reseller/accounts/{account_id}/renew", reseller_renew_handler)
    app.router.add_post("/api/admin/login", admin_login_handler)
    app.router.add_post("/api/admin/logout", admin_logout_handler)
    app.router.add_get("/api/admin/session", admin_session_handler)
    app.router.add_post("/api/admin/change-password", admin_change_password_handler)
    app.router.add_post("/api/admin/apk-url", admin_apk_url_handler)
    app.router.add_post("/api/admin/saved-lists", admin_saved_lists_add_handler)
    app.router.add_post(
        "/api/admin/saved-lists/{preset_id}/activate",
        admin_saved_lists_activate_handler,
    )
    app.router.add_delete("/api/admin/saved-lists/{preset_id}", admin_saved_lists_delete_handler)
    app.router.add_get("/api/admin/channels", admin_channels_list_handler)
    app.router.add_post("/api/admin/channels", admin_channels_add_handler)
    app.router.add_post("/api/admin/channels/import", admin_channels_import_handler)
    app.router.add_post("/api/admin/channels/{channel_id}/toggle", admin_channel_toggle_handler)
    app.router.add_delete("/api/admin/channels/{channel_id}", admin_channel_delete_handler)
    app.router.add_post("/api/app/login", app_login_handler)
    app.router.add_get("/api/app/me", app_me_handler)
    app.router.add_get("/api/app/catalog", app_catalog_handler)
    app.router.add_get("/api/app/plans", app_plans_handler)
    app.router.add_get("/api/app/version", app_version_handler)
    app.router.add_post("/api/app/orders/pix", app_create_pix_order_handler)
    app.router.add_get("/api/app/orders/{order_id}/status", app_order_status_handler)
    app.router.add_post("/webhook/pushinpay", pushinpay_webhook_handler)


async def portal_admin_handler(request: web.Request) -> web.Response:
    """Serve o Painel Web Exclusivo do Administrador (/admin)."""
    if STATIC_ADMIN.exists():
        return web.FileResponse(STATIC_ADMIN)
    return web.Response(text="Brazil IPTV Admin Panel", content_type="text/html")


async def admin_login_handler(request: web.Request) -> web.Response:
    """Autentica o administrador para gerenciar a lista de canais/filmes."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload inválido."}, status=400)

    login = str(data.get("login", "")).strip()
    password = str(data.get("password", ""))
    rate_key = f"admin:{_client_ip(request)}"
    now_ts = time.monotonic()
    if len(_prune_attempts(rate_key, now_ts)) >= _LOGIN_MAX_ATTEMPTS:
        return web.json_response(
            {"ok": False, "error": "Muitas tentativas. Aguarde alguns minutos."},
            status=429,
        )

    async with get_session() as session:
        ok, msg, using_default = await authenticate_admin_web_async(session, login, password)
    if not ok:
        recent = _prune_attempts(rate_key, now_ts)
        recent.append(now_ts)
        _LOGIN_ATTEMPTS[rate_key] = recent
        return web.json_response({"ok": False, "error": msg}, status=401)

    _LOGIN_ATTEMPTS.pop(rate_key, None)
    token = sign_session_token(0, "admin", ttl_seconds=86400 * 3)
    resp = web.json_response({"ok": True, "message": msg, "using_default_password": using_default})
    is_https = request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    resp.set_cookie(
        ADMIN_SESSION_COOKIE,
        token,
        max_age=86400 * 3,
        httponly=True,
        samesite="Lax",
        secure=is_https,
        path="/",
    )
    return resp


async def admin_logout_handler(request: web.Request) -> web.Response:
    resp = web.json_response({"ok": True})
    is_https = request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    resp.del_cookie(ADMIN_SESSION_COOKIE, path="/", secure=is_https)
    return resp


async def admin_session_handler(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "authenticated": _is_authenticated_admin(request)})


async def admin_change_password_handler(request: web.Request) -> web.Response:
    """Permite ao administrador autenticado alterar login/senha no banco."""
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload inválido."}, status=400)

    current_pw = str(data.get("current_password", ""))
    new_pw = str(data.get("new_password", ""))
    new_login = str(data.get("new_login", "")).strip() or None

    async with get_session() as session:
        ok, msg = await change_admin_web_credentials(
            session,
            current_password=current_pw,
            new_password=new_pw,
            new_login=new_login,
        )
    if not ok:
        return web.json_response({"ok": False, "error": msg}, status=400)
    return web.json_response({"ok": True, "message": msg})


async def admin_channels_list_handler(request: web.Request) -> web.Response:
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    cat = request.query.get("category")
    search = request.query.get("q")
    async with get_session() as session:
        items = await list_channels(session, only_active=False, category=cat, search=search)
        summary = await get_catalog_summary(session)
        apk_url = await get_effective_apk_url(session)
        saved_lists = await get_saved_m3u_lists(session)
    return web.json_response(
        {
            "ok": True,
            "summary": summary,
            "apk_url": apk_url,
            "apk_available": has_local_apk_file() or bool(apk_url),
            "saved_lists": saved_lists,
            "items": [serialize_channel(it) for it in items],
        }
    )


async def download_apk_handler(request: web.Request) -> web.Response:
    """Serve o arquivo .apk local (se existir) ou redireciona para a URL configurada."""
    if has_local_apk_file():
        return web.FileResponse(
            LOCAL_APK_PATH,
            headers={
                "Content-Disposition": 'attachment; filename="brazil-iptv.apk"',
                "Content-Type": "application/vnd.android.package-archive",
            },
        )
    async with get_session() as session:
        apk_url = await get_effective_apk_url(session)
    if apk_url:
        raise web.HTTPFound(location=apk_url)
    return web.json_response(
        {
            "ok": False,
            "error": (
                "APK ainda não publicado para download. "
                "Configure a URL do APK no Painel Admin (/admin) ou no bot."
            ),
        },
        status=404,
    )


async def admin_apk_url_handler(request: web.Request) -> web.Response:
    """Permite ao Admin configurar ou limpar a URL oficial de download do APK."""
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload inválido."}, status=400)

    raw_url = str(data.get("apk_url", "")).strip()
    if raw_url and not is_valid_http_url(raw_url):
        return web.json_response(
            {"ok": False, "error": "URL inválida. Use http:// ou https://."}, status=400
        )

    async with get_session() as session:
        await set_dynamic_setting(session, KEY_APK_DOWNLOAD_URL, raw_url)
    return web.json_response(
        {
            "ok": True,
            "apk_url": raw_url,
            "message": (
                "Link do APK atualizado no Bot e Painéis!" if raw_url else "Link do APK removido."
            ),
        }
    )


async def admin_saved_lists_add_handler(request: web.Request) -> web.Response:
    """Salva uma URL M3U testada/aprovada nas configurações do Admin."""
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload inválido."}, status=400)

    async with get_session() as session:
        ok, msg, lists = await save_m3u_preset(
            session,
            name=str(data.get("name", "")),
            url=str(data.get("url", "")),
            status=str(data.get("status", "Active")),
        )
    if not ok:
        return web.json_response({"ok": False, "error": msg}, status=400)
    return web.json_response({"ok": True, "message": msg, "saved_lists": lists})


async def admin_saved_lists_delete_handler(request: web.Request) -> web.Response:
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    preset_id = request.match_info.get("preset_id", "").strip()
    async with get_session() as session:
        lists = await delete_m3u_preset(session, preset_id)
    return web.json_response({"ok": True, "saved_lists": lists})


async def admin_saved_lists_activate_handler(request: web.Request) -> web.Response:
    """Importa e ativa uma lista M3U salva diretamente para o APK (substituindo a atual)."""
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    preset_id = request.match_info.get("preset_id", "").strip()
    async with get_session() as session:
        lists = await get_saved_m3u_lists(session)
        target = next((it for it in lists if it.get("id") == preset_id), None)
        if target is None:
            return web.json_response(
                {"ok": False, "error": "Lista salva não encontrada."}, status=404
            )
        ok, msg, total, counts = await import_channels_from_url(
            session, target["url"], replace_existing=True
        )
    if not ok:
        return web.json_response({"ok": False, "error": msg}, status=400)
    return web.json_response(
        {"ok": True, "message": f"{target['name']}: {msg}", "total": total, "counts": counts}
    )


async def admin_channels_add_handler(request: web.Request) -> web.Response:
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload inválido."}, status=400)

    async with get_session() as session:
        ok, msg, item = await add_single_channel(
            session,
            title=str(data.get("title", "")),
            category=str(data.get("category", "Canais")),
            group_title=str(data.get("group_title", "Geral")),
            stream_url=str(data.get("stream_url", "")),
            logo_url=str(data.get("logo_url", "")),
            epg_id=str(data.get("epg_id", "")),
        )
    if not ok or item is None:
        return web.json_response({"ok": False, "error": msg}, status=400)
    return web.json_response({"ok": True, "message": msg, "item": serialize_channel(item)})


async def admin_channels_import_handler(request: web.Request) -> web.Response:
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload inválido."}, status=400)

    replace = bool(data.get("replace", False))
    m3u_url = str(data.get("m3u_url", "")).strip()
    raw_text = str(data.get("m3u_text", "")).strip()

    async with get_session() as session:
        if m3u_url:
            ok, msg, total, counts = await import_channels_from_url(
                session, m3u_url, replace_existing=replace
            )
            if not ok:
                return web.json_response({"ok": False, "error": msg}, status=400)
            return web.json_response({"ok": True, "message": msg, "total": total, "counts": counts})
        if raw_text:
            total, counts = await import_channels_from_text(
                session, raw_text, replace_existing=replace
            )
            if total == 0:
                return web.json_response(
                    {"ok": False, "error": "Nenhum item M3U válido encontrado."},
                    status=400,
                )
            return web.json_response(
                {
                    "ok": True,
                    "message": f"{total} itens importados com sucesso.",
                    "total": total,
                    "counts": counts,
                }
            )
    return web.json_response({"ok": False, "error": "Informe m3u_url ou m3u_text."}, status=400)


async def admin_channel_toggle_handler(request: web.Request) -> web.Response:
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    try:
        ch_id = int(request.match_info["channel_id"])
    except (KeyError, ValueError):
        return web.json_response({"ok": False, "error": "ID inválido."}, status=400)

    async with get_session() as session:
        item = (
            await session.execute(select(ChannelItem).where(ChannelItem.id == ch_id))
        ).scalar_one_or_none()
        if item is None:
            return web.json_response({"ok": False, "error": "Item não encontrado."}, status=404)
        item.is_active = not item.is_active
        await session.commit()
        await session.refresh(item)
    return web.json_response({"ok": True, "item": serialize_channel(item)})


async def admin_channel_delete_handler(request: web.Request) -> web.Response:
    if not _is_authenticated_admin(request):
        return web.json_response({"ok": False, "error": "Acesso restrito ao Admin."}, status=401)
    try:
        ch_id = int(request.match_info["channel_id"])
    except (KeyError, ValueError):
        return web.json_response({"ok": False, "error": "ID inválido."}, status=400)

    async with get_session() as session:
        item = (
            await session.execute(select(ChannelItem).where(ChannelItem.id == ch_id))
        ).scalar_one_or_none()
        if item is None:
            return web.json_response({"ok": False, "error": "Item não encontrado."}, status=404)
        await session.delete(item)
        await session.commit()
    return web.json_response({"ok": True})


async def _fetch_active_user_account(session, user_id: int) -> IPTVAccount | None:
    now_utc = datetime.now(UTC)
    accounts = list(
        (
            await session.execute(
                select(IPTVAccount)
                .where(
                    IPTVAccount.assigned_user_id == user_id,
                    IPTVAccount.is_used.is_(True),
                    (
                        IPTVAccount.client_label.is_(None)
                        | IPTVAccount.assigned_order_id.is_not(None)
                    ),
                )
                .order_by(IPTVAccount.id.desc())
            )
        ).scalars()
    )
    for acc in accounts:
        if acc.expires_at is None:
            return acc
        exp = (
            acc.expires_at.replace(tzinfo=UTC) if acc.expires_at.tzinfo is None else acc.expires_at
        )
        if exp > now_utc:
            return acc
    return None


async def app_login_handler(request: web.Request) -> web.Response:
    """Endpoint de login do App Android IPTV (/api/app/login) com Bearer Token."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload inválido."}, status=400)

    login = str(data.get("login", "")).strip()
    password = str(data.get("password", ""))
    rate_key = f"app:{_client_ip(request)}:{login.lower()}"
    now_ts = time.monotonic()
    if len(_prune_attempts(rate_key, now_ts)) >= _LOGIN_MAX_ATTEMPTS:
        return web.json_response(
            {"ok": False, "error": "Muitas tentativas. Aguarde alguns minutos."},
            status=429,
        )

    async with get_session() as session:
        ok, msg, user = await authenticate_portal_user(
            session, portal_type="user", raw_login=login, raw_password=password
        )
        if not ok or user is None:
            adm_ok, adm_msg, _ = await authenticate_admin_web_async(session, login, password)
            if adm_ok:
                _LOGIN_ATTEMPTS.pop(rate_key, None)
                summary = await get_catalog_summary(session)
                adm_token = sign_session_token(0, "admin", ttl_seconds=86400 * 14)
                return web.json_response(
                    {
                        "ok": True,
                        "access_token": adm_token,
                        "message": adm_msg,
                        "has_active_subscription": True,
                        "user": {
                            "id": 0,
                            "full_name": "Administrador",
                            "web_login": login,
                            "username": "admin",
                        },
                        "account": {
                            "id": 0,
                            "host": "Painel Admin",
                            "username": login,
                            "max_connections": 99,
                            "is_trial": False,
                            "expires_at": None,
                        },
                        "catalog_version": summary["catalog_version"],
                    }
                )
            recent = _prune_attempts(rate_key, now_ts)
            recent.append(now_ts)
            _LOGIN_ATTEMPTS[rate_key] = recent
            status_code = 403 if "bloqueada" in msg else 401
            return web.json_response({"ok": False, "error": msg}, status=status_code)

        _LOGIN_ATTEMPTS.pop(rate_key, None)
        active_acc = await _fetch_active_user_account(session, user.id)
        summary = await get_catalog_summary(session)

    token = sign_session_token(user.id, "user", ttl_seconds=86400 * 14)
    return web.json_response(
        {
            "ok": True,
            "access_token": token,
            "message": msg,
            "has_active_subscription": active_acc is not None,
            "user": {
                "id": user.id,
                "full_name": user.full_name,
                "web_login": user.web_login or "",
                "username": user.username or "",
            },
            "account": _serialize_account(active_acc) if active_acc else None,
            "catalog_version": summary["catalog_version"],
        }
    )


async def app_me_handler(request: web.Request) -> web.Response:
    """Retorna perfil, assinatura ativa e versão atual do catálogo para o App Android."""
    ctx = await _get_app_context(request)
    if ctx is None:
        return web.json_response({"ok": False, "error": "Token inválido ou expirado."}, status=401)
    user, is_admin = ctx
    async with get_session() as session:
        summary = await get_catalog_summary(session)
        if is_admin:
            return web.json_response(
                {
                    "ok": True,
                    "has_active_subscription": True,
                    "user": {
                        "id": 0,
                        "full_name": "Administrador",
                        "web_login": "admin",
                        "username": "admin",
                    },
                    "account": {
                        "id": 0,
                        "host": "Painel Admin",
                        "username": "admin",
                        "max_connections": 99,
                        "is_trial": False,
                        "expires_at": None,
                    },
                    "catalog_version": summary["catalog_version"],
                }
            )
        if user is None:
            return web.json_response({"ok": False, "error": "Token inválido."}, status=401)
        active_acc = await _fetch_active_user_account(session, user.id)
    return web.json_response(
        {
            "ok": True,
            "has_active_subscription": active_acc is not None,
            "user": {
                "id": user.id,
                "full_name": user.full_name,
                "web_login": user.web_login or "",
                "username": user.username or "",
            },
            "account": _serialize_account(active_acc) if active_acc else None,
            "catalog_version": summary["catalog_version"],
        }
    )


async def app_catalog_handler(request: web.Request) -> web.Response:
    """Retorna lista de canais/filmes/séries para clientes autenticados no App Android."""
    ctx = await _get_app_context(request)
    if ctx is None:
        return web.json_response({"ok": False, "error": "Token inválido ou expirado."}, status=401)
    user, is_admin = ctx

    category = request.query.get("category")
    group_title = request.query.get("group")
    search = request.query.get("q")
    async with get_session() as session:
        if not is_admin:
            if user is None:
                return web.json_response({"ok": False, "error": "Token inválido."}, status=401)
            active_acc = await _fetch_active_user_account(session, user.id)
            if active_acc is None:
                return web.json_response(
                    {
                        "ok": False,
                        "error": (
                            "Sua assinatura está expirada ou pendente. Adquira ou renove pelo bot."
                        ),
                    },
                    status=403,
                )
        clean_group = (group_title or "").strip()
        has_group = bool(clean_group and clean_group.lower() != "todos")
        has_search = bool(search and search.strip())
        if not has_group and not has_search:
            items = await list_balanced_catalog(
                session,
                category=category,
                per_group=12,
                max_total=900,
            )
        else:
            items = await list_channels(
                session,
                only_active=True,
                category=category,
                group_title=group_title if has_group else None,
                search=search,
                limit=1000,
            )
        groups = await list_channel_groups(session, category=category)
        summary = await get_catalog_summary(session)

    return web.json_response(
        {
            "ok": True,
            "catalog_version": summary["catalog_version"],
            "total": len(items),
            "by_category": summary["by_category"],
            "groups": groups,
            "items": [serialize_channel(it) for it in items],
        }
    )


async def app_version_handler(request: web.Request) -> web.Response:
    """Retorna versão mais recente do APK e URL de download para auto-atualização."""
    async with get_session() as session:
        ext_url = await get_effective_apk_url(session)
    apk_available = has_local_apk_file() or bool(ext_url)
    base = settings.effective_website_url().rstrip("/")
    dl_url = f"{base}/download/apk" if has_local_apk_file() else ext_url
    return web.json_response(
        {
            "ok": True,
            "version_code": settings.APP_VERSION_CODE,
            "version_name": settings.APP_VERSION_NAME,
            "apk_available": apk_available,
            "apk_url": dl_url,
            "bot_username": settings.BOT_USERNAME or "BrazilIPTVBot",
            "release_notes": "Nova versão disponível com melhorias de layout e player.",
        }
    )


async def app_plans_handler(request: web.Request) -> web.Response:
    """Lista os planos IPTV ativos para assinatura/renovação dentro do App Android."""
    async with get_session() as session:
        plans = list(
            (
                await session.execute(
                    select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.sort_order.asc())
                )
            ).scalars()
        )
    return web.json_response(
        {
            "ok": True,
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
        }
    )


async def app_create_pix_order_handler(request: web.Request) -> web.Response:
    """Gera pedido e cobrança PIX (PushinPay ou EMV + QR Code) direto para o App Android."""
    ctx = await _get_app_context(request)
    if ctx is None:
        return web.json_response({"ok": False, "error": "Token inválido ou expirado."}, status=401)
    user, is_admin = ctx
    if is_admin or user is None:
        return web.json_response(
            {"ok": False, "error": "Conta Admin já possui acesso ilimitado."},
            status=400,
        )

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON inválido."}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "Payload inválido."}, status=400)

    try:
        plan_id = int(data.get("plan_id", 0))
    except (TypeError, ValueError):
        plan_id = 0

    async with get_session() as session:
        plan = (
            await session.execute(select(Plan).where(Plan.id == plan_id, Plan.is_active.is_(True)))
        ).scalar_one_or_none()
        if plan is None:
            return web.json_response({"ok": False, "error": "Plano não encontrado."}, status=404)

        order, pix_res = await create_plan_order(session, user, plan)
        if not pix_res.pix_code:
            return web.json_response(
                {
                    "ok": False,
                    "error": (
                        "PIX não configurado no servidor. "
                        "Configure PushinPay ou Chave PIX no /admin."
                    ),
                },
                status=503,
            )

        import base64

        png_bytes = build_pix_qr_png(pix_res.pix_code, getattr(pix_res, "qr_base64", None))
        qr_b64 = base64.b64encode(png_bytes).decode("ascii")

        return web.json_response(
            {
                "ok": True,
                "order_id": order.id,
                "plan_name": plan.name,
                "amount_cents": order.amount_cents,
                "provider": pix_res.provider,
                "pix_code": pix_res.pix_code,
                "qr_base64": qr_b64,
                "status": order.status,
            }
        )


async def app_order_status_handler(request: web.Request) -> web.Response:
    """Consulta/confirma pagamento PIX de um pedido do usuário autenticado no App."""
    ctx = await _get_app_context(request)
    if ctx is None:
        return web.json_response({"ok": False, "error": "Token inválido ou expirado."}, status=401)
    user, is_admin = ctx
    if is_admin or user is None:
        return web.json_response({"ok": False, "error": "Não aplicável ao Admin."}, status=400)

    try:
        order_id = int(request.match_info["order_id"])
    except (KeyError, ValueError):
        return web.json_response({"ok": False, "error": "ID inválido."}, status=400)

    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id, Order.user_id == user.id)
            )
        ).scalar_one_or_none()
        if order is None:
            return web.json_response({"ok": False, "error": "Pedido não encontrado."}, status=404)

        if order.status == "PAID":
            return web.json_response(
                {
                    "ok": True,
                    "order_id": order.id,
                    "status": "PAID",
                    "paid": True,
                    "message": "Pagamento confirmado! Sua assinatura está ativa.",
                }
            )

        if order.payment_provider == "PUSHINPAY" and order.external_payment_id:
            cfg = await get_effective_pix_config(session)
            live_status, val_cents = await check_pushinpay_payment_details(
                order.external_payment_id,
                pushinpay_token=cfg.pushinpay_token,
                pushinpay_api_url=cfg.pushinpay_api_url,
            )
            if live_status in _PAID_STATUSES and (
                val_cents is None or val_cents >= order.amount_cents
            ):
                ok, _, _, msg = await confirm_order_payment(session, order.id)
                if ok:
                    return web.json_response(
                        {
                            "ok": True,
                            "order_id": order.id,
                            "status": "PAID",
                            "paid": True,
                            "message": msg,
                        }
                    )

        return web.json_response(
            {
                "ok": True,
                "order_id": order.id,
                "status": order.status,
                "paid": False,
                "message": (
                    "Aguardando confirmação do pagamento PIX."
                    if order.payment_provider == "PUSHINPAY"
                    else "PIX gerado! Envie o comprovante ao suporte para liberação."
                ),
            }
        )
