from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import CallbackQuery, Message
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token, hash_password, verify_password
from app.models.assistant import AssistantConfig
from app.models.payment import Payment
from app.models.tenant import Tenant, User
from app.services.admin_service import AdminService
from app.services.payment_service import PaymentService
from app.services.settings_service import load_runtime_settings, save_pricing_settings
from app.telegram_bot.admin_handlers import (
    AdminCfgCB,
    AdminPageCB,
    AdminPayCB,
    AdminTenantCB,
    handle_admin,
    handle_admin_health,
    q,
)


def test_callback_data_size_under_64_bytes():
    """Invariante Telegram API: nenhum CallbackData com UUID completo pode exceder 64 bytes."""
    sample_uuid = "550e8400-e29b-41d4-a716-446655440000"
    samples = [
        AdminPageCB(sec="p", flt="w", p=99).pack(),
        AdminTenantCB(act="xc", tid=sample_uuid, p=99).pack(),
        AdminPayCB(act="chk", pid=sample_uuid, flt="w", p=99).pack(),
        AdminCfgCB(act="dp", val=-10).pack(),
    ]
    for packed in samples:
        assert len(packed.encode("utf-8")) <= 64


def test_html_sanitization_escapes_dangerous_chars():
    """Garante que nomes maliciosos com <, > e & sejam escapados para ParseMode.HTML."""
    raw = 'Loja <script>alert("x")</script> & Cia'
    escaped = q(raw)
    assert "<script>" not in escaped
    assert "&lt;script&gt;" in escaped
    assert "&amp;" in escaped


@pytest.mark.asyncio
async def test_saas_settings_persistence_in_db(db_session: AsyncSession):
    """Testa se preço e dias são persistidos no banco e sobrevivem a reset de runtime."""
    orig_price = settings.SUBSCRIPTION_PRICE_BRL
    orig_days = settings.SUBSCRIPTION_DAYS
    try:
        await save_pricing_settings(db_session, price_brl=79.90, days=45)
        assert settings.SUBSCRIPTION_PRICE_BRL == 79.90
        assert settings.SUBSCRIPTION_DAYS == 45

        # Simula reinicialização resetando memória
        settings.SUBSCRIPTION_PRICE_BRL = 10.0
        settings.SUBSCRIPTION_DAYS = 1

        loaded_price, loaded_days = await load_runtime_settings(db_session)
        assert loaded_price == 79.90
        assert loaded_days == 45
    finally:
        settings.SUBSCRIPTION_PRICE_BRL = orig_price
        settings.SUBSCRIPTION_DAYS = orig_days


@pytest.mark.asyncio
async def test_admin_service_aggregations_search_and_actions(db_session: AsyncSession):
    """Testa queries agregadas, busca, paginação e ações de extensão/suspensão no AdminService."""
    now = datetime.now(UTC)

    t_active = Tenant(
        name="Empresa Ativa <Alpha>",
        telegram_id=1001,
        telegram_username="alpha_bot",
        is_active=True,
        subscription_active_until=now + timedelta(days=20),
    )
    t_expired = Tenant(
        name="Empresa Expirada",
        telegram_id=1002,
        telegram_username="expirada",
        is_active=True,
        subscription_active_until=now - timedelta(days=5),
    )
    t_suspended = Tenant(
        name="Empresa Suspensa",
        telegram_id=1003,
        is_active=False,
        subscription_active_until=now + timedelta(days=10),
    )
    db_session.add_all([t_active, t_expired, t_suspended])
    await db_session.flush()

    db_session.add(
        User(
            tenant_id=t_active.id,
            email="alpha@empresa.com",
            hashed_password="hash",
            role="owner",
            is_active=True,
        )
    )
    db_session.add(
        AssistantConfig(
            tenant_id=t_active.id,
            waha_session_name="tenant_alpha",
            waha_status="WORKING",
        )
    )
    db_session.add_all([
        Payment(
            tenant_id=t_active.id,
            amount=49.90,
            status="approved",
            external_reference="ref_1",
            approved_at=now,
        ),
        Payment(
            tenant_id=t_expired.id,
            amount=49.90,
            status="created",
            external_reference="ref_2",
        ),
    ])
    await db_session.commit()

    svc = AdminService(db_session)
    metrics = await svc.get_dashboard_metrics()
    assert metrics["total_tenants"] == 3
    assert metrics["active_subs"] == 1
    assert metrics["expired_subs"] == 1
    assert metrics["suspended_tenants"] == 1
    assert metrics["paid_total"] == 1
    assert metrics["pending_count"] == 1
    assert metrics["total_revenue"] == pytest.approx(49.90)
    assert metrics["conversion_rate"] == 50.0
    assert metrics["waha_working"] == 1

    # Busca por email e username
    found_email = await svc.search_tenants("alpha@empresa.com")
    assert len(found_email) == 1
    assert found_email[0].id == t_active.id

    found_id = await svc.search_tenants("1002")
    assert len(found_id) == 1
    assert found_id[0].id == t_expired.id

    # Extensão de assinatura e alternância ativo/suspenso
    extended = await svc.extend_tenant_subscription(t_expired.id, days=30)
    assert extended is not None
    assert extended.has_active_subscription() is True

    toggled = await svc.toggle_tenant_active(t_active.id)
    assert toggled is not None
    assert toggled.is_active is False


@pytest.mark.asyncio
async def test_admin_telegram_bot_handler_rbac_and_button_lengths(db_session: AsyncSession):
    """Testa RBAC do /admin no bot e verifica limite <= 25 chars em todos os botões."""
    non_admin_msg = MagicMock()
    non_admin_msg.from_user = MagicMock(id=999999999)
    non_admin_msg.answer = AsyncMock()
    state = MagicMock()
    state.clear = AsyncMock()

    await handle_admin(non_admin_msg, state)
    non_admin_msg.answer.assert_awaited_once()
    assert "Acesso Negado" in non_admin_msg.answer.call_args.args[0]

    # Agora como administrador real
    admin_msg = MagicMock()
    admin_msg.from_user = MagicMock(id=settings.ADMIN_TELEGRAM_ID)
    admin_msg.answer = AsyncMock()

    with patch("app.telegram_bot.admin_handlers.AsyncSessionLocal", return_value=db_session):
        # Context manager mock para usar db_session diretamente sem fechá-la
        db_session.__aenter__ = AsyncMock(return_value=db_session)
        db_session.__aexit__ = AsyncMock(return_value=False)
        await handle_admin(admin_msg, state)

    admin_msg.answer.assert_awaited_once()
    text_sent = admin_msg.answer.call_args.args[0]
    kb = admin_msg.answer.call_args.kwargs["reply_markup"]

    assert "Painel Admin" in text_sent
    for row in kb.inline_keyboard:
        max_len = 25 if len(row) == 1 else 15
        for btn in row:
            assert len(btn.text) <= max_len, f"Botão '{btn.text}' excede {max_len} chars"


@pytest.mark.asyncio
async def test_admin_health_handler_in_bot():
    """Testa o callback admin:health e checagem de limites de botões."""
    cb = MagicMock(spec=CallbackQuery)
    cb.from_user = MagicMock(id=settings.ADMIN_TELEGRAM_ID)
    cb.data = "admin:health"
    cb.message = MagicMock(spec=Message)
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()

    await handle_admin_health(cb, bot_supervisor=None)
    cb.message.edit_text.assert_awaited_once()
    text_sent = cb.message.edit_text.call_args.args[0]
    kb = cb.message.edit_text.call_args.kwargs["reply_markup"]
    assert "Saúde da Infraestrutura" in text_sent
    for row in kb.inline_keyboard:
        for btn in row:
            assert len(btn.text) <= 15


@pytest.mark.asyncio
async def test_payment_approval_notifies_admin(db_session: AsyncSession):
    """Garante que PaymentService envia notificação para ADMIN_TELEGRAM_ID após venda aprovada."""
    svc = PaymentService(db_session)
    tenant = Tenant(name="Cliente <VIP> & Co", telegram_id=777888, telegram_username="vip_user")
    db_session.add(tenant)
    await db_session.flush()

    payment = Payment(
        tenant_id=tenant.id,
        amount=49.90,
        status="pending",
        external_reference="sub_notify_admin_test",
        payer_email="vip@co.com",
    )
    db_session.add(payment)
    await db_session.commit()

    orig_token = settings.TELEGRAM_BOT_TOKEN
    settings.TELEGRAM_BOT_TOKEN = "9099917938:AATestFakeButNotPrefix"
    try:
        with patch("app.telegram_bot.bot.bot.send_message", new_callable=AsyncMock) as mock_send:
            await svc._notify_admin_payment_approved(
                payment=payment,
                tenant=tenant,
                user_email="vip@co.com",
                is_new_customer=True,
            )
            mock_send.assert_awaited_once()
            kwargs = mock_send.call_args.kwargs
            assert kwargs["chat_id"] == settings.ADMIN_TELEGRAM_ID
            assert "Venda PIX Confirmada" in kwargs["text"]
            assert "&lt;VIP&gt; &amp; Co" in kwargs["text"]
    finally:
        settings.TELEGRAM_BOT_TOKEN = orig_token


@pytest.mark.asyncio
async def test_admin_service_credentials_creation_and_safe_deletion(db_session: AsyncSession):
    """Testa criação manual, alteração de email, reset de senha e proteção contra excluir admin."""
    svc = AdminService(db_session)

    # 1. Criar cliente + acesso web + assistente
    tenant, user, plain_pw, err = await svc.create_tenant_with_user(
        name="Loja Nova",
        email="novo@lojanova.com",
        days=45,
        telegram_id=55443322,
    )
    assert err is None
    assert tenant is not None and user is not None
    assert verify_password(plain_pw, user.hashed_password) is True

    # Rejeita email duplicado
    t2, _, _, err_dup = await svc.create_tenant_with_user(
        name="Outra",
        email="novo@lojanova.com",
        days=30,
    )
    assert t2 is None and err_dup is not None

    # 2. Redefinir senha manual
    res_pw = await svc.reset_user_password(tenant.id, new_password="NovaSenhaSegura!23")
    assert res_pw is not None
    u_updated, pw_returned = res_pw
    assert pw_returned == "NovaSenhaSegura!23"
    assert verify_password("NovaSenhaSegura!23", u_updated.hashed_password) is True

    # 3. Alterar email
    u_email, email_err = await svc.update_user_email(tenant.id, "suporte@lojanova.com")
    assert email_err is None
    assert u_email is not None and u_email.email == "suporte@lojanova.com"

    # 4. Proteção contra excluir admin master
    admin_tenant = Tenant(name="Master Admin", telegram_id=settings.ADMIN_TELEGRAM_ID, is_active=True)
    db_session.add(admin_tenant)
    await db_session.flush()
    db_session.add(
        User(
            tenant_id=admin_tenant.id,
            email="master_guard@zapflow.ai",
            hashed_password=hash_password("Admin123!"),
            role="admin",
            is_active=True,
        )
    )
    await db_session.commit()

    ok_del_admin, del_err = await svc.delete_tenant(admin_tenant.id)
    assert ok_del_admin is False
    assert del_err is not None

    # Exclui cliente comum com sucesso
    ok_del_client, client_err = await svc.delete_tenant(tenant.id)
    assert ok_del_client is True
    assert client_err is None


@pytest.mark.asyncio
async def test_web_admin_full_client_management_and_impersonation(
    client: AsyncClient, db_session: AsyncSession
):
    """
    Testa fluxo Web Completo do Superadmin:
    1. Criar cliente via POST /admin/tenant/create
    2. Acessar ficha GET /admin/tenant/{id}
    3. Redefinir senha via POST /admin/tenant/{id}/reset-password
    4. Entrar como cliente via POST /admin/tenant/{id}/impersonate (Impersonate)
    5. Ver banner no /dashboard e retornar via GET /admin/impersonate/exit
    """
    admin_tenant = Tenant(name="Admin Root", is_active=True)
    db_session.add(admin_tenant)
    await db_session.flush()
    admin_user = User(
        tenant_id=admin_tenant.id,
        email="root_admin@zapflow.ai",
        hashed_password=hash_password("RootPass123!"),
        role="admin",
        is_active=True,
    )
    db_session.add(admin_user)

    client_tenant = Tenant(name="Cliente Suporte", is_active=True)
    db_session.add(client_tenant)
    await db_session.flush()
    client_user = User(
        tenant_id=client_tenant.id,
        email="cliente_suporte@teste.com",
        hashed_password=hash_password("OldPass123!"),
        role="owner",
        is_active=True,
    )
    db_session.add(client_user)
    db_session.add(
        AssistantConfig(
            tenant_id=client_tenant.id,
            bot_name="Bot Suporte",
            waha_session_name="tenant_suporte_test",
        )
    )
    await db_session.commit()

    admin_jwt = create_access_token(
        {"sub": admin_user.id, "tenant_id": admin_tenant.id, "role": "admin"}
    )
    client.cookies.set("access_token", admin_jwt)

    # 1. Ficha detalhada
    r_detail = await client.get(f"/admin/tenant/{client_tenant.id}")
    assert r_detail.status_code == 200
    assert "cliente_suporte@teste.com" in r_detail.text
    assert "Login &amp; Senha" in r_detail.text or "Login & Senha" in r_detail.text

    # 2. Reset de senha pelo painel web
    r_pw = await client.post(
        f"/admin/tenant/{client_tenant.id}/reset-password",
        data={"new_password": "SenhaSuporte2026"},
    )
    assert r_pw.status_code == 200
    assert "SenhaSuporte2026" in r_pw.text

    # 3. Criar novo cliente via web
    r_create = await client.post(
        "/admin/tenant/create",
        data={"name": "Cliente Manual Web", "email": "manual@web.com", "days": "30"},
    )
    assert r_create.status_code == 200
    assert "manual@web.com" in r_create.text

    # 4. Impersonate (entrar como o cliente)
    r_imp = await client.post(
        f"/admin/tenant/{client_tenant.id}/impersonate",
        follow_redirects=False,
    )
    assert r_imp.status_code == 302
    assert r_imp.headers["location"] == "/dashboard"

    r_dash = await client.get("/dashboard")
    assert r_dash.status_code == 200
    assert "Modo Suporte Admin" in r_dash.text
    assert "cliente_suporte@teste.com" in r_dash.text

    # 5. Sair do impersonate e voltar ao /admin
    r_exit = await client.get("/admin/impersonate/exit", follow_redirects=False)
    assert r_exit.status_code == 302
    assert r_exit.headers["location"] == "/admin"

    r_back_admin = await client.get("/admin")
    assert r_back_admin.status_code == 200
    assert "Painel Administrativo Master" in r_back_admin.text


@pytest.mark.asyncio
async def test_advanced_settings_encrypts_secrets_and_loads_runtime(db_session: AsyncSession):
    """Garante criptografia Fernet no banco, mascaramento e troca dinâmica de gateway."""
    from sqlalchemy import select

    from app.models.settings import SaaSSetting
    from app.providers.payment import MercadoPagoProvider, PushinPayProvider, get_payment_provider
    from app.services.settings_service import (
        KEY_PUSHINPAY_TOKEN,
        get_masked_admin_settings,
        save_gateway_settings,
        save_integrations_settings,
        save_system_runtime_settings,
    )

    snapshot = {
        "PAYMENT_GATEWAY": settings.PAYMENT_GATEWAY,
        "PUSHINPAY_API_URL": settings.PUSHINPAY_API_URL,
        "PUSHINPAY_TOKEN": settings.PUSHINPAY_TOKEN,
        "PUSHINPAY_WEBHOOK_SECRET": settings.PUSHINPAY_WEBHOOK_SECRET,
        "MERCADO_PAGO_ACCESS_TOKEN": settings.MERCADO_PAGO_ACCESS_TOKEN,
        "MERCADO_PAGO_WEBHOOK_SECRET": settings.MERCADO_PAGO_WEBHOOK_SECRET,
        "WAHA_API_URL": settings.WAHA_API_URL,
        "WAHA_API_KEY": settings.WAHA_API_KEY,
        "FIVESIM_API_KEY": settings.FIVESIM_API_KEY,
        "FIVESIM_COUNTRY": settings.FIVESIM_COUNTRY,
        "FIVESIM_OPERATOR": settings.FIVESIM_OPERATOR,
        "BASE_PUBLIC_URL": settings.BASE_PUBLIC_URL,
        "KEEPALIVE_ENABLED": settings.KEEPALIVE_ENABLED,
        "KEEPALIVE_INTERVAL_SECONDS": settings.KEEPALIVE_INTERVAL_SECONDS,
        "KEEPALIVE_PING_PUBLIC_URL": settings.KEEPALIVE_PING_PUBLIC_URL,
    }
    try:
        raw_pp_token = "pp_live_secret_token_987654321"
        raw_mp_token = "APP_USR-9999999999-live-mp-token"
        await save_gateway_settings(
            db_session,
            payment_gateway="mercadopago",
            pushinpay_api_url="https://api.pushinpay.com.br/",
            pushinpay_token=raw_pp_token,
            pushinpay_webhook_secret="pp_wh_sec_abc123",
            mercado_pago_access_token=raw_mp_token,
            mercado_pago_webhook_secret="mp_wh_sec_xyz",
        )
        assert isinstance(get_payment_provider(), MercadoPagoProvider)
        assert settings.PUSHINPAY_API_URL == "https://api.pushinpay.com.br"

        # Verifica que o token salvo em saas_settings NÃO está em texto puro
        row = (
            await db_session.execute(select(SaaSSetting).where(SaaSSetting.key == KEY_PUSHINPAY_TOKEN))
        ).scalar_one()
        assert row.value != raw_pp_token
        assert row.value.startswith("gAAAAA")

        # Submeter string vazia preserva o token existente
        masked = await save_gateway_settings(
            db_session,
            payment_gateway="pushinpay",
            pushinpay_token="",
        )
        assert settings.PUSHINPAY_TOKEN == raw_pp_token
        assert isinstance(get_payment_provider(), PushinPayProvider)
        assert raw_pp_token not in masked["pushinpay_token_masked"]
        assert raw_mp_token not in masked["mercado_pago_token_masked"]
        assert masked["pushinpay_sandbox"] is False
        assert masked["mercado_pago_sandbox"] is False

        await save_integrations_settings(
            db_session,
            waha_api_url="http://waha.internal:3000/",
            waha_api_key="waha_super_key_1234",
            fivesim_country="usa",
            fivesim_operator="any",
        )
        await save_system_runtime_settings(
            db_session,
            base_public_url="https://zapflow.example.com/",
            keepalive_enabled=False,
            keepalive_interval_seconds=240,
            keepalive_ping_public_url=False,
        )

        # Simula restart limpando variáveis em memória e recarregando do banco
        settings.PAYMENT_GATEWAY = "mercadopago"
        settings.PUSHINPAY_TOKEN = "wiped"
        settings.WAHA_API_URL = "http://wiped:1"
        settings.BASE_PUBLIC_URL = "http://wiped"
        settings.KEEPALIVE_INTERVAL_SECONDS = 99

        await load_runtime_settings(db_session)
        assert settings.PAYMENT_GATEWAY == "pushinpay"
        assert settings.PUSHINPAY_TOKEN == raw_pp_token
        assert settings.MERCADO_PAGO_ACCESS_TOKEN == raw_mp_token
        assert settings.WAHA_API_URL == "http://waha.internal:3000"
        assert settings.FIVESIM_COUNTRY == "usa"
        assert settings.BASE_PUBLIC_URL == "https://zapflow.example.com"
        assert settings.KEEPALIVE_ENABLED is False
        assert settings.KEEPALIVE_INTERVAL_SECONDS == 240
        assert "pushinpay_token_masked" in get_masked_admin_settings()
    finally:
        for k, v in snapshot.items():
            setattr(settings, k, v)


@pytest.mark.asyncio
async def test_web_admin_settings_endpoints_and_masking(client: AsyncClient, db_session: AsyncSession):
    """Valida RBAC, persistência via POST e não vazamento de segredos no HTML /admin."""
    snapshot = {
        "PAYMENT_GATEWAY": settings.PAYMENT_GATEWAY,
        "PUSHINPAY_TOKEN": settings.PUSHINPAY_TOKEN,
        "MERCADO_PAGO_ACCESS_TOKEN": settings.MERCADO_PAGO_ACCESS_TOKEN,
        "WAHA_API_URL": settings.WAHA_API_URL,
        "FIVESIM_COUNTRY": settings.FIVESIM_COUNTRY,
        "BASE_PUBLIC_URL": settings.BASE_PUBLIC_URL,
        "KEEPALIVE_ENABLED": settings.KEEPALIVE_ENABLED,
        "KEEPALIVE_INTERVAL_SECONDS": settings.KEEPALIVE_INTERVAL_SECONDS,
    }
    try:
        t_adm = Tenant(name="Master", is_active=True)
        t_cli = Tenant(name="Cliente", is_active=True)
        db_session.add_all([t_adm, t_cli])
        await db_session.flush()

        u_adm = User(tenant_id=t_adm.id, email="adm_cfg@teste.com", hashed_password=hash_password("AdminCfg1!"), role="admin", is_active=True)
        u_cli = User(tenant_id=t_cli.id, email="cli_cfg@teste.com", hashed_password=hash_password("CliCfg1!"), role="owner", is_active=True)
        db_session.add_all([u_adm, u_cli])
        await db_session.commit()

        # 1. Cliente comum recebe 403 nos novos endpoints de config
        client.cookies.set("access_token", create_access_token({"sub": u_cli.id, "tenant_id": t_cli.id, "role": "owner"}))
        r_forbid = await client.post("/admin/settings/gateway", data={"payment_gateway": "mercadopago"})
        assert r_forbid.status_code == 403

        # 2. Admin salva gateway + token secreto
        client.cookies.set("access_token", create_access_token({"sub": u_adm.id, "tenant_id": t_adm.id, "role": "admin"}))
        secret_tok = "APP_USR-SECRET-DO-NOT-LEAK-IN-HTML"
        r_gw = await client.post(
            "/admin/settings/gateway",
            data={
                "payment_gateway": "mercadopago",
                "mercado_pago_access_token": secret_tok,
            },
        )
        assert r_gw.status_code == 200
        assert "Mercado Pago" in r_gw.text
        assert settings.PAYMENT_GATEWAY == "mercadopago"
        assert settings.MERCADO_PAGO_ACCESS_TOKEN == secret_tok

        # 3. GET /admin renderiza o painel sem vazar o token real no HTML
        r_page = await client.get("/admin")
        assert r_page.status_code == 200
        assert "Gateway de Pagamento PIX" in r_page.text
        assert secret_tok not in r_page.text
        assert "APP_••••HTML" in r_page.text

        # 4. Validação de URL inválida em /admin/settings/integrations
        r_bad_int = await client.post("/admin/settings/integrations", data={"waha_api_url": "ftp://invalid"})
        assert r_bad_int.status_code == 400

        r_ok_int = await client.post(
            "/admin/settings/integrations",
            data={"waha_api_url": "http://127.0.0.1:3005", "fivesim_country": "portugal", "fivesim_operator": "any"},
        )
        assert r_ok_int.status_code == 200
        assert settings.WAHA_API_URL == "http://127.0.0.1:3005"
        assert settings.FIVESIM_COUNTRY == "portugal"

        # 5. Sistema / Keep-Alive (desativado no teste para não deixar task em aberto)
        r_sys = await client.post(
            "/admin/settings/system",
            data={
                "base_public_url": "https://painel.teste.com",
                "admin_telegram_id": str(settings.ADMIN_TELEGRAM_ID),
                "keepalive_interval_seconds": "120",
            },
        )
        assert r_sys.status_code == 200
        assert "Pausado" in r_sys.text
        assert settings.BASE_PUBLIC_URL == "https://painel.teste.com"
        assert settings.KEEPALIVE_INTERVAL_SECONDS == 120
    finally:
        for k, v in snapshot.items():
            setattr(settings, k, v)


@pytest.mark.asyncio
async def test_admin_bot_gateway_and_system_callbacks(db_session: AsyncSession):
    """Testa callbacks de configuração avançada do Bot Admin, tamanho de botões e <= 64 bytes."""
    from app.telegram_bot.admin_handlers import handle_admin_settings_cb

    snapshot = {
        "PAYMENT_GATEWAY": settings.PAYMENT_GATEWAY,
        "SUBSCRIPTION_PRICE_BRL": settings.SUBSCRIPTION_PRICE_BRL,
        "SUBSCRIPTION_DAYS": settings.SUBSCRIPTION_DAYS,
    }
    try:
        # Garante <= 64 bytes para todas as novas ações AdminCfgCB
        for act in ("v", "dp", "dd", "ep", "ed", "gw", "sgw", "eppt", "epps", "empt", "emps", "tpix", "int", "ewu", "ewk", "efk", "sys", "ka_t", "ka_i", "eburl"):
            assert len(AdminCfgCB(act=act, val=300).pack().encode("utf-8")) <= 64

        cb = MagicMock(spec=CallbackQuery)
        cb.from_user = MagicMock(id=settings.ADMIN_TELEGRAM_ID)
        cb.message = MagicMock()
        cb.message.edit_text = AsyncMock()
        cb.answer = AsyncMock()
        state = MagicMock()
        state.clear = AsyncMock()
        state.set_state = AsyncMock()

        db_session.__aenter__ = AsyncMock(return_value=db_session)
        db_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.telegram_bot.admin_handlers.AsyncSessionLocal", return_value=db_session):
            await handle_admin_settings_cb(cb, AdminCfgCB(act="sgw", val=1), state)
            assert settings.PAYMENT_GATEWAY == "mercadopago"
            text_gw, kwargs_gw = cb.message.edit_text.call_args[0][0], cb.message.edit_text.call_args[1]
            assert "Configuração do Gateway PIX" in text_gw
            assert "Mercado Pago PIX" in text_gw
            for row in kwargs_gw["reply_markup"].inline_keyboard:
                for btn in row:
                    assert len(btn.text) <= 25

            await handle_admin_settings_cb(cb, AdminCfgCB(act="int"), state)
            text_int, kwargs_int = cb.message.edit_text.call_args[0][0], cb.message.edit_text.call_args[1]
            assert "Integrações WAHA" in text_int
            for row in kwargs_int["reply_markup"].inline_keyboard:
                for btn in row:
                    assert len(btn.text) <= 25

            await handle_admin_settings_cb(cb, AdminCfgCB(act="sys"), state)
            text_sys, kwargs_sys = cb.message.edit_text.call_args[0][0], cb.message.edit_text.call_args[1]
            assert "Sistema, URL" in text_sys
            for row in kwargs_sys["reply_markup"].inline_keyboard:
                for btn in row:
                    assert len(btn.text) <= 25
    finally:
        for k, v in snapshot.items():
            setattr(settings, k, v)
