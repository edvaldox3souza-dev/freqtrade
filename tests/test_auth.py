import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.models.tenant import Tenant, User


@pytest.mark.asyncio
async def test_login_invalid_credentials_returns_401(client: AsyncClient):
    """Critério Crítico: O login deve retornar 401 para credenciais inválidas."""
    response = await client.post(
        "/api/v1/auth/login",
        json={"email": "inexistente@empresa.com", "password": "senha_incorreta_123"}
    )
    assert response.status_code == 401
    assert "Credenciais inválidas" in response.json().get("detail", "")


@pytest.mark.asyncio
async def test_login_success_and_protected_route(client: AsyncClient, db_session: AsyncSession):
    """Testa criação de usuário, hash de senha, login bem sucedido e consulta ao perfil."""
    tenant = Tenant(name="Empresa Teste LTDA", is_active=True)
    db_session.add(tenant)
    await db_session.flush()

    user = User(
        tenant_id=tenant.id,
        email="diretoria@empresa.com",
        hashed_password=hash_password("senhaSegura@2026"),
        role="owner",
        is_active=True
    )
    db_session.add(user)
    await db_session.commit()

    # Login
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "diretoria@empresa.com", "password": "senhaSegura@2026"}
    )
    assert login_res.status_code == 200
    data = login_res.json()
    assert "access_token" in data
    assert "refresh_token" in data
    assert data["token_type"] == "bearer"

    # Consulta perfil autenticado
    headers = {"Authorization": f"Bearer {data['access_token']}"}
    me_res = await client.get("/api/v1/auth/me", headers=headers)
    assert me_res.status_code == 200
    me_data = me_res.json()
    assert me_data["email"] == "diretoria@empresa.com"
    assert me_data["tenant_id"] == tenant.id
