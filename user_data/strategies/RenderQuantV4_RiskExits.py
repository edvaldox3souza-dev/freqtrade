"""RenderQuantV4_RiskExits - Variante de risco da V4 (branch fix/risk-exits-v1).

Cópia exata da RenderQuantV4_Adaptive neste commit de base; as mudanças
de risco entram nos commits seguintes, uma por commit. NÃO usar em live
sem backtest + dry-run aprovados.

RenderQuantV4_Adaptive - Estratégia Quantitativa Multi-Regime Institucional (4h).

Inspirada no cruzamento de dados de mercado, NostalgiaForInfinity e SMAOffsetProtect:
1. Multi-Timeframe Context: BTC Macro Guard em 4h (não compra altcoins se BTC estiver sob crash).
2. Mean Reversion com Confirmação de Pavio (Wick Rejection): elimina compras em faca caindo.
3. Stoploss Dinâmico com Breakeven Automático:
   - Trava de Breakeven (+0.6% cobrindo taxas da Kraken) assim que o trade atinge +2.5% de lucro.
   - Trailing Stop dinâmico de 2.0% quando o lucro ultrapassa +5.0% para surfar ralis parabólicos.
4. Paridade de Risco e Suporte a Micro-Bancas (Kraken ordermin adaptativo).
5. Proteções Nativas Freqtrade: CooldownPeriod, StoplossGuard e MaxDrawdown.
"""
import logging
import pathlib
import time
from datetime import datetime, timezone
from typing import Any, Optional

import numpy as np
import pandas as pd
import talib.abstract as ta
from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy
from pandas import DataFrame

logger = logging.getLogger(__name__)


class RenderQuantV4_RiskExits(IStrategy):
    INTERFACE_VERSION = 3
    timeframe: str = "4h"
    startup_candle_count: int = 220
    process_only_new_candles: bool = True  # RiskExits: só avalia vela de 4h fechada
    can_short: bool = False

    # Stop Loss de segurança nativo na Kraken (-3.5% para manter Risco:Retorno positivo)
    stoploss: float = -0.035
    use_custom_stoploss: bool = True
    minimal_roi = {
        "0": 0.030,     # RiskExits: 3,0% (era 6,0% - nenhuma vitoria live chegou a 6%)
        "1440": 0.020,  # 2,0% após 24h (era 4,5%)
        "2880": 0.015,  # 1,5% após 48h (era 3,0%)
    }

    order_types = {
        "entry": "limit",
        "exit": "limit",
        "emergency_exit": "market",
        "force_entry": "market",
        "force_exit": "market",
        "stoploss": "market",
        "stoploss_on_exchange": True,
        "stoploss_on_exchange_interval": 60,
        "stoploss_on_exchange_limit_ratio": 0.99,
    }

    use_exit_signal: bool = True
    exit_profit_only: bool = False

    @property
    def protections(self):
        # RiskExits: protecoes endurecidas e com escopo da carteira (nao por par).
        return [
            {
                "method": "CooldownPeriod",
                "stop_duration_candles": getattr(self, "_tuned_cooldown_candles", 3),
            },
            {
                "method": "StoplossGuard",
                "lookback_period_candles": 24,  # ~4 dias (era 18)
                "trade_limit": getattr(self, "_tuned_sg_trade_limit", 3),
                "stop_duration_candles": getattr(self, "_tuned_sg_stop_duration_candles", 6),
                "only_per_pair": False,  # era True: o limite era por par, nao da carteira
            },
            {
                "method": "MaxDrawdown",
                "calculation_mode": "equity",
                "lookback_period_candles": 48,  # ~8 dias (era 84 velas / 14 dias)
                "trade_limit": 10,
                "stop_duration_candles": 6,
                "max_allowed_drawdown": 0.05,  # 5% (era 10%)
            },
        ]

    # Parâmetros Quantitativos Calibrados
    bb_pos_entry: float = 0.18          # Fundo relativo da banda inferior (0 a 18%)
    ema200_floor: float = 0.80          # RiskExits: piso original 0,80 - o piso 0,95 zerou os trades no backtest
    bb_pos_exit: float = 0.80           # Saída no topo da banda de Bollinger
    rsi_exit: int = 70                  # Saída por sobrecompra extrema
    min_vol_usd_24h: float = 150_000.0  # Mínimo $150k USD negociados em 24h (compatível com LINK/USDT Kraken)
    min_wick_ratio: float = 0.15        # Pavio inferior mínimo (rejeição de preço)

    # -- Ciclo automático de dry-run (Fase 2) ---------------------------
    # Os parâmetros ajustáveis vivem em
    # user_data/strategy_params_riskexits.json e são lidos UMA VEZ no
    # arranque. Se o ficheiro for inválido ou estiver em falta, usam-se
    # os parâmetros originais aprovados (fail-closed) e regista-se o erro.
    # Nunca se mudam parâmetros "a quente" com o bot a correr.
    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._tuned_cooldown_candles = 3
        self._tuned_sg_trade_limit = 3
        self._tuned_sg_stop_duration_candles = 6
        self._apply_tuned_params()

    def _apply_tuned_params(self) -> None:
        try:
            from user_data.auto_tune.params import default_params_path, load_params
            tuned = load_params(default_params_path())
        except Exception as exc:  # noqa: BLE001 - arranque tem de ser fail-closed
            logger.warning("auto-tune: nao foi possivel ler os parametros (%s); "
                           "a usar os originais aprovados", exc)
            return
        self.stoploss = tuned["stoploss"]
        self.minimal_roi = {k: float(v) for k, v in tuned["minimal_roi"].items()}
        self.bb_pos_exit = tuned["bb_pos_exit"]
        self.rsi_exit = tuned["rsi_exit"]
        self._tuned_cooldown_candles = tuned["cooldown_candles"]
        self._tuned_sg_trade_limit = tuned["stoploss_guard_trade_limit"]
        self._tuned_sg_stop_duration_candles = tuned["stoploss_guard_stop_duration_candles"]
        logger.info("auto-tune: parametros em vigor: stoploss=%s roi=%s "
                    "bb_pos_exit=%s rsi_exit=%s cooldown=%s",
                    self.stoploss, self.minimal_roi, self.bb_pos_exit,
                    self.rsi_exit, self._tuned_cooldown_candles)

    def informative_pairs(self):
        """Monitora BTC em 4h como termômetro macro do mercado cripto."""
        stake = "USDT"
        if hasattr(self, "config") and self.config:
            stake = self.config.get("stake_currency", "USDT")
        return [(f"BTC/{stake}", self.timeframe)]

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        if dataframe.empty:
            return dataframe
        close = dataframe["close"]
        high = dataframe["high"]
        low = dataframe["low"]
        open_p = dataframe["open"]

        # Médias estruturais
        dataframe["ema20"] = ta.EMA(dataframe, timeperiod=20)
        dataframe["ema50"] = ta.EMA(dataframe, timeperiod=50)
        dataframe["ema200"] = ta.EMA(dataframe, timeperiod=200)

        # Volatilidade e Momentum
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        dataframe["atr"] = ta.ATR(dataframe, timeperiod=14)
        dataframe["atr_pct"] = (dataframe["atr"] / close).fillna(0.02)

        # Bandas de Bollinger (20, 2.0)
        bb = ta.BBANDS(dataframe, timeperiod=20, nbdevup=2.0, nbdevdn=2.0, matype=0)
        dataframe["bb_lo"] = bb["lowerband"]
        dataframe["bb_mid"] = bb["middleband"]
        dataframe["bb_hi"] = bb["upperband"]
        width = (dataframe["bb_hi"] - dataframe["bb_lo"]).replace(0, np.nan)
        dataframe["bb_pos"] = ((close - dataframe["bb_lo"]) / width).clip(-1, 2).fillna(1.5)

        # Pavio de rejeição inferior (Wick Rejection)
        candle_body_bottom = np.minimum(open_p, close)
        candle_range = (high - low).replace(0, np.nan)
        dataframe["lower_wick_ratio"] = ((candle_body_bottom - low) / candle_range).fillna(0.0)

        # Volume notional acumulado em 24h (6 velas de 4h)
        vol = dataframe["volume"]
        dataframe["vol_usd_24h"] = (vol * close).rolling(6, min_periods=3).sum().fillna(0)

        # Modified Z-Score de Volume via MAD (janela 24 velas de 4h = 4 dias)
        rolling_vol = vol.rolling(window=24, min_periods=6)
        med_vol = rolling_vol.median().fillna(vol)
        mad_vol = (vol - med_vol).abs().rolling(window=24, min_periods=6).median().fillna(1.0)
        safe_mad = np.maximum(mad_vol.values, 1e-4)
        raw_z = 0.6745 * (vol.values - med_vol.values) / safe_mad
        dataframe["vol_modified_z"] = np.clip(
            np.nan_to_num(raw_z, nan=0.0, posinf=10.0, neginf=-10.0), -10.0, 10.0
        )

        # Kaufman Efficiency Ratio (KER - janela 10 velas de 4h)
        ker_dir = (close - close.shift(10)).abs()
        ker_vol = close.diff().abs().rolling(10, min_periods=10).sum().replace(0, np.nan)
        dataframe["ker"] = (ker_dir / ker_vol).clip(lower=0.0, upper=1.0).fillna(0.0)

        # Distância estrutural da EMA200, MACD histograma e retorno 24h
        dataframe["ema200_dist_pct"] = ((close / dataframe["ema200"].replace(0, np.nan)) - 1.0).fillna(0.0)
        dataframe["ret_24h_pct"] = close.pct_change(6).fillna(0.0)
        macd_line = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
        dataframe["macd_hist"] = (macd_line - macd_line.ewm(span=9, adjust=False).mean()).fillna(0.0)

        # BTC Macro Guard (alinhado por timestamp 'date' quando disponível para evitar drift de RangeIndex)
        stake = "USDT"
        if hasattr(self, "config") and self.config:
            stake = self.config.get("stake_currency", "USDT")
        btc_pair = f"BTC/{stake}"
        dp = getattr(self, "dp", None)
        if metadata.get("pair") != btc_pair and dp is not None:
            try:
                btc_df = dp.get_pair_dataframe(btc_pair, self.timeframe)
                if btc_df is not None and not btc_df.empty:
                    btc_close = btc_df["close"]
                    btc_ema20 = btc_close.ewm(span=20, adjust=False).mean()
                    btc_ema50 = ta.EMA(btc_df, timeperiod=50)
                    btc_change_4h = btc_close.pct_change()
                    above20_series = (btc_close > btc_ema20)
                    above_series = (btc_close > btc_ema50)
                    nocrash_series = (btc_change_4h > -0.035)
                    if "date" in dataframe.columns and "date" in btc_df.columns:
                        btc_aligned = pd.DataFrame({
                            "date": pd.to_datetime(btc_df["date"], utc=True),
                            "btc_above_ema20": above20_series.values,
                            "btc_above_ema50": above_series.values,
                            "btc_no_crash": nocrash_series.values,
                        }).sort_values("date")
                        left_dates = pd.DataFrame({
                            "date": pd.to_datetime(dataframe["date"], utc=True),
                            "_orig_idx": dataframe.index,
                        }).sort_values("date")
                        merged = pd.merge_asof(left_dates, btc_aligned, on="date", direction="backward")
                        merged = merged.set_index("_orig_idx").reindex(dataframe.index)
                        dataframe["btc_above_ema20"] = merged["btc_above_ema20"].fillna(False).astype(bool)
                        dataframe["btc_above_ema50"] = merged["btc_above_ema50"].fillna(False).astype(bool)
                        dataframe["btc_no_crash"] = merged["btc_no_crash"].fillna(True).astype(bool)
                    else:
                        dataframe["btc_above_ema20"] = above20_series.reindex(dataframe.index, method="ffill").fillna(False)
                        dataframe["btc_above_ema50"] = above_series.reindex(dataframe.index, method="ffill").fillna(False)
                        dataframe["btc_no_crash"] = nocrash_series.reindex(dataframe.index, method="ffill").fillna(True)
                else:
                    dataframe["btc_above_ema20"] = False
                    dataframe["btc_above_ema50"] = False
                    dataframe["btc_no_crash"] = True
            except Exception:
                dataframe["btc_above_ema20"] = False
                dataframe["btc_above_ema50"] = False
                dataframe["btc_no_crash"] = True
        else:
            dataframe["btc_above_ema20"] = (close > dataframe["ema20"]).fillna(False).astype(bool)
            dataframe["btc_above_ema50"] = (close > dataframe["ema50"]).fillna(False).astype(bool)
            dataframe["btc_no_crash"] = (close.pct_change() > -0.035).fillna(True).astype(bool)

        # Regime de mercado real: ativo acima da EMA50 e BTC saudável acima da EMA50
        dataframe["market_regime_bull"] = (
            (close > dataframe["ema50"]).fillna(False) & dataframe["btc_above_ema50"].astype(bool)
        )

        return dataframe

    @staticmethod
    def _extract_ai_metrics(last_row: Any) -> tuple[float, float, float, bool, dict[str, Any], float | None]:
        """Extrai métricas reais da última vela para o Guardião IA sem valores chumbados."""
        close_v = float(last_row.get("close", 0.0) or 0.0)
        ema50_v = last_row.get("ema50")
        ema200_v = last_row.get("ema200")
        btc_above = bool(last_row.get("btc_above_ema50", False))

        if "market_regime_bull" in last_row and pd.notna(last_row["market_regime_bull"]):
            regime_bull = bool(last_row["market_regime_bull"])
        elif ema50_v is not None and pd.notna(ema50_v) and close_v > 0:
            regime_bull = bool(close_v > float(ema50_v)) and btc_above
        else:
            regime_bull = btc_above

        ker_val = float(last_row.get("ker", 0.30) if pd.notna(last_row.get("ker", 0.30)) else 0.30)
        atr_val = float(last_row.get("atr_pct", 0.02) if pd.notna(last_row.get("atr_pct", 0.02)) else 0.02)
        vol_z_val = float(last_row.get("vol_modified_z", 0.5) if pd.notna(last_row.get("vol_modified_z", 0.5)) else 0.5)

        if "ema200_dist_pct" in last_row and pd.notna(last_row["ema200_dist_pct"]):
            ema200_dist = float(last_row["ema200_dist_pct"])
        elif ema200_v is not None and pd.notna(ema200_v) and float(ema200_v) > 0 and close_v > 0:
            ema200_dist = (close_v / float(ema200_v)) - 1.0
        else:
            ema200_dist = None

        candle_dt = last_row.get("date")
        c_ts = candle_dt.timestamp() if hasattr(candle_dt, "timestamp") else None
        market_ctx = {
            "rsi": float(last_row["rsi"]) if "rsi" in last_row and pd.notna(last_row["rsi"]) else None,
            "bb_pos": float(last_row["bb_pos"]) if "bb_pos" in last_row and pd.notna(last_row["bb_pos"]) else None,
            "ema200_dist_pct": ema200_dist,
            "btc_above_ema50": btc_above,
            "ret_24h_pct": float(last_row["ret_24h_pct"]) if "ret_24h_pct" in last_row and pd.notna(last_row["ret_24h_pct"]) else None,
        }
        return ker_val, atr_val, vol_z_val, regime_bull, market_ctx, c_ts

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        if dataframe.empty:
            return dataframe

        close = dataframe["close"]
        open_p = dataframe["open"]
        ema20 = dataframe["ema20"] if "ema20" in dataframe.columns else close
        ema50 = dataframe["ema50"] if "ema50" in dataframe.columns else dataframe.get("ema200", close)
        ema200 = dataframe["ema200"] if "ema200" in dataframe.columns else close
        if "macd_hist" in dataframe.columns:
            macd_hist = dataframe["macd_hist"]
        else:
            macd_line = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
            macd_hist = macd_line - macd_line.ewm(span=9, adjust=False).mean()

        btc_above_ema20 = (
            dataframe["btc_above_ema20"].astype(bool)
            if "btc_above_ema20" in dataframe.columns
            else pd.Series(False, index=dataframe.index, dtype=bool)
        )
        btc_above_ema50 = (
            dataframe["btc_above_ema50"].astype(bool)
            if "btc_above_ema50" in dataframe.columns
            else pd.Series(False, index=dataframe.index, dtype=bool)
        )
        btc_no_crash = (
            dataframe["btc_no_crash"].astype(bool)
            if "btc_no_crash" in dataframe.columns
            else pd.Series(True, index=dataframe.index, dtype=bool)
        )

        # Modo 1: Trend Pullback (Alta estrutural BTC + ativo acima da EMA50 com vela verde)
        cond_pullback = (
            btc_above_ema50
            & (close > ema50)
            & (dataframe["bb_pos"] <= 0.45)
            & (dataframe["rsi"] < 55)
            & (close > open_p)
            & btc_no_crash
            & (dataframe["vol_usd_24h"] >= self.min_vol_usd_24h)
            & (dataframe["volume"] > 0)
        )

        # Modo 2: Reclaim de Recuperação (BTC e ativo acima da EMA20 + MACD positivo crescendo)
        # RiskExits: gate de regime REVERTIDO (commit 504bc6d) - backtest
        # 15/09-06/12 provou que ele zera os trades: bb_pos <= 0,18 sozinho
        # elimina os 29 sinais reclaim da janela (todos com bb_pos > 0,35) e
        # market_regime_bull (close > EMA50 e BTC > EMA50) deixa só 3
        # velas em 82 dias. O gate contradiz a premissa mean-reversion do
        # reclaim. Mantido: process_only_new_candles = True.
        cond_reclaim = (
            btc_above_ema20
            & (close > ema20)
            & (close >= ema200 * self.ema200_floor)
            & (macd_hist > 0)
            & (macd_hist > macd_hist.shift(1).fillna(macd_hist))
            & (dataframe["bb_pos"] <= 0.55)
            & (dataframe["rsi"] < 55)
            & (close > open_p)
            & btc_no_crash
            & (dataframe["vol_usd_24h"] >= self.min_vol_usd_24h)
            & (dataframe["volume"] > 0)
        )

        dataframe.loc[cond_reclaim, "enter_long"] = 1
        dataframe.loc[cond_reclaim, "enter_tag"] = "V4:reclaim_recovery"

        # DISABLED in RiskExits: trend_pullback desligado (backtest 15/09-06/12:
        # pullback 17 trades, 35,3% win, -1,51%; reclaim 16 trades, 68,8% win,
        # +0,89%). Só reclaim_recovery entra.
        # dataframe.loc[cond_pullback, "enter_long"] = 1
        # dataframe.loc[cond_pullback, "enter_tag"] = "V4:trend_pullback"

        # Atualiza diagnóstico /why para telemetria em tempo real (somente live/dry_run)
        try:
            dp = getattr(self, "dp", None)
            runmode = getattr(dp, "runmode", None) if dp is not None else None
            if runmode is None and isinstance(getattr(self, "config", None), dict):
                runmode = self.config.get("runmode")
            rm_str = str(getattr(runmode, "value", runmode)).lower() if runmode is not None else "live"
            if rm_str in ("live", "dry_run"):
                pair = str(metadata.get("pair", ""))
                last_row = dataframe.iloc[-1]
                has_sig = bool(dataframe["enter_long"].iloc[-1] == 1) if "enter_long" in dataframe.columns else False
                bb_p = float(last_row.get("bb_pos", 1.0))
                rsi_v = float(last_row.get("rsi", 50.0))
                c_price = float(last_row.get("close", 0.0))
                vol_v = float(last_row.get("vol_usd_24h", 0.0))

                if not hasattr(self, "_v4_pairs_cache"):
                    self._v4_pairs_cache: dict[str, dict] = {}
                if pair:
                    self._v4_pairs_cache[pair] = {
                        "price": c_price,
                        "bb_pos": round(bb_p, 4),
                        "rsi": round(rsi_v, 2),
                        "vol_usd_24h": round(vol_v, 0),
                        "signal": has_sig,
                    }

                if (pair.startswith("BTC") or has_sig) and self._v4_pairs_cache:
                    from user_data.state_store import save_state_async
                    why_dict = {
                        "strategy": "RenderQuantV4_Adaptive",
                        "timeframe": self.timeframe,
                        "bb_pos_target": self.bb_pos_entry,
                        "updated_at": datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC"),
                        "pairs": dict(self._v4_pairs_cache),
                    }
                    save_state_async(
                        "why_state",
                        why_dict,
                        [pathlib.Path("user_data/why_state.json"), pathlib.Path("/freqtrade/user_data/why_state.json")],
                    )
        except Exception as exc:
            logger.debug("Falha ao gravar telemetria why_state: %s", exc)

        # Pré-avaliação assíncrona não bloqueante para o Guardião IA (somente live/dry_run)
        try:
            dp = getattr(self, "dp", None)
            runmode = getattr(dp, "runmode", None) if dp is not None else None
            if runmode is None and isinstance(getattr(self, "config", None), dict):
                runmode = self.config.get("runmode")
            rm_str = str(getattr(runmode, "value", runmode)).lower() if runmode is not None else "live"
            if rm_str in ("live", "dry_run") and not dataframe.empty and "enter_long" in dataframe.columns and dataframe["enter_long"].iloc[-1] == 1:
                from user_data.ai_guardian import enqueue_ai_pre_evaluation
                last_row = dataframe.iloc[-1]
                ker_val, atr_val, vol_z_val, regime_bull_val, market_ctx, c_ts = self._extract_ai_metrics(last_row)
                enqueue_ai_pre_evaluation(
                    pair=str(metadata.get("pair", "")),
                    rate=float(last_row.get("close", 0.0)),
                    ker=ker_val,
                    atr_pct=atr_val,
                    vol_z=vol_z_val,
                    regime_bull=regime_bull_val,
                    daily_drawdown_pct=0.0,
                    mode="RenderQuantV4_Adaptive",
                    side="long",
                    signal_tag=str(last_row.get("enter_tag", "V4:entry")),
                    timeframe_secs=14400,
                    candle_ts=c_ts,
                    market_context=market_ctx,
                )
        except Exception as exc:
            logger.debug("V4: pré-avaliação IA ignorada: %s", exc)

        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        if dataframe.empty:
            return dataframe

        # Saída regular por regressão à média superior ou sobrecompra de momentum
        cond = (
            ((dataframe["bb_pos"] > self.bb_pos_exit) | (dataframe["rsi"] > self.rsi_exit))
            & (dataframe["volume"] > 0)
        )
        dataframe.loc[cond, "exit_long"] = 1
        return dataframe

    def custom_stoploss(
        self, pair: str, trade: Trade, current_time: datetime, current_rate: float,
        current_profit: float, after_fill: bool, **kwargs: Any,
    ) -> Optional[float]:
        """Stop-Loss Dinâmico com Breakeven Real (+1.2% bruto) e Trailing Stop."""
        # 1. Se lucro atingir +3.0%: trava stop em +1.2% (~+0.68% líquido após taxas Kraken)
        if 0.030 <= current_profit < 0.055:
            return -(current_profit - 0.012)

        # 2. Se lucro atingir +5.5% ou mais: trailing stop de 1.8%
        if current_profit >= 0.055:
            return -0.018

        # Caso contrário, mantém o stoploss em vigor (afinado ou -3,5% original)
        return self.stoploss

    def custom_stake_amount(
        self, pair: str, current_time: datetime, current_rate: float,
        proposed_stake: float, min_stake: Optional[float], max_stake: float,
        leverage: float, entry_tag: Optional[str], side: str, **kwargs: Any,
    ) -> float:
        """Risk parity institucional com reserva de taxas e veto estrito se min_stake violar risco."""
        if not np.isfinite(max_stake) or max_stake <= 0:
            logger.warning("V4 [ZERO FREE STAKE]: Saldo livre insuficiente em %s (max_stake=%s).", pair, max_stake)
            return 0.0
        total_wallet = max(float(max_stake), float(proposed_stake), 0.0)
        wallets = getattr(self, "wallets", None)
        if wallets is not None:
            try:
                total_wallet = float(wallets.get_total_stake_amount())
            except Exception:
                pass
        stop_d = 0.035 + 0.0062
        fee_buffer_pct = 0.0062
        effective_max_stake = float(max_stake) * (1.0 - fee_buffer_pct)
        stake = min((total_wallet * 0.01) / stop_d, total_wallet * 0.10, effective_max_stake)
        from user_data.micro_risk import resolve_stake_with_micro_floor

        stake = resolve_stake_with_micro_floor(
            pair=pair,
            prefix="V4",
            total_wallet=total_wallet,
            cap=stake,
            min_stake=min_stake,
            effective_max_stake=effective_max_stake,
            stressed_dist_pct=stop_d,
            strat_logger=logger,
        )
        if not np.isfinite(stake) or stake <= 0:
            return 0.0
        return round(float(stake), 8)

    def confirm_trade_entry(
        self, pair: str, order_type: str, amount: float, rate: float,
        time_in_force: str, current_time: datetime, entry_tag: Optional[str],
        side: str, **kwargs: Any,
    ) -> bool:
        """Gate de risco fail-closed: circuit breaker diário -2.5% e heat cap 3-6%."""
        try:
            ct_utc = current_time.replace(tzinfo=timezone.utc) if current_time.tzinfo is None else current_time.astimezone(timezone.utc)
            today_start = ct_utc.replace(hour=0, minute=0, second=0, microsecond=0)
            closed = Trade.get_trades_proxy(is_open=False)
            realized = 0.0
            for t in closed:
                cdate = getattr(t, "close_date_utc", None)
                if cdate:
                    cdate_utc = cdate.replace(tzinfo=timezone.utc) if cdate.tzinfo is None else cdate.astimezone(timezone.utc)
                    if cdate_utc >= today_start:
                        realized += float(t.close_profit_abs or 0.0)
            open_tr = Trade.get_trades_proxy(is_open=True)
            unreal = 0.0
            for t in open_tr:
                r = getattr(t, "current_rate", None) or getattr(t, "open_rate", None)
                if r and hasattr(t, "calc_profit_abs"):
                    unreal += float(t.calc_profit_abs(r))
            total_balance = 1000.0
            wallets = getattr(self, "wallets", None)
            if wallets is not None:
                total_balance = float(wallets.get_total_stake_amount())
            daily_dd = (realized + unreal) / max(total_balance, 10.0)
            if daily_dd <= -0.025:
                logger.warning("V4 [CIRCUIT BREAKER]: dd diário %.2f%% - entrada %s vetada", daily_dd * 100, pair)
                return False

            open_heat = 0.0
            for t in open_tr:
                sl = getattr(t, "stop_loss_or_limit", None) or (t.open_rate or 0) * 0.965
                open_heat += abs((t.open_rate or 0) - sl) * float(getattr(t, "amount", 0) or 0)
            incoming = 0.035 * float(amount) * float(rate)
            from user_data.micro_risk import effective_portfolio_heat_limit

            max_heat = effective_portfolio_heat_limit(total_balance, 0.03)
            if (open_heat + incoming) / max(total_balance, 10.0) > max_heat:
                logger.warning("V4 [HEAT VETO]: heat projetado acima de %.2f%% - %s vetada", max_heat * 100, pair)
                return False

            # Gatekeeper Cognitivo AI Guardian O(1) Não Bloqueante (somente live/dry_run)
            try:
                dp_rm = getattr(getattr(self, "dp", None), "runmode", None)
                if dp_rm is None and isinstance(getattr(self, "config", None), dict):
                    dp_rm = self.config.get("runmode")
                rm_str = str(getattr(dp_rm, "value", dp_rm)).lower() if dp_rm is not None else "live"
                if rm_str not in ("live", "dry_run"):
                    return True

                from user_data.ai_guardian import get_or_enqueue_ai_verdict, get_state
                s_ai = get_state()
                if s_ai.get("enabled", False):
                    ker_val, atr_val, vol_z_val, regime_bull_val = 0.30, 0.02, 0.5, False
                    market_ctx: dict[str, Any] | None = None
                    c_ts = None
                    dp = getattr(self, "dp", None)
                    if dp is not None:
                        df, _ = dp.get_analyzed_dataframe(pair, self.timeframe)
                        if df is not None and not df.empty:
                            ker_val, atr_val, vol_z_val, regime_bull_val, market_ctx, c_ts = self._extract_ai_metrics(df.iloc[-1])
                    verdict = get_or_enqueue_ai_verdict(
                        pair=pair,
                        rate=rate,
                        ker=ker_val,
                        atr_pct=atr_val,
                        vol_z=vol_z_val,
                        regime_bull=regime_bull_val,
                        daily_drawdown_pct=daily_dd,
                        mode="RenderQuantV4_Adaptive",
                        side=side,
                        signal_tag=str(entry_tag or ""),
                        timeframe_secs=14400,
                        candle_ts=c_ts,
                        market_context=market_ctx,
                    )
                    # Telemetria assíncrona de Shadow Trading no Neon PostgreSQL (não bloqueante)
                    try:
                        from user_data.shadow_tracker import record_shadow_signal_async
                        record_shadow_signal_async(
                            pair=pair,
                            strategy="RenderQuantV4_Adaptive",
                            entry_rate=rate,
                            entry_tag=entry_tag or "v4_entry",
                            ai_approved=verdict.get("aprovado", False),
                            ai_conviccao=verdict.get("conviccao", 0.0),
                            ai_motivo=verdict.get("motivo", ""),
                        )
                    except Exception as exc:
                        logger.debug("V4: shadow tracker record falhou: %s", exc)

                    if not verdict.get("aprovado", False):
                        logger.warning("V4 [AI GUARDIAN VETO]: entrada em %s vetada pela IA: %s", pair, verdict.get("motivo"))
                        return False
                    logger.info("V4 [AI GUARDIAN PASS]: entrada em %s aprovada pela IA (%.0f%% | %s)", pair, verdict.get("conviccao", 0.70) * 100, verdict.get("motivo"))
            except Exception as exc:
                logger.debug("V4: falha não crítica na consulta ao AI Guardian: %s", exc)
        except Exception as exc:
            logger.error("V4 [FAIL-CLOSED]: erro no gate de risco (%s) - %s vetada", exc, pair)
            return False
        return True

    _last_ai_exit_check: dict[str, float] = {}

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs: Any,
    ) -> Optional[str]:
        """Saída cognitiva inteligente da V4 (Profit Shield + corte de estagnação em 4h)."""
        open_minutes = 0.0
        trade_open_date = getattr(trade, "open_date_utc", None)
        if trade_open_date is not None and current_time is not None:
            try:
                ct_utc = current_time.replace(tzinfo=timezone.utc) if current_time.tzinfo is None else current_time.astimezone(timezone.utc)
                od_utc = trade_open_date.replace(tzinfo=timezone.utc) if trade_open_date.tzinfo is None else trade_open_date.astimezone(timezone.utc)
                open_minutes = max(0.0, (ct_utc - od_utc).total_seconds() / 60.0)
            except Exception as exc:
                logger.debug("V4: erro ao calcular duração do trade: %s", exc)

        qualifies_profit_shield = current_profit >= 0.020
        qualifies_stagnation_cut = open_minutes >= 240.0 and current_profit < 0.005
        if not (qualifies_profit_shield or qualifies_stagnation_cut):
            return None

        now_ts = time.time()
        if (now_ts - self._last_ai_exit_check.get(pair, 0.0)) < 900.0:
            return None

        dp = getattr(self, "dp", None)
        dp_rm = getattr(dp, "runmode", None) if dp is not None else None
        if dp_rm is None and isinstance(getattr(self, "config", None), dict):
            dp_rm = self.config.get("runmode")
        rm_str = str(getattr(dp_rm, "value", dp_rm)).lower() if dp_rm is not None else "live"
        if rm_str not in ("live", "dry_run"):
            return None

        ker_val, atr_val, regime_bull_val = 0.30, 0.02, False
        if dp is not None:
            try:
                df, _ = dp.get_analyzed_dataframe(pair, self.timeframe)
                if df is not None and not df.empty:
                    ker_val, atr_val, _, regime_bull_val, _, _ = self._extract_ai_metrics(df.iloc[-1])
            except Exception as exc:
                logger.debug("V4: erro ao ler métricas de saída da IA: %s", exc)

        self._last_ai_exit_check[pair] = now_ts
        try:
            from user_data.ai_guardian import consult_ai_exit
            verdict = consult_ai_exit(
                pair=pair,
                current_profit_pct=current_profit,
                open_duration_min=open_minutes,
                ker=ker_val,
                atr_pct=atr_val,
                regime_bull=regime_bull_val,
            )
            if verdict.get("sair", False):
                reason = str(verdict.get("motivo", "IA Profit Shield"))
                logger.info(
                    "V4 [AI GUARDIAN EXIT]: Encerrando %s (Lucro: %+.2f%% | Duração: %.0fm) -> %s",
                    pair, current_profit * 100, open_minutes, reason,
                )
                return f"ia_eden_{reason[:25].strip()}"
        except Exception as exc:
            logger.debug("V4: erro não crítico no custom_exit da IA: %s", exc)
        return None
