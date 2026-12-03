import asyncio
import os
import sqlite3
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import AsyncClient
from openai import (
    APIConnectionError,
    APIStatusError,
    AuthenticationError,
    BadRequestError,
    PermissionDeniedError,
    RateLimitError,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token, decrypt_secret, hash_password
from app.models.settings import SaaSSetting
from app.models.tenant import Tenant, User
from app.providers.llm import (
    EdenAIProvider,
    ProviderConfigError,
    ProviderOutOfCreditError,
    ProviderRateLimitError,
    ProviderRefusedError,
    ProviderUnavailableError,
)
from app.services.bot_orchestrator import _CONVERSATION_HISTORY, BotOrchestrator
from app.services.payment_service import PaymentService
from app.services.plan_service import (
    count_active_assistants,
    create_assistant_slot,
    get_tenant_period_usage,
    set_tenant_plan,
)
from app.services.settings_service import KEY_EDENAI_API_KEY, save_edenai_settings


def _fake_openai_response(text: str, total_tokens: int = 42) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(total_tokens=total_tokens),
    )


def _http_resp(status_code: int) -> httpx.Response:
    req = httpx.Request("POST", "https://api.edenai.run/v3/chat/completions")
    return httpx.Response(status_code=status_code, request=req)


@pytest.mark.asyncio
async def test_multi_assistant_plan_limits_and_downgrade(client: AsyncClient, db_session: AsyncSession):
    """Testa criação de 2º assistente no plano duo, bloqueio no single e preservação em downgrade."""
    tenant = Tenant(
        name="Empresa Planos",
        is_active=True,
        subscription_active_until=datetime.now(UTC) + timedelta(days=30),
    )
    db_session.add(tenant)
    await db_session.flush()

    await set_tenant_plan(db_session, tenant, "single")
    slot1 = await create_assistant_slot(db_session, tenant, bot_name="Bot Principal")
    user = User(
        tenant_id=tenant.id,
        email="planos@teste.com",
        hashed_password=hash_password("Senha123!"),
        role="owner",
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()

    assert await count_active_assistants(db_session, tenant.id) == 1
    assert slot1.slot_index == 1

    # No plano single, criar 2º assistente deve ser bloqueado
    with pytest.raises(ValueError, match="Limite do plano atingido"):
        await create_assistant_slot(db_session, tenant, bot_name="Bot Extra")

    token = create_access_token({"sub": user.id, "tenant_id": tenant.id, "role": "owner"})
    client.cookies.set("access_token", token)

    r_api_block = await client.post("/api/v1/assistant/create")
    assert r_api_block.status_code == 403

    r_web_block = await client.post("/web/assistants/create", data={"bot_name": "Bot 2"})
    assert r_web_block.status_code == 400
    assert "Limite do plano atingido" in r_web_block.text

    # Upgrade para duo permite 2º assistente com sessão WAHA única
    await set_tenant_plan(db_session, tenant, "duo")
    await db_session.commit()

    r_api_ok = await client.post("/api/v1/assistant/create?bot_name=Bot+Secundario")
    assert r_api_ok.status_code == 200
    data2 = r_api_ok.json()
    assert data2["slot_index"] == 2
    assert data2["waha_session_name"] != slot1.waha_session_name
    assert data2["waha_session_name"].endswith("_2")
    assert await count_active_assistants(db_session, tenant.id) == 2

    # Listagem via /web/assistants retorna ambos os slots
    r_list = await client.get("/web/assistants")
    assert r_list.status_code == 200
    payload_list = r_list.json()
    assert payload_list["plan"]["code"] == "duo"
    assert len(payload_list["assistants"]) == 2

    # 3º assistente mesmo no plano duo é bloqueado
    r_api_3 = await client.post("/api/v1/assistant/create")
    assert r_api_3.status_code == 403

    # Downgrade para single NÃO deleta nem desativa slot 2 existente, mas bloqueia novos
    await set_tenant_plan(db_session, tenant, "single")
    await db_session.commit()
    assert await count_active_assistants(db_session, tenant.id) == 2
    with pytest.raises(ValueError, match="Limite do plano atingido"):
        await create_assistant_slot(db_session, tenant, bot_name="Bot 3")


@pytest.mark.asyncio
async def test_bot_orchestrator_multi_assistant_isolation(db_session: AsyncSession):
    """Mensagens simultâneas para dois assistentes do mesmo tenant e mesmo chat_id não se misturam."""
    _CONVERSATION_HISTORY.clear()
    tenant = Tenant(
        name="Empresa Duo",
        is_active=True,
        subscription_active_until=datetime.now(UTC) + timedelta(days=30),
    )
    db_session.add(tenant)
    await db_session.flush()
    await set_tenant_plan(db_session, tenant, "duo")

    a1 = await create_assistant_slot(db_session, tenant, bot_name="Vendas")
    a1.llm_provider = "openai"
    a1.llm_model = "gpt-4o-mini"
    a1.system_prompt = "PROMPT_VENDAS"
    a1.encrypted_api_key = "enc_dummy"

    a2 = await create_assistant_slot(db_session, tenant, bot_name="Suporte")
    a2.llm_provider = "openai"
    a2.llm_model = "gpt-4o-mini"
    a2.system_prompt = "PROMPT_SUPORTE"
    a2.encrypted_api_key = "enc_dummy"
    await db_session.commit()

    chat_id = "5511999990000@c.us"
    captured_prompts: list[tuple[str, str]] = []

    async def fake_generate(prompt, system_prompt, history=None, temperature=0.7, max_tokens=800):
        captured_prompts.append((system_prompt, prompt))
        await asyncio.sleep(0.02)
        return f"Reply[{system_prompt}]:{prompt}"

    fake_llm = MagicMock()
    fake_llm.generate_response = AsyncMock(side_effect=fake_generate)

    orch = BotOrchestrator(db_session)
    orch.waha_provider = MagicMock()
    orch.waha_provider.start_typing = AsyncMock()
    orch.waha_provider.stop_typing = AsyncMock()
    orch.waha_provider.send_text_message = AsyncMock(return_value={"ok": True})

    with (
        patch("app.services.bot_orchestrator.decrypt_secret", return_value="sk-byok-test"),
        patch("app.services.bot_orchestrator.get_llm_provider", return_value=fake_llm),
    ):
        r1, r2 = await asyncio.gather(
            orch.handle_waha_event("message", a1.waha_session_name, {"from": chat_id, "body": "Oi vendas"}),
            orch.handle_waha_event("message", a2.waha_session_name, {"from": chat_id, "body": "Oi suporte"}),
        )

    assert r1["status"] == "success"
    assert r2["status"] == "success"
    key1 = f"{tenant.id}:{a1.id}:{chat_id}"
    key2 = f"{tenant.id}:{a2.id}:{chat_id}"
    assert key1 in _CONVERSATION_HISTORY and key2 in _CONVERSATION_HISTORY
    assert _CONVERSATION_HISTORY[key1][0]["content"] == "Oi vendas"
    assert _CONVERSATION_HISTORY[key2][0]["content"] == "Oi suporte"
    assert ("PROMPT_VENDAS", "Oi vendas") in captured_prompts
    assert ("PROMPT_SUPORTE", "Oi suporte") in captured_prompts


@pytest.mark.asyncio
async def test_payment_approval_maps_plan_by_cents(db_session: AsyncSession):
    """Aprovação PIX mapeia valor pago / plano escolhido diretamente para Tenant.plan_id."""
    svc = PaymentService(db_session)
    with patch.object(svc.waha_provider, "create_session", new_callable=AsyncMock):
        order = await svc.create_pix_order(
            payer_telegram_id=888777666,
            telegram_username="cliente_duo",
            plan_code="duo",
        )
        assert order["amount"] == 35.90
        assert order["plan_code"] == "duo"

        approved = await svc.handle_payment_approval(
            identifier=order["external_reference"],
            transaction_id=order["transaction_id"],
            received_cents=3590,
        )
        assert approved is True

    t = (
        await db_session.execute(select(Tenant).where(Tenant.telegram_id == 888777666))
    ).scalar_one()
    await db_session.refresh(t, ["plan", "assistants"])
    assert t.plan is not None
    assert t.plan.code == "duo"
    assert t.plan.max_assistants == 2
    assert len(t.assistants) == 1
    assert t.assistants[0].slot_index == 1


def test_alembic_upgrade_downgrade_with_existing_data(tmp_path):
    """Migração Alembic preserva tenants e assistentes pré-existentes e é reversível."""
    db_file = tmp_path / "legacy_copy.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    # 1. Cria banco na revisão inicial e popula dados legados (Tenant + AssistantConfig 1:1)
    r_base = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "9e0b589b4b28"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_base.returncode == 0, r_base.stderr

    tid = str(uuid.uuid4())
    aid = str(uuid.uuid4())
    now_iso = datetime.now(UTC).isoformat()
    con = sqlite3.connect(db_file)
    con.execute(
        "INSERT INTO tenants (id, name, is_active, created_at) VALUES (?, ?, ?, ?)",
        (tid, "Tenant Legado", 1, now_iso),
    )
    con.execute(
        "INSERT INTO assistant_configs (id, tenant_id, bot_name, system_prompt, llm_provider, llm_model, "
        "temperature, business_hours_enabled, business_hours_start, business_hours_end, out_of_hours_message, "
        "waha_session_name, waha_status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (aid, tid, "Bot Legado", "Prompt", "openai", "gpt-4o-mini", 0.7, 0, "08:00", "18:00", "Msg", f"tenant_{tid[:8]}", "WORKING", now_iso),
    )
    con.commit()
    con.close()

    # 2. Upgrade até head e valida backfill de plan_id ('single') e slot_index (1)
    r_up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_up.returncode == 0, r_up.stderr

    con = sqlite3.connect(db_file)
    plan_code = con.execute(
        "SELECT p.code FROM tenants t JOIN plans p ON t.plan_id = p.id WHERE t.id = ?",
        (tid,),
    ).fetchone()[0]
    slot_idx, is_act, bname = con.execute(
        "SELECT slot_index, is_active, bot_name FROM assistant_configs WHERE id = ?",
        (aid,),
    ).fetchone()
    con.close()
    assert plan_code == "single"
    assert slot_idx == 1
    assert is_act == 1
    assert bname == "Bot Legado"

    # 3. Downgrade reversível para revisão anterior preserva dados legados
    r_down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "9e0b589b4b28"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_down.returncode == 0, r_down.stderr

    con = sqlite3.connect(db_file)
    row_after = con.execute("SELECT bot_name FROM assistant_configs WHERE id = ?", (aid,)).fetchone()
    con.close()
    assert row_after is not None and row_after[0] == "Bot Legado"


@pytest.mark.asyncio
async def test_edenai_provider_error_mapping_and_alerts():
    """Cobre 401, 402 (alerta admin), 403, 429, 451/400 (fallback) e 5xx no EdenAIProvider."""
    provider = EdenAIProvider(
        api_key="eden-secret-test",
        model="anthropic/claude-sonnet-latest",
        fallback_model="openai/gpt-latest",
        retry_delay=0.0,
    )

    # 401 AuthenticationError -> ProviderConfigError + alerta admin
    with (
        patch.object(
            provider.client.chat.completions,
            "create",
            new_callable=AsyncMock,
            side_effect=AuthenticationError("bad key", response=_http_resp(401), body=None),
        ),
        patch("app.providers.llm.edenai_provider.notify_admin_edenai_critical", new_callable=AsyncMock) as mock_alert,
    ):
        with pytest.raises(ProviderConfigError):
            await provider.generate_response("oi", "sys")
        mock_alert.assert_awaited_once()
        assert "401" in mock_alert.call_args[0][0]

    # 402 APIStatusError -> ProviderOutOfCreditError + alerta imediato admin
    with (
        patch.object(
            provider.client.chat.completions,
            "create",
            new_callable=AsyncMock,
            side_effect=APIStatusError("no credits", response=_http_resp(402), body=None),
        ),
        patch("app.providers.llm.edenai_provider.notify_admin_edenai_critical", new_callable=AsyncMock) as mock_alert,
    ):
        with pytest.raises(ProviderOutOfCreditError):
            await provider.generate_response("oi", "sys")
        mock_alert.assert_awaited_once()
        assert "402" in mock_alert.call_args[0][0]

    # 403 PermissionDeniedError -> ProviderRefusedError
    with patch.object(
        provider.client.chat.completions,
        "create",
        new_callable=AsyncMock,
        side_effect=PermissionDeniedError("guardrail", response=_http_resp(403), body=None),
    ):
        with pytest.raises(ProviderRefusedError):
            await provider.generate_response("oi", "sys")

    # 429 RateLimitError -> retry + ProviderRateLimitError se persistir
    with patch.object(
        provider.client.chat.completions,
        "create",
        new_callable=AsyncMock,
        side_effect=RateLimitError("slow down", response=_http_resp(429), body=None),
    ):
        with pytest.raises(ProviderRateLimitError):
            await provider.generate_response("oi", "sys")

    # 451 / 400 modelo indisponível -> fallback automático para fallback_model
    for err in (
        APIStatusError("legal region", response=_http_resp(451), body=None),
        BadRequestError("Model(s) not found or inactive", response=_http_resp(400), body=None),
    ):
        call_models: list[str] = []

        async def mock_fallback(
            *, _models: list[str] = call_models, _err: Exception = err, **kwargs
        ):
            _models.append(kwargs["model"])
            if len(_models) == 1:
                raise _err
            return _fake_openai_response("Fallback OK", total_tokens=55)

        with patch.object(provider.client.chat.completions, "create", side_effect=mock_fallback):
            res = await provider.generate_response("oi", "sys")
            assert res == "Fallback OK"
            assert call_models == ["anthropic/claude-sonnet-latest", "openai/gpt-latest"]
            assert provider.last_usage_tokens == 55

    # 503 & APIConnectionError -> ProviderUnavailableError
    with patch.object(
        provider.client.chat.completions,
        "create",
        new_callable=AsyncMock,
        side_effect=APIStatusError("upstream down", response=_http_resp(503), body=None),
    ):
        with pytest.raises(ProviderUnavailableError):
            await provider.generate_response("oi", "sys")

    with patch.object(
        provider.client.chat.completions,
        "create",
        new_callable=AsyncMock,
        side_effect=APIConnectionError(request=httpx.Request("POST", "https://api.edenai.run/v3")),
    ):
        with pytest.raises(ProviderUnavailableError):
            await provider.generate_response("oi", "sys")


@pytest.mark.asyncio
async def test_edenai_usage_cap_vs_byok_unlimited(db_session: AsyncSession):
    """Teto de requisições bloqueia Eden AI com mensagem fallback; BYOK nunca é limitado."""
    snapshot = {
        "EDENAI_API_KEY": settings.EDENAI_API_KEY,
        "EDENAI_LIMIT_SINGLE": settings.EDENAI_LIMIT_SINGLE,
        "EDENAI_LIMIT_FALLBACK_MSG": settings.EDENAI_LIMIT_FALLBACK_MSG,
    }
    try:
        raw_eden_key = "sk-eden-live-secret-123456f07e"
        await save_edenai_settings(
            db_session,
            edenai_api_key=raw_eden_key,
            edenai_limit_single=2,
            edenai_limit_fallback_msg="Limite atingido neste ciclo.",
        )

        # Verifica criptografia Fernet no saas_settings
        row = (
            await db_session.execute(select(SaaSSetting).where(SaaSSetting.key == KEY_EDENAI_API_KEY))
        ).scalar_one()
        assert row.value != raw_eden_key
        assert decrypt_secret(row.value) == raw_eden_key

        tenant = Tenant(
            name="Cliente Limite",
            is_active=True,
            subscription_active_until=datetime.now(UTC) + timedelta(days=20),
        )
        db_session.add(tenant)
        await db_session.flush()
        await set_tenant_plan(db_session, tenant, "duo")

        asst_eden = await create_assistant_slot(db_session, tenant, bot_name="Bot Eden")
        asst_eden.llm_provider = "edenai"
        asst_eden.llm_model = "openai/gpt-latest"
        asst_eden.encrypted_api_key = None

        asst_byok = await create_assistant_slot(db_session, tenant, bot_name="Bot BYOK")
        asst_byok.llm_provider = "openai"
        asst_byok.llm_model = "gpt-4o-mini"
        asst_byok.encrypted_api_key = "enc_byok_key"
        await db_session.commit()

        # Rebaixa limite via single para testar teto=2 mesmo com 2 slots
        await set_tenant_plan(db_session, tenant, "single")
        await db_session.commit()

        fake_llm = MagicMock()
        fake_llm.last_usage_tokens = 30
        fake_llm.generate_response = AsyncMock(return_value="Resposta normal")

        orch = BotOrchestrator(db_session)
        orch.waha_provider = MagicMock()
        orch.waha_provider.start_typing = AsyncMock()
        orch.waha_provider.stop_typing = AsyncMock()
        orch.waha_provider.send_text_message = AsyncMock(return_value={"ok": True})

        with (
            patch("app.services.bot_orchestrator.decrypt_secret", return_value="sk-client-byok"),
            patch("app.services.bot_orchestrator.get_llm_provider", return_value=fake_llm),
        ):
            r1 = await orch.handle_waha_event("message", asst_eden.waha_session_name, {"from": "5511@c.us", "body": "1"})
            r2 = await orch.handle_waha_event("message", asst_eden.waha_session_name, {"from": "5511@c.us", "body": "2"})
            r3 = await orch.handle_waha_event("message", asst_eden.waha_session_name, {"from": "5511@c.us", "body": "3"})

            assert r1["status"] == "success"
            assert r2["status"] == "success"
            assert r3["status"] == "usage_limit_reached"
            assert orch.waha_provider.send_text_message.call_args[0][2] == "Limite atingido neste ciclo."

            # BYOK não sofre bloqueio mesmo com o contador Eden AI no teto
            r_byok = await orch.handle_waha_event(
                "message", asst_byok.waha_session_name, {"from": "5511@c.us", "body": "BYOK livre"}
            )
            assert r_byok["status"] == "success"

        usage = await get_tenant_period_usage(db_session, tenant)
        assert usage["requests_count"] == 2
        assert usage["tokens_estimated"] == 60
        assert usage["limit_reached"] is True
    finally:
        for k, v in snapshot.items():
            setattr(settings, k, v)


@pytest.mark.asyncio
async def test_dashboard_hides_api_key_for_edenai_and_admin_masks_key(client: AsyncClient, db_session: AsyncSession):
    """Dashboard esconde campo BYOK quando Eden AI e exibe quando BYOK; /admin mascara segredo."""
    snapshot = {
        "EDENAI_API_KEY": settings.EDENAI_API_KEY,
        "EDENAI_ALLOWED_MODELS": settings.EDENAI_ALLOWED_MODELS,
    }
    try:
        t_adm = Tenant(name="Master Admin", is_active=True)
        t_cli = Tenant(
            name="Cliente Painel",
            is_active=True,
            subscription_active_until=datetime.now(UTC) + timedelta(days=30),
        )
        db_session.add_all([t_adm, t_cli])
        await db_session.flush()

        u_adm = User(tenant_id=t_adm.id, email="adm_eden@teste.com", hashed_password=hash_password("Adm123!"), role="admin", is_active=True)
        u_cli = User(tenant_id=t_cli.id, email="cli_eden@teste.com", hashed_password=hash_password("Cli123!"), role="owner", is_active=True)
        db_session.add_all([u_adm, u_cli])
        await set_tenant_plan(db_session, t_cli, "single")
        asst = await create_assistant_slot(db_session, t_cli, bot_name="Bot Painel")
        await db_session.commit()

        # 1. Admin salva chave Eden AI e confirma mascaramento em GET /admin
        raw_secret = "sk-eden-live-topsecret-f07e"
        client.cookies.set("access_token", create_access_token({"sub": u_adm.id, "tenant_id": t_adm.id, "role": "admin"}))
        r_save_eden = await client.post(
            "/admin/settings/edenai",
            data={
                "edenai_api_key": raw_secret,
                "edenai_default_model": "openai/gpt-latest",
                "edenai_allowed_models": "openai/gpt-latest,vertex/gemini-flash-latest",
                "edenai_limit_single": "400",
                "edenai_limit_duo": "1200",
            },
        )
        assert r_save_eden.status_code == 200
        assert raw_secret not in r_save_eden.text

        r_admin_page = await client.get("/admin")
        assert r_admin_page.status_code == 200
        assert raw_secret not in r_admin_page.text
        assert "sk-e••••f07e" in r_admin_page.text

        # 2. Cliente alterna para provider == "edenai" sem enviar api_key
        client.cookies.set("access_token", create_access_token({"sub": u_cli.id, "tenant_id": t_cli.id, "role": "owner"}))
        r_cli_save = await client.post(
            "/web/assistant/save",
            data={
                "assistant_id": asst.id,
                "bot_name": "Bot Eden",
                "llm_provider": "edenai",
                "edenai_model": "vertex/gemini-flash-latest",
                "system_prompt": "Ajude o cliente.",
                "temperature": "0.5",
                "business_hours_start": "08:00",
                "business_hours_end": "18:00",
            },
        )
        assert r_cli_save.status_code == 200
        await db_session.refresh(asst)
        assert asst.llm_provider == "edenai"
        assert asst.llm_model == "vertex/gemini-flash-latest"
        assert asst.encrypted_api_key is None

        # Dashboard com Eden AI oculta campo BYOK e exibe uso Eden AI
        r_dash_eden = await client.get(f"/dashboard?assistant_id={asst.id}")
        assert r_dash_eden.status_code == 200
        assert raw_secret not in r_dash_eden.text
        assert 'id="byok-api-key-group" class="hidden"' in r_dash_eden.text
        assert "Consumo Eden AI" in r_dash_eden.text

        # Cliente volta para OpenAI BYOK -> campo BYOK reaparece visível e chave é criptografada
        r_byok_save = await client.post(
            "/web/assistant/save",
            data={
                "assistant_id": asst.id,
                "bot_name": "Bot OpenAI",
                "llm_provider": "openai",
                "llm_model": "gpt-4o-mini",
                "api_key": "sk-user-byok-key-999",
                "system_prompt": "Prompt BYOK",
                "temperature": "0.7",
                "business_hours_start": "08:00",
                "business_hours_end": "18:00",
            },
        )
        assert r_byok_save.status_code == 200
        await db_session.refresh(asst)
        assert asst.llm_provider == "openai"
        assert decrypt_secret(asst.encrypted_api_key) == "sk-user-byok-key-999"

        r_dash_byok = await client.get(f"/dashboard?assistant_id={asst.id}")
        assert r_dash_byok.status_code == 200
        assert 'id="byok-api-key-group" class=""' in r_dash_byok.text
    finally:
        for k, v in snapshot.items():
            setattr(settings, k, v)


@pytest.mark.asyncio
async def test_pushinpay_plural_transactions_endpoint_and_qr_image_and_tg_plans(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    """Valida endpoint plural /api/transactions/{id}, QR Code PNG e fluxo dos 2 planos no Bot."""
    from aiogram.types import CallbackQuery

    from app.models.payment import Payment
    from app.providers.payment.pushinpay_provider import PushinPayProvider
    from app.services.admin_service import AdminService, pick_target_user
    from app.services.qr_helper import build_pix_qr_data_uri, build_pix_qr_png_bytes
    from app.telegram_bot.handlers import (
        handle_check_pix_callback,
        handle_generate_pix,
        handle_planos,
    )

    # 1. PushinPayProvider.get_payment usa /api/transactions/{id} (plural)
    pp = PushinPayProvider(token="live_token_test")
    captured_urls: list[str] = []

    class FakeHttpClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            captured_urls.append(url)
            req = httpx.Request("GET", url)
            return httpx.Response(200, json={"id": "tx_123", "status": "created", "value": "1990"}, request=req)

    with patch("app.providers.payment.pushinpay_provider.httpx.AsyncClient", return_value=FakeHttpClient()):
        tx = await pp.get_payment("tx_123")
    assert tx["status"] == "created"
    assert captured_urls == ["https://api.pushinpay.com.br/api/transactions/tx_123"]

    # 2. QR Code Helper gera PNG real mesmo quando base64 é stub 1x1
    stub_b64 = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    png_bytes = build_pix_qr_png_bytes("00020126580014BR.GOV.BCB.PIX0136teste", stub_b64)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png_bytes) > 200
    assert build_pix_qr_data_uri("00020126580014BR.GOV.BCB.PIX0136teste", stub_b64).startswith("data:image/png;base64,")

    # 3. /planos no Bot exibe os 2 planos (19,90 e 35,90) + gera imagem QR Code e verifica pagamento
    monkeypatch.setattr(settings, "PUSHINPAY_TOKEN", "pushinpay_token_placeholder_test")
    db_session.__aenter__ = AsyncMock(return_value=db_session)
    db_session.__aexit__ = AsyncMock(return_value=False)

    cb_plan = MagicMock(spec=CallbackQuery)
    cb_plan.from_user = MagicMock(id=777111222, username="tg_teste", first_name="Tester")
    cb_plan.message = MagicMock()
    cb_plan.message.edit_text = AsyncMock()
    cb_plan.message.answer_photo = AsyncMock()
    cb_plan.message.answer = AsyncMock()
    cb_plan.answer = AsyncMock()
    cb_plan.data = "action:planos"

    with patch("app.telegram_bot.handlers.AsyncSessionLocal", return_value=db_session):
        await handle_planos(cb_plan)
        plan_text = cb_plan.message.edit_text.call_args[0][0]
        assert "19.90" in plan_text
        assert "35.90" in plan_text

        cb_plan.data = "action:pay_plan:duo"
        await handle_generate_pix(cb_plan)
        cb_plan.message.answer_photo.assert_awaited_once()
        photo_kwargs = cb_plan.message.answer_photo.call_args[1]
        assert "R$ 35.90" in photo_kwargs["caption"]

        # Clica em Verificar Pagamento (chkpay:<payment_id>)
        pay_row = (
            await db_session.execute(select(Payment).order_by(Payment.created_at.desc()))
        ).scalars().first()
        assert pay_row is not None
        cb_plan.data = f"chkpay:{pay_row.id}"
        await handle_check_pix_callback(cb_plan)
        assert "Pagamento confirmado" in cb_plan.answer.call_args[0][0]

    # 4. Admin prioriza usuário cliente ('owner') ao visualizar login e trocar senha
    t_shared = Tenant(name="Compartilhado", is_active=True)
    db_session.add(t_shared)
    await db_session.flush()
    u_adm = User(tenant_id=t_shared.id, email="adm_s@zap.ai", hashed_password=hash_password("Adm123!"), role="admin", is_active=True)
    u_cli = User(tenant_id=t_shared.id, email="cli_real@zap.ai", hashed_password=hash_password("Cli123!"), role="owner", is_active=True)
    db_session.add_all([u_adm, u_cli])
    await db_session.commit()

    picked = pick_target_user([u_adm, u_cli])
    assert picked is not None and picked.email == "cli_real@zap.ai"

    reset_res = await AdminService(db_session).reset_user_password(t_shared.id, new_password="NovaSenhaCli99")
    assert reset_res is not None
    assert reset_res[0].email == "cli_real@zap.ai"


@pytest.mark.asyncio
async def test_admin_complete_functions_id_sort_csv_manual_pix_and_bot(
    client, db_session, monkeypatch
):
    """Cobre funções operacionais do Admin Web e Bot: IDs, CSV seguro, slot manual, PIX manual, notificação e Eden AI."""
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy import select

    from app.core.security import create_access_token, hash_password
    from app.models.payment import Payment
    from app.models.plan import DEFAULT_PLANS, Plan
    from app.models.tenant import Tenant, User
    from app.services.admin_service import AdminService
    from app.telegram_bot import admin_handlers
    from app.telegram_bot.admin_handlers import (
        AdminCfgCB,
        AdminTenantCB,
        _render_tenants_page,
        handle_admin_settings_cb,
        handle_admin_tenant_action,
    )

    # Garante planos single e duo no banco em memória
    plans_by_code: dict[str, Plan] = {}
    for p_def in DEFAULT_PLANS:
        existing_p = (
            await db_session.execute(select(Plan).where(Plan.code == str(p_def["code"])))
        ).scalar_one_or_none()
        if not existing_p:
            existing_p = Plan(**p_def)
            db_session.add(existing_p)
            await db_session.flush()
        plans_by_code[existing_p.code] = existing_p

    single_plan = plans_by_code["single"]
    duo_plan = plans_by_code["duo"]

    # Tenant admin
    t_admin = Tenant(name="ZapFlow Admin", is_active=True, plan_id=duo_plan.id)
    db_session.add(t_admin)
    await db_session.flush()
    u_admin = User(
        tenant_id=t_admin.id,
        email="root_admin@zapflow.local",
        hashed_password=hash_password("Admin@123456"),
        role="admin",
        is_active=True,
    )
    db_session.add(u_admin)

    # Tenant ativo com nome iniciando em '=' para validar neutralização de CSV injection
    t_active = Tenant(
        id="00000001-aaaa-bbbb-cccc-000000000001",
        name="=cmd|'/C calc'!A0",
        telegram_id=99887766,
        is_active=True,
        plan_id=single_plan.id,
        subscription_active_until=datetime.now(UTC) + timedelta(days=15),
    )
    # Tenant expirado sem telegram_id
    t_expired = Tenant(
        id="00000002-aaaa-bbbb-cccc-000000000002",
        name="Cliente Expirado",
        telegram_id=None,
        is_active=True,
        plan_id=single_plan.id,
        subscription_active_until=datetime.now(UTC) - timedelta(days=3),
    )
    db_session.add_all([t_active, t_expired])
    await db_session.flush()

    u_client = User(
        tenant_id=t_active.id,
        email="cliente_formula@zap.ai",
        hashed_password=hash_password("CliPass123!"),
        role="owner",
        is_active=True,
    )
    db_session.add(u_client)

    pending_pay = Payment(
        tenant_id=t_expired.id,
        plan_id=duo_plan.id,
        external_reference="manual_pix_ref_001",
        amount=35.90,
        status="pending",
    )
    db_session.add(pending_pay)
    await db_session.commit()

    # 1. RBAC: usuário comum não acessa exportação CSV do Admin
    client_tok = create_access_token(
        {"sub": u_client.id, "tenant_id": u_client.tenant_id, "role": "owner"}
    )
    client.cookies.set("access_token", client_tok)
    forbidden_csv = await client.get("/admin/export/tenants.csv")
    assert forbidden_csv.status_code == 403

    # Autentica como admin
    admin_tok = create_access_token(
        {"sub": u_admin.id, "tenant_id": u_admin.tenant_id, "role": "admin"}
    )
    client.cookies.set("access_token", admin_tok)

    # 2. GET /admin?status=act&sort=id: exibe IDs completos e aplica filtro ativo
    res_admin = await client.get("/admin?status=act&sort=id")
    assert res_admin.status_code == 200
    assert t_active.id in res_admin.text
    assert t_expired.id not in res_admin.text
    assert "Aprovar Manual" in res_admin.text

    # 3. GET /admin/export/tenants.csv: inclui IDs e escapa fórmula com aspa simples
    res_csv = await client.get("/admin/export/tenants.csv")
    assert res_csv.status_code == 200
    assert "text/csv" in res_csv.headers.get("content-type", "")
    assert t_active.id in res_csv.text
    assert "'=cmd|'/C calc'!A0" in res_csv.text

    # 4. Criação manual de slot respeita limite do plano
    res_slot1 = await client.post(
        f"/admin/tenant/{t_active.id}/assistant/create",
        data={"bot_name": "Atendente 1"},
    )
    assert res_slot1.status_code == 200
    assert res_slot1.headers.get("hx-refresh") == "true"

    res_slot_blocked = await client.post(
        f"/admin/tenant/{t_active.id}/assistant/create",
        data={"bot_name": "Atendente Extra"},
    )
    assert res_slot_blocked.status_code == 400

    # Upgrade para duo libera 2o slot
    await AdminService(db_session).change_tenant_plan(t_active.id, "duo")
    await db_session.commit()
    res_slot2 = await client.post(
        f"/admin/tenant/{t_active.id}/assistant/create",
        data={"bot_name": "Atendente 2"},
    )
    assert res_slot2.status_code == 200
    assert res_slot2.headers.get("hx-refresh") == "true"

    # 5. Aprovação manual de PIX ativa/estende assinatura do tenant expirado
    res_approve = await client.post(
        f"/admin/payment/{pending_pay.id}/approve-manual",
    )
    assert res_approve.status_code == 200
    assert res_approve.headers.get("hx-refresh") == "true"
    await db_session.refresh(pending_pay)
    await db_session.refresh(t_expired)
    assert pending_pay.status == "approved"
    assert t_expired.has_active_subscription() is True

    # 6. Envio de mensagem no Telegram pelo Admin (mock bot.send_message)
    import sys

    mock_send = AsyncMock()
    fake_bot = MagicMock()
    fake_bot.send_message = mock_send
    monkeypatch.setattr(sys.modules["app.telegram_bot.bot"], "bot", fake_bot)
    monkeypatch.setattr("app.core.config.settings.TELEGRAM_BOT_TOKEN", "999999:UnitTestBotToken")

    res_empty_msg = await client.post(
        f"/admin/tenant/{t_active.id}/notify",
        data={"message": "   "},
    )
    assert res_empty_msg.status_code == 400

    res_no_tg = await client.post(
        f"/admin/tenant/{t_expired.id}/notify",
        data={"message": "Teste sem TG"},
    )
    assert res_no_tg.status_code == 400

    res_ok_msg = await client.post(
        f"/admin/tenant/{t_active.id}/notify",
        data={"message": "Olá <cliente>! Sua conta está ativa."},
    )
    assert res_ok_msg.status_code == 200
    assert mock_send.await_count == 1
    sent_args = mock_send.await_args
    assert sent_args.kwargs.get("chat_id") == 99887766 or (
        sent_args.args and sent_args.args[0] == 99887766
    )

    # 7. Handlers do Admin no Bot Telegram: lista por ID/filtros, troca de plano e tela Eden AI
    from aiogram.types import CallbackQuery, Message
    from sqlalchemy.orm import selectinload

    from app.core.config import settings

    class _SessionCtx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(admin_handlers, "AsyncSessionLocal", lambda: _SessionCtx())

    def _make_callback():
        cb = MagicMock(spec=CallbackQuery)
        cb.from_user = MagicMock(id=settings.ADMIN_TELEGRAM_ID)
        cb.message = MagicMock(spec=Message)
        cb.message.edit_text = AsyncMock()
        cb.answer = AsyncMock()
        return cb

    def _assert_markup_limits(markup) -> None:
        assert markup is not None
        for row in markup.inline_keyboard:
            for btn in row:
                assert len(btn.text) <= 25, f"Botão excede 25 chars: {btn.text!r}"
                if btn.callback_data is not None:
                    assert len(btn.callback_data.encode("utf-8")) <= 64, (
                        f"callback_data > 64 bytes: {btn.callback_data!r}"
                    )

    # Filtro ativos no bot exibe ID completo
    cb_list = _make_callback()
    await _render_tenants_page(cb_list, page=0, flt="act")
    list_text = cb_list.message.edit_text.await_args.args[0]
    list_markup = cb_list.message.edit_text.await_args.kwargs["reply_markup"]
    assert t_active.id in list_text
    _assert_markup_limits(list_markup)

    # Troca de plano no bot via AdminTenantCB(act="pl") alterna duo -> single
    cb_plan = _make_callback()
    fsm_state = MagicMock()
    fsm_state.set_state = AsyncMock()
    fsm_state.clear = AsyncMock()
    await handle_admin_tenant_action(
        cb_plan,
        AdminTenantCB(act="pl", tid=t_active.id, p=0),
        fsm_state,
    )
    t_reloaded = (
        await db_session.execute(
            select(Tenant).options(selectinload(Tenant.plan)).where(Tenant.id == t_active.id)
        )
    ).scalar_one()
    assert t_reloaded.plan is not None and t_reloaded.plan.code == "single"

    # Submenu Eden AI no bot via AdminCfgCB(act="edai")
    cb_eden = _make_callback()
    await handle_admin_settings_cb(
        cb_eden,
        AdminCfgCB(act="edai"),
        fsm_state,
    )
    eden_text = cb_eden.message.edit_text.await_args.args[0]
    eden_markup = cb_eden.message.edit_text.await_args.kwargs["reply_markup"]
    assert "Eden AI" in eden_text
    _assert_markup_limits(eden_markup)


@pytest.mark.asyncio
async def test_bot_back_buttons_across_menu_admin_and_qrcode(db_session, monkeypatch):
    """Garante botões de voltar no menu, no painel Admin e após gerar QR Code PIX (inclusive em mensagem com foto)."""
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.types import CallbackQuery, Message

    from app.core.config import settings
    from app.telegram_bot import admin_handlers, handlers

    class _SessionCtx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(handlers, "AsyncSessionLocal", lambda: _SessionCtx())
    monkeypatch.setattr(admin_handlers, "AsyncSessionLocal", lambda: _SessionCtx())

    # 1. /start para admin inclui atalho Painel Admin
    msg_start = MagicMock(spec=Message)
    msg_start.from_user = MagicMock(id=settings.ADMIN_TELEGRAM_ID, first_name="Admin")
    msg_start.answer = AsyncMock()
    await handlers.handle_start(msg_start)
    start_kb = msg_start.answer.await_args.kwargs["reply_markup"]
    start_cbs = [b.callback_data for row in start_kb.inline_keyboard for b in row if b.callback_data]
    assert "admin:refresh" in start_cbs

    # 2. /admin principal inclui botão de voltar ao Menu Bot
    fsm = MagicMock()
    fsm.clear = AsyncMock()
    msg_admin = MagicMock(spec=Message)
    msg_admin.from_user = MagicMock(id=settings.ADMIN_TELEGRAM_ID, first_name="Admin")
    msg_admin.answer = AsyncMock()
    await admin_handlers.handle_admin(msg_admin, fsm)
    adm_kb = msg_admin.answer.await_args.kwargs["reply_markup"]
    adm_cbs = [b.callback_data for row in adm_kb.inline_keyboard for b in row if b.callback_data]
    assert "action:start_menu" in adm_cbs
    for row in adm_kb.inline_keyboard:
        max_len = 25 if len(row) == 1 else 15
        for btn in row:
            assert len(btn.text) <= max_len

    # 3. Após gerar QR Code PIX, mensagem com foto inclui Verificar Pagamento + Voltar (Planos & Menu)
    monkeypatch.setattr(
        handlers.PaymentService,
        "create_pix_order",
        AsyncMock(
            return_value={
                "payment_id": "pay-back-01",
                "amount": 19.90,
                "plan_name": "Plano 1 Assistente",
                "qr_code": "00020101021226330014br.gov.bcb.pix0111123456789095204000053039865802BR",
                "qr_code_base64": None,
            }
        ),
    )
    cb_pix = MagicMock(spec=CallbackQuery)
    cb_pix.from_user = MagicMock(id=777111, username="cli_qr", first_name="Cli")
    cb_pix.data = "action:pay_plan:single"
    cb_pix.answer = AsyncMock()
    cb_pix.message = MagicMock(spec=Message)
    cb_pix.message.answer_photo = AsyncMock()
    cb_pix.message.answer = AsyncMock()
    await handlers.handle_generate_pix(cb_pix)

    cb_pix.message.answer_photo.assert_awaited_once()
    qr_kb = cb_pix.message.answer_photo.await_args.kwargs["reply_markup"]
    qr_cbs = [b.callback_data for row in qr_kb.inline_keyboard for b in row if b.callback_data]
    assert "chkpay:pay-back-01" in qr_cbs
    assert "action:planos" in qr_cbs
    assert "action:start_menu" in qr_cbs
    for row in qr_kb.inline_keyboard:
        max_len = 25 if len(row) == 1 else 15
        for btn in row:
            assert len(btn.text) <= max_len

    # 4. Clicar em Voltar vindo de mensagem com foto envia o menu sem quebrar edit_text
    cb_back_from_photo = MagicMock(spec=CallbackQuery)
    cb_back_from_photo.from_user = MagicMock(id=777111, first_name="Cli")
    cb_back_from_photo.message = MagicMock(spec=Message)
    cb_back_from_photo.message.photo = [MagicMock()]
    cb_back_from_photo.message.answer = AsyncMock()
    cb_back_from_photo.message.edit_text = AsyncMock()
    cb_back_from_photo.answer = AsyncMock()
    await handlers.handle_back_menu(cb_back_from_photo)
    cb_back_from_photo.message.edit_text.assert_not_awaited()
    cb_back_from_photo.message.answer.assert_awaited_once()


