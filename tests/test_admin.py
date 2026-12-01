import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.core.security import create_access_token, hash_password
from app.models.tenant import Tenant, User


@pytest.mark.asyncio
async def test_admin_requires_authentication(client: AsyncClient):
    """Acesso ao painel admin sem login deve redirecionar para /login."""
    response = await client.get("/admin", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_admin_rejects_regular_user(client: AsyncClient, db_session):
    """Usuário regular (não-admin) é redirecionado para o dashboard."""
    tenant = Tenant(name="Cliente Comum", is_active=True)
    db_session.add(tenant)
    await db_session.flush()

    user = User(
        tenant_id=tenant.id,
        email="regular_user@teste.com",
        hashed_password=hash_password("senha123"),
        role="owner",
        is_active=True
    )
    db_session.add(user)
    await db_session.commit()

    token = create_access_token({"sub": user.id, "tenant_id": user.tenant_id, "role": user.role})
    client.cookies.set("access_token", token)

    response = await client.get("/admin", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/dashboard"


@pytest.mark.asyncio
async def test_admin_access_and_extend_subscription(client: AsyncClient, db_session):
    """Superadmin consegue acessar o /admin e estender a assinatura de um tenant."""
    tenant = Tenant(name="Empresa Teste", is_active=True)
    db_session.add(tenant)
    await db_session.flush()

    admin_user = User(
        tenant_id=tenant.id,
        email="superadmin@teste.com",
        hashed_password=hash_password("adminSecret!"),
        role="admin",
        is_active=True
    )
    db_session.add(admin_user)
    await db_session.commit()

    token = create_access_token({"sub": admin_user.id, "tenant_id": admin_user.tenant_id, "role": admin_user.role})
    client.cookies.set("access_token", token)

    # Acessa /admin
    res_admin = await client.get("/admin")
    assert res_admin.status_code == 200
    assert "Painel Administrativo Master" in res_admin.text

    # Estende assinatura
    res_extend = await client.post(f"/admin/tenant/{tenant.id}/extend")
    assert res_extend.status_code == 200
    assert "+30d" in res_extend.text

    # Salva novas configurações
    res_save = await client.post("/admin/settings/save", data={"price": "59.90", "days": "30"})
    assert res_save.status_code == 200
    assert "Parâmetros salvos com sucesso" in res_save.text
    assert settings.SUBSCRIPTION_PRICE_BRL == 59.90

    # Restaura
    settings.SUBSCRIPTION_PRICE_BRL = 49.90
