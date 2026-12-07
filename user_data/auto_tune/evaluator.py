"""Avaliador do ciclo automático — regras R1–R7 do projeto §3.2.

Módulo puro (só stdlib): recebe métricas já calculadas (``metrics.py``) e
os parâmetros em vigor, e devolve UMA proposta (ou nenhuma).

Princípios (projeto §3.1):
- Uma só mudança por ciclo de avaliação. A primeira regra que dispara, por
  ordem de prioridade (R5 > R4 > R1 > R2 > R3), ganha; as restantes ficam
  para o ciclo seguinte.
- Um ciclo = 7 dias OU 10 novas operações fechadas, o que acontecer por
  último; nunca antes de 20 fechadas E 14 dias (§2.2) — exceto R4 e R5,
  que são defesa e podem disparar antes.
- Máximo de 2 ajustes por 14 dias; o terceiro exige aprovação humana.
- R6 e R7 nunca ajustam nada sozinhas: sinalizam para o humano.
- Ajustes de gates de entrada (ema200_floor, teto de bb_pos, RSI de
  entrada) só podem ser PROPOSTOS, nunca aplicados por este módulo.

Decisões possíveis (projeto §3.4):
- "APLICAR_NO_DRYRUN": ajuste defensivo/pequeno, dentro dos limites,
  para aplicar só no dry-run depois do backtest de revalidação (§4.2).
- "PROPOR_PARA_HUMANO": precisa de decisão humana antes de qualquer
  aplicação.
- "SEM_AJUSTE": nada a fazer neste ciclo.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .metrics import sample_is_enough
from .params import APPROVED_PARAMS, ROI_FLOOR, ROI_STEP

# Ordem de prioridade: defesa primeiro, otimização depois.
_RULE_ORDER = ("R5", "R4", "R1", "R2", "R3")

# Gatilhos de paragem imediata (projeto §4.3).
HARD_STOP_LOSS_ABS = -0.50      # perda acumulada simulada <= -0,50 USDT
HARD_STOP_MAX_DD_PCT = 5.0      # drawdown > 5%
HARD_STOP_CONSEC_LOSSES = 5     # 5 stops consecutivos
HARD_STOP_WORST_LOSS = -0.065   # uma perda pior que -6,5%


def hard_stop_triggered(metrics: dict[str, Any]) -> str | None:
    """Devolve o motivo da paragem imediata, ou None se não há paragem."""
    if metrics["total_profit_abs"] <= HARD_STOP_LOSS_ABS:
        return f"perda_acumulada {metrics['total_profit_abs']} USDT <= -0,50 USDT"
    if metrics["max_drawdown_pct"] > HARD_STOP_MAX_DD_PCT:
        return f"drawdown {metrics['max_drawdown_pct']}% > 5%"
    if metrics["max_consecutive_losses"] >= HARD_STOP_CONSEC_LOSSES:
        return f"{metrics['max_consecutive_losses']} derrotas consecutivas (>= 5)"
    worst = min(
        (t["profit_ratio"] for t in metrics.get("_trades", [])),
        default=0.0,
    )
    if worst < HARD_STOP_WORST_LOSS:
        return f"pior perda {worst:.2%} < -6,5%"
    return None


def _new_params(current: dict[str, Any], **changes: Any) -> dict[str, Any]:
    updated = deepcopy(current)
    for key, value in changes.items():
        if key == "minimal_roi":
            updated["minimal_roi"] = dict(value)
        else:
            updated[key] = value
    return updated


def _proposal(rule: str, reason: str, current: dict[str, Any],
              proposed: dict[str, Any], decision: str,
              flags: list[str]) -> dict[str, Any]:
    changed = {
        key: {"atual": current[key], "proposto": proposed[key]}
        for key in proposed
        if proposed[key] != current[key]
    }
    return {
        "regra": rule,
        "motivo": reason,
        "decisao": decision,
        "parametros_atuais": deepcopy(current),
        "parametros_propostos": deepcopy(proposed),
        "mudancas": changed,
        "sinalizacoes_para_humano": flags,
        "backtest_revalidacao": "PENDENTE",
    }


def evaluate(metrics: dict[str, Any], trades: list[dict[str, Any]],
             days_elapsed: float, current_params: dict[str, Any] | None = None,
             adjustments_last_14d: int = 0) -> dict[str, Any]:
    """Avalia um ciclo e devolve a proposta (ver docstring do módulo)."""
    params = deepcopy(current_params) if current_params else deepcopy(APPROVED_PARAMS)
    flags: list[str] = []

    # --- Sinalizações R6 / R7 (nunca ajustam sozinhas) -------------------
    for pair, info in metrics.get("by_pair", {}).items():
        if info["trades"] >= 4 and info["wins"] == 0 and info["profit_abs"] < -0.30:
            flags.append(
                f"R6: par {pair} com {info['trades']} fechadas, 0 vitorias, "
                f"perda acumulada {info['profit_abs']} USDT — decidir com humano; "
                "pares nao saem da whitelist automaticamente"
            )
    if metrics["closed_trades"] == 0 and days_elapsed >= 7:
        flags.append("R7: SEM_SINAL_7D — 0 operacoes fechadas em 7 dias; nao afrouxar gates")

    # --- Paragem imediata (projeto §4.3) ----------------------------------
    metrics_with_trades = dict(metrics)
    metrics_with_trades["_trades"] = trades
    stop_reason = hard_stop_triggered(metrics_with_trades)
    if stop_reason:
        return _proposal(
            "HARD_STOP", f"paragem imediata: {stop_reason}", params, params,
            "PROPOR_PARA_HUMANO", flags + [f"parar dry-run: {stop_reason}"],
        )

    # --- R5: drawdown a aproximar-se do limite ---------------------------
    if metrics["max_drawdown_pct"] > 3.0:
        return _proposal(
            "R5",
            f"drawdown {metrics['max_drawdown_pct']}% > 3% (limite 5%) — pausar novas entradas",
            params, params, "APLICAR_NO_DRYRUN",
            flags + ["pausa de novas entradas no dry-run ate avaliacao humana"],
        )

    # --- R4: derrotas consecutivas (defesa, sem esperar pela amostra) -----
    if metrics["max_consecutive_losses"] >= 3:
        proposed = _new_params(
            params,
            max_open_trades=1,
            stoploss_guard_trade_limit=2,
            stoploss_guard_stop_duration_candles=12,
        )
        return _proposal(
            "R4",
            f"{metrics['max_consecutive_losses']} derrotas consecutivas — modo defensivo",
            params, proposed, "APLICAR_NO_DRYRUN", flags,
        )

    # --- Amostra mínima para otimização (R1/R2/R3) -----------------------
    enough, sample_reason = sample_is_enough(metrics, days_elapsed)
    if not enough:
        return _proposal(
            "SEM_AJUSTE", sample_reason, params, params, "SEM_AJUSTE", flags,
        )
    if adjustments_last_14d >= 2:
        return _proposal(
            "SEM_AJUSTE",
            f"limite de 2 ajustes por 14 dias ja atingido ({adjustments_last_14d})",
            params, params, "PROPOR_PARA_HUMANO",
            flags + ["terceiro ajuste em 14 dias exige aprovacao humana expressa"],
        )

    pf = metrics["profit_factor"]
    pf = float("inf") if pf is None else pf

    # --- R1: stops a mais --------------------------------------------------
    if metrics["stop_exit_share"] >= 0.50 and pf < 1.0:
        stop_losses = [
            float(t["profit_ratio"]) for t in trades
            if str(t.get("exit_reason")) in
            {"stoploss_on_exchange", "stop_loss", "trailing_stop_loss"}
        ]
        avg_stop = sum(stop_losses) / len(stop_losses) if stop_losses else 0.0
        if avg_stop < -0.05:
            return _proposal(
                "R1",
                "stops a mais, mas perda media por stop ja pior que -5% — problema "
                "pode ser de execucao (stop limitado a 99% do gatilho), nao do parametro",
                params, params, "PROPOR_PARA_HUMANO", flags,
            )
        if params["stoploss"] > -0.030:
            proposed = _new_params(params, stoploss=round(params["stoploss"] + 0.005, 3))
            return _proposal(
                "R1",
                f"{metrics['stop_exit_share']:.0%} das fechadas por stop e PF {metrics['profit_factor']} < 1,0 — apertar stop",
                params, proposed, "APLICAR_NO_DRYRUN", flags,
            )
        if params["cooldown_candles"] < 5:
            proposed = _new_params(params, cooldown_candles=params["cooldown_candles"] + 1)
            return _proposal(
                "R1",
                f"{metrics['stop_exit_share']:.0%} das fechadas por stop e PF {metrics['profit_factor']} < 1,0 — aumentar cooldown",
                params, proposed, "APLICAR_NO_DRYRUN", flags,
            )
        return _proposal(
            "R1", "stops a mais, mas stop e cooldown ja estao nos limites",
            params, params, "PROPOR_PARA_HUMANO", flags,
        )

    # --- R2: vitórias não chegam ao ROI ------------------------------------
    wins = [t for t in trades if float(t["profit_abs"]) > 0]
    wins_ge_3pct = sum(1 for t in wins if float(t["profit_ratio"]) >= 0.03)
    if wins_ge_3pct == 0 and metrics["avg_win_ratio"] < 0.015:
        new_roi = {
            key: max(ROI_FLOOR[key], round(params["minimal_roi"][key] - ROI_STEP[key], 3))
            for key in ("0", "1440", "2880")
        }
        if new_roi != params["minimal_roi"]:
            proposed = _new_params(params, minimal_roi=new_roi)
            return _proposal(
                "R2",
                "0 vitorias >= 3% e ganho medio "
                f"{metrics['avg_win_ratio']:.2%} < 1,5% — baixar ROI um passo",
                params, proposed, "APLICAR_NO_DRYRUN", flags,
            )
        return _proposal(
            "R2", "vitorias nao chegam ao ROI, mas o ROI ja esta no piso — problema e a entrada",
            params, params, "PROPOR_PARA_HUMANO", flags,
        )

    # --- R3: saídas por sinal demasiado cedo -------------------------------
    early_exits = [
        t for t in trades
        if str(t.get("exit_reason")) == "exit_signal" and float(t["profit_ratio"]) < 0.005
    ]
    if len(early_exits) >= 5:
        if params["bb_pos_exit"] < 0.90:
            proposed = _new_params(params, bb_pos_exit=round(params["bb_pos_exit"] + 0.05, 2))
            return _proposal(
                "R3",
                f"{len(early_exits)} saidas por exit_signal com lucro < +0,5% — subir bb_pos_exit",
                params, proposed, "APLICAR_NO_DRYRUN", flags,
            )
        if params["rsi_exit"] < 80:
            proposed = _new_params(params, rsi_exit=params["rsi_exit"] + 5)
            return _proposal(
                "R3",
                f"{len(early_exits)} saidas por exit_signal com lucro < +0,5% — subir rsi_exit",
                params, proposed, "APLICAR_NO_DRYRUN", flags,
            )
        return _proposal(
            "R3", "saidas precoces por exit_signal, mas fasquias ja estao nos limites",
            params, params, "PROPOR_PARA_HUMANO", flags,
        )

    return _proposal(
        "SEM_AJUSTE",
        "nenhuma regra disparou neste ciclo",
        params, params, "SEM_AJUSTE", flags,
    )
