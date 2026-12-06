import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import marketing_agent_service as mas


def test_should_auto_post_every_30_minutes_round_the_clock():
    agent = mas.MarketingAgent()
    tz = timezone(timedelta(hours=-3))
    now = datetime(2026, 12, 6, 3, 35, 0, tzinfo=tz)

    # Sem timestamp anterior -> dispara
    ok_init, _ = agent._should_auto_post_now({"interval_minutes": 30, "last_post_timestamp": None}, now)
    assert ok_init is True

    # Há 29 minutos -> NÃO dispara
    ts_29m = (now - timedelta(minutes=29)).isoformat()
    ok_29, _ = agent._should_auto_post_now({"interval_minutes": 30, "last_post_timestamp": ts_29m}, now)
    assert ok_29 is False

    # Há 30 minutos -> DISPARA (inclusive de madrugada)
    ts_30m = (now - timedelta(minutes=30)).isoformat()
    ok_30, _ = agent._should_auto_post_now({"interval_minutes": 30, "last_post_timestamp": ts_30m}, now)
    assert ok_30 is True


def test_generate_copy_pt_fallback_always_portuguese_and_service_info(monkeypatch):
    agent = mas.MarketingAgent()
    monkeypatch.setattr(agent, "_call_ai_sync", lambda *a, **kw: (None, None))
    copy = agent.generate_copy("reabastecimento", lang="pt-BR")

    assert "Brazil SmS" in copy or "BRAZIL SMS" in copy
    assert "WhatsApp Mundial" in copy
    assert "PIX" in copy
    assert "estorno" in copy.lower()
    assert "@BrazilSmSOfficialBot" in copy
    assert "@BrazilSmSSuporteBot" in copy
    assert "Atención" not in copy
    assert "Look no further" not in copy


@pytest.mark.asyncio
async def test_post_to_channel_uses_support_bot_token_first(monkeypatch):
    agent = mas.MarketingAgent()
    monkeypatch.setattr(mas, "SUPPORT_TOKEN", "SUPPORT_TOK_TEST")
    monkeypatch.setattr(mas, "BOT_TOKEN", "MAIN_TOK_TEST")
    monkeypatch.setattr(agent, "_record_post", lambda *a, **kw: None)

    called_urls = []

    class FakeResp:
        def json(self):
            return {"ok": True, "result": {"message_id": 123}}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            called_urls.append((url, json))
            return FakeResp()

    with (
        patch.object(agent, "generate_copy_async", new=AsyncMock(return_value="<b>Teste PT-BR</b>")),
        patch("marketing_agent_service.httpx.AsyncClient", FakeClient),
    ):
        ok = await agent.post_to_channel(campaign_type="reabastecimento", lang="pt-BR", use_support_bot=True)

    assert ok is True
    assert len(called_urls) == 1
    assert "/botSUPPORT_TOK_TEST/sendMessage" in called_urls[0][0]
    assert called_urls[0][1]["chat_id"] == mas.CHANNEL_ID


@pytest.mark.asyncio
async def test_post_to_channel_falls_back_to_main_bot_when_support_fails(monkeypatch):
    agent = mas.MarketingAgent()
    monkeypatch.setattr(mas, "SUPPORT_TOKEN", "SUPPORT_TOK_TEST")
    monkeypatch.setattr(mas, "BOT_TOKEN", "MAIN_TOK_TEST")
    monkeypatch.setattr(agent, "_record_post", lambda *a, **kw: None)

    called_urls = []

    class FakeResp:
        def __init__(self, ok_val: bool):
            self._ok = ok_val

        def json(self):
            return {"ok": self._ok, "description": "Forbidden"} if not self._ok else {"ok": True}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            called_urls.append(url)
            return FakeResp("/botMAIN_TOK_TEST/" in url)

    with (
        patch.object(agent, "generate_copy_async", new=AsyncMock(return_value="<b>Teste PT-BR</b>")),
        patch("marketing_agent_service.httpx.AsyncClient", FakeClient),
    ):
        ok = await agent.post_to_channel(campaign_type="reabastecimento", lang="pt-BR", use_support_bot=True)

    assert ok is True
    assert len(called_urls) == 2
    assert "/botSUPPORT_TOK_TEST/sendMessage" in called_urls[0]
    assert "/botMAIN_TOK_TEST/sendMessage" in called_urls[1]
