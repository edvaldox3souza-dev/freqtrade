from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from bot.config import settings
from bot.main import create_web_app
from bot.models import IPTVAccount, User
from bot.services.dispatcharr_service import DispatcharrProvisionResult
from bot.services.iptv_service import (
    allocate_stock_account,
    fetch_expired_trials_to_notify,
    get_or_create_user,
)
from bot.services.keepalive import KeepAliveService
from bot.services.xtream_service import get_player_status


async def test_allocate_falls_back_to_dispatcharr_when_stock_empty(db_session):
    user = await get_or_create_user(db_session, telegram_id=9001, full_name="Cliente Dispatcharr")
    fake_prov = DispatcharrProvisionResult(
        user_id=77,
        host="https://dispatcharr.go.altare.global",
        username="iptv_abcd1234",
        password="secret",
        m3u_url="https://dispatcharr.go.altare.global/get.php?username=iptv_abcd1234&password=secret&type=m3u_plus&output=ts",
        epg_url="https://dispatcharr.go.altare.global/xmltv.php?username=iptv_abcd1234&password=secret",
        max_connections=2,
    )
    with patch(
        "bot.services.iptv_service.provision_dispatcharr_user",
        new=AsyncMock(return_value=fake_prov),
    ):
        acc = await allocate_stock_account(
            db_session,
            user_id=user.id,
            order_id=None,
            duration_days=30,
            max_connections=2,
            client_label="Cliente Dispatcharr",
        )

    assert acc is not None
    assert acc.provider == "DISPATCHARR"
    assert acc.dispatcharr_user_id == 77
    assert acc.max_connections == 2
    assert acc.epg_url is not None


async def test_expired_trial_watcher_marks_notified_and_revokes_dispatcharr(db_session):
    user = await get_or_create_user(db_session, telegram_id=9002, full_name="Trial Expired")
    acc = IPTVAccount(
        host="https://dispatcharr.go.altare.global",
        username="trial_123",
        password="abc",
        provider="DISPATCHARR",
        dispatcharr_user_id=88,
        is_trial=True,
        is_used=True,
        assigned_user_id=user.id,
        expires_at=datetime.now(UTC) - timedelta(minutes=5),
        trial_reminder_sent=False,
    )
    db_session.add(acc)
    await db_session.commit()

    with patch(
        "bot.services.iptv_service.delete_dispatcharr_user",
        new=AsyncMock(return_value=True),
    ) as mock_del:
        expired = await fetch_expired_trials_to_notify(db_session)
        assert len(expired) == 1
        assert expired[0][1] == 9002
        mock_del.assert_awaited_once_with(88)

        # Segunda execução não deve renotificar
        expired_again = await fetch_expired_trials_to_notify(db_session)
        assert expired_again == []

    refreshed = (
        await db_session.execute(select(IPTVAccount).where(IPTVAccount.id == acc.id))
    ).scalar_one()
    assert refreshed.trial_reminder_sent is True
    assert (await db_session.execute(select(User).where(User.id == user.id))).scalar_one()


async def test_xtream_get_player_status_parses_response():
    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "user_info": {
                    "auth": 1,
                    "status": "Active",
                    "active_cons": "1",
                    "max_connections": "2",
                    "exp_date": "1804301980",
                    "allowed_output_formats": ["ts", "m3u8"],
                }
            }

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            return FakeResp()

    with patch("bot.services.xtream_service.httpx.AsyncClient", return_value=FakeClient()):
        st = await get_player_status("https://dispatcharr.go.altare.global", "u", "p")

    assert st is not None
    assert st.auth_ok is True
    assert st.status == "Active"
    assert st.active_cons == "1"
    assert st.max_connections == "2"
    assert "ts" in st.formats


async def test_health_endpoint_and_webhook_mode_detection(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_MODE", "auto")
    monkeypatch.setattr(settings, "FLY_APP_NAME", "")
    monkeypatch.setattr(settings, "RENDER_EXTERNAL_URL", "")
    monkeypatch.setattr(settings, "WEBHOOK_BASE_URL", "")
    assert settings.effective_mode() == "polling"

    monkeypatch.setattr(settings, "FLY_APP_NAME", "brazil-iptv-bot")
    assert settings.effective_webhook_base_url() == "https://brazil-iptv-bot.fly.dev"
    assert settings.effective_mode() == "webhook"
    monkeypatch.setattr(settings, "FLY_APP_NAME", "")

    monkeypatch.setattr(settings, "RENDER_EXTERNAL_URL", "https://brazil-iptv-bot.onrender.com/")
    assert settings.effective_webhook_base_url() == "https://brazil-iptv-bot.onrender.com"
    assert settings.effective_mode() == "webhook"

    app = create_web_app()
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/health")
        assert resp.status == 200
        data = await resp.json()
        assert data["status"] == "healthy"
        assert data["service"] == "brazil-iptv-bot"
        assert data["mode"] == "webhook"
        assert "keepalive" in data

        resp_site = await client.get("/")
        assert resp_site.status == 200
        body = await resp_site.text()
        assert "Brazil IPTV" in body


async def test_keepalive_service_pings_public_url():
    ka = KeepAliveService(interval_seconds=180, ping_public_url=True)

    class FakeResp:
        status_code = 200

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            assert url.endswith("/health")
            return FakeResp()

    with patch("bot.services.keepalive.httpx.AsyncClient", return_value=FakeClient()):
        ok = await ka.ping_once()

    assert ok is True
    stats = ka.get_stats()
    assert stats["successful_pings"] == 1
    assert stats["failed_pings"] == 0
