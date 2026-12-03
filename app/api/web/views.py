import csv
import html
import io
import logging
import re
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Form, Query, Request, responses, status
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import limiter
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    decrypt_secret,
    encrypt_secret,
    hash_password,
    verify_password,
)
from app.models.assistant import AssistantConfig
from app.models.payment import Payment
from app.models.tenant import Tenant, User
from app.providers.llm import get_llm_provider
from app.providers.virtual_number.fivesim_provider import FiveSimProvider
from app.providers.whatsapp.waha_provider import WAHAProvider

logger = logging.getLogger("app.api.web")
web_router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory="app/templates")


async def _load_active_user_and_tenant(db: AsyncSession, user_id: str) -> User | None:
    """Carrega usuário ativo e garante que seu tenant também não esteja suspenso."""
    query = select(User).where(User.id == user_id, User.is_active == True)
    user = (await db.execute(query)).scalar_one_or_none()
    if not user:
        return None
    if user.role != "admin":
        t_res = await db.execute(select(Tenant).where(Tenant.id == user.tenant_id))
        tenant = t_res.scalar_one_or_none()
        if not tenant or not tenant.is_active:
            return None
    return user


async def get_web_user(request: Request, db: AsyncSession) -> User | None:
    """Recupera o usuário logado a partir do cookie de sessão (access ou refresh transparente)."""
    token = request.cookies.get("access_token")
    if token:
        payload = decode_token(token)
        if payload and payload.get("type") == "access":
            user_id = payload.get("sub")
            if user_id:
                user = await _load_active_user_and_tenant(db, user_id)
                if user:
                    return user

    # Renovação silenciosa de sessão via refresh_token (7 dias) + emissão de novo access_token
    refresh_tok = request.cookies.get("refresh_token")
    if refresh_tok:
        r_payload = decode_token(refresh_tok)
        if r_payload and r_payload.get("type") == "refresh":
            user_id = r_payload.get("sub")
            if user_id:
                user = await _load_active_user_and_tenant(db, user_id)
                if user:
                    request.state.new_access_token = create_access_token(
                        {"sub": user.id, "tenant_id": user.tenant_id, "role": user.role}
                    )
                    request.state.user_id = user.id
                    request.state.tenant_id = user.tenant_id
                    return user

    return None


@web_router.get("/")
async def root_redirect(request: Request, db: AsyncSession = Depends(get_db)):
    user = await get_web_user(request, db)
    if user:
        if user.role == "admin":
            return responses.RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
        return responses.RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)


@web_router.get("/login")
async def login_page(request: Request, db: AsyncSession = Depends(get_db)):
    user = await get_web_user(request, db)
    if user:
        if user.role == "admin":
            return responses.RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
        return responses.RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(request=request, name="login.html", context={"error": None})


@web_router.post("/login")
@limiter.limit("10/minute")
async def process_login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db)
):
    query = select(User).where(User.email == email.lower().strip())
    res = await db.execute(query)
    user = res.scalar_one_or_none()

    if not user or not verify_password(password, user.hashed_password):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "Credenciais inválidas. Verifique seu e-mail e senha."},
            status_code=status.HTTP_401_UNAUTHORIZED
        )

    if not user.is_active:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "Esta conta de usuário foi desativada pelo administrador."},
            status_code=status.HTTP_403_FORBIDDEN
        )

    if user.role != "admin":
        t_res = await db.execute(select(Tenant).where(Tenant.id == user.tenant_id))
        tenant = t_res.scalar_one_or_none()
        if not tenant or not tenant.is_active:
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={"error": "Esta conta foi suspensa pelo administrador. Contate o suporte."},
                status_code=status.HTTP_403_FORBIDDEN
            )

    access_token = create_access_token({"sub": user.id, "tenant_id": user.tenant_id, "role": user.role})
    refresh_token = create_refresh_token({"sub": user.id, "tenant_id": user.tenant_id, "role": user.role})
    target_url = "/admin" if user.role == "admin" else "/dashboard"
    response = responses.RedirectResponse(url=target_url, status_code=status.HTTP_302_FOUND)
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        samesite="lax",
        max_age=15 * 60,
        secure=False if settings.ENVIRONMENT == "development" else True
    )
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        samesite="lax",
        max_age=7 * 24 * 3600,
        secure=False if settings.ENVIRONMENT == "development" else True
    )
    return response


@web_router.api_route("/logout", methods=["GET", "POST"])
async def logout():
    response = responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    response.delete_cookie(key="access_token")
    response.delete_cookie(key="refresh_token")
    response.delete_cookie(key="admin_return_token")
    return response


@web_router.get("/dashboard")
async def dashboard_page(
    request: Request,
    assistant_id: str | None = Query(None),
    slot: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    user = await get_web_user(request, db)
    if not user:
        return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    # Verifica se está em sessão de suporte (Impersonate) iniciada por um Admin
    impersonating_admin = False
    return_tok = request.cookies.get("admin_return_token")
    if return_tok:
        r_payload = decode_token(return_tok)
        if r_payload and r_payload.get("type") == "impersonate_return" and r_payload.get("role") == "admin":
            impersonating_admin = True

    from app.services.plan_service import (
        build_waha_session_name,
        count_active_assistants,
        ensure_plans_seeded,
        get_tenant_period_usage,
        get_tenant_plan,
        list_tenant_assistants,
    )
    from app.services.settings_service import get_edenai_allowed_models, load_runtime_settings

    sub_price, sub_days = await load_runtime_settings(db)
    plans_map = await ensure_plans_seeded(db)

    # Carrega Tenant
    t_query = select(Tenant).options(selectinload(Tenant.plan)).where(Tenant.id == user.tenant_id)
    t_res = await db.execute(t_query)
    tenant = t_res.scalar_one_or_none()
    if not tenant:
        return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    plan = await get_tenant_plan(db, tenant)
    assistants = await list_tenant_assistants(db, user.tenant_id)

    if not assistants:
        first_assistant = AssistantConfig(
            tenant_id=user.tenant_id,
            slot_index=1,
            is_active=True,
            bot_name="Assistente WhatsApp",
            waha_session_name=build_waha_session_name(user.tenant_id, 1),
            waha_status="STOPPED",
        )
        db.add(first_assistant)
        await db.commit()
        await db.refresh(first_assistant)
        assistants = [first_assistant]

    assistant = assistants[0]
    if assistant_id:
        for a in assistants:
            if a.id == assistant_id:
                assistant = a
                break
    elif slot is not None:
        for a in assistants:
            if a.slot_index == slot:
                assistant = a
                break

    active_assistants_count = await count_active_assistants(db, user.tenant_id)
    edenai_usage = await get_tenant_period_usage(db, tenant, plan)
    has_subscription = tenant.has_active_subscription()

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "user": user,
            "tenant": tenant,
            "plan": plan,
            "plans": [plans_map["single"], plans_map["duo"]],
            "assistants": assistants,
            "active_assistants_count": active_assistants_count,
            "can_add_assistant": active_assistants_count < plan.max_assistants,
            "assistant": assistant,
            "has_subscription": has_subscription,
            "impersonating_admin": impersonating_admin,
            "subscription_price": sub_price,
            "subscription_days": sub_days,
            "edenai_allowed_models": get_edenai_allowed_models(),
            "edenai_usage": edenai_usage,
        }
    )


# --------------------------------------------------------------------------
# Endpoints HTMX para o Painel Web
# --------------------------------------------------------------------------

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


async def _ensure_assistant(
    db: AsyncSession,
    tenant_id: str,
    assistant_id: str | None = None,
    slot_index: int | None = None,
) -> AssistantConfig | None:
    """Resolve assistente do tenant por assistant_id/slot_index ou cria slot 1 quando omitido."""
    from app.services.plan_service import build_waha_session_name

    stmt = select(AssistantConfig).where(AssistantConfig.tenant_id == tenant_id)
    if assistant_id and assistant_id.strip():
        stmt = stmt.where(AssistantConfig.id == assistant_id.strip())
        return (await db.execute(stmt)).scalar_one_or_none()
    if slot_index is not None:
        stmt = stmt.where(AssistantConfig.slot_index == slot_index)
        return (await db.execute(stmt)).scalar_one_or_none()

    stmt = stmt.order_by(AssistantConfig.slot_index.asc())
    assistant = (await db.execute(stmt)).scalars().first()
    if not assistant:
        assistant = AssistantConfig(
            tenant_id=tenant_id,
            slot_index=1,
            is_active=True,
            bot_name="Assistente WhatsApp",
            waha_session_name=build_waha_session_name(tenant_id, 1),
            waha_status="STOPPED",
        )
        db.add(assistant)
        await db.commit()
        await db.refresh(assistant)
    return assistant


@web_router.get("/web/assistants")
async def list_web_assistants(request: Request, db: AsyncSession = Depends(get_db)):
    """Retorna todos os assistentes configurados do tenant autenticado com status WAHA."""
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    from app.services.plan_service import (
        count_active_assistants,
        get_tenant_plan,
        list_tenant_assistants,
    )

    t_res = await db.execute(select(Tenant).where(Tenant.id == user.tenant_id))
    tenant = t_res.scalar_one_or_none()
    if not tenant:
        return responses.Response("Tenant não encontrado", status_code=404)

    plan = await get_tenant_plan(db, tenant)
    assistants = await list_tenant_assistants(db, tenant.id)
    active_count = await count_active_assistants(db, tenant.id)

    return responses.JSONResponse(
        {
            "tenant_id": tenant.id,
            "plan": {
                "code": plan.code,
                "display_name": plan.display_name,
                "max_assistants": plan.max_assistants,
                "active_count": active_count,
            },
            "assistants": [
                {
                    "id": a.id,
                    "slot_index": a.slot_index,
                    "is_active": a.is_active,
                    "bot_name": a.bot_name,
                    "llm_provider": a.llm_provider,
                    "llm_model": a.llm_model,
                    "waha_session_name": a.waha_session_name,
                    "waha_status": a.waha_status,
                    "waha_phone_number": a.waha_phone_number,
                }
                for a in assistants
            ],
        }
    )


@web_router.post("/web/assistants/create")
async def create_web_assistant_htmx(
    request: Request,
    bot_name: str = Form("Assistente WhatsApp 2"),
    db: AsyncSession = Depends(get_db),
):
    """Cria novo slot de assistente no dashboard respeitando o limite do plano."""
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    from app.services.plan_service import create_assistant_slot

    tenant = (await db.execute(select(Tenant).where(Tenant.id == user.tenant_id))).scalar_one_or_none()
    if not tenant:
        return responses.Response("Conta não encontrada", status_code=404)

    try:
        assistant = await create_assistant_slot(
            db, tenant, bot_name=(bot_name or "Assistente WhatsApp").strip()[:255]
        )
        await db.commit()
        await db.refresh(assistant)
    except ValueError as exc:
        return responses.HTMLResponse(
            f'<div class="p-3 rounded-lg bg-amber-500/10 border border-amber-500/30 text-xs text-amber-300">🔒 {html.escape(str(exc))}</div>',
            status_code=400,
        )

    resp = responses.HTMLResponse(
        '<div class="p-3 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-xs text-emerald-300">✅ Novo slot criado! Redirecionando...</div>'
    )
    resp.headers["HX-Redirect"] = f"/dashboard?assistant_id={assistant.id}"
    return resp


async def _has_active_web_subscription(db: AsyncSession, user: User) -> tuple[bool, Tenant | None]:
    """Verifica se o tenant do usuário web possui assinatura ativa (ou se é admin)."""
    t_res = await db.execute(select(Tenant).where(Tenant.id == user.tenant_id))
    tenant = t_res.scalar_one_or_none()
    if user.role == "admin":
        return True, tenant
    if not tenant or not tenant.has_active_subscription():
        return False, tenant
    return True, tenant


@web_router.get("/web/assistant/qr")
async def get_assistant_qr_htmx(
    request: Request,
    assistant_id: str | None = Query(None),
    slot_index: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    has_sub, _ = await _has_active_web_subscription(db, user)
    if not has_sub:
        return responses.HTMLResponse(
            '<div class="p-3 rounded-xl bg-amber-500/10 border border-amber-500/30 text-amber-300 text-xs">'
            '⚠️ Assinatura expirada. Renove acima para conectar o WhatsApp.</div>'
        )

    assistant = await _ensure_assistant(db, user.tenant_id, assistant_id=assistant_id, slot_index=slot_index)
    if not assistant:
        return responses.Response("Assistente não encontrado", status_code=404)
    waha = WAHAProvider()
    webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
    await waha.create_session(assistant.waha_session_name, webhook_url)
    qr_data = await waha.get_qr_code(assistant.waha_session_name)
    status_info = await waha.get_session_status(assistant.waha_session_name)
    status_str = str(status_info.get("status", "STOPPED")).upper()

    assistant.waha_status = status_str
    await db.commit()

    return templates.TemplateResponse(
        request=request,
        name="partials/qr_box.html",
        context={
            "qr_code": qr_data,
            "status": status_str,
            "oob_badge": True,
        }
    )


@web_router.get("/web/assistant/status")
async def get_assistant_status_htmx(
    request: Request,
    assistant_id: str | None = Query(None),
    slot_index: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    assistant = await _ensure_assistant(db, user.tenant_id, assistant_id=assistant_id, slot_index=slot_index)
    if not assistant:
        return responses.Response("Assistente não encontrado", status_code=404)
    status_info = await WAHAProvider().get_session_status(assistant.waha_session_name)
    status_str = str(status_info.get("status", assistant.waha_status)).upper()
    assistant.waha_status = status_str
    await db.commit()

    return templates.TemplateResponse(
        request=request,
        name="partials/qr_box.html",
        context={"qr_code": None, "status": status_str, "oob_badge": True},
    )


@web_router.post("/web/assistant/stop")
async def stop_assistant_htmx(
    request: Request,
    assistant_id: str | None = Query(None),
    slot_index: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    assistant = await _ensure_assistant(db, user.tenant_id, assistant_id=assistant_id, slot_index=slot_index)
    if not assistant:
        return responses.Response("Assistente não encontrado", status_code=404)
    res_waha = await WAHAProvider().stop_session(assistant.waha_session_name)
    status_str = str(res_waha.get("status") or "STOPPED").upper()
    assistant.waha_status = status_str
    await db.commit()

    return templates.TemplateResponse(
        request=request,
        name="partials/qr_box.html",
        context={"qr_code": None, "status": status_str, "oob_badge": True},
    )


@web_router.post("/web/assistant/pairing-code")
async def get_pairing_code_htmx(
    request: Request,
    phone_number: str = Form(...),
    assistant_id: str | None = Form(None),
    slot_index: int | None = Form(None),
    db: AsyncSession = Depends(get_db)
):
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    has_sub, _ = await _has_active_web_subscription(db, user)
    if not has_sub:
        return templates.TemplateResponse(
            request=request,
            name="partials/pairing_result.html",
            context={"pairing_code": None, "error": "Assinatura expirada. Renove para conectar o WhatsApp."}
        )

    assistant = await _ensure_assistant(db, user.tenant_id, assistant_id=assistant_id, slot_index=slot_index)
    if not assistant:
        return responses.Response("Assistente não encontrado", status_code=404)
    waha = WAHAProvider()
    webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
    await waha.create_session(assistant.waha_session_name, webhook_url)

    try:
        clean_num = "".join(filter(str.isdigit, phone_number))
        if len(clean_num) < 10:
            raise ValueError("Número inválido. Informe com DDI e DDD (ex: 5511999998888).")
        code = await waha.request_pairing_code(assistant.waha_session_name, clean_num)
        assistant.waha_phone_number = clean_num
        await db.commit()
        return templates.TemplateResponse(
            request=request,
            name="partials/pairing_result.html",
            context={"pairing_code": code, "error": None}
        )
    except ValueError as ve:
        return templates.TemplateResponse(
            request=request,
            name="partials/pairing_result.html",
            context={"pairing_code": None, "error": str(ve)}
        )
    except Exception as e:
        logger.warning(f"Erro ao gerar pairing code no painel web: {e!s}")
        return templates.TemplateResponse(
            request=request,
            name="partials/pairing_result.html",
            context={"pairing_code": None, "error": "Gateway WAHA indisponível no momento."}
        )


@web_router.post("/web/assistant/save")
async def save_assistant_htmx(
    request: Request,
    bot_name: str = Form(...),
    llm_provider: str = Form(...),
    llm_model: str = Form(""),
    edenai_model: str = Form(""),
    system_prompt: str = Form(...),
    temperature: float = Form(0.7),
    api_key: str | None = Form(None),
    assistant_id: str | None = Form(None),
    slot_index: int | None = Form(None),
    business_hours_enabled: bool | None = Form(False),
    business_hours_start: str = Form("08:00"),
    business_hours_end: str = Form("18:00"),
    out_of_hours_message: str = Form(""),
    db: AsyncSession = Depends(get_db)
):
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    assistant = await _ensure_assistant(db, user.tenant_id, assistant_id=assistant_id, slot_index=slot_index)
    if not assistant:
        return responses.Response("Assistente não encontrado", status_code=404)

    from app.services.settings_service import get_edenai_allowed_models

    clean_provider = llm_provider.strip().lower()
    if clean_provider not in ("openai", "gemini", "edenai"):
        return templates.TemplateResponse(
            request=request,
            name="partials/save_alert.html",
            context={"success": False, "error": "Provedor LLM inválido (use OpenAI, Gemini ou Eden AI)."}
        )

    clean_bot = bot_name.strip()[:255]
    if clean_provider == "edenai":
        allowed = get_edenai_allowed_models()
        candidate = (edenai_model or llm_model).strip()
        clean_model = candidate if candidate in allowed else (allowed[0] if allowed else settings.EDENAI_DEFAULT_MODEL)
    else:
        clean_model = llm_model.strip()[:100]

    if not clean_bot or not clean_model:
        return templates.TemplateResponse(
            request=request,
            name="partials/save_alert.html",
            context={"success": False, "error": "Nome do bot e modelo LLM são obrigatórios."}
        )

    try:
        temp_val = float(temperature)
        if not (0.0 <= temp_val <= 2.0):
            raise ValueError()
    except ValueError:
        return templates.TemplateResponse(
            request=request,
            name="partials/save_alert.html",
            context={"success": False, "error": "A temperatura deve estar entre 0.0 e 2.0."}
        )

    start_str = business_hours_start.strip()
    end_str = business_hours_end.strip()
    if not _HHMM_RE.match(start_str) or not _HHMM_RE.match(end_str):
        return templates.TemplateResponse(
            request=request,
            name="partials/save_alert.html",
            context={"success": False, "error": "Horário deve estar no formato HH:MM (ex: 08:00 e 18:00)."}
        )

    assistant.bot_name = clean_bot
    assistant.llm_provider = clean_provider
    assistant.llm_model = clean_model[:100]
    assistant.system_prompt = system_prompt[:4000]
    assistant.temperature = temp_val

    if clean_provider == "edenai":
        # Chave é da plataforma; limpa eventual chave BYOK antiga do slot
        assistant.encrypted_api_key = None
    elif api_key and api_key.strip():
        assistant.encrypted_api_key = encrypt_secret(api_key.strip())

    assistant.business_hours_enabled = bool(business_hours_enabled)
    assistant.business_hours_start = start_str
    assistant.business_hours_end = end_str
    assistant.out_of_hours_message = out_of_hours_message[:1000]

    await db.commit()
    return templates.TemplateResponse(
        request=request,
        name="partials/save_alert.html",
        context={"success": True, "error": None}
    )


@web_router.post("/web/assistant/test-prompt")
async def test_assistant_prompt_htmx(
    request: Request,
    test_message: str = Form(...),
    assistant_id: str | None = Form(None),
    slot_index: int | None = Form(None),
    db: AsyncSession = Depends(get_db)
):
    """
    Simulador Sandbox de IA: Permite ao usuário testar a resposta do seu assistente
    direto no painel web antes de conectar o WhatsApp.
    """
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    clean_message = test_message.strip()
    if not clean_message:
        return responses.Response("", status_code=204)

    has_sub, tenant = await _has_active_web_subscription(db, user)
    if not has_sub or not tenant:
        return templates.TemplateResponse(
            request=request,
            name="partials/test_chat_reply.html",
            context={
                "user_message": clean_message,
                "ai_reply": "Assinatura expirada. Renove sua assinatura para usar o simulador.",
                "is_error": True
            }
        )

    assistant = await _ensure_assistant(db, user.tenant_id, assistant_id=assistant_id, slot_index=slot_index)
    if not assistant:
        return responses.Response("Assistente não encontrado", status_code=404)

    from app.providers.llm import ProviderError
    from app.services.plan_service import get_tenant_period_usage, record_edenai_usage

    provider_name = (assistant.llm_provider or "openai").lower().strip()
    api_key = ""
    if provider_name == "edenai":
        usage = await get_tenant_period_usage(db, tenant)
        if usage["limit_reached"]:
            return templates.TemplateResponse(
                request=request,
                name="partials/test_chat_reply.html",
                context={
                    "user_message": clean_message,
                    "ai_reply": settings.EDENAI_LIMIT_FALLBACK_MSG,
                    "is_error": True,
                },
            )
        api_key = (settings.EDENAI_API_KEY or "").strip()
        if not api_key:
            return templates.TemplateResponse(
                request=request,
                name="partials/test_chat_reply.html",
                context={
                    "user_message": clean_message,
                    "ai_reply": "Chave da plataforma Eden AI ainda não configurada pelo administrador.",
                    "is_error": True,
                },
            )
    else:
        if assistant.encrypted_api_key:
            try:
                api_key = decrypt_secret(assistant.encrypted_api_key)
            except Exception as e:
                logger.error(f"Erro ao descriptografar chave de API para teste: {e!s}")

        if not api_key:
            return templates.TemplateResponse(
                request=request,
                name="partials/test_chat_reply.html",
                context={
                    "user_message": clean_message,
                    "ai_reply": "Para testar o simulador, preencha e salve sua Chave de API (OpenAI ou Gemini) no formulário acima.",
                    "is_error": True
                }
            )

    try:
        llm = get_llm_provider(
            provider_name=provider_name,
            api_key=api_key,
            model=assistant.llm_model
        )
        ai_reply = await llm.generate_response(
            prompt=clean_message[:1000],
            system_prompt=(assistant.system_prompt or "")[:4000],
            temperature=assistant.temperature,
            max_tokens=600
        )
        if provider_name == "edenai":
            await record_edenai_usage(
                db, tenant, assistant.id, tokens=getattr(llm, "last_usage_tokens", 0)
            )
            await db.commit()
        return templates.TemplateResponse(
            request=request,
            name="partials/test_chat_reply.html",
            context={
                "user_message": clean_message,
                "ai_reply": ai_reply,
                "is_error": False
            }
        )
    except ProviderError as e:
        logger.warning(f"Erro controlado no simulador ({provider_name}): {e!s}")
        return templates.TemplateResponse(
            request=request,
            name="partials/test_chat_reply.html",
            context={
                "user_message": clean_message,
                "ai_reply": "Instabilidade temporária no provedor de IA. Tente novamente em instantes.",
                "is_error": True,
            },
        )
    except Exception as e:
        logger.error(f"Erro ao simular prompt no painel: {e!s}")
        return templates.TemplateResponse(
            request=request,
            name="partials/test_chat_reply.html",
            context={
                "user_message": clean_message,
                "ai_reply": "Não foi possível obter resposta do provedor de IA. Verifique sua API Key e o modelo escolhido.",
                "is_error": True
            }
        )


@web_router.post("/web/account/change-password")
async def change_own_password_htmx(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """Permite ao cliente alterar sua própria senha no painel web."""
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    if not verify_password(current_password, user.hashed_password):
        return responses.HTMLResponse(
            '<span class="text-xs text-red-400 font-semibold">⚠️ Senha atual incorreta.</span>'
        )
    clean_new = new_password.strip()
    if len(clean_new) < 6:
        return responses.HTMLResponse(
            '<span class="text-xs text-red-400 font-semibold">⚠️ A nova senha deve ter no mínimo 6 caracteres.</span>'
        )
    if clean_new != confirm_password.strip():
        return responses.HTMLResponse(
            '<span class="text-xs text-red-400 font-semibold">⚠️ A confirmação não coincide com a nova senha.</span>'
        )

    user.hashed_password = hash_password(clean_new)
    await db.commit()
    return responses.HTMLResponse(
        '<span class="text-xs text-emerald-400 font-semibold">✅ Sua senha foi alterada com sucesso!</span>'
    )


@web_router.post("/web/subscription/renew-pix")
async def renew_subscription_pix_htmx(
    request: Request,
    plan_code: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Gera cobrança PIX diretamente no painel web para o cliente renovar ou fazer upgrade."""
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    from app.services.payment_service import PaymentService
    from app.services.settings_service import load_runtime_settings

    await load_runtime_settings(db)
    t_res = await db.execute(select(Tenant).where(Tenant.id == user.tenant_id))
    tenant = t_res.scalar_one_or_none()
    if not tenant:
        return responses.HTMLResponse('<div class="text-xs text-red-400">Conta não encontrada.</div>')

    try:
        order = await PaymentService(db).create_pix_order(
            payer_telegram_id=tenant.telegram_id,
            telegram_username=tenant.telegram_username,
            payer_email=user.email,
            plan_code=plan_code,
        )
    except PermissionError as exc:
        return responses.HTMLResponse(
            f'<div class="p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-xs text-red-300">⛔ {html.escape(str(exc))}</div>'
        )
    except Exception as exc:
        logger.error(f"Erro ao gerar PIX no painel web: {exc!s}")
        return responses.HTMLResponse(
            '<div class="p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-xs text-red-300">⚠️ Não foi possível gerar o PIX no momento.</div>'
        )

    from app.services.qr_helper import build_pix_qr_data_uri

    return templates.TemplateResponse(
        request=request,
        name="partials/renew_pix_box.html",
        context={
            "payment_id": order["payment_id"],
            "amount": order["amount"],
            "plan_name": order.get("plan_name"),
            "qr_code": order["qr_code"],
            "qr_image_uri": build_pix_qr_data_uri(order.get("qr_code"), order.get("qr_code_base64")),
        },
    )


@web_router.post("/web/subscription/check-pix")
async def check_subscription_pix_htmx(
    request: Request,
    payment_id: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """Verifica sob demanda se o PIX gerado no painel web foi pago."""
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    from app.providers.payment import get_payment_provider
    from app.services.admin_service import PAID_STATUSES
    from app.services.payment_service import PaymentService

    p_res = await db.execute(
        select(Payment).where(Payment.id == payment_id, Payment.tenant_id == user.tenant_id)
    )
    payment = p_res.scalar_one_or_none()
    if not payment:
        return responses.HTMLResponse('<span class="text-xs text-red-400">Cobrança não encontrada.</span>')

    if payment.status in PAID_STATUSES:
        resp = responses.HTMLResponse('<span class="text-xs text-emerald-400 font-semibold">✅ Pagamento confirmado!</span>')
        resp.headers["HX-Refresh"] = "true"
        return resp

    if not payment.mercado_pago_id:
        return responses.HTMLResponse('<span class="text-xs text-amber-300">⏳ Aguardando confirmação do banco.</span>')

    try:
        tx_info = await get_payment_provider().get_payment(payment.mercado_pago_id)
        remote_status = str(tx_info.get("status") or "").lower()
        if remote_status in PAID_STATUSES:
            raw_val = tx_info.get("value")
            cents = int(raw_val) if raw_val is not None else None
            await PaymentService(db).handle_payment_approval(
                identifier=payment.external_reference,
                transaction_id=payment.mercado_pago_id,
                received_cents=cents,
            )
            resp = responses.HTMLResponse('<span class="text-xs text-emerald-400 font-semibold">✅ Pagamento confirmado! Recarregando...</span>')
            resp.headers["HX-Refresh"] = "true"
            return resp
        return responses.HTMLResponse(
            '<span class="text-xs text-amber-300">⏳ PIX ainda aguardando pagamento. Tente novamente em instantes.</span>'
        )
    except Exception as exc:
        logger.warning(f"Erro ao checar PIX web {payment_id}: {exc!s}")
        return responses.HTMLResponse('<span class="text-xs text-red-400">Erro ao consultar gateway.</span>')


@web_router.post("/web/virtual-number/buy")
async def buy_virtual_number_htmx(
    request: Request,
    country: str = Form("brazil"),
    operator: str = Form("any"),
    confirm_risk: bool | None = Form(False),
    assistant_id: str | None = Form(None),
    db: AsyncSession = Depends(get_db)
):
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    has_sub, _ = await _has_active_web_subscription(db, user)
    if not has_sub:
        return templates.TemplateResponse(
            request=request,
            name="partials/virtual_number_result.html",
            context={
                "order_id": None,
                "phone": None,
                "pairing_code": None,
                "error": "Assinatura expirada. Renove sua assinatura para usar este módulo."
            }
        )

    if not confirm_risk:
        return templates.TemplateResponse(
            request=request,
            name="partials/virtual_number_result.html",
            context={
                "order_id": None,
                "phone": None,
                "pairing_code": None,
                "error": "Você deve confirmar o reconhecimento dos riscos de banimento."
            }
        )

    assistant = await _ensure_assistant(db, user.tenant_id, assistant_id=assistant_id)
    if not assistant:
        return responses.Response("Assistente não encontrado", status_code=404)
    fivesim = FiveSimProvider()
    try:
        order = await fivesim.buy_number(country=country, operator=operator, product="whatsapp")
        raw_phone = str(order.get("phone", ""))
        order_id = str(order.get("id", ""))
        clean_phone = "".join(filter(str.isdigit, raw_phone))
        assistant.virtual_number_order_id = order_id
        assistant.waha_phone_number = clean_phone
        await db.commit()

        # Tenta gerar pairing code (pode exigir ativação prévia via SMS no app WhatsApp)
        pairing_code = None
        waha = WAHAProvider()
        webhook_url = f"{settings.BASE_PUBLIC_URL}/api/v1/webhooks/waha"
        await waha.create_session(assistant.waha_session_name, webhook_url)
        try:
            pairing_code = await waha.request_pairing_code(assistant.waha_session_name, clean_phone)
        except Exception:
            pairing_code = None

        return templates.TemplateResponse(
            request=request,
            name="partials/virtual_number_result.html",
            context={
                "order_id": order_id,
                "phone": raw_phone,
                "pairing_code": pairing_code,
                "error": None
            }
        )
    except Exception as e:
        logger.warning(f"Erro ao adquirir número 5sim no painel web: {e!s}")
        return templates.TemplateResponse(
            request=request,
            name="partials/virtual_number_result.html",
            context={
                "order_id": None,
                "phone": None,
                "pairing_code": None,
                "error": "Falha ao adquirir número no 5sim. Verifique o saldo/disponibilidade."
            }
        )


@web_router.get("/web/virtual-number/order/{order_id}")
async def check_virtual_number_htmx(
    order_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Consulta SMS e status de ordem 5sim pertencente ao tenant logado."""
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    res_a = await db.execute(
        select(AssistantConfig).where(
            AssistantConfig.tenant_id == user.tenant_id,
            AssistantConfig.virtual_number_order_id == order_id,
        )
    )
    assistant = res_a.scalars().first()
    if not assistant:
        return responses.HTMLResponse('<div class="text-xs text-red-400">Ordem não encontrada para sua conta.</div>')

    try:
        info = await FiveSimProvider().check_order(order_id)
        status_str = html.escape(str(info.get("status", "UNKNOWN")))
        sms_list = info.get("sms") or []
        if sms_list:
            codes = ", ".join(html.escape(str(s.get("code") or s.get("text") or "")) for s in sms_list)
            return responses.HTMLResponse(
                f'<div class="p-2 rounded bg-emerald-500/10 border border-emerald-500/30 text-xs text-emerald-300">'
                f'<b>Status:</b> {status_str} • <b>SMS:</b> <code class="font-bold select-all">{codes}</code></div>'
            )
        return responses.HTMLResponse(
            f'<div class="p-2 rounded bg-slate-900 border border-slate-700 text-xs text-slate-300">'
            f'<b>Status:</b> {status_str} • Nenhum SMS recebido ainda.</div>'
        )
    except Exception as e:
        logger.warning(f"Erro ao checar ordem 5sim {order_id}: {e!s}")
        return responses.HTMLResponse('<div class="text-xs text-red-400">Erro ao consultar status no 5sim.</div>')


@web_router.post("/web/virtual-number/order/{order_id}/cancel")
async def cancel_virtual_number_htmx(
    order_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Cancela ordem 5sim pertencente ao tenant logado."""
    user = await get_web_user(request, db)
    if not user:
        return responses.Response("Não autenticado", status_code=401)

    res_a = await db.execute(
        select(AssistantConfig).where(
            AssistantConfig.tenant_id == user.tenant_id,
            AssistantConfig.virtual_number_order_id == order_id,
        )
    )
    assistant = res_a.scalars().first()
    if not assistant:
        return responses.HTMLResponse('<div class="text-xs text-red-400">Ordem não encontrada para sua conta.</div>')

    try:
        await FiveSimProvider().cancel_order(order_id)
        assistant.virtual_number_order_id = None
        await db.commit()
        return responses.HTMLResponse(
            '<div class="p-2 rounded bg-amber-500/10 border border-amber-500/30 text-xs text-amber-300">'
            '❌ Ordem cancelada no 5sim.</div>'
        )
    except Exception as e:
        logger.warning(f"Erro ao cancelar ordem 5sim {order_id}: {e!s}")
        return responses.HTMLResponse('<div class="text-xs text-red-400">Não foi possível cancelar esta ordem.</div>')


# --------------------------------------------------------------------------
# Rotas do Painel Administrativo Master (/admin)
# --------------------------------------------------------------------------

@web_router.get("/admin")
async def admin_dashboard(
    request: Request,
    q: str | None = None,
    status_filter: str = Query("a", alias="status"),
    sort: str = Query("recent"),
    db: AsyncSession = Depends(get_db)
):
    """Renderiza o Painel Administrativo Master completo para superadmins."""
    user = await get_web_user(request, db)
    if not user:
        return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    if user.role != "admin":
        return responses.RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)

    from app.services.admin_service import AdminService
    from app.services.health_service import collect_system_health
    from app.services.plan_service import ensure_plans_seeded
    from app.services.settings_service import load_runtime_settings

    await load_runtime_settings(db)
    plans_map = await ensure_plans_seeded(db)
    admin_svc = AdminService(db)
    metrics = await admin_svc.get_dashboard_metrics()
    edenai_usage = await admin_svc.get_edenai_usage_summary()

    clean_status = status_filter if status_filter in ("a", "act", "exp", "susp") else "a"
    clean_sort = "id" if sort == "id" else "recent"

    if q and q.strip():
        tenants = await admin_svc.search_tenants(q.strip(), limit=50)
        if tenants:
            ids = [t.id for t in tenants]
            order_col = Tenant.id.asc() if clean_sort == "id" else Tenant.created_at.desc()
            t_res = await db.execute(
                select(Tenant)
                .options(
                    selectinload(Tenant.users),
                    selectinload(Tenant.assistants),
                    selectinload(Tenant.plan),
                )
                .where(Tenant.id.in_(ids))
                .order_by(order_col)
            )
            tenants = list(t_res.scalars().all())
    else:
        tenants, _, _, _ = await admin_svc.list_tenants_paginated(
            page=0, per_page=100, status_filter=clean_status, sort_by=clean_sort
        )

    p_query = (
        select(Payment)
        .options(selectinload(Payment.tenant))
        .order_by(Payment.created_at.desc())
        .limit(100)
    )
    payments = list((await db.execute(p_query)).scalars().all())

    supervisor = getattr(request.app.state, "bot_supervisor", None)
    health = await collect_system_health(bot_supervisor=supervisor, include_waha=False)

    from app.services.keepalive import keepalive_service
    from app.services.settings_service import get_masked_admin_settings

    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "user": user,
            "tenants": tenants,
            "payments": payments,
            "search_query": q or "",
            "status_filter": clean_status,
            "sort_by": clean_sort,
            "metrics": metrics,
            "health": health,
            "total_tenants": metrics["total_tenants"],
            "total_revenue": metrics["total_revenue"],
            "total_paid_count": metrics["paid_total"],
            "active_subs": metrics["active_subs"],
            "price": settings.SUBSCRIPTION_PRICE_BRL,
            "days": settings.SUBSCRIPTION_DAYS,
            "base_url": settings.BASE_PUBLIC_URL,
            "admin_settings": get_masked_admin_settings(),
            "keepalive_stats": keepalive_service.get_stats(),
            "edenai_usage": edenai_usage,
            "plans": [plans_map["single"], plans_map["duo"]],
        }
    )


@web_router.post("/admin/tenant/create")
async def admin_create_tenant(
    request: Request,
    name: str = Form(...),
    email: str = Form(...),
    password: str | None = Form(None),
    days: int = Form(30),
    telegram_id: str | None = Form(None),
    plan_code: str = Form("single"),
    db: AsyncSession = Depends(get_db)
):
    """Cria manualmente um novo cliente, login web e assistente pelo painel admin."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    parsed_tg_id = None
    if telegram_id and telegram_id.strip():
        if not telegram_id.strip().isdigit():
            return responses.HTMLResponse(
                '<div class="p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-red-300 text-xs">'
                '⚠️ Telegram ID deve conter apenas números.</div>',
                status_code=400,
            )
        parsed_tg_id = int(telegram_id.strip())

    tenant, created_user, plain_pw, err = await AdminService(db).create_tenant_with_user(
        name=name,
        email=email,
        password=password,
        days=days,
        telegram_id=parsed_tg_id,
        plan_code=plan_code,
    )
    if err or not tenant or not created_user:
        return responses.HTMLResponse(
            f'<div class="p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-red-300 text-xs">'
            f'⚠️ {html.escape(err or "Erro ao criar cliente.")}</div>',
            status_code=400,
        )

    return responses.HTMLResponse(
        f'<div class="p-4 rounded-xl bg-emerald-500/10 border border-emerald-500/30 text-emerald-200 text-xs space-y-1.5">'
        f'<div class="font-bold text-emerald-300">✅ Cliente criado com sucesso!</div>'
        f'<div><b>Login:</b> <code class="bg-slate-900 px-1.5 py-0.5 rounded select-all">{html.escape(created_user.email)}</code></div>'
        f'<div><b>Senha:</b> <code class="bg-slate-900 px-1.5 py-0.5 rounded select-all text-amber-300">{html.escape(plain_pw)}</code></div>'
        f'<div class="pt-1"><a href="/admin/tenant/{tenant.id}" class="underline text-indigo-300 font-semibold">Abrir Ficha Completa →</a></div>'
        f'</div>'
    )


@web_router.get("/admin/tenant/{tenant_id}")
async def admin_tenant_detail(
    tenant_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Página completa de gestão de cliente: login, senha, assinatura, assistente IA e WAHA."""
    user = await get_web_user(request, db)
    if not user:
        return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    if user.role != "admin":
        return responses.RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)

    from app.services.admin_service import AdminService, pick_target_user
    from app.services.plan_service import (
        count_active_assistants,
        ensure_plans_seeded,
        get_tenant_period_usage,
    )

    detail = await AdminService(db).get_tenant_detail(tenant_id)
    if not detail:
        return responses.RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)

    plans_map = await ensure_plans_seeded(db)
    tenant = detail["tenant"]
    plan = detail["plan"]
    target_user = pick_target_user(tenant.users)
    active_count = await count_active_assistants(db, tenant.id)
    usage = await get_tenant_period_usage(db, tenant, plan)

    return templates.TemplateResponse(
        request=request,
        name="admin_tenant_detail.html",
        context={
            "user": user,
            "tenant": tenant,
            "plan": plan,
            "plans": [plans_map["single"], plans_map["duo"]],
            "target_user": target_user,
            "assistants": tenant.assistants,
            "assistant": tenant.assistant,
            "active_assistants_count": active_count,
            "edenai_usage": usage,
            "payments": detail["payments"],
            "paid_count": detail["paid_count"],
            "total_spent": detail["total_spent"],
            "days_cycle": settings.SUBSCRIPTION_DAYS,
        }
    )


@web_router.post("/admin/tenant/{tenant_id}/plan")
async def admin_change_tenant_plan(
    tenant_id: str,
    request: Request,
    plan_code: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """Altera o plano do cliente (single/duo) sem apagar assistentes já configurados."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    _, plan, err = await AdminService(db).change_tenant_plan(tenant_id, plan_code)
    if err or not plan:
        return responses.HTMLResponse(
            f'<span class="text-xs text-red-400 font-semibold">⚠️ {html.escape(err or "Erro ao alterar plano.")}</span>',
            status_code=400,
        )
    return responses.HTMLResponse(
        f'<span class="text-xs text-emerald-400 font-semibold">✅ Plano alterado para {html.escape(plan.display_name)} ({plan.max_assistants} assistentes)!</span>'
    )


@web_router.post("/admin/tenant/{tenant_id}/extend")
async def admin_extend_subscription(
    tenant_id: str,
    request: Request,
    days: int | None = Form(None),
    db: AsyncSession = Depends(get_db)
):
    """Estende manualmente a assinatura de um tenant via HTMX."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    add_days = days if days and days > 0 else settings.SUBSCRIPTION_DAYS
    tenant = await AdminService(db).extend_tenant_subscription(tenant_id, days=add_days)
    if not tenant:
        return responses.Response("Tenant não encontrado", status_code=404)

    formatted_date = tenant.subscription_active_until.strftime("%d/%m/%Y")
    return responses.HTMLResponse(
        f'<span class="text-xs text-emerald-400 font-semibold animate-pulse">✅ +{add_days}d! Até {formatted_date}</span>'
    )


@web_router.post("/admin/tenant/{tenant_id}/toggle")
async def admin_toggle_tenant(
    tenant_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Suspende ou reativa um tenant via HTMX."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    tenant = await AdminService(db).toggle_tenant_active(tenant_id)
    if not tenant:
        return responses.Response("Tenant não encontrado", status_code=404)

    if tenant.is_active:
        resp = responses.HTMLResponse('<span class="text-xs text-emerald-400 font-semibold">✅ Conta Reativada!</span>')
    else:
        resp = responses.HTMLResponse('<span class="text-xs text-amber-400 font-semibold">⛔ Conta Suspensa!</span>')
    resp.headers["HX-Refresh"] = "true"
    return resp


@web_router.post("/admin/tenant/{tenant_id}/reset-password")
async def admin_reset_user_password(
    tenant_id: str,
    request: Request,
    new_password: str | None = Form(None),
    user_id: str | None = Form(None),
    db: AsyncSession = Depends(get_db)
):
    """Redefine ou gera nova senha segura para o login do cliente."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    try:
        res = await AdminService(db).reset_user_password(tenant_id, new_password=new_password, user_id=user_id)
    except ValueError as exc:
        return responses.HTMLResponse(
            f'<div class="p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-red-300 text-xs">⚠️ {html.escape(str(exc))}</div>',
            status_code=400,
        )

    if not res:
        return responses.Response("Cliente não encontrado", status_code=404)

    target_user, plain_pw = res
    return responses.HTMLResponse(
        f'<div class="p-3 rounded-xl bg-emerald-500/10 border border-emerald-500/30 text-xs space-y-1">'
        f'<div class="text-emerald-300 font-semibold">🔑 Nova senha gravada com sucesso!</div>'
        f'<div class="text-slate-300"><b>Login:</b> <code class="bg-slate-900 px-1.5 py-0.5 rounded select-all">{html.escape(target_user.email)}</code></div>'
        f'<div class="text-slate-300"><b>Nova Senha:</b> <code class="bg-slate-900 px-1.5 py-0.5 rounded select-all text-amber-300">{html.escape(plain_pw)}</code></div>'
        f'</div>'
    )


@web_router.post("/admin/tenant/{tenant_id}/update-email")
async def admin_update_user_email(
    tenant_id: str,
    request: Request,
    email: str = Form(...),
    user_id: str | None = Form(None),
    db: AsyncSession = Depends(get_db)
):
    """Altera o e-mail de login de um cliente."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    updated_user, err = await AdminService(db).update_user_email(tenant_id, email, user_id=user_id)
    if err or not updated_user:
        return responses.HTMLResponse(
            f'<span class="text-xs text-red-400 font-semibold">⚠️ {html.escape(err or "Erro ao atualizar e-mail.")}</span>',
            status_code=400,
        )

    return responses.HTMLResponse(
        f'<span class="text-xs text-emerald-400 font-semibold">✅ Login alterado para {html.escape(updated_user.email)}</span>'
    )


@web_router.post("/admin/tenant/{tenant_id}/assistant")
async def admin_update_tenant_assistant(
    tenant_id: str,
    request: Request,
    bot_name: str = Form(...),
    llm_provider: str = Form(...),
    llm_model: str = Form(...),
    system_prompt: str = Form(...),
    api_key: str | None = Form(None),
    assistant_id: str | None = Form(None),
    business_hours_enabled: bool | None = Form(False),
    business_hours_start: str = Form("08:00"),
    business_hours_end: str = Form("18:00"),
    db: AsyncSession = Depends(get_db)
):
    """Permite ao admin editar diretamente a configuração de IA de qualquer cliente."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    assistant = await AdminService(db).update_tenant_assistant(
        tenant_id=tenant_id,
        bot_name=bot_name,
        llm_provider=llm_provider,
        llm_model=llm_model,
        system_prompt=system_prompt,
        api_key=api_key,
        business_hours_enabled=bool(business_hours_enabled),
        business_hours_start=business_hours_start,
        business_hours_end=business_hours_end,
        assistant_id=assistant_id,
    )
    if not assistant:
        return responses.Response("Assistente não encontrado", status_code=404)

    return responses.HTMLResponse(
        '<span class="text-xs text-emerald-400 font-semibold">✅ Configurações da IA do cliente salvas!</span>'
    )


@web_router.post("/admin/tenant/{tenant_id}/waha/{action}")
async def admin_control_tenant_waha(
    tenant_id: str,
    action: str,
    request: Request,
    assistant_id: str | None = Query(None),
    db: AsyncSession = Depends(get_db)
):
    """Inicia, para ou consulta a sessão WAHA de um cliente pelo painel admin."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    if action not in ("start", "stop", "status"):
        return responses.Response("Ação inválida", status_code=400)

    res = await AdminService(db).control_waha_session(tenant_id, action, assistant_id=assistant_id)
    status_str = html.escape(str(res.get("status", "UNKNOWN")))
    color = "text-emerald-400" if status_str in ("WORKING", "STARTING", "SCAN_QR_CODE") else "text-amber-400"
    return responses.HTMLResponse(
        f'<span class="text-xs {color} font-semibold">📡 WAHA Status: {status_str}</span>'
    )


@web_router.post("/admin/tenant/{tenant_id}/assistant/create")
async def admin_create_tenant_assistant(
    tenant_id: str,
    request: Request,
    bot_name: str = Form("Assistente WhatsApp 2"),
    db: AsyncSession = Depends(get_db),
):
    """Cria novo slot de assistente para o cliente pelo painel admin."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    asst, err = await AdminService(db).create_tenant_assistant_slot(tenant_id, bot_name=bot_name)
    if err or not asst:
        return responses.HTMLResponse(
            f'<span class="text-xs text-red-400 font-semibold">⚠️ {html.escape(err or "Erro ao criar slot.")}</span>',
            status_code=400,
        )
    resp = responses.HTMLResponse(
        f'<span class="text-xs text-emerald-400 font-semibold">✅ Slot #{asst.slot_index} criado!</span>'
    )
    resp.headers["HX-Refresh"] = "true"
    return resp


@web_router.post("/admin/tenant/{tenant_id}/notify")
async def admin_notify_tenant_telegram(
    tenant_id: str,
    request: Request,
    message: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """Envia mensagem de suporte pelo bot do Telegram diretamente ao cliente."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    ok, err = await AdminService(db).notify_tenant_telegram(tenant_id, message)
    if not ok:
        return responses.HTMLResponse(
            f'<span class="text-xs text-red-400 font-semibold">⚠️ {html.escape(err or "Erro ao enviar.")}</span>',
            status_code=400,
        )
    return responses.HTMLResponse(
        '<span class="text-xs text-emerald-400 font-semibold">✅ Mensagem entregue no Telegram do cliente!</span>'
    )


@web_router.get("/admin/export/tenants.csv")
async def admin_export_tenants_csv(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Exporta lista completa de clientes com ID, login, plano e validade em CSV seguro."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import pick_target_user

    stmt = (
        select(Tenant)
        .options(selectinload(Tenant.users), selectinload(Tenant.assistants), selectinload(Tenant.plan))
        .order_by(Tenant.id.asc())
    )
    tenants = list((await db.execute(stmt)).scalars().all())

    def _csv_safe(val: object) -> str:
        s = str(val if val is not None else "")
        if s.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + s
        return s

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "id",
        "name",
        "login_email",
        "telegram_id",
        "plan",
        "active_assistants",
        "max_assistants",
        "is_active",
        "subscription_active_until",
        "created_at",
    ])
    for t in tenants:
        u = pick_target_user(t.users)
        active_cnt = sum(1 for a in (t.assistants or []) if a.is_active)
        max_cnt = t.plan.max_assistants if t.plan else 1
        writer.writerow([
            _csv_safe(t.id),
            _csv_safe(t.name),
            _csv_safe(u.email if u else ""),
            _csv_safe(t.telegram_id or ""),
            _csv_safe(t.plan.display_name if t.plan else "Plano 1 Assistente"),
            active_cnt,
            max_cnt,
            t.is_active,
            t.subscription_active_until.isoformat() if t.subscription_active_until else "",
            t.created_at.isoformat() if t.created_at else "",
        ])

    return responses.Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="zapflow_clientes.csv"'},
    )


@web_router.post("/admin/tenant/{tenant_id}/delete")
async def admin_delete_tenant(
    tenant_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Exclui um cliente definitivamente (protegendo contas admin master)."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    deleted, err = await AdminService(db).delete_tenant(tenant_id)
    if not deleted:
        return responses.HTMLResponse(
            f'<span class="text-xs text-red-400 font-semibold">⚠️ {html.escape(err or "Erro ao excluir.")}</span>',
            status_code=400,
        )

    resp = responses.Response("", status_code=200)
    resp.headers["HX-Redirect"] = "/admin"
    return resp


@web_router.post("/admin/tenant/{tenant_id}/impersonate")
async def admin_impersonate_tenant(
    tenant_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Permite ao admin acessar o /dashboard como se fosse o cliente, mantendo retorno seguro."""
    admin_user = await get_web_user(request, db)
    if not admin_user or admin_user.role != "admin":
        return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    from app.services.admin_service import AdminService

    detail = await AdminService(db).get_tenant_detail(tenant_id)
    if not detail or not detail["tenant"].users:
        return responses.RedirectResponse(url=f"/admin/tenant/{tenant_id}", status_code=status.HTTP_302_FOUND)

    target_tenant = detail["tenant"]
    target_user = target_tenant.users[0]
    if target_user.role == "admin" or not target_user.is_active or not target_tenant.is_active:
        return responses.RedirectResponse(url=f"/admin/tenant/{tenant_id}", status_code=status.HTTP_302_FOUND)
    import jwt as pyjwt
    admin_return_jwt = pyjwt.encode(
        {
            "sub": admin_user.id,
            "tenant_id": admin_user.tenant_id,
            "role": "admin",
            "type": "impersonate_return",
            "exp": datetime.now(UTC) + timedelta(hours=2),
        },
        settings.JWT_SECRET,
        algorithm=settings.JWT_ALGORITHM,
    )

    target_access = create_access_token(
        {"sub": target_user.id, "tenant_id": target_user.tenant_id, "role": target_user.role}
    )
    target_refresh = create_refresh_token(
        {"sub": target_user.id, "tenant_id": target_user.tenant_id, "role": target_user.role}
    )

    response = responses.RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    secure_flag = False if settings.ENVIRONMENT == "development" else True
    response.set_cookie(
        key="admin_return_token", value=admin_return_jwt, httponly=True, samesite="lax", max_age=7200, secure=secure_flag
    )
    response.set_cookie(
        key="access_token", value=target_access, httponly=True, samesite="lax", max_age=15 * 60, secure=secure_flag
    )
    response.set_cookie(
        key="refresh_token", value=target_refresh, httponly=True, samesite="lax", max_age=7 * 24 * 3600, secure=secure_flag
    )
    return response


@web_router.api_route("/admin/impersonate/exit", methods=["GET", "POST"])
async def admin_exit_impersonate(request: Request, db: AsyncSession = Depends(get_db)):
    """Encerra o modo suporte e restaura a sessão do Administrador Master."""
    return_tok = request.cookies.get("admin_return_token")
    if not return_tok:
        return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    payload = decode_token(return_tok)
    if not payload or payload.get("type") != "impersonate_return" or payload.get("role") != "admin":
        return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    admin_id = payload.get("sub")
    admin_user = (
        await db.execute(select(User).where(User.id == admin_id, User.role == "admin", User.is_active == True))
    ).scalar_one_or_none()
    if not admin_user:
        return responses.RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    access_token = create_access_token({"sub": admin_user.id, "tenant_id": admin_user.tenant_id, "role": "admin"})
    refresh_token = create_refresh_token({"sub": admin_user.id, "tenant_id": admin_user.tenant_id, "role": "admin"})

    response = responses.RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
    secure_flag = False if settings.ENVIRONMENT == "development" else True
    response.delete_cookie(key="admin_return_token")
    response.set_cookie(
        key="access_token", value=access_token, httponly=True, samesite="lax", max_age=15 * 60, secure=secure_flag
    )
    response.set_cookie(
        key="refresh_token", value=refresh_token, httponly=True, samesite="lax", max_age=7 * 24 * 3600, secure=secure_flag
    )
    return response


@web_router.post("/admin/payment/{payment_id}/verify")
async def admin_verify_payment_web(
    payment_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """Consulta pagamento pendente sob demanda no gateway e ativa se confirmado."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.providers.payment import get_payment_provider
    from app.services.admin_service import PAID_STATUSES, AdminService
    from app.services.payment_service import PaymentService
    from app.services.settings_service import load_runtime_settings

    await load_runtime_settings(db)
    payment = await AdminService(db).get_payment_detail(payment_id)
    if not payment:
        return responses.Response("Pagamento não encontrado", status_code=404)

    if payment.status in PAID_STATUSES:
        return responses.HTMLResponse('<span class="text-xs text-emerald-400 font-semibold">✅ Já aprovado</span>')

    if not payment.mercado_pago_id:
        return responses.HTMLResponse('<span class="text-xs text-slate-400">Sem ID no gateway</span>')

    try:
        tx_info = await get_payment_provider().get_payment(payment.mercado_pago_id)
        remote_status = str(tx_info.get("status") or "").lower()
        if remote_status in PAID_STATUSES:
            raw_val = tx_info.get("value")
            cents = int(raw_val) if raw_val is not None else None
            await PaymentService(db).handle_payment_approval(
                identifier=payment.external_reference,
                transaction_id=payment.mercado_pago_id,
                received_cents=cents,
            )
            return responses.HTMLResponse('<span class="text-xs text-emerald-400 font-semibold">✅ Confirmado e Ativado!</span>')
        return responses.HTMLResponse(
            f'<span class="text-xs text-amber-400">Status gateway: {html.escape(remote_status)}</span>'
        )
    except Exception as exc:
        logger.warning(f"Erro ao verificar pagamento {payment_id}: {exc}")
        return responses.HTMLResponse('<span class="text-xs text-red-400">Erro na consulta</span>')


@web_router.post("/admin/payment/{payment_id}/approve-manual")
async def admin_approve_payment_manual_web(
    payment_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Aprova manualmente um pagamento PIX conferido pelo admin fora do webhook."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.admin_service import AdminService

    ok, err = await AdminService(db).approve_payment_manual(payment_id)
    if not ok:
        return responses.HTMLResponse(
            f'<span class="text-xs text-red-400 font-semibold">⚠️ {html.escape(err or "Erro ao aprovar.")}</span>',
            status_code=400,
        )
    resp = responses.HTMLResponse('<span class="text-xs text-emerald-400 font-semibold">✅ Aprovado manualmente!</span>')
    resp.headers["HX-Refresh"] = "true"
    return resp


@web_router.post("/admin/infra/test")
async def admin_infra_test_web(request: Request, db: AsyncSession = Depends(get_db)):
    """Testa conectividade WAHA e Gateway PIX sob demanda pelo painel admin web."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.health_service import check_pix_gateway_health, collect_system_health

    supervisor = getattr(request.app.state, "bot_supervisor", None)
    health = await collect_system_health(bot_supervisor=supervisor, include_waha=True)
    pix = await check_pix_gateway_health()
    waha = health["checks"].get("waha", {})

    waha_badge = (
        f'<span class="text-emerald-400">Online ({waha.get("latency_ms")}ms • {waha.get("working_count", 0)}/{waha.get("sessions_count", 0)} sessões)</span>'
        if waha.get("online")
        else f'<span class="text-red-400">Offline ({html.escape(str(waha.get("error") or "inacessível"))})</span>'
    )
    pix_badge = (
        f'<span class="text-emerald-400">Acessível ({pix.get("latency_ms")}ms • HTTP {pix.get("http_status")})</span>'
        if pix.get("reachable")
        else f'<span class="text-red-400">Falha ({html.escape(str(pix.get("error") or ""))})</span>'
    )
    return responses.HTMLResponse(
        f'<div class="text-xs space-y-1 bg-slate-900/80 p-3 rounded-lg border border-slate-700">'
        f'<div><b>WAHA Gateway:</b> {waha_badge}</div>'
        f'<div><b>{html.escape(str(pix.get("gateway", "PIX")))}:</b> {pix_badge}</div>'
        f'</div>'
    )


@web_router.post("/admin/settings/save")
async def admin_save_settings(
    request: Request,
    price: float = Form(...),
    days: int = Form(...),
    db: AsyncSession = Depends(get_db)
):
    """Salva configurações globais de assinatura persistindo no banco de dados."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.settings_service import save_pricing_settings
    try:
        await save_pricing_settings(db, price_brl=float(price), days=int(days))
    except ValueError as exc:
        return responses.HTMLResponse(
            f'<span class="text-red-400 font-semibold">⚠️ {html.escape(str(exc))}</span>',
            status_code=400,
        )

    return responses.HTMLResponse(
        '<span class="text-emerald-400 font-semibold">✅ Parâmetros salvos com sucesso!</span>'
    )


@web_router.post("/admin/settings/gateway")
async def admin_save_gateway_settings(
    request: Request,
    payment_gateway: str = Form(...),
    pushinpay_api_url: str = Form(""),
    pushinpay_token: str = Form(""),
    pushinpay_webhook_secret: str = Form(""),
    clear_pushinpay_webhook_secret: bool = Form(False),
    mercado_pago_access_token: str = Form(""),
    mercado_pago_webhook_secret: str = Form(""),
    clear_mercado_pago_webhook_secret: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """Salva e aplica imediatamente as configurações do Gateway PIX (PushinPay / Mercado Pago)."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.settings_service import save_gateway_settings

    try:
        masked = await save_gateway_settings(
            db,
            payment_gateway=payment_gateway,
            pushinpay_api_url=pushinpay_api_url,
            pushinpay_token=pushinpay_token,
            pushinpay_webhook_secret=pushinpay_webhook_secret,
            clear_pushinpay_webhook_secret=clear_pushinpay_webhook_secret,
            mercado_pago_access_token=mercado_pago_access_token,
            mercado_pago_webhook_secret=mercado_pago_webhook_secret,
            clear_mercado_pago_webhook_secret=clear_mercado_pago_webhook_secret,
        )
    except ValueError as exc:
        return responses.HTMLResponse(
            f'<span class="text-red-400 font-semibold">⚠️ {html.escape(str(exc))}</span>',
            status_code=400,
        )

    gw_label = "PushinPay" if masked["payment_gateway"] == "pushinpay" else "Mercado Pago"
    pp_mode = "Sandbox" if masked["pushinpay_sandbox"] else f"Ativo ({html.escape(masked['pushinpay_token_masked'])})"
    mp_mode = "Sandbox" if masked["mercado_pago_sandbox"] else f"Ativo ({html.escape(masked['mercado_pago_token_masked'])})"

    return responses.HTMLResponse(
        f'<span class="text-emerald-400 font-semibold">✅ Gateway {gw_label} salvo e ativado com criptografia!</span>'
        f'<span id="badge-active-gateway" hx-swap-oob="true" class="text-[11px] font-bold px-2.5 py-1 rounded-full bg-indigo-500/20 text-indigo-300 border border-indigo-500/30">Ativo: {gw_label}</span>'
        f'<span id="badge-pushinpay-status" hx-swap-oob="true" class="text-[11px] text-slate-400">{pp_mode}</span>'
        f'<span id="badge-mp-status" hx-swap-oob="true" class="text-[11px] text-slate-400">{mp_mode}</span>'
    )


@web_router.post("/admin/settings/integrations")
async def admin_save_integrations_settings(
    request: Request,
    waha_api_url: str = Form(""),
    waha_api_key: str = Form(""),
    clear_waha_api_key: bool = Form(False),
    waha_webhook_secret: str = Form(""),
    fivesim_api_key: str = Form(""),
    clear_fivesim_api_key: bool = Form(False),
    fivesim_country: str = Form("brazil"),
    fivesim_operator: str = Form("any"),
    db: AsyncSession = Depends(get_db),
):
    """Salva configurações dos gateways WAHA (WhatsApp) e 5sim (Números Virtuais Beta)."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.settings_service import save_integrations_settings

    try:
        masked = await save_integrations_settings(
            db,
            waha_api_url=waha_api_url,
            waha_api_key=waha_api_key,
            clear_waha_api_key=clear_waha_api_key,
            waha_webhook_secret=waha_webhook_secret,
            fivesim_api_key=fivesim_api_key,
            clear_fivesim_api_key=clear_fivesim_api_key,
            fivesim_country=fivesim_country,
            fivesim_operator=fivesim_operator,
        )
    except ValueError as exc:
        return responses.HTMLResponse(
            f'<span class="text-red-400 font-semibold">⚠️ {html.escape(str(exc))}</span>',
            status_code=400,
        )

    waha_badge = html.escape(masked["waha_api_key_masked"] or "Sem API Key")
    fivesim_badge = "Sandbox/Mock" if masked["fivesim_sandbox"] else html.escape(masked["fivesim_api_key_masked"])

    return responses.HTMLResponse(
        '<span class="text-emerald-400 font-semibold">✅ Integrações WAHA e 5sim salvas com sucesso!</span>'
        f'<span id="badge-waha-key" hx-swap-oob="true" class="text-[11px] text-slate-400">Key: {waha_badge}</span>'
        f'<span id="badge-5sim-key" hx-swap-oob="true" class="text-[11px] text-slate-400">5sim: {fivesim_badge}</span>'
    )


@web_router.post("/admin/settings/system")
async def admin_save_system_settings(
    request: Request,
    base_public_url: str = Form(""),
    admin_telegram_id: int = Form(...),
    telegram_webhook_secret: str = Form(""),
    clear_telegram_webhook_secret: bool = Form(False),
    keepalive_enabled: bool = Form(False),
    keepalive_interval_seconds: int = Form(180),
    keepalive_ping_public_url: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """Salva configurações operacionais (URL Pública, Admin Telegram, Keep-Alive anti-sleep)."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.settings_service import (
        save_system_runtime_settings,
        sync_keepalive_lifecycle,
    )

    try:
        masked = await save_system_runtime_settings(
            db,
            base_public_url=base_public_url,
            admin_telegram_id=admin_telegram_id,
            telegram_webhook_secret=telegram_webhook_secret,
            clear_telegram_webhook_secret=clear_telegram_webhook_secret,
            keepalive_enabled=keepalive_enabled,
            keepalive_interval_seconds=keepalive_interval_seconds,
            keepalive_ping_public_url=keepalive_ping_public_url,
        )
        active = await sync_keepalive_lifecycle()
    except ValueError as exc:
        return responses.HTMLResponse(
            f'<span class="text-red-400 font-semibold">⚠️ {html.escape(str(exc))}</span>',
            status_code=400,
        )

    ka_label = f"Ativo ({masked['keepalive_interval_seconds']}s)" if active else "Pausado"
    return responses.HTMLResponse(
        '<span class="text-emerald-400 font-semibold">✅ Configurações de Sistema e Keep-Alive aplicadas!</span>'
        f'<span id="badge-keepalive-status" hx-swap-oob="true" class="text-[11px] font-semibold px-2.5 py-1 rounded-full bg-slate-900 border border-slate-700 text-slate-300">Keep-Alive: {ka_label}</span>'
    )


@web_router.post("/admin/settings/edenai")
async def admin_save_edenai_settings(
    request: Request,
    edenai_api_key: str = Form(""),
    clear_edenai_api_key: bool = Form(False),
    edenai_default_model: str = Form("openai/gpt-latest"),
    edenai_allowed_models: str = Form(""),
    edenai_limit_single: int = Form(500),
    edenai_limit_duo: int = Form(1500),
    edenai_limit_fallback_msg: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    """Salva credencial mestra Eden AI (criptografada Fernet), modelos curados e tetos de uso."""
    user = await get_web_user(request, db)
    if not user or user.role != "admin":
        return responses.Response("Acesso negado", status_code=403)

    from app.services.settings_service import save_edenai_settings

    try:
        masked = await save_edenai_settings(
            db,
            edenai_api_key=edenai_api_key,
            clear_edenai_api_key=clear_edenai_api_key,
            edenai_default_model=edenai_default_model,
            edenai_allowed_models=edenai_allowed_models,
            edenai_limit_single=edenai_limit_single,
            edenai_limit_duo=edenai_limit_duo,
            edenai_limit_fallback_msg=edenai_limit_fallback_msg,
        )
    except ValueError as exc:
        return responses.HTMLResponse(
            f'<span class="text-red-400 font-semibold">⚠️ {html.escape(str(exc))}</span>',
            status_code=400,
        )

    eden_badge = (
        f"Configurada ({html.escape(masked['edenai_api_key_masked'])})"
        if masked["edenai_api_key_set"]
        else "Não configurada"
    )
    return responses.HTMLResponse(
        '<span class="text-emerald-400 font-semibold">✅ Configurações da Eden AI salvas com criptografia!</span>'
        f'<span id="badge-edenai-key" hx-swap-oob="true" class="text-[11px] text-slate-400">Chave: {eden_badge}</span>'
    )
