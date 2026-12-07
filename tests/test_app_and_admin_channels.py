from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot import web_portal
from bot.config import settings
from bot.main import create_web_app
from bot.models import Base, IPTVAccount
from bot.seed import ensure_seed_data
from bot.services.channel_service import (
    import_channels_from_text,
    import_channels_from_url,
    parse_m3u_content,
)
from bot.services.iptv_service import get_or_create_user


def test_parse_m3u_and_pipe_formats():
    raw = (
        "#EXTM3U\n"
        '#EXTINF:-1 tvg-id="globo.br" tvg-logo="https://img.test/globo.png" '
        'group-title="Canais Abertos",Globo HD\n'
        "https://cdn.test/live/globo.m3u8\n"
        '#EXTINF:-1 group-title="Filmes Lançamentos",Vingadores\n'
        "https://cdn.test/movie/vingadores.mp4\n"
        "Série Exemplo | Séries | https://cdn.test/series/ep1.mp4 | https://img.test/serie.jpg\n"
    )
    items = parse_m3u_content(raw)
    assert len(items) == 3
    assert items[0].title == "Globo HD"
    assert items[0].category == "Canais"
    assert items[0].logo_url == "https://img.test/globo.png"
    assert items[1].title == "Vingadores"
    assert items[1].category == "Filmes"
    assert items[2].title == "Série Exemplo"
    assert items[2].category == "Séries"


async def test_admin_channels_rbac_and_app_api_flow(monkeypatch, tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def _fake_get_session():
        async with session_factory() as s:
            yield s

    monkeypatch.setattr(web_portal, "get_session", _fake_get_session)
    monkeypatch.setattr(web_portal, "LOCAL_APK_PATH", tmp_path / "missing.apk")
    monkeypatch.setattr(web_portal, "has_local_apk_file", lambda: False)
    monkeypatch.setattr(settings, "ADMIN_WEB_LOGIN", "admin")
    monkeypatch.setattr(settings, "ADMIN_WEB_PASSWORD", "AdminSuperSegura99!")
    monkeypatch.setattr(settings, "WEB_SESSION_SECRET", "test-secret-key-123456")
    web_portal.reset_login_rate_limiter()

    async with session_factory() as session:
        await ensure_seed_data(session)
        user = await get_or_create_user(
            session, telegram_id=88001, username="cli_app", full_name="Cliente App"
        )
        acc = IPTVAccount(
            host="https://stream.brazil.test",
            username="iptvuser1",
            password="iptvpass1",  # noqa: S106
            is_used=True,
            assigned_user_id=user.id,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            max_connections=2,
        )
        session.add(acc)
        await session.commit()

        # Import inicial para testar também contagem
        total, _ = await import_channels_from_text(
            session,
            "Canal Teste | Canais | https://cdn.test/live/1.m3u8",
        )
        assert total == 1

    app = create_web_app()
    async with TestClient(TestServer(app)) as client:
        # 1. Sem login admin, não acessa /api/admin/channels
        r_unauth = await client.get("/api/admin/channels")
        assert r_unauth.status == 401

        # 2. Login admin com senha errada falha
        r_bad_adm = await client.post(
            "/api/admin/login", json={"login": "admin", "password": "errada"}
        )
        assert r_bad_adm.status == 401

        # 3. Login admin válido funciona e importa M3U para o APK
        r_adm = await client.post(
            "/api/admin/login",
            json={"login": "admin", "password": "AdminSuperSegura99!"},
        )
        assert r_adm.status == 200
        d_adm = await r_adm.json()
        assert d_adm["ok"] is True

        r_imp = await client.post(
            "/api/admin/channels/import",
            json={
                "replace": True,
                "m3u_text": (
                    "#EXTM3U\n"
                    '#EXTINF:-1 group-title="Filmes",Matrix HD\n'
                    "https://cdn.test/movie/matrix.mp4\n"
                ),
            },
        )
        assert r_imp.status == 200
        d_imp = await r_imp.json()
        assert d_imp["total"] == 1
        assert d_imp["counts"]["Filmes"] == 1

        # 4. Cliente faz login no APK com credencial IPTV recebida do fornecedor
        r_app_login = await client.post(
            "/api/app/login",
            json={"login": "iptvuser1", "password": "iptvpass1"},
        )
        assert r_app_login.status == 200
        d_login = await r_app_login.json()
        assert d_login["ok"] is True
        assert d_login["has_active_subscription"] is True
        token = d_login["access_token"]
        assert token

        # 5. Cliente busca catálogo no APK com Bearer token e recebe o filme inserido pelo Admin
        r_cat = await client.get(
            "/api/app/catalog",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_cat.status == 200
        d_cat = await r_cat.json()
        assert d_cat["ok"] is True
        assert d_cat["total"] == 1
        assert d_cat["items"][0]["title"] == "Matrix HD"
        assert d_cat["items"][0]["category"] == "Filmes"
        assert "Filmes" in d_cat["groups"]

        # 6. Cliente lista planos e gera PIX direto pelo App
        monkeypatch.setattr(settings, "PIX_KEY", "pix@braziliptv.com.br")
        r_plans = await client.get("/api/app/plans")
        assert r_plans.status == 200
        plans = (await r_plans.json())["plans"]
        assert len(plans) >= 1

        r_pix = await client.post(
            "/api/app/orders/pix",
            headers={"Authorization": f"Bearer {token}"},
            json={"plan_id": plans[0]["id"]},
        )
        assert r_pix.status == 200
        d_pix = await r_pix.json()
        assert d_pix["ok"] is True
        assert d_pix["pix_code"]
        assert d_pix["qr_base64"]

        r_st = await client.get(
            f"/api/app/orders/{d_pix['order_id']}/status",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_st.status == 200
        assert (await r_st.json())["ok"] is True

        r_ver = await client.get("/api/app/version")
        assert r_ver.status == 200
        d_ver = await r_ver.json()
        assert d_ver["ok"] is True
        assert d_ver["version_code"] >= 2

    await engine.dispose()


async def test_admin_default_password_change_ssrf_and_non_ascii(monkeypatch, tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def _fake_get_session():
        async with session_factory() as s:
            yield s

    monkeypatch.setattr(web_portal, "get_session", _fake_get_session)
    monkeypatch.setattr(web_portal, "LOCAL_APK_PATH", tmp_path / "missing.apk")
    monkeypatch.setattr(web_portal, "has_local_apk_file", lambda: False)
    monkeypatch.setattr(settings, "ADMIN_WEB_LOGIN", "admin")
    monkeypatch.setattr(settings, "ADMIN_WEB_PASSWORD", "")
    monkeypatch.setattr(settings, "WEB_SESSION_SECRET", "test-secret-key-123456")
    web_portal.reset_login_rate_limiter()

    async with session_factory() as session:
        await ensure_seed_data(session)
        # SSRF bloqueado para localhost / metadata
        ok1, msg1, _, _ = await import_channels_from_url(session, "http://127.0.0.1/lista.m3u")
        assert ok1 is False
        assert "não são permitidos" in msg1.lower()
        ok2, _, _, _ = await import_channels_from_url(
            session, "http://169.254.169.254/latest/meta-data/"
        )
        assert ok2 is False

    app = create_web_app()
    async with TestClient(TestServer(app)) as client:
        # Senha com acento não deve dar HTTP 500
        r_non_ascii = await client.post(
            "/api/admin/login", json={"login": "admin", "password": "áéíóú"}
        )
        assert r_non_ascii.status == 401

        # Login padrão admin/admin funciona
        r_def = await client.post(
            "/api/admin/login", json={"login": "admin", "password": "admin"}
        )
        assert r_def.status == 200
        d_def = await r_def.json()
        assert d_def["using_default_password"] is True

        # Troca de senha após login
        r_chg = await client.post(
            "/api/admin/change-password",
            json={"current_password": "admin", "new_password": "NovaSenhaForte!2026"},
        )
        assert r_chg.status == 200

        await client.post("/api/admin/logout")

        # Senha antiga não funciona mais
        r_old = await client.post(
            "/api/admin/login", json={"login": "admin", "password": "admin"}
        )
        assert r_old.status == 401

        # Nova senha funciona
        r_new = await client.post(
            "/api/admin/login",
            json={"login": "admin", "password": "NovaSenhaForte!2026"},
        )
        assert r_new.status == 200
        d_new = await r_new.json()
        assert d_new["using_default_password"] is False

        # Admin também consegue logar direto no APK (/api/app/login -> /api/app/catalog)
        r_adm_app = await client.post(
            "/api/app/login",
            json={"login": "admin", "password": "NovaSenhaForte!2026"},
        )
        assert r_adm_app.status == 200
        d_adm_app = await r_adm_app.json()
        assert d_adm_app["has_active_subscription"] is True
        r_adm_cat = await client.get(
            "/api/app/catalog",
            headers={"Authorization": f"Bearer {d_adm_app['access_token']}"},
        )
        assert r_adm_cat.status == 200

        # Sem APK publicado, /download/apk retorna 404 e /api/public/info apk_available=False
        r_dl_404 = await client.get("/download/apk")
        assert r_dl_404.status == 404
        r_pub_0 = await client.get("/api/public/info")
        assert (await r_pub_0.json())["apk_available"] is False

        # Admin configura URL do APK e /download/apk redireciona (302)
        r_apk_set = await client.post(
            "/api/admin/apk-url",
            json={"apk_url": "https://github.com/exemplo/releases/download/v1/brazil-iptv.apk"},
        )
        assert r_apk_set.status == 200
        r_pub_1 = await client.get("/api/public/info")
        assert (await r_pub_1.json())["apk_available"] is True
        r_dl_302 = await client.get("/download/apk", allow_redirects=False)
        assert r_dl_302.status == 302
        assert (
            r_dl_302.headers["Location"]
            == "https://github.com/exemplo/releases/download/v1/brazil-iptv.apk"
        )

    await engine.dispose()
