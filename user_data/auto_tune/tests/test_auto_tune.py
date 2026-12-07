"""Testes do ciclo automático — Fase 2.

Correr da raiz do projeto (o diretório que contém user_data/):
    python3 -m unittest discover -s tests -v

A fixture riskexits-17-trades.json são os 17 trades REAIS do backtest de
referência (Kraken 4h, 15/09–06/12/2026, extraídos de
riskexits-backtest-20260915-20261206.zip). O teste de reprodução exige
que o avaliador reproduza PF 2,30 e DD 0,37% sobre esses trades — se não
reproduzir, o avaliador está errado (projeto §7, Fase 2).
"""

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from user_data.auto_tune.evaluator import evaluate, hard_stop_triggered  # noqa: E402
from user_data.auto_tune.metrics import compute_metrics, sample_is_enough  # noqa: E402
from user_data.auto_tune.params import APPROVED_PARAMS, load_params  # noqa: E402


def load_fixture() -> list[dict]:
    with open(ROOT / "fixtures" / "riskexits-17-trades.json", encoding="utf-8") as fh:
        return json.load(fh)


class TestMetricsReproduceBaseline(unittest.TestCase):
    """Reprodução da baseline conhecida: 17 trades, PF 2,30, DD 0,37%."""

    def test_baseline(self):
        trades = load_fixture()
        m = compute_metrics(trades, wallet=1000.0)
        self.assertEqual(m["closed_trades"], 17)
        self.assertEqual(m["wins"], 12)
        self.assertEqual(m["losses"], 5)
        self.assertAlmostEqual(m["win_rate"], 0.7059, places=3)
        self.assertAlmostEqual(m["profit_factor"], 2.304, places=2)
        self.assertAlmostEqual(m["total_profit_abs"], 11.23, places=1)
        self.assertAlmostEqual(m["max_drawdown_pct"], 0.368, places=2)
        self.assertEqual(m["by_exit_reason"]["exit_signal"]["trades"], 8)
        self.assertEqual(m["by_exit_reason"]["roi"]["trades"], 6)
        self.assertEqual(m["by_exit_reason"]["trailing_stop_loss"]["trades"], 3)
        self.assertEqual(m["max_consecutive_losses"], 2)

    def test_sample_not_enough_before_20_trades(self):
        trades = load_fixture()
        m = compute_metrics(trades, wallet=1000.0)
        enough, _ = sample_is_enough(m, days_elapsed=82.0)
        self.assertFalse(enough)  # 17 < 20, mesmo com 82 dias


class TestParamsFailClosed(unittest.TestCase):
    def test_valid_file_loads(self):
        params = load_params(ROOT / "user_data" / "strategy_params_riskexits.json")
        self.assertEqual(params["stoploss"], -0.035)
        self.assertEqual(params["minimal_roi"], {"0": 0.03, "1440": 0.02, "2880": 0.015})
        self.assertEqual(params["rsi_exit"], 70)

    def test_missing_file_falls_back_to_approved(self):
        self.assertEqual(load_params("/nao/existe.json"), APPROVED_PARAMS)

    def test_out_of_bounds_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({**APPROVED_PARAMS, "stoploss": -0.10}, fh)
            path = fh.name
        self.assertEqual(load_params(path), APPROVED_PARAMS)

    def test_unknown_key_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({**APPROVED_PARAMS, "dry_run": False}, fh)
            path = fh.name
        # dry_run:false tem de ser rejeitado — nunca se muda para dinheiro real.
        self.assertEqual(load_params(path), APPROVED_PARAMS)

    def test_invalid_json_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("{ invalido")
            path = fh.name
        self.assertEqual(load_params(path), APPROVED_PARAMS)


class TestEvaluatorRules(unittest.TestCase):
    def test_baseline_no_adjustment_before_sample(self):
        trades = load_fixture()
        # Carteira 1000, como no backtest de referência (ver comentário em
        # test_r4_three_consecutive_losses).
        m = compute_metrics(trades, wallet=1000.0)
        proposal = evaluate(m, trades, days_elapsed=82.0)
        self.assertEqual(proposal["decisao"], "SEM_AJUSTE")

    def test_r4_three_consecutive_losses(self):
        trades = load_fixture()
        # Carteira 1000: a fixture traz profit_abs da escala do backtest
        # (stake ~99 USDT); com 14,713 o DD% explodiria e dispararia o
        # hard stop antes da regra em teste.
        # Forçar 3 derrotas consecutivas no fim.
        for t in trades[-3:]:
            t["profit_abs"] = -1.0
            t["profit_ratio"] = -0.02
        m = compute_metrics(trades, wallet=1000.0)
        proposal = evaluate(m, trades, days_elapsed=15.0)
        self.assertEqual(proposal["regra"], "R4")
        self.assertEqual(proposal["parametros_propostos"]["max_open_trades"], 1)
        self.assertEqual(proposal["parametros_propostos"]["stoploss_guard_trade_limit"], 2)

    def test_r5_drawdown_over_3pct(self):
        trades = load_fixture()
        m = compute_metrics(trades, wallet=1000.0)
        m["max_drawdown_pct"] = 3.5
        proposal = evaluate(m, trades, days_elapsed=15.0)
        self.assertEqual(proposal["regra"], "R5")
        self.assertEqual(proposal["decisao"], "APLICAR_NO_DRYRUN")
        self.assertEqual(proposal["parametros_propostos"], proposal["parametros_atuais"])

    def test_hard_stop_on_big_drawdown(self):
        trades = load_fixture()
        m = compute_metrics(trades, wallet=1000.0)
        m["max_drawdown_pct"] = 6.0
        self.assertIsNotNone(hard_stop_triggered({**m, "_trades": trades}))

    def test_r2_roi_lowered_when_no_win_reaches_3pct(self):
        trades = []
        # 20 trades sintéticos intercalados (máx. 2 derrotas seguidas,
        # para não disparar R4 antes de R2): 12 vitórias pequenas (<3%),
        # 8 derrotas.
        for i in range(20):
            win = i % 5 in (0, 1, 2)
            trades.append({
                "id": i + 1, "pair": "BTC/USDT", "enter_tag": "V4:reclaim_recovery",
                "open_date": f"2026-10-{(i % 28) + 1:02d} 00:00:00+00:00",
                "close_date": f"2026-10-{(i % 28) + 1:02d} 12:00:00+00:00",
                "profit_ratio": 0.012 if win else -0.010,
                "profit_abs": 0.5 if win else -0.4,
                "exit_reason": "exit_signal",
            })
        m = compute_metrics(trades, wallet=1000.0)
        proposal = evaluate(m, trades, days_elapsed=15.0)
        self.assertEqual(proposal["regra"], "R2")
        self.assertEqual(proposal["parametros_propostos"]["minimal_roi"]["0"], 0.025)

    def test_max_two_adjustments_per_14d(self):
        # Amostra suficiente (20 trades sintéticos, sem regra a disparar)
        # para o teste do limite chegar à verificação dos 2 ajustes.
        trades = []
        for i in range(20):
            win = i % 2 == 0
            trades.append({
                "id": i + 1, "pair": "BTC/USDT", "enter_tag": "V4:reclaim_recovery",
                "open_date": f"2026-10-{(i % 28) + 1:02d} 00:00:00+00:00",
                "close_date": f"2026-10-{(i % 28) + 1:02d} 12:00:00+00:00",
                "profit_ratio": 0.02 if win else -0.01,
                "profit_abs": 0.8 if win else -0.4,
                "exit_reason": "roi" if win else "exit_signal",
            })
        m = compute_metrics(trades, wallet=1000.0)
        proposal = evaluate(m, trades, days_elapsed=20.0, adjustments_last_14d=2)
        self.assertEqual(proposal["decisao"], "PROPOR_PARA_HUMANO")

    def test_r6_flags_losing_pair_without_adjusting(self):
        trades = load_fixture()
        for t in trades:
            if t["pair"] == "LINK/USDT":
                pass
        # Construir amostra: LINK com 4 fechadas, 0 vitórias.
        sample = []
        for i, t in enumerate(load_fixture()):
            t = dict(t)
            t["id"] = i + 1
            sample.append(t)
        for i in range(4):
            sample.append({
                "id": 100 + i, "pair": "LINK/USDT", "enter_tag": "V4:reclaim_recovery",
                "open_date": "2026-11-01 00:00:00+00:00",
                "close_date": f"2026-11-0{i+2} 00:00:00+00:00",
                "profit_ratio": -0.02, "profit_abs": -0.20,
                "exit_reason": "trailing_stop_loss",
            })
        m = compute_metrics(sample, wallet=1000.0)
        proposal = evaluate(m, sample, days_elapsed=15.0)
        self.assertTrue(any("R6" in f and "LINK/USDT" in f
                            for f in proposal["sinalizacoes_para_humano"]))
        # R6 nunca ajusta sozinha: se houve ajuste, não foi por causa do par.
        self.assertNotIn("pair_blacklist", str(proposal["mudancas"]))


class TestCollector(unittest.TestCase):
    """Coletor com API simulada — sem rede, sem credenciais."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        from user_data.auto_tune import collect_dryrun
        self.collect_dryrun = collect_dryrun
        self.tmp = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _stub_api(self, trades):
        class Stub:
            def login(self):
                pass

            def trades(self):
                return trades

            def profit(self):
                return {"profit_closed_coin": 0.0, "profit_closed_ratio": 0.0}
        return Stub()

    def _trade(self, trade_id, profit_abs=1.0):
        return {
            "id": trade_id, "pair": "BTC/USDT", "enter_tag": "V4:reclaim_recovery",
            "open_date": "2026-11-01 00:00:00+00:00",
            "close_date": "2026-11-02 00:00:00+00:00",
            "stake_amount": 3.0, "open_rate": 50000.0, "close_rate": 51000.0,
            "profit_ratio": 0.02, "profit_abs": profit_abs,
            "exit_reason": "roi", "trade_duration": 720, "is_open": False,
        }

    def test_collect_appends_and_dedups(self):
        api = self._stub_api([self._trade(1), self._trade(2)])
        self.assertEqual(self.collect_dryrun.collect(self.out_dir, api), 0)
        self.assertEqual(self.collect_dryrun.collect(self.out_dir, api), 0)
        with open(self.out_dir / "dryrun-trades.csv", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 2)  # segunda coleta não duplicou

    def test_collect_flags_data_loss(self):
        api = self._stub_api([self._trade(1), self._trade(2)])
        self.collect_dryrun.collect(self.out_dir, api)
        # Simular perda do SQLite: a API passa a devolver só 1 operação.
        api2 = self._stub_api([self._trade(1)])
        self.collect_dryrun.collect(self.out_dir, api2)
        log = (self.out_dir / "dryrun-events.log").read_text(encoding="utf-8")
        self.assertIn("PERDA_DE_DADOS_SUSPEITA", log)
        with open(self.out_dir / "dryrun-trades.csv", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 2)  # CSV mantido, nada apagado

    def test_collect_api_down_returns_2(self):
        class Down:
            def login(self):
                raise RuntimeError("API sem ligacao (timeout)")

            def trades(self):
                return []

            def profit(self):
                return {}
        self.assertEqual(self.collect_dryrun.collect(self.out_dir, Down()), 2)
        log = (self.out_dir / "dryrun-events.log").read_text(encoding="utf-8")
        self.assertIn("API_INDISPONIVEL", log)


if __name__ == "__main__":
    unittest.main()
