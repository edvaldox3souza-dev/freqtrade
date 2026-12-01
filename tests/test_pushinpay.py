import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.payment import Payment
from app.models.tenant import Tenant, User
from app.providers.payment.pushinpay_provider import PushinPayProvider
from app.services.payment_service import PaymentService


@pytest.mark.asyncio
async def test_pushinpay_provider_cents_conversion_and_mock():
    """Testa se o PushinPayProvider converte corretamente reais em centavos inteiros."""
    provider = PushinPayProvider(token="pushinpay_token_placeholder_test")
    res = await provider.create_pix_payment(
        amount=49.90,
        description="Assinatura Pro",
        payer_email="cliente@exemplo.com",
        external_reference="ref_test_123"
    )

    assert "id" in res
    assert "qr_code" in res
    assert res["status"] == "created"
    # R$ 49.90 deve ser 4990 centavos
    assert res["value"] == 4990


@pytest.mark.asyncio
async def test_pushinpay_pix_order_generation_and_webhook_approval(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    """
    Testa o fluxo completo da PushinPay:
    1. Geração de PIX pelo PaymentService
    2. Recebimento da notificação do webhook da PushinPay (autenticado via secret)
    3. Confirmação e ativação da assinatura do tenant
    4. Criação de credenciais de acesso
    5. Idempotência em notificações repetidas
    """
    monkeypatch.setattr(settings, "PUSHINPAY_TOKEN", "pushinpay_token_placeholder_test")
    payment_service = PaymentService(db_session)
    order = await payment_service.create_pix_order(
        payer_telegram_id=1122334455,
        telegram_username="pushinpay_user",
        payer_email="pagador_pushinpay@empresa.com"
    )

    assert "payment_id" in order
    assert "qr_code" in order
    assert order["amount"] == 49.90
    transaction_id = order["transaction_id"]

    # Simula webhook oficial enviado pela PushinPay
    webhook_payload = {
        "id": transaction_id,
        "value": 4990,
        "status": "paid",
        "end_to_end_id": "E12345678202611300000abcpushin123",
        "payer_name": "Cliente PushinPay",
        "payer_national_registration": "123.456.789-00"
    }
    webhook_url = f"/api/v1/webhooks/pushinpay?secret={settings.PUSHINPAY_WEBHOOK_SECRET}"

    # 1º disparo do webhook
    response = await client.post(webhook_url, json=webhook_payload)
    assert response.status_code == 200
    res_data = response.json()
    assert res_data.get("status") == "success"
    assert res_data.get("approved") is True

    # 2º disparo do webhook (Teste de Idempotência)
    response_repeat = await client.post(webhook_url, json=webhook_payload)
    assert response_repeat.status_code == 200
    assert response_repeat.json().get("approved") is True

    # Verifica persistência no banco de dados
    q_pay = select(Payment).where(Payment.id == order["payment_id"])
    r_pay = await db_session.execute(q_pay)
    payment = r_pay.scalar_one_or_none()

    assert payment is not None
    assert payment.status == "approved"
    assert payment.approved_at is not None

    # Verifica tenant ativo com assinatura estendida
    q_tenant = select(Tenant).where(Tenant.id == payment.tenant_id)
    r_tenant = await db_session.execute(q_tenant)
    tenant = r_tenant.scalar_one_or_none()

    assert tenant is not None
    assert tenant.has_active_subscription() is True

    # Verifica credenciais de usuário criadas
    q_user = select(User).where(User.tenant_id == tenant.id)
    r_user = await db_session.execute(q_user)
    user = r_user.scalar_one_or_none()

    assert user is not None
    assert user.is_active is True
