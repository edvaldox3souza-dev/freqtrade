"""Registo de parâmetros ajustáveis da RenderQuantV4_RiskExits.

Fase 2 do ciclo automático de dry-run (projeto em
``~/workspace/your_files/ciclo-automatico-dryrun.md``).

Princípios (projeto §3 e §5.2):
- Os parâmetros ajustáveis vivem num ÚNICO ficheiro JSON, lido pela
  estratégia no arranque — nunca espalhados pelo código.
- Se o ficheiro for inválido, estiver em falta ou trouxer um valor fora
  dos limites, usa-se SEMPRE os parâmetros originais aprovados e regista-se
  o erro (fail-closed). Nunca se negoceia com parâmetros inválidos.
- Este módulo NÃO depende do Freqtrade: pode ser importado e testado
  isoladamente, sem o bot a correr.

Parâmetros que NUNCA podem estar neste ficheiro (projeto §3.3):
stake/carteira, alavancagem/margem/futuros, short, remover/afrouxar o
stoploss, DCA, timeframe (4h), pares, chaves API, Telegram, dry_run,
force_entry_enable, ligar/desligar o live, afrouxar proteções, gates de
risco (confirm_trade_entry). Qualquer chave desconhecida no JSON é
rejeitada.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Parâmetros originais aprovados (branch fix/risk-exits-v1, commits d7fb444
# + b5db9d5). Estes são os valores de referência e o destino do rollback
# (projeto §4.4). Lidos no código de RenderQuantV4_RiskExits.py.
# ---------------------------------------------------------------------------
APPROVED_PARAMS: dict[str, Any] = {
    "stoploss": -0.035,
    "minimal_roi": {"0": 0.030, "1440": 0.020, "2880": 0.015},
    "bb_pos_exit": 0.80,
    "rsi_exit": 70,
    "cooldown_candles": 3,
    "stoploss_guard_trade_limit": 3,
    "stoploss_guard_stop_duration_candles": 6,
    "max_open_trades": 3,
}

# Intervalos fechados (projeto §3.2). Nenhum ajuste pode sair daqui.
BOUNDS: dict[str, tuple[float, float]] = {
    "stoploss": (-0.045, -0.025),  # nunca mais apertado que -2,5% nem mais largo que -4,5%
    "bb_pos_exit": (0.80, 0.90),
    "rsi_exit": (70, 80),
    "cooldown_candles": (3, 5),
    "stoploss_guard_trade_limit": (2, 3),
    "stoploss_guard_stop_duration_candles": (6, 12),
    "max_open_trades": (1, 3),
}

# ROI: chaves fixas e pisos por chave (projeto §3.2, regra R2).
ROI_KEYS = ("0", "1440", "2880")
ROI_FLOOR: dict[str, float] = {"0": 0.020, "1440": 0.010, "2880": 0.005}
ROI_CEILING: dict[str, float] = {"0": 0.030, "1440": 0.020, "2880": 0.015}
# Passo da regra R2: 3/2/1,5% -> 2,5/1,5/1,0%.
ROI_STEP: dict[str, float] = {"0": 0.005, "1440": 0.005, "2880": 0.005}


def _validate(params: dict[str, Any]) -> list[str]:
    """Valida um dicionário de parâmetros. Devolve a lista de erros (vazia = válido)."""
    errors: list[str] = []
    if not isinstance(params, dict):
        return ["parametros_nao_sao_um_objeto_json"]
    # Chaves com "_" inicial são metadados (ex. "_comentario") e são ignoradas.
    unknown = sorted(
        k for k in set(params) - set(APPROVED_PARAMS) if not k.startswith("_")
    )
    if unknown:
        errors.append(f"chaves_desconhecidas: {unknown}")
    for key, (lo, hi) in BOUNDS.items():
        if key not in params:
            errors.append(f"chave_em_falta: {key}")
            continue
        value = params[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{key}: nao_e_numero ({value!r})")
            continue
        if not lo <= float(value) <= hi:
            errors.append(f"{key}: {value} fora de [{lo}, {hi}]")
    roi = params.get("minimal_roi")
    if not isinstance(roi, dict):
        errors.append("minimal_roi: nao_e_um_objeto")
    else:
        if sorted(roi) != sorted(ROI_KEYS):
            errors.append(f"minimal_roi: chaves invalidas {sorted(roi)}")
        for key in ROI_KEYS:
            if key in roi:
                value = roi[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    errors.append(f"minimal_roi.{key}: nao_e_numero ({value!r})")
                elif not ROI_FLOOR[key] <= float(value) <= ROI_CEILING[key]:
                    errors.append(
                        f"minimal_roi.{key}: {value} fora de "
                        f"[{ROI_FLOOR[key]}, {ROI_CEILING[key]}]"
                    )
    return errors


def load_params(path: str | Path) -> dict[str, Any]:
    """Carrega os parâmetros do ficheiro JSON.

    Fail-closed (projeto §5.2): qualquer problema — ficheiro em falta,
    JSON inválido, chaves desconhecidas, valor fora dos limites — devolve
    uma cópia dos parâmetros originais aprovados e regista o erro.
    """
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.error("auto-tune: ficheiro de parametros em falta: %s — a usar os aprovados", path)
        return dict(APPROVED_PARAMS)
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("auto-tune: ficheiro de parametros invalido (%s): %s — a usar os aprovados", path, exc)
        return dict(APPROVED_PARAMS)
    errors = _validate(raw)
    if errors:
        logger.error("auto-tune: parametros rejeitados (%s): %s — a usar os aprovados", path, errors)
        return dict(APPROVED_PARAMS)
    # Normalizar tipos (rsi_exit / velas são inteiros).
    out = dict(raw)
    out["minimal_roi"] = {k: float(v) for k, v in raw["minimal_roi"].items()}
    for key in ("rsi_exit", "cooldown_candles", "stoploss_guard_trade_limit",
                "stoploss_guard_stop_duration_candles", "max_open_trades"):
        out[key] = int(out[key])
    out["stoploss"] = float(out["stoploss"])
    out["bb_pos_exit"] = float(out["bb_pos_exit"])
    return out


def default_params_path() -> Path:
    """Caminho padrão do ficheiro de parâmetros dentro de user_data."""
    return Path("user_data") / "strategy_params_riskexits.json"
