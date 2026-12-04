"""Testes TDD da migração do AI Guardian para Eden AI v3 (modelos gratuitos)."""

import json
import os
import pathlib
import sys
from unittest.mock import MagicMock, patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from user_data import ai_guardian


def test_defaults_point_to_edenai_v3_and_free_model():
    assert ai_guardian.DEFAULT_STATE["endpoint"] == "https://api.edenai.run/v3/chat/completions"
    assert ai_guardian.DEFAULT_STATE["model"] in ai_guardian.EDENAI_FREE_MODELS
    assert ai_guardian.DEFAULT_STATE["model"] == "cloudflare/@cf/mistral/mistral-7b-instruct-v0.2-lora"


def test_normalize_endpoint_handles_base_url_and_legacy_mirai():
    assert ai_guardian.normalize_endpoint("https://api.edenai.run/v3") == "https://api.edenai.run/v3/chat/completions"
    assert ai_guardian.normalize_endpoint("https://api.edenai.run/v3/") == "https://api.edenai.run/v3/chat/completions"
    assert ai_guardian.normalize_endpoint("https://api.edenai.run/v3/chat/completions") == "https://api.edenai.run/v3/chat/completions"
    assert ai_guardian.normalize_endpoint("https://api.miraiapi.com/v1/chat/completions") == "https://api.edenai.run/v3/chat/completions"
    assert ai_guardian.normalize_endpoint("") == "https://api.edenai.run/v3/chat/completions"


def test_get_state_migrates_legacy_mirai_from_db_and_env():
    legacy_db_state = {
        "enabled": True,
        "api_key": "old-key",
        "endpoint": "https://api.miraiapi.com/v1/chat/completions",
        "model": "claude-opus-5.5",
        "min_conviccao": 0.65,
    }
    with (
        patch("user_data.ai_guardian.load_state", return_value=dict(legacy_db_state)),
        patch.dict(os.environ, {"AI_GUARDIAN_MODEL": "claude-opus-5.5", "AI_GUARDIAN_API_KEY": "sk-eden-test-123"}, clear=False),
    ):
        st = ai_guardian.get_state()
        assert st["endpoint"] == "https://api.edenai.run/v3/chat/completions"
        assert st["model"] == "cloudflare/@cf/mistral/mistral-7b-instruct-v0.2-lora"
        assert st["api_key"] == "sk-eden-test-123"


def test_get_state_preserves_explicit_edenai_free_model_and_base_url_env():
    with (
        patch("user_data.ai_guardian.load_state", return_value=dict(ai_guardian.DEFAULT_STATE)),
        patch.dict(
            os.environ,
            {
                "AI_GUARDIAN_ENDPOINT": "https://api.edenai.run/v3",
                "AI_GUARDIAN_MODEL": "google/gemma-4-31b-it",
            },
            clear=False,
        ),
    ):
        st = ai_guardian.get_state()
        assert st["endpoint"] == "https://api.edenai.run/v3/chat/completions"
        assert st["model"] == "google/gemma-4-31b-it"


def test_consult_ai_guardian_parses_markdown_json_and_uses_sufficient_max_tokens():
    ai_guardian.clear_verdict_cache()
    mock_state = {
        "enabled": True,
        "api_key": "sk-eden-live-dummy-key-9999",
        "endpoint": "https://api.edenai.run/v3",
        "model": "cloudflare/@cf/mistral/mistral-7b-instruct-v0.2-lora",
        "min_conviccao": 0.65,
    }
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": '```json\n{"aprovado": true, "conviccao": 0.84, "motivo": "Tendência limpa"}\n```',
                }
            }
        ]
    }

    with (
        patch("user_data.ai_guardian.get_state", return_value=mock_state),
        patch("user_data.ai_guardian.update_state"),
        patch("requests.post", return_value=mock_resp) as m_post,
    ):
        res = ai_guardian.consult_ai_guardian(
            pair="BTC/USDT",
            rate=95000.0,
            ker=0.45,
            atr_pct=0.015,
            vol_z=1.2,
            regime_bull=True,
            daily_drawdown_pct=0.0,
        )
        assert res["aprovado"] is True
        assert res["origem"] == "ia"
        called_url = m_post.call_args.args[0]
        called_payload = m_post.call_args.kwargs["json"]
        assert called_url == "https://api.edenai.run/v3/chat/completions"
        assert called_payload["max_tokens"] >= 500


def test_consult_ai_guardian_handles_none_content_fail_closed():
    ai_guardian.clear_verdict_cache()
    mock_state = {
        "enabled": True,
        "api_key": "sk-eden-live-dummy-key-9999",
        "endpoint": "https://api.edenai.run/v3/chat/completions",
        "model": "google/gemma-4-26b-a4b-it",
        "min_conviccao": 0.65,
    }
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"choices": [{"message": {"content": None, "reasoning_content": "thinking..."}}]}

    with (
        patch("user_data.ai_guardian.get_state", return_value=mock_state),
        patch("user_data.ai_guardian.update_state"),
        patch("requests.post", return_value=mock_resp),
    ):
        res = ai_guardian.consult_ai_guardian(
            pair="ETH/USDT",
            rate=3200.0,
            ker=0.42,
            atr_pct=0.02,
            vol_z=1.0,
            regime_bull=True,
            daily_drawdown_pct=0.0,
        )
        assert res["aprovado"] is False
        assert res["origem"] == "fail_closed"


def test_test_ai_connection_uses_sufficient_max_tokens_and_normalized_url():
    mock_state = {
        "enabled": True,
        "api_key": "sk-eden-live-dummy-key-9999",
        "endpoint": "https://api.edenai.run/v3",
        "model": "ovhcloud/Olala-v1.0-mini-7A1B",
    }
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"choices": [{"message": {"content": '{"status": "ok"}'}}]}

    with (
        patch("user_data.ai_guardian.get_state", return_value=mock_state),
        patch("requests.post", return_value=mock_resp) as m_post,
    ):
        ok, msg = ai_guardian.test_ai_connection()
        assert ok is True
        assert "ovhcloud/Olala-v1.0-mini-7A1B" in msg
        assert m_post.call_args.args[0] == "https://api.edenai.run/v3/chat/completions"
        assert m_post.call_args.kwargs["json"]["max_tokens"] >= 200
        assert "sk-eden-live-dummy" not in json.dumps(msg)
