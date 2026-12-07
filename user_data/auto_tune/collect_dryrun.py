#!/usr/bin/env python3
"""Coletor externo do dry-run (projeto §1.3).

Chama a API REST do Freqtrade do dry-run e guarda os dados FORA do Render
(o SQLite do dry-run é efémero: perde-se ao hibernar, reiniciar ou fazer
redeploy). Frequência prevista: a cada 6h e após cada operação fechada.

Uso:
    DRYRUN_API_URL=https://tradefreeqdryrun.onrender.com \\
    DRYRUN_API_USER=freqtrader DRYRUN_API_PASSWORD='<do fluxo seguro>' \\
    python3 collect_dryrun.py --out-dir /caminho/para/dados

- A senha NUNCA vai para ficheiros, logs ou documentos: vem de variável
  de ambiente (no Render, é a FREQTRADE__API_SERVER__PASSWORD do serviço
  TradeFreeqDryRun).
- Formato append-only, nunca sobrescrever:
  - dryrun-trades.csv — uma linha por operação fechada (+ coletado_em, fonte).
  - dryrun-snapshots.jsonl — um objeto JSON por coleta.
  - dryrun-events.log — erros, hibernações, divergências.
- Deduplicação por id da operação. Se a API trouxer MENOS operações do
  que o CSV guardado, marca PERDA_DE_DADOS_SUSPEITA e NÃO apaga o CSV.
- Se a API estiver fora do ar (hibernação), regista API_INDISPONIVEL e
  sai sem decidir nada (código 0, sem dados — nunca inventa métricas).
- O coletor NUNCA envia ordens, nunca usa force_entry/force_exit, nunca
  muda initial_state, nunca toca no live.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

TRADE_FIELDS = [
    "id", "pair", "enter_tag", "open_date", "close_date", "stake_amount",
    "open_rate", "close_rate", "profit_ratio", "profit_abs", "exit_reason",
    "trade_duration", "is_open",
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log(events_path: Path, message: str) -> None:
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(f"{_now_iso()} {message}\n")


class DryRunApi:
    """Cliente mínimo da API do Freqtrade (só stdlib)."""

    def __init__(self, base_url: str, username: str, password: str):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self._token: str | None = None

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        if self._token:
            req.add_header("Authorization", f"Bearer {self._token}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"API {method} {path} -> HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"API {method} {path} -> sem ligacao ({exc.reason})") from exc

    def login(self) -> None:
        result = self._request("POST", "/api/v1/token/login",
                               {"username": self.username, "password": self.password})
        self._token = result.get("access_token")
        if not self._token:
            raise RuntimeError("login na API do dry-run sem access_token")

    def trades(self) -> list[dict]:
        result = self._request("GET", "/api/v1/trades?limit=500")
        return result.get("trades", []) if isinstance(result, dict) else result

    def profit(self) -> dict:
        return self._request("GET", "/api/v1/profit")

    def status(self) -> dict:
        return self._request("GET", "/api/v1/status")


def _normalize(trade: dict) -> dict:
    """Normaliza uma operação da API para o formato do CSV (projeto §1.2)."""
    return {
        "id": trade.get("id"),
        "pair": trade.get("pair"),
        "enter_tag": trade.get("enter_tag"),
        "open_date": trade.get("open_date"),
        "close_date": trade.get("close_date"),
        "stake_amount": trade.get("stake_amount"),
        "open_rate": trade.get("open_rate"),
        "close_rate": trade.get("close_rate"),
        "profit_ratio": trade.get("profit_ratio", trade.get("close_profit")),
        "profit_abs": trade.get("profit_abs", trade.get("close_profit_abs")),
        "exit_reason": trade.get("exit_reason"),
        "trade_duration": trade.get("trade_duration"),
        "is_open": trade.get("is_open", False),
    }


def collect(out_dir: Path, api: DryRunApi) -> int:
    """Uma coleta. Devolve 0 se ok, 2 se a API estava indisponível."""
    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / "dryrun-events.log"
    csv_path = out_dir / "dryrun-trades.csv"
    snapshots_path = out_dir / "dryrun-snapshots.jsonl"

    try:
        api.login()
        raw_trades = api.trades()
        profit = api.profit()
    except RuntimeError as exc:
        _log(events_path, f"API_INDISPONIVEL: {exc}")
        return 2

    closed = [_normalize(t) for t in raw_trades if not t.get("is_open")]
    open_trades = [t for t in raw_trades if t.get("is_open")]

    # Deduplicação por id; conflito de valores é registado, não sobrescrito.
    seen: dict[str, dict] = {}
    if csv_path.exists():
        with csv_path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                seen[str(row["id"])] = row
    new_rows = []
    conflicts = 0
    for trade in closed:
        key = str(trade["id"])
        if key in seen:
            old = seen[key]
            if str(old.get("profit_abs")) != str(trade["profit_abs"]) or \
               str(old.get("exit_reason")) != str(trade["exit_reason"]):
                conflicts += 1
                _log(events_path, f"CONFLITO trade id={key}: valores diferentes da coleta anterior")
            continue
        row = {**trade, "coletado_em": _now_iso(), "fonte": "api"}
        new_rows.append(row)
        seen[key] = row

    if len(closed) < len(seen) - len(new_rows):
        # A API trouxe menos operações do que já tínhamos guardadas.
        _log(events_path,
             f"PERDA_DE_DADOS_SUSPEITA: API com {len(closed)} fechadas, "
             f"CSV com {len(seen) - len(new_rows)} — CSV mantido, nada apagado")
        data_loss_suspected = True
    else:
        data_loss_suspected = False

    write_header = not csv_path.exists()
    with csv_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=TRADE_FIELDS + ["coletado_em", "fonte"])
        if write_header:
            writer.writeheader()
        writer.writerows(new_rows)

    snapshot = {
        "coletado_em": _now_iso(),
        "fonte": "api",
        "operacoes_abertas": len(open_trades),
        "operacoes_fechadas_api": len(closed),
        "operacoes_fechadas_guardadas": len(seen),
        "novas_operacoes": len(new_rows),
        "conflitos": conflicts,
        "perda_de_dados_suspeita": data_loss_suspected,
        "lucro": profit,
    }
    with snapshots_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(snapshot, ensure_ascii=False) + "\n")

    _log(events_path,
         f"coleta ok: {len(new_rows)} novas, {len(closed)} fechadas na API, "
         f"{len(open_trades)} abertas, perda_suspeita={data_loss_suspected}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", required=True, help="diretório de guarda (fora do Render)")
    parser.add_argument("--api-url", default=os.environ.get("DRYRUN_API_URL", ""),
                        help="URL base do dry-run (ou DRYRUN_API_URL)")
    args = parser.parse_args(argv)
    username = os.environ.get("DRYRUN_API_USER", "")
    password = os.environ.get("DRYRUN_API_PASSWORD", "")
    if not args.api_url or not username or not password:
        print("ERRO: definir DRYRUN_API_URL, DRYRUN_API_USER e DRYRUN_API_PASSWORD",
              file=sys.stderr)
        return 1
    api = DryRunApi(args.api_url, username, password)
    return collect(Path(args.out_dir), api)


if __name__ == "__main__":
    raise SystemExit(main())
