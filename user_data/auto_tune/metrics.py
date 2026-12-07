"""Métricas do dry-run — fórmulas exatas do projeto §2.1.

Módulo puro (só stdlib): recebe operações fechadas já normalizadas e
devolve as métricas. Calcula-se SÓ sobre operações fechadas; abertas não
contam para lucro nem para fator de lucro.

Uma operação fechada normalizada é um dicionário com, pelo menos:
    id, pair, profit_abs (USDT), profit_ratio (fração, ex. -0.0427),
    exit_reason, open_date, close_date (ISO ou datetime).
Campos em falta são tratados como inválidos e a operação é ignorada
(contada em ``invalid``), nunca adivinhada.

Nunca se calcula aqui "lucro projetado por dia", "lucro anualizado" ou
qualquer projeção de rendimento futuro (projeto §2.1). Só o observado.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import Any


def _parse_date(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _is_valid(trade: dict[str, Any]) -> bool:
    try:
        float(trade["profit_abs"])
        float(trade["profit_ratio"])
    except (KeyError, TypeError, ValueError):
        return False
    if _parse_date(trade.get("close_date")) is None:
        return False
    return True


def compute_metrics(trades: list[dict[str, Any]], wallet: float) -> dict[str, Any]:
    """Calcula as métricas do projeto §2.1 sobre operações fechadas.

    ``wallet`` é a carteira dry-run em USDT (14.713); o drawdown máximo é
    expresso em % dessa carteira.
    """
    valid = [t for t in trades if _is_valid(t)]
    invalid = len(trades) - len(valid)
    # Curva de equity por ordem de fecho.
    valid.sort(key=lambda t: _parse_date(t["close_date"]) or datetime.min)

    n = len(valid)
    wins = [t for t in valid if float(t["profit_abs"]) > 0]
    losses = [t for t in valid if float(t["profit_abs"]) <= 0]
    gross_win = sum(float(t["profit_abs"]) for t in wins)
    gross_loss = -sum(float(t["profit_abs"]) for t in losses)
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else float("inf") if gross_win > 0 else 0.0
    win_rate = (len(wins) / n) if n else 0.0
    avg_win = (sum(float(t["profit_ratio"]) for t in wins) / len(wins)) if wins else 0.0
    avg_loss = (sum(float(t["profit_ratio"]) for t in losses) / len(losses)) if losses else 0.0
    expectancy = win_rate * avg_win - (1 - win_rate) * abs(avg_loss)
    total_profit = sum(float(t["profit_abs"]) for t in valid)

    # Drawdown máximo da curva de equity (em % da carteira).
    equity = 0.0
    peak = 0.0
    max_dd_abs = 0.0
    for t in valid:
        equity += float(t["profit_abs"])
        peak = max(peak, equity)
        max_dd_abs = min(max_dd_abs, equity - peak)
    max_drawdown_pct = (abs(max_dd_abs) / wallet * 100.0) if wallet > 0 else 0.0

    # Derrotas consecutivas (máx.).
    max_consec_losses = 0
    run = 0
    for t in valid:
        if float(t["profit_abs"]) <= 0:
            run += 1
            max_consec_losses = max(max_consec_losses, run)
        else:
            run = 0

    # Duração média em minutos.
    durations: list[float] = []
    for t in valid:
        opened = _parse_date(t.get("open_date"))
        closed = _parse_date(t.get("close_date"))
        if opened and closed:
            durations.append((closed - opened).total_seconds() / 60.0)
    avg_duration_min = sum(durations) / len(durations) if durations else 0.0

    # Por par e por motivo de saída.
    by_pair: dict[str, dict[str, Any]] = {}
    for pair, group in _group(valid, "pair").items():
        w = [t for t in group if float(t["profit_abs"]) > 0]
        by_pair[pair] = {
            "trades": len(group),
            "wins": len(w),
            "profit_abs": round(sum(float(t["profit_abs"]) for t in group), 4),
        }
    by_exit: dict[str, dict[str, Any]] = {}
    for reason, group in _group(valid, "exit_reason").items():
        by_exit[reason] = {
            "trades": len(group),
            "avg_profit_ratio": round(
                sum(float(t["profit_ratio"]) for t in group) / len(group), 4
            ),
            "profit_abs": round(sum(float(t["profit_abs"]) for t in group), 4),
        }

    # Percentagem de saídas por stop (R1): stoploss_on_exchange / stop_loss /
    # trailing_stop_loss sobre o total de fechadas.
    stop_reasons = {"stoploss_on_exchange", "stop_loss", "trailing_stop_loss"}
    stop_exits = sum(1 for t in valid if str(t.get("exit_reason")) in stop_reasons)
    stop_share = (stop_exits / n) if n else 0.0

    return {
        "closed_trades": n,
        "invalid_trades": invalid,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(win_rate, 4),
        "avg_win_ratio": round(avg_win, 4),
        "avg_loss_ratio": round(avg_loss, 4),
        "profit_factor": round(profit_factor, 3) if profit_factor != float("inf") else None,
        "expectancy": round(expectancy, 4),
        "total_profit_abs": round(total_profit, 4),
        "max_drawdown_pct": round(max_drawdown_pct, 3),
        "max_consecutive_losses": max_consec_losses,
        "avg_duration_min": round(avg_duration_min, 1),
        "stop_exit_share": round(stop_share, 4),
        "stop_exits": stop_exits,
        "by_pair": by_pair,
        "by_exit_reason": by_exit,
    }


def _group(trades: list[dict[str, Any]], key: str) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in trades:
        grouped[str(trade.get(key, "desconhecido"))].append(trade)
    return dict(grouped)


def sample_is_enough(metrics: dict[str, Any], days_elapsed: float) -> tuple[bool, str]:
    """Amostra mínima (projeto §2.2): 20 fechadas E 14 dias. Os dois, não um só."""
    if metrics["closed_trades"] < 20:
        return False, f"amostra_insuficiente: {metrics['closed_trades']} fechadas (< 20)"
    if days_elapsed < 14:
        return False, f"amostra_insuficiente: {days_elapsed:.1f} dias (< 14)"
    return True, "amostra_suficiente"
