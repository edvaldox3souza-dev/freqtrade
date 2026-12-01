import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payment import Payment
from app.models.tenant import Tenant, User
from app.services.payment_service import PaymentService


@pytest.mark.asyncio
async def test_pix_order_generation_and_webhook_approval(client: AsyncClient, db_session: AsyncSession):
    """
    Critério Crítico: O fluxo PIX deve ser testado com o sandbox do Mercado Pago,
    gerando o pagamento e confirmando a aprovação via webhook.
    """
    # 1. Cria cobrança PIX para usuário via Telegram ID
    payment_service = PaymentService(db_session)
    order = await payment_service.create_pix_order(
        payer_telegram_id=987654321,
        telegram_username="cliente_teste",
        payer_email="comprador@empresa.com"
    )

    assert "payment_id" in order
    assert "qr_code" in order
    assert order["status"] in ["pending", "created"]
    external_ref = order["external_reference"]

    # 2. Simula o recebimento do webhook do Mercado Pago notificando aprovação
    mp_payment_id = f"mp_sim_{external_ref}"
    webhook_res = await client.post(
        f"/api/v1/webhooks/mercadopago?data.id={mp_payment_id}&type=payment"
    )
    assert webhook_res.status_code == 200

    # 3. Verifica no banco se o pagamento foi marcado como 'approved'
    q_pay = select(Payment).where(Payment.external_reference == external_ref)
    r_pay = await db_session.execute(q_pay)
    payment = r_pay.scalar_one_or_none()

    assert payment is not None
    assert payment.status == "approved"
    assert payment.approved_at is not None

    # 4. Verifica se o Tenant foi ativado e teve a data de assinatura estendida
    q_tenant = select(Tenant).where(Tenant.id == payment.tenant_id)
    r_tenant = await db_session.execute(q_tenant)
    tenant = r_tenant.scalar_one_or_none()

    assert tenant is not None
    assert tenant.has_active_subscription() is True

    # 5. Verifica se as credenciais de acesso ao painel foram geradas
    q_user = select(User).where(User.tenant_id == tenant.id)
    r_user = await db_session.execute(q_user)
    user = r_user.scalar_one_or_none()

    assert user is not None
    assert user.is_active is True
