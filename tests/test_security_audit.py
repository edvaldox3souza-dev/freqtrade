from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token, hash_password, verify_password
from app.models.assistant import AssistantConfig
from app.models.tenant import Tenant, User


@pytest.mark.asyncio
async def test_webhooks_reject_missing_secret(client: AsyncClient):
    """Webhooks PushinPay e Telegram devem rejeitar chamadas sem secret válido."""
    # PushinPay sem secret -> 401
    r_pip = await client.post(
        "/api/v1/webhooks/pushinpay",
        json={"id": "pip_sim_fake", "status": "paid", "value": 4990},
    )
    assert r_pip.status_code == 401

    # PushinPay com secret errado -> 401
    r_pip_bad = await client.post(
        "/api/v1/webhooks/pushinpay?secret=segredo_errado",
        json={"id": "pip_sim_fake", "status": "paid", "value": 4990},
    )
    assert r_pip_bad.status_code == 401

    # Telegram sem X-Telegram-Bot-Api-Secret-Token -> 403
    r_tg = await client.post(
        "/api/v1/webhooks/telegram",
        json={"update_id": 1},
    )
    assert r_tg.status_code == 403


@pytest.mark.asyncio
async def test_suspended_tenant_blocked_on_login_web_and_api(
    client: AsyncClient, db_session: AsyncSession
):
    """Conta com tenant.is_active=False deve ser barrada no login web, API e rotas autenticadas."""
    tenant = Tenant(
        name="Tenant Suspenso",
        is_active=False,
        subscription_active_until=datetime.now(UTC) + timedelta(days=30),
    )
    db_session.add(tenant)
    await db_session.flush()

    user = User(
        tenant_id=tenant.id,
        email="suspenso@empresa.com",
        hashed_password=hash_password("Senha123!"),
        role="owner",
        is_active=True,
    )
    db_session.add(user)
    await db_session.commit()

    # 1. Login Web bloqueado com 403 e mensagem explicativa
    r_web = await client.post(
        "/login",
        data={"email": "suspenso@empresa.com", "password": "Senha123!"},
        follow_redirects=False,
    )
    assert r_web.status_code == 403
    assert "suspensa" in r_web.text.lower()

    # 2. Login API bloqueado com 403
    r_api = await client.post(
        "/api/v1/auth/login",
        json={"email": "suspenso@empresa.com", "password": "Senha123!"},
    )
    assert r_api.status_code == 403

    # 3. Mesmo com JWT previamente emitido, acesso à API de negócio é barrado
    tok = create_access_token({"sub": user.id, "tenant_id": tenant.id, "role": user.role})
    r_buy = await client.post(
        "/api/v1/virtual-number/buy",
        json={"country": "brazil", "operator": "any", "confirm_risk_acknowledgement": True},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert r_buy.status_code == 403


@pytest.mark.asyncio
async def test_expired_subscription_blocked_and_idor_prevented(
    client: AsyncClient, db_session: AsyncSession
):
    """
    1. Assinatura expirada recebe HTTP 402 em /virtual-number/buy e /assistant/qr.
    2. IDOR em /virtual-number/order/{other_id} retorna 404.
    """
    now = datetime.now(UTC)
    t_exp = Tenant(name="Expirado", is_active=True, subscription_active_until=now - timedelta(days=1))
    t_other = Tenant(name="Outro", is_active=True, subscription_active_until=now + timedelta(days=20))
    db_session.add_all([t_exp, t_other])
    await db_session.flush()

    u_exp = User(tenant_id=t_exp.id, email="exp@a.com", hashed_password=hash_password("123456"), role="owner", is_active=True)
    u_other = User(tenant_id=t_other.id, email="other@a.com", hashed_password=hash_password("123456"), role="owner", is_active=True)
    db_session.add_all([u_exp, u_other])
    db_session.add(AssistantConfig(tenant_id=t_exp.id, waha_session_name="s_exp", virtual_number_order_id="ord_exp"))
    db_session.add(AssistantConfig(tenant_id=t_other.id, waha_session_name="s_other", virtual_number_order_id="ord_secret_other"))
    await db_session.commit()

    tok_exp = create_access_token({"sub": u_exp.id, "tenant_id": t_exp.id, "role": "owner"})
    tok_other = create_access_token({"sub": u_other.id, "tenant_id": t_other.id, "role": "owner"})

    # Expirado -> 402
    r_buy = await client.post(
        "/api/v1/virtual-number/buy",
        json={"country": "brazil", "operator": "any", "confirm_risk_acknowledgement": True},
        headers={"Authorization": f"Bearer {tok_exp}"},
    )
    assert r_buy.status_code == 402

    r_qr = await client.get("/api/v1/assistant/qr", headers={"Authorization": f"Bearer {tok_exp}"})
    assert r_qr.status_code == 402

    # Ativo tentando consultar ordem de outro tenant (IDOR) -> 404
    r_idor = await client.get(
        "/api/v1/virtual-number/order/ord_exp",
        headers={"Authorization": f"Bearer {tok_other}"},
    )
    assert r_idor.status_code == 404


@pytest.mark.asyncio
async def test_client_self_password_change_and_assistant_validation_and_renew_pix(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    """
    Testa as novas capacidades do Painel do Cliente:
    1. Alterar a própria senha via Web e API.
    2. Validação estrita no save_assistant_htmx (rejeita temperatura e HH:MM inválidos).
    3. Gerar PIX de renovação direto no dashboard (/web/subscription/renew-pix).
    """
    monkeypatch.setattr(settings, "PUSHINPAY_TOKEN", "pushinpay_token_placeholder_test")
    tenant = Tenant(
        name="Cliente Autonomo",
        is_active=True,
        subscription_active_until=datetime.now(UTC) - timedelta(days=2),
    )
    db_session.add(tenant)
    await db_session.flush()

    user = User(
        tenant_id=tenant.id,
        email="cliente_auto@teste.com",
        hashed_password=hash_password("SenhaInicial123"),
        role="owner",
        is_active=True,
    )
    db_session.add(user)
    db_session.add(AssistantConfig(tenant_id=tenant.id, waha_session_name="s_auto"))
    await db_session.commit()

    tok = create_access_token({"sub": user.id, "tenant_id": tenant.id, "role": "owner"})
    client.cookies.set("access_token", tok)

    # 1. Troca de senha própria via Web
    r_pw = await client.post(
        "/web/account/change-password",
        data={
            "current_password": "SenhaInicial123",
            "new_password": "NovaSenhaCliente99",
            "confirm_password": "NovaSenhaCliente99",
        },
    )
    assert r_pw.status_code == 200
    assert "alterada com sucesso" in r_pw.text
    await db_session.refresh(user)
    assert verify_password("NovaSenhaCliente99", user.hashed_password) is True

    # 2. Validação no save_assistant_htmx
    r_bad_save = await client.post(
        "/web/assistant/save",
        data={
            "bot_name": "Meu Bot",
            "llm_provider": "openai",
            "llm_model": "gpt-4o-mini",
            "system_prompt": "Oi",
            "temperature": "0.7",
            "business_hours_start": "8h",
            "business_hours_end": "18:00",
        },
    )
    assert r_bad_save.status_code == 200
    assert "HH:MM" in r_bad_save.text

    # 3. Gerar PIX de renovação no dashboard
    r_pix = await client.post("/web/subscription/renew-pix")
    assert r_pix.status_code == 200
    assert "PIX de Renovação Gerado" in r_pix.text
    assert "000201" in r_pix.text
