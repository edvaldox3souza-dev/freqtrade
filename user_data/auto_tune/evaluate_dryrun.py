#!/usr/bin/env python3
"""CLI do avaliador (projeto §3.4 e §5.2).

Lê o CSV guardado pelo coletor, calcula as métricas (§2), verifica a
amostra mínima e escreve UMA proposta de ajuste por ciclo:

    tuning-proposal-YYYY-MM-DD.json

Uso:
    python3 evaluate_dryrun.py --trades dryrun-trades.csv \\
        --params strategy_params_riskexits.json \\
        --days 14 --out-dir /caminho/para/propostas

O ficheiro da proposta é a única fonte de verdade do ciclo: sem ele,
nenhum ajuste existe. Este CLI NÃO aplica parâmetros e NÃO faz deploy —
só escreve a proposta. A aplicação exige backtest de revalidação (§4.2)
e, no live, aprovação expressa do Leandro.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from user_data.auto_tune.evaluator import evaluate  # noqa: E402
from user_data.auto_tune.metrics import compute_metrics  # noqa: E402
from user_data.auto_tune.params import load_params  # noqa: E402


def _read_trades(csv_path: Path) -> list[dict]:
    trades: list[dict] = []
    with csv_path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if str(row.get("is_open", "")).lower() in ("true", "1"):
                continue
            try:
                trades.append({
                    "id": row["id"],
                    "pair": row["pair"],
                    "enter_tag": row.get("enter_tag"),
                    "open_date": row.get("open_date"),
                    "close_date": row.get("close_date"),
                    "profit_ratio": float(row["profit_ratio"]),
                    "profit_abs": float(row["profit_abs"]),
                    "exit_reason": row.get("exit_reason"),
                })
            except (KeyError, TypeError, ValueError):
                continue
    return trades


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trades", required=True, help="CSV do coletor")
    parser.add_argument("--params", required=True,
                        help="ficheiro strategy_params_riskexits.json em vigor")
    parser.add_argument("--days", type=float, required=True,
                        help="dias decorridos desde o início do teste / último ajuste")
    parser.add_argument("--wallet", type=float, default=14.713,
                        help="carteira dry-run em USDT (padrão 14.713)")
    parser.add_argument("--adjustments-last-14d", type=int, default=0,
                        help="ajustes já aplicados nos últimos 14 dias")
    parser.add_argument("--out-dir", required=True, help="diretório das propostas")
    args = parser.parse_args(argv)

    trades = _read_trades(Path(args.trades))
    params = load_params(args.params)
    metrics = compute_metrics(trades, wallet=args.wallet)
    proposal = evaluate(metrics, trades, args.days, params, args.adjustments_last_14d)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"tuning-proposal-{today}.json"
    document = {
        "data": today,
        "amostra": {
            "operacoes_fechadas": metrics["closed_trades"],
            "dias_decorridos": args.days,
            "parametros_em_vigor": params,
        },
        "metricas": metrics,
        "proposta": proposal,
    }
    out_path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"proposta escrita: {out_path}")
    print(f"regra={proposal['regra']} decisao={proposal['decisao']} motivo={proposal['motivo']}")
    for flag in proposal["sinalizacoes_para_humano"]:
        print(f"sinalizacao: {flag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
