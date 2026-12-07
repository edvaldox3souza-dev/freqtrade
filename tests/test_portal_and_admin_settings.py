from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.main import create_web_app
from bot.models import Base, IPTVAccount, Order, Plan, User
from bot.seed import ensure_seed_data
from bot.services.auth_service import authenticate_portal_user, set_user_web_credentials
from bot.services.dispatcharr_service import DispatcharrProvisionResult
from bot.services.iptv_service import get_or_create_user
from bot.services.order_service import create_plan_order
from bot.services.settings_service import (
    KEY_PIX_KEY,
    KEY_PUSHINPAY_TOKEN,
    get_effective_pix_config,
    mask_secret,
    set_dynamic_setting,
)


async def test_dynamic_pix_settings_override_env_and_mask(db_session):
    assert mask_secret("") == "Não configurado"
    assert mask_secret("1234567890abcdef") == "1234••••••cdef"

    await set_dynamic_setting(db_session, KEY_PUSHINPAY_TOKEN, "pp_live_token_123456")
    await set_dynamic_setting(db_session, KEY_PIX_KEY, "pix@braziliptv.com.br")

    cfg = await get_effective_pix_config(db_session)
    assert cfg.pushinpay_token == "pp_live_token_123456"  # noqa: S105
    assert cfg.pix_key == "pix@braziliptv.com.br"


async def test_portal_auth_separates_common_user_and_reseller(db_session):
    user = await get_or_create_user(
        db_session, telegram_id=7001, username="cliweb", full_name="Cliente Web"
    )
    ok, _ = await set_user_web_credentials(db_session, user, "cliente7001", "SenhaSegura1")
    assert ok is True

    # Login comum funciona
    auth_u, _, found_u = await authenticate_portal_user(
        db_session, "user", "cliente7001", "SenhaSegura1"
    )
    assert auth_u is True and found_u is not None

    # Usuário comum NÃO entra no portal de Revendedor
    auth_r_fail, msg_r_fail, _ = await authenticate_portal_user(
        db_session, "reseller", "cliente7001", "SenhaSegura1"
    )
    assert auth_r_fail is False
    assert "Revendedor" in msg_r_fail

    # Também pode logar como usuário comum com credencial IPTV ativa entregue pelo bot
    acc = IPTVAccount(
        host="https://dispatcharr.go.altare.global",
        username="trial_abc123",
        password="iptvpass99",
        is_trial=True,
        is_used=True,
        assigned_user_id=user.id,
    )
    db_session.add(acc)
    await db_session.commit()

    auth_iptv, _, found_iptv = await authenticate_portal_user(
        db_session, "user", "trial_abc123", "iptvpass99"
    )
    assert auth_iptv is True and found_iptv is not None and found_iptv.id == user.id

    # Senha IPTV não loga no painel de revendedor
    auth_iptv_r, _, _ = await authenticate_portal_user(
        db_session, "reseller", "trial_abc123", "iptvpass99"
    )
    assert auth_iptv_r is False

    # Habilitando usuário como revendedor -> passa a autenticar na aba Revendedor
    user.is_reseller = True
    user.reseller_credits = 3
    await db_session.commit()
    auth_r_ok, _, found_r = await authenticate_portal_user(
        db_session, "reseller", "cliente7001", "SenhaSegura1"
    )
    assert auth_r_ok is True and found_r is not None


async def test_web_portal_endpoints_and_pushinpay_webhook(tmp_path, monkeypatch):
    db_path = tmp_path / "portal.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _test_get_session():
        async with session_factory() as sess:
            yield sess

    monkeypatch.setattr("bot.web_portal.get_session", _test_get_session)

    async with session_factory() as setup_sess:
        await ensure_seed_data(setup_sess)
        reseller = await get_or_create_user(
            setup_sess, telegram_id=8001, username="revweb", full_name="Revendedor Web"
        )
        reseller.is_reseller = True
        reseller.reseller_credits = 5
        await setup_sess.commit()
        ok, _ = await set_user_web_credentials(setup_sess, reseller, "revendedor1", "RevPass123")
        assert ok is True

        buyer = await get_or_create_user(
            setup_sess, telegram_id=8002, username="comprador", full_name="Comprador PIX"
        )
        plan = (
            await setup_sess.execute(select(Plan).order_by(Plan.id.asc()).limit(1))
        ).scalar_one()
        order, _ = await create_plan_order(setup_sess, buyer, plan)
        order.payment_provider = "PUSHINPAY"
        order.external_payment_id = "pp_tx_999"
        await setup_sess.commit()
        order_id = order.id

    fake_prov = DispatcharrProvisionResult(
        user_id=501,
        host="https://dispatcharr.go.altare.global",
        username="rev_user_501",
        password="revpass501",
        m3u_url="https://dispatcharr.go.altare.global/get.php?username=rev_user_501&password=revpass501",
        epg_url="https://dispatcharr.go.altare.global/xmltv.php?username=rev_user_501&password=revpass501",
        max_connections=1,
    )

    app = create_web_app()
    async with TestClient(TestServer(app)) as client:
        # 1. WebPainel (/) contém apenas Cliente; PortalRevenda (/revenda) apenas Revendedor
        r_idx = await client.get("/")
        assert r_idx.status == 200
        html_body = await r_idx.text()
        assert "Login do Cliente" in html_body
        assert "Login do Revendedor" not in html_body

        r_rev = await client.get("/revenda")
        assert r_rev.status == 200
        rev_html = await r_rev.text()
        assert "Login do Revendedor" in rev_html
        assert "Login do Cliente" not in rev_html

        from bot.ui import reseller_menu_keyboard

        rev_urls = [
            btn.url for row in reseller_menu_keyboard(1).inline_keyboard for btn in row if btn.url
        ]
        assert any(u.endswith("/revenda") for u in rev_urls)

        # 2. Catálogo público e checagem de sessão deslogada sem 401
        r_sess = await client.get("/api/session")
        assert r_sess.status == 200
        assert (await r_sess.json())["authenticated"] is False

        r_pub = await client.get("/api/public/info")
        assert r_pub.status == 200
        pub_json = await r_pub.json()
        assert len(pub_json["plans"]) >= 5

        # 3. Login revendedor + gerar acesso consumindo 1 crédito
        r_login = await client.post(
            "/api/login",
            json={"portal": "reseller", "login": "revendedor1", "password": "RevPass123"},
        )
        assert r_login.status == 200

        r_me = await client.get("/api/me")
        assert r_me.status == 200
        me_json = await r_me.json()
        assert me_json["role"] == "reseller"
        assert me_json["user"]["reseller_credits"] == 5

        with patch(
            "bot.services.iptv_service.provision_dispatcharr_user",
            new=AsyncMock(return_value=fake_prov),
        ):
            r_gen = await client.post("/api/reseller/generate", json={"client_label": "Carlos"})
        assert r_gen.status == 200
        gen_json = await r_gen.json()
        assert gen_json["credits"] == 4
        assert gen_json["account"]["username"] == "rev_user_501"

        # 4. Webhook PushinPay valida API externa e confirma pedido idempotentemente
        with (
            patch(
                "bot.web_portal.check_pushinpay_payment_details",
                new=AsyncMock(return_value=("paid", None)),
            ),
            patch(
                "bot.services.iptv_service.provision_dispatcharr_user",
                new=AsyncMock(return_value=fake_prov),
            ),
        ):
            r_wh = await client.post(
                "/webhook/pushinpay", json={"id": "pp_tx_999", "status": "paid"}
            )
        assert r_wh.status == 200
        wh_json = await r_wh.json()
        assert wh_json["confirmed"] is True

    async with session_factory() as check_sess:
        refreshed_order = (
            await check_sess.execute(select(Order).where(Order.id == order_id))
        ).scalar_one()
        assert refreshed_order.status == "PAID"
        rev_refreshed = (
            await check_sess.execute(select(User).where(User.telegram_id == 8001))
        ).scalar_one()
        assert rev_refreshed.reseller_credits == 4

    await engine.dispose()


async def test_reseller_client_iptv_cannot_login_as_reseller_and_xtream_malformed(db_session):
    from bot.services.iptv_service import add_stock_accounts_bulk, generate_reseller_access
    from bot.services.xtream_service import get_player_status

    await add_stock_accounts_bulk(db_session, "http://dns.br:8080|cli_rev_1|pass_rev_1")
    reseller = await get_or_create_user(
        db_session, telegram_id=9009, username="rev_isol", full_name="Revendedor Isolado"
    )
    reseller.is_reseller = True
    reseller.reseller_credits = 2
    await db_session.commit()

    ok, _, acc = await generate_reseller_access(db_session, reseller, client_label="Cliente Final")
    assert ok is True and acc is not None

    # Cliente gerado por revendedor NÃO deve autenticar como revendedor em '/'
    leaked, _, _ = await authenticate_portal_user(db_session, "user", "cli_rev_1", "pass_rev_1")
    assert leaked is False

    # Xtream com auth=None não deve levantar TypeError
    class BadResp:
        status_code = 200

        def json(self):
            return {"user_info": {"auth": None, "status": "Disabled"}}

    class BadClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            return BadResp()

    with patch("bot.services.xtream_service.httpx.AsyncClient", return_value=BadClient()):
        st = await get_player_status("https://dispatcharr.go.altare.global", "u", "p")
    assert st is not None
    assert st.auth_ok is False


async def test_adversarial_json_array_and_dispatcharr_missing_id(tmp_path):
    from bot.services.dispatcharr_service import provision_dispatcharr_user

    # 1. Dispatcharr respondendo 200 sem campo 'id' não deve levantar KeyError
    class NoIdResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"detail": "unexpected ok without id"}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return NoIdResp()

    with (
        patch("bot.services.dispatcharr_service._is_enabled", return_value=True),
        patch("bot.services.dispatcharr_service.httpx.AsyncClient", return_value=FakeClient()),
    ):
        res = await provision_dispatcharr_user()
    assert res is None

    # 2. POST /api/login com lista JSON '[]' deve retornar 400 (nunca 500)
    app = create_web_app()
    async with TestClient(TestServer(app)) as client:
        r_bad = await client.post("/api/login", json=[])
        assert r_bad.status == 400
        r_wh_bad = await client.post("/webhook/pushinpay", json=["x"])
        assert r_wh_bad.status == 200


async def test_reseller_renew_endpoint_auth_and_success(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from bot.services.iptv_service import add_stock_accounts_bulk

    db_path = tmp_path / "reseller_renew.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def _test_get_session():
        async with session_factory() as sess:
            yield sess

    monkeypatch.setattr("bot.web_portal.get_session", _test_get_session)

    async with session_factory() as sess:
        await ensure_seed_data(sess)
        await add_stock_accounts_bulk(sess, "http://dns.br:8080|web_cli1|pass1")
        reseller = await get_or_create_user(
            sess, telegram_id=8801, username="rev_http", full_name="Rev HTTP"
        )
        reseller.is_reseller = True
        reseller.reseller_credits = 2
        await sess.commit()
        await set_user_web_credentials(sess, reseller, "rev_http_8801", "SenhaForte99")

    app = create_web_app()
    async with TestClient(TestServer(app)) as client:
        # Sem autenticação -> 401
        r_unauth = await client.post("/api/reseller/accounts/1/renew")
        assert r_unauth.status == 401

        r_login = await client.post(
            "/api/login",
            json={"portal": "reseller", "login": "rev_http_8801", "password": "SenhaForte99"},
        )
        assert r_login.status == 200

        r_gen = await client.post("/api/reseller/generate", json={"client_label": "Pedro"})
        assert r_gen.status == 200
        gen_data = await r_gen.json()
        assert gen_data["credits"] == 1
        acc_id = gen_data["account"]["id"]
        exp_before = gen_data["account"]["expires_at"]

        r_ren = await client.post(f"/api/reseller/accounts/{acc_id}/renew")
        assert r_ren.status == 200
        ren_data = await r_ren.json()
        assert ren_data["ok"] is True
        assert ren_data["credits"] == 0
        assert ren_data["account"]["expires_at"] > exp_before

        # ID inválido -> 400
        r_bad_id = await client.post("/api/reseller/accounts/abc/renew")
        assert r_bad_id.status == 400

    await engine.dispose()


async def test_security_expired_iptv_login_bruteforce_csrf_and_headers(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime, timedelta

    from bot.web_portal import reset_login_rate_limiter

    reset_login_rate_limiter()
    db_path = tmp_path / "sec_hardening.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def _test_get_session():
        async with session_factory() as sess:
            yield sess

    monkeypatch.setattr("bot.web_portal.get_session", _test_get_session)

    async with session_factory() as sess:
        await ensure_seed_data(sess)
        owner = await get_or_create_user(
            sess, telegram_id=9501, username="dono_trial", full_name="Dono Trial"
        )
        expired_acc = IPTVAccount(
            host="http://dns.br:8080",
            username="trial_expirado",
            password="pass_expirado",
            is_trial=True,
            is_used=True,
            assigned_user_id=owner.id,
            expires_at=datetime.now(UTC) - timedelta(hours=1),
        )
        sess.add(expired_acc)
        await sess.commit()

        # Conta IPTV expirada NÃO pode autenticar no WebPainel
        auth_ok, _, _ = await authenticate_portal_user(
            sess, "user", "trial_expirado", "pass_expirado"
        )
        assert auth_ok is False

    app = create_web_app()
    async with TestClient(TestServer(app)) as client:
        # 1. Headers de segurança HTTP presentes
        r_idx = await client.get("/")
        assert r_idx.status == 200
        assert r_idx.headers.get("X-Content-Type-Options") == "nosniff"
        assert r_idx.headers.get("X-Frame-Options") == "DENY"

        # 2. CSRF cross-site bloqueado com 403
        r_csrf = await client.post(
            "/api/login",
            json={"portal": "user", "login": "x", "password": "y"},
            headers={"Origin": "https://evil.attacker.example"},
        )
        assert r_csrf.status == 403

        # 3. Brute-force bloqueado com 429 após 10 falhas
        for _ in range(10):
            r_fail = await client.post(
                "/api/login",
                json={"portal": "user", "login": "alvo_bf", "password": "errada"},
            )
            assert r_fail.status == 401
        r_blocked = await client.post(
            "/api/login",
            json={"portal": "user", "login": "alvo_bf", "password": "errada"},
        )
        assert r_blocked.status == 429

    reset_login_rate_limiter()
    await engine.dispose()
