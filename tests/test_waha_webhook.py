import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.assistant import AssistantConfig
from app.models.tenant import Tenant


def compute_waha_signature(payload_bytes: bytes, secret: str) -> str:
    """Gera a assinatura HMAC-SHA512 esperada pelo WAHA."""
    return hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha512).hexdigest()


@pytest.mark.asyncio
async def test_waha_webhook_rejects_missing_hmac_signature(client: AsyncClient):
    """Critério Crítico: O webhook do WAHA deve rejeitar requisições sem HMAC válido (401)."""
    payload = {"event": "message", "session": "tenant_123", "payload": {}}
    response = await client.post("/api/v1/webhooks/waha", json=payload)
    assert response.status_code == 401
    assert "Assinatura HMAC-SHA512" in response.json().get("detail", "")


@pytest.mark.asyncio
async def test_waha_webhook_rejects_invalid_hmac_signature(client: AsyncClient):
    """Critério Crítico: Rejeita com 401 se o hash HMAC for fraudulento ou incorreto."""
    payload = {"event": "message", "session": "tenant_123", "payload": {}}
    headers = {"X-Waha-Signature": "hash_totalmente_invalido_e_falso"}
    response = await client.post("/api/v1/webhooks/waha", json=payload, headers=headers)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_waha_webhook_accepts_valid_hmac_and_updates_status(client: AsyncClient, db_session: AsyncSession):
    """Aceita requisição com HMAC-SHA512 válido e atualiza status da sessão."""
    tenant = Tenant(name="Tenant WhatsApp", is_active=True)
    db_session.add(tenant)
    await db_session.flush()

    assistant = AssistantConfig(
        tenant_id=tenant.id,
        waha_session_name="tenant_sess_test",
        waha_status="STARTING"
    )
    db_session.add(assistant)
    await db_session.commit()

    event_data = {
        "event": "session.status",
        "session": "tenant_sess_test",
        "payload": {"status": "WORKING", "me": {"id": "5511999998888@c.us"}}
    }
    raw_body = json.dumps(event_data).encode("utf-8")
    valid_signature = compute_waha_signature(raw_body, settings.WAHA_WEBHOOK_SECRET)

    response = await client.post(
        "/api/v1/webhooks/waha",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Waha-Signature": valid_signature}
    )
    assert response.status_code == 200
    res_json = response.json()
    assert res_json.get("waha_status") == "WORKING"


@pytest.mark.asyncio
async def test_waha_webhook_rejects_expired_subscription(client: AsyncClient, db_session: AsyncSession):
    """
    Multi-tenancy Crítico: Verificar a validade da assinatura (active_until > now)
    antes de processar qualquer mensagem do WhatsApp.
    """
    # Cria tenant com assinatura expirada no passado
    past_date = datetime.now(UTC) - timedelta(days=5)
    tenant = Tenant(
        name="Tenant Inadimplente",
        is_active=True,
        subscription_active_until=past_date
    )
    db_session.add(tenant)
    await db_session.flush()

    assistant = AssistantConfig(
        tenant_id=tenant.id,
        waha_session_name="tenant_expired_sess",
        waha_status="WORKING"
    )
    db_session.add(assistant)
    await db_session.commit()

    event_data = {
        "event": "message",
        "session": "tenant_expired_sess",
        "payload": {
            "from": "5511977776666@c.us",
            "body": "Gostaria de agendar uma consulta",
            "fromMe": False
        }
    }
    raw_body = json.dumps(event_data).encode("utf-8")
    valid_signature = compute_waha_signature(raw_body, settings.WAHA_WEBHOOK_SECRET)

    response = await client.post(
        "/api/v1/webhooks/waha",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Waha-Signature": valid_signature}
    )
    assert response.status_code == 200
    res_json = response.json()
    assert res_json.get("status") == "rejected"
    assert res_json.get("reason") == "subscription_expired"
