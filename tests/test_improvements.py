from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token, encrypt_secret
from app.models.assistant import AssistantConfig
from app.models.tenant import Tenant, User
from app.services.payment_service import PaymentService


@pytest.mark.asyncio
async def test_pushinpay_webhook_value_tampering_rejected(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    """
    Invariante de Segurança: Se um webhook malicioso tentar aprovar um pagamento
    enviando um valor inferior ou adulterado (ex: R$ 0,50 em vez de R$ 49,90),
    a aprovação deve ser rejeitada.
    """
    monkeypatch.setattr(settings, "PUSHINPAY_TOKEN", "pushinpay_token_placeholder_test")
    payment_service = PaymentService(db_session)
    order = await payment_service.create_pix_order(
        payer_telegram_id=987654321,
        telegram_username="tamper_attacker",
        payer_email="tamper@attacker.com"
    )

    transaction_id = order["transaction_id"]

    # Tentativa de fraude: enviando 50 centavos em vez de 4990
    tampered_payload = {
        "id": transaction_id,
        "value": 50,
        "status": "paid",
        "end_to_end_id": "E_FRAUD_0001"
    }

    response = await client.post(
        f"/api/v1/webhooks/pushinpay?secret={settings.PUSHINPAY_WEBHOOK_SECRET}",
        json=tampered_payload,
    )
    assert response.status_code == 200
    res_data = response.json()
    # Aprovado deve ser False devido à validação de valor em centavos
    assert res_data.get("approved") is False


def test_assistant_business_hours_overnight_shifts():
    """
    Testa se o cálculo de horário de atendimento suporta turnos noturnos
    que cruzam a meia-noite (ex: 22:00 às 06:00) e respeita o fuso horário.
    """
    config = AssistantConfig(
        tenant_id="tenant_overnight_test",
        business_hours_enabled=True,
        business_hours_start="22:00",
        business_hours_end="06:00"
    )

    tz = ZoneInfo("America/Sao_Paulo")

    # 23:30 (dentro do expediente noturno)
    t_night = datetime(2026, 11, 30, 23, 30, tzinfo=tz)
    assert config.is_within_business_hours(t_night) is True

    # 03:15 da madrugada (dentro do expediente noturno)
    t_dawn = datetime(2026, 11, 30, 3, 15, tzinfo=tz)
    assert config.is_within_business_hours(t_dawn) is True

    # 14:00 da tarde (fora do expediente)
    t_afternoon = datetime(2026, 11, 30, 14, 0, tzinfo=tz)
    assert config.is_within_business_hours(t_afternoon) is False


@pytest.mark.asyncio
async def test_web_assistant_test_prompt_simulator_flow(client: AsyncClient, db_session: AsyncSession):
    """
    Testa o Simulador Sandbox de IA no painel web:
    1. Rejeita se usuário não autenticado.
    2. Alerta amigavelmente se chave de IA não configurada.
    3. Retorna resposta simulada estilo balão de WhatsApp quando a chave estiver configurada.
    """
    # 1. Não autenticado -> 401
    resp_unauth = await client.post("/web/assistant/test-prompt", data={"test_message": "Olá!"})
    assert resp_unauth.status_code == 401

    # Cria Tenant com assinatura ativa e Usuário
    tenant = Tenant(
        name="Tenant Simulator",
        is_active=True,
        subscription_active_until=datetime.now(UTC) + timedelta(days=30),
    )
    db_session.add(tenant)
    await db_session.flush()

    user = User(
        email="sim_user@empresa.com",
        hashed_password="hash_password_test",
        tenant_id=tenant.id,
        role="client",
        is_active=True
    )
    db_session.add(user)

    assistant = AssistantConfig(
        tenant_id=tenant.id,
        bot_name="Bot Simulator",
        waha_session_name="tenant_sim123",
        encrypted_api_key=None  # Sem chave inicialmente
    )
    db_session.add(assistant)
    await db_session.commit()

    token = create_access_token({"sub": user.id, "tenant_id": tenant.id, "role": user.role})
    cookies = {"access_token": token}

    # 2. Usuário autenticado mas sem chave de IA configurada
    resp_no_key = await client.post(
        "/web/assistant/test-prompt",
        data={"test_message": "Qual é o cardápio?"},
        cookies=cookies
    )
    assert resp_no_key.status_code == 200
    assert "Chave de API" in resp_no_key.text

    # 3. Usuário com chave criptografada configurada
    assistant.encrypted_api_key = encrypt_secret("sk-test-ai-key-simulated")
    await db_session.commit()

    with patch("app.providers.llm.openai_provider.OpenAIProvider.generate_response", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = "Nosso cardápio inclui pizzas artesanais e sobremesas especiais!"

        resp_success = await client.post(
            "/web/assistant/test-prompt",
            data={"test_message": "Qual é o cardápio de hoje?"},
            cookies=cookies
        )
        assert resp_success.status_code == 200
        assert "pizzas artesanais" in resp_success.text
        assert "Assistente IA (Simulador)" in resp_success.text
