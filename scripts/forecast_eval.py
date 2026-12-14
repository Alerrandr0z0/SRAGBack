"""Valida os modelos de previsão semanal de casos com os dados reais do SRAG.

Uso (na raiz do SRAGBack, com o banco já carregado):

    uv run python scripts/forecast_eval.py
    uv run python scripts/forecast_eval.py --agents COVID-19 --csv previsoes.csv

Imprime a tabela comparativa (validação walk-forward) e a previsão das próximas 4 semanas.
O CSV traz, para cada modelo e horizonte, a previsão e o valor real de cada semana avaliada,
para você montar os gráficos do relatório.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from srag.api.core import apply_surveillance_filters, get_df  # noqa: E402
from srag.data.analytics.forecast import (  # noqa: E402
    BASELINES,
    DEFAULT_MIN_TRAIN,
    HORIZONS,
    ML_MODELS,
    evaluate_models,
    forecast_next,
    summarize_scores,
    weekly_series,
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agents", nargs="*", help="filtra por agente (ex.: COVID-19 Influenza)")
    parser.add_argument("--min-train", type=int, default=DEFAULT_MIN_TRAIN)
    parser.add_argument("--refit-every", type=int, default=4, help="re-treina a cada N semanas")
    parser.add_argument("--trees", type=int, default=300, help="árvores do Random Forest")
    parser.add_argument("--drop-last", type=int, default=2, help="semanas finais descartadas")
    parser.add_argument("--csv", type=Path, help="grava previsão x real de cada semana avaliada")
    parser.add_argument("--json", type=Path, help="grava o resumo completo em JSON")
    return parser.parse_args()


def main() -> int:
    """Roda a validação e imprime os resultados."""
    args = _parse_args()
    df = get_df()
    df = apply_surveillance_filters(df, None, args.agents, None)
    series = weekly_series(df, drop_last=args.drop_last)
    print(f"Série: {len(series)} semanas ({series.index[0].date()} a {series.index[-1].date()})")
    print(f"Casos: {int(series.sum())} | mediana semanal: {series.median():.0f}")
    scores = evaluate_models(
        series,
        (*BASELINES, *ML_MODELS),
        HORIZONS,
        args.min_train,
        args.refit_every,
        args.trees,
    )
    if not scores:
        print("Histórico insuficiente: são necessárias pelo menos 104 semanas.")
        return 1

    table = summarize_scores(scores)
    print(f"\nValidação walk-forward ({scores[0].n} semanas avaliadas por horizonte)\n")
    print("| Modelo | MAE | RMSE | WAPE % | Ganho vs. última semana % | Cobertura 80% |")
    print("|---|---|---|---|---|---|")
    for row in table:
        cov = "-" if row["coverage"] is None else f"{row['coverage']}%"
        print(
            f"| {row['label']} | {row['mae']} | {row['rmse']} | {row['wape']} | "
            f"{row['skill']} | {cov} |"
        )
    print("\nMAE por horizonte (semanas à frente):")
    for row in table:
        cells = "  ".join(f"h{h['horizon']}={h['mae']}" for h in row["by_horizon"])
        print(f"  {row['label']}: {cells}")

    forecast = forecast_next(series, scores)
    print(f"\nPrevisão com {forecast['label']}:")
    for week in forecast["weeks"]:
        print(
            f"  SE {week['epi_year']}-{week['epi_week']:02d} (início {week['week_start']}): "
            f"{week['forecast']} casos (80%: {week['low']} a {week['high']})"
        )

    if args.csv:
        rows = [
            {"model": s.model, "horizon": s.horizon, "predicted": p, "actual": a}
            for s in scores
            for p, a in zip(s.predictions, s.actuals, strict=True)
        ]
        pd.DataFrame(rows).to_csv(args.csv, index=False)
        print(f"\nCSV gravado em {args.csv}")
    if args.json:
        args.json.write_text(
            json.dumps({"models": table, "forecast": forecast}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
