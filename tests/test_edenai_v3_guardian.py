"""Testes TDD da migração do AI Guardian para Eden AI v3 (modelos gratuitos)."""

import json
import os
import pathlib
import sys
from unittest.mock import MagicMock, patch

import pytest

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


def test_prompt_marks_bear_regime_and_includes_market_context():
    ai_guardian.clear_verdict_cache()
    mock_state = {
        "enabled": True,
        "api_key": "sk-eden-live-dummy-key-9999",
        "endpoint": "https://api.edenai.run/v3/chat/completions",
        "model": "cloudflare/@cf/mistral/mistral-7b-instruct-v0.2-lora",
        "min_conviccao": 0.65,
    }
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": '{"aprovado": false, "conviccao": 0.30, "motivo": "Bear market"}'}}]
    }

    with (
        patch("user_data.ai_guardian.get_state", return_value=mock_state),
        patch("user_data.ai_guardian.update_state"),
        patch("requests.post", return_value=mock_resp) as m_post,
    ):
        res = ai_guardian.consult_ai_guardian(
            pair="LINK/USDT",
            rate=7.28,
            ker=0.18,
            atr_pct=0.032,
            vol_z=0.4,
            regime_bull=False,
            daily_drawdown_pct=-0.01,
            mode="RenderQuantV4_Adaptive",
            market_context={
                "rsi": 31.5,
                "bb_pos": 0.15,
                "ema200_dist_pct": -0.16,
                "btc_above_ema50": False,
                "ret_24h_pct": -0.052,
            },
        )
        assert res["aprovado"] is False
        sent_prompt = m_post.call_args.kwargs["json"]["messages"][0]["content"]
        assert "BEAR / CONTRA-TENDÊNCIA" in sent_prompt
        assert "BULL EXPANSÃO" not in sent_prompt
        assert "RSI(14): 31.5" in sent_prompt
        assert "EMA200" in sent_prompt


def test_v4_passes_real_bear_metrics_and_supports_ai_custom_exit():
    from datetime import UTC, datetime, timedelta
    import pandas as pd

    for mod in ["talib", "talib.abstract", "freqtrade", "freqtrade.persistence", "freqtrade.strategy"]:
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

    class MockIStrategy:
        pass

    sys.modules["freqtrade.strategy"].IStrategy = MockIStrategy
    from user_data.strategies.RenderQuantV4_Adaptive import RenderQuantV4_Adaptive

    strat = RenderQuantV4_Adaptive()
    df = pd.DataFrame({
        "date": pd.date_range("2026-12-01", periods=5, freq="4h", tz="UTC"),
        "open": [100.0, 96.0, 92.0, 88.0, 85.0],
        "high": [101.0, 97.0, 93.0, 89.0, 86.0],
        "low": [95.0, 91.0, 87.0, 84.0, 81.0],
        "close": [96.0, 92.0, 88.0, 85.0, 82.0],
        "volume": [1000.0, 1100.0, 1200.0, 1300.0, 1400.0],
        "ema50": [98.0] * 5,
        "ema200": [105.0] * 5,
        "rsi": [35.0] * 5,
        "bb_pos": [0.10] * 5,
        "atr_pct": [0.025] * 5,
        "btc_above_ema50": [False] * 5,
        "ker": [0.22] * 5,
        "vol_modified_z": [0.35] * 5,
        "market_regime_bull": [False] * 5,
        "ema200_dist_pct": [-0.219] * 5,
        "ret_24h_pct": [-0.14] * 5,
    })
    strat.dp = MagicMock()
    strat.dp.runmode = "live"
    strat.dp.get_analyzed_dataframe.return_value = (df, None)

    with (
        patch("user_data.ai_guardian.get_state", return_value={"enabled": True}),
        patch("user_data.ai_guardian.get_or_enqueue_ai_verdict", return_value={"aprovado": False, "conviccao": 0.25, "motivo": "Bear"}) as m_verdict,
    ):
        ok = strat.confirm_trade_entry("LINK/USDT", "limit", 1.0, 82.0, "gtc", datetime.now(UTC), "V4:reversion", "long")
        assert ok is False
        kw = m_verdict.call_args.kwargs
        assert kw["regime_bull"] is False
        assert kw["ker"] == pytest.approx(0.22)
        assert kw["vol_z"] == pytest.approx(0.35)
        assert kw["market_context"]["btc_above_ema50"] is False

    # Testa custom_exit da V4 acionando consult_ai_exit em lucro >= 2.0%
    mock_trade = MagicMock()
    mock_trade.open_date_utc = datetime.now(UTC) - timedelta(minutes=60)
    with patch("user_data.ai_guardian.consult_ai_exit", return_value={"sair": True, "motivo": "Reversão bear", "origem": "ia"}) as m_exit:
        exit_sig = strat.custom_exit("LINK/USDT", mock_trade, datetime.now(UTC), 83.5, 0.022)
        assert isinstance(exit_sig, str) and exit_sig.startswith("ia_eden_")
        m_exit.assert_called_once()
        assert m_exit.call_args.kwargs["regime_bull"] is False


def test_v4_blocks_falling_knife_without_btc_ema20_and_macd_reclaim():
    import pandas as pd

    for mod in ["talib", "talib.abstract", "freqtrade", "freqtrade.persistence", "freqtrade.strategy"]:
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

    class MockIStrategy:
        pass

    sys.modules["freqtrade.strategy"].IStrategy = MockIStrategy
    from user_data.strategies.RenderQuantV4_Adaptive import RenderQuantV4_Adaptive

    strat = RenderQuantV4_Adaptive()
    strat.dp = MagicMock()
    strat.dp.runmode = "backtest"

    # Mercado em bear crash: abaixo da EMA20/EMA50 e BTC abaixo da EMA20 -> NÃO pode entrar!
    df_bear = pd.DataFrame({
        "open": [88.0, 86.0, 83.0],
        "high": [88.5, 86.5, 84.5],
        "low": [84.0, 81.5, 80.5],
        "close": [85.0, 82.0, 83.5],
        "volume": [1000.0, 1200.0, 1500.0],
        "ema20": [89.0, 88.0, 87.0],
        "ema50": [94.0, 93.0, 92.0],
        "ema200": [100.0, 100.0, 100.0],
        "rsi": [32.0, 26.0, 30.0],
        "bb_pos": [0.20, 0.05, 0.12],
        "macd_hist": [-0.5, -0.6, -0.4],
        "btc_above_ema20": [False, False, False],
        "btc_above_ema50": [False, False, False],
        "btc_no_crash": [True, True, True],
        "vol_usd_24h": [500_000.0, 500_000.0, 500_000.0],
    })
    out_bear = strat.populate_entry_trend(df_bear, {"pair": "LINK/USDT"})
    assert "enter_long" not in out_bear.columns or out_bear["enter_long"].fillna(0).iloc[-1] == 0
