"""Previsão semanal de casos de SRAG com validação walk-forward.

A série é a contagem de casos por semana epidemiológica (data dos primeiros sintomas).
Cada horizonte (1 a 4 semanas à frente) tem o seu próprio modelo ("estratégia direta"),
treinado só com o que já era conhecido na data de origem. A validação é *walk-forward*:
para cada semana de origem, o modelo é treinado com o passado e testado na semana prevista,
sem nunca olhar para o futuro.

Modelos comparados:
- ``naive``: repete a última semana (piso que todo modelo precisa vencer);
- ``seasonal_naive``: repete a mesma semana do ano anterior;
- ``media_4s``: média das últimas 4 semanas;
- ``ridge``: regressão linear regularizada sobre os atrasos;
- ``random_forest``: floresta aleatória sobre atrasos, médias móveis e sazonalidade;
- ``gradient_boosting``: gradient boosting em histograma.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor, RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from srag.utils.epi_weeks import get_epi_week

if TYPE_CHECKING:
    from collections.abc import Callable

HORIZONS: Final = (1, 2, 3, 4)
DEFAULT_MIN_TRAIN: Final = 78  # semanas de histórico antes da primeira previsão avaliada
DEFAULT_REFIT_EVERY: Final = 4
MIN_SERIES_WEEKS: Final = 104  # 2 anos: sem isso não há como validar com sazonalidade
DEFAULT_DROP_LAST: Final = 2  # as últimas semanas ainda estão incompletas (atraso de notificação)
INTERVAL_LEVEL: Final = 0.8
MIN_RESIDUALS_FOR_INTERVAL: Final = 20
_WEEKS_PER_YEAR: Final = 52
_LAGS: Final = tuple(range(8))  # y[t], y[t-1], ..., y[t-7]
_ROLLING: Final = (4, 8, 13)
_SEASONAL_PERIOD: Final = 52.18


class Regressor(Protocol):
    """O pedaço do contrato do scikit-learn que o módulo usa."""

    def fit(self, X: np.ndarray, y: np.ndarray) -> object:  # noqa: N803
        """Treina o modelo."""
        ...

    def predict(self, X: np.ndarray) -> np.ndarray:  # noqa: N803
        """Prevê o alvo (em log1p)."""
        ...


BASELINES: Final = ("naive", "seasonal_naive", "media_4s")
ML_MODELS: Final = ("ridge", "random_forest", "gradient_boosting")
MODEL_LABELS: Final = {
    "naive": "Última semana",
    "seasonal_naive": "Mesma semana do ano anterior",
    "media_4s": "Média das últimas 4 semanas",
    "ridge": "Regressão linear (Ridge)",
    "random_forest": "Random Forest",
    "gradient_boosting": "Gradient Boosting",
}


def _make_model(name: str, n_estimators: int = 200) -> Regressor:
    if name == "ridge":
        pipeline = make_pipeline(
            SimpleImputer(strategy="median"), StandardScaler(), Ridge(alpha=3.0)
        )
        return cast("Regressor", pipeline)
    if name == "random_forest":
        return RandomForestRegressor(
            n_estimators=n_estimators,
            min_samples_leaf=2,
            max_features=0.5,
            random_state=0,
            n_jobs=1,
        )
    if name == "gradient_boosting":
        return HistGradientBoostingRegressor(
            max_depth=3,
            learning_rate=0.05,
            max_iter=200,
            min_samples_leaf=10,
            l2_regularization=1.0,
            random_state=0,
        )
    msg = f"Modelo desconhecido: {name}"
    raise ValueError(msg)


# --------------------------------------------------------------------------- série


def weekly_series(df: pd.DataFrame, drop_last: int = DEFAULT_DROP_LAST) -> pd.Series:
    """Casos por semana epidemiológica, indexados pelo domingo da semana, sem buracos.

    As ``drop_last`` últimas semanas saem: o atraso de notificação deixa essas contagens
    incompletas e o modelo aprenderia uma queda que não existe.
    """
    empty = pd.Series(dtype="float64", index=pd.DatetimeIndex([]))
    if df.empty or "DT_SIN_PRI" not in df.columns:
        return empty
    dates = pd.to_datetime(df["DT_SIN_PRI"], errors="coerce").dropna()
    if dates.empty:
        return empty
    sundays = dates.dt.normalize() - pd.to_timedelta((dates.dt.weekday + 1) % 7, unit="D")
    counts = sundays.value_counts().sort_index().astype("float64")
    full = pd.date_range(counts.index.min(), counts.index.max(), freq="7D")
    series = counts.reindex(full, fill_value=0.0)
    series.index.name = "week_start"
    return series.iloc[: len(series) - drop_last] if drop_last > 0 else series


def _epi_week_of(day: date) -> int:
    return get_epi_week(day)[1] or 1


def _week_dates(series: pd.Series) -> list[date]:
    """Os domingos que indexam a série, como ``date``."""
    return [date.fromisoformat(str(stamp)[:10]) for stamp in series.index]


# ------------------------------------------------------------------ atributos


def _features(log_y: np.ndarray, dates: list[date], origin: int, horizon: int) -> list[float]:
    """Atributos de uma previsão feita na semana ``origin`` para ``origin + horizon``."""
    row = [float(log_y[origin - lag]) if origin - lag >= 0 else math.nan for lag in _LAGS]
    for window in _ROLLING:
        start = max(0, origin - window + 1)
        row.append(float(log_y[start : origin + 1].mean()))
    row.append(float(log_y[origin] - log_y[origin - 4]) if origin >= 4 else math.nan)
    target = dates[origin] + timedelta(weeks=horizon)
    angle = 2 * math.pi * _epi_week_of(target) / _SEASONAL_PERIOD
    row += [math.sin(angle), math.cos(angle)]
    ly = origin + horizon - _WEEKS_PER_YEAR  # mesma semana um ano antes
    if 1 <= ly <= origin:
        row.append(float(log_y[ly - 1 : min(ly + 2, origin + 1)].mean()))
    else:
        row.append(math.nan)
    return row


def _design(log_y: np.ndarray, dates: list[date], horizon: int) -> tuple[np.ndarray, np.ndarray]:
    """Matriz X e alvo (log1p do valor ``horizon`` semanas à frente) de todas as origens."""
    n = len(log_y)
    origins = range(0, n - horizon)
    x = np.array([_features(log_y, dates, o, horizon) for o in origins], dtype="float64")
    y = log_y[horizon:]
    return x.reshape(len(origins), -1), y


# -------------------------------------------------------------------- baselines


def _baseline(name: str, y: np.ndarray, origin: int, horizon: int) -> float:
    if name == "seasonal_naive":
        idx = origin + horizon - _WEEKS_PER_YEAR
        if 0 <= idx <= origin:
            return float(y[idx])
    if name == "media_4s":
        return float(y[max(0, origin - 3) : origin + 1].mean())
    return float(y[origin])


# ------------------------------------------------------------------ validação


@dataclass(frozen=True)
class ModelScore:
    """Erro de um modelo em um horizonte, medido fora da amostra."""

    model: str
    horizon: int
    n: int
    mae: float
    rmse: float
    wape: float
    bias: float
    skill: float  # 1 - MAE/MAE do naive: > 0 vence o piso, <= 0 não adiciona nada
    coverage: float | None  # fração dos reais dentro do intervalo de 80%
    residuals: np.ndarray  # log-resíduos (real - previsto), na ordem das origens
    predictions: np.ndarray
    actuals: np.ndarray


def _interval_coverage(
    log_resid: np.ndarray, pred: np.ndarray, actual: np.ndarray
) -> float | None:
    """Cobertura fora da amostra: o intervalo de cada ponto usa só os resíduos anteriores."""
    lo_q, hi_q = (1 - INTERVAL_LEVEL) / 2, 1 - (1 - INTERVAL_LEVEL) / 2
    hits = total = 0
    for i in range(MIN_RESIDUALS_FOR_INTERVAL, len(pred)):
        past = log_resid[:i]
        low = max(0.0, math.expm1(math.log1p(pred[i]) + float(np.quantile(past, lo_q))))
        high = math.expm1(math.log1p(pred[i]) + float(np.quantile(past, hi_q)))
        hits += int(low <= actual[i] <= high)
        total += 1
    return hits / total if total else None


def _walk_forward(
    name: str,
    log_y: np.ndarray,
    dates: list[date],
    horizon: int,
    min_train: int,
    refit_every: int,
    n_estimators: int,
) -> tuple[np.ndarray, np.ndarray]:
    """(previsões, reais) em contagens, para cada origem a partir de ``min_train``."""
    n = len(log_y)
    y_counts = np.expm1(log_y)
    origins = list(range(min_train - 1, n - horizon))
    preds: list[float] = []
    if name in BASELINES:
        preds = [_baseline(name, y_counts, o, horizon) for o in origins]
    else:
        x_all, y_all = _design(log_y, dates, horizon)
        model: Regressor | None = None
        for k, origin in enumerate(origins):
            if model is None or k % refit_every == 0:
                # só entram alvos já conhecidos na origem: o alvo da linha s é y[s+horizon]
                known = origin - horizon + 1
                model = _make_model(name, n_estimators)
                model.fit(x_all[:known], y_all[:known])
            row = np.array([_features(log_y, dates, origin, horizon)], dtype="float64")
            preds.append(max(0.0, math.expm1(float(model.predict(row)[0]))))
    actual = y_counts[[o + horizon for o in origins]]
    return np.array(preds, dtype="float64"), actual


def evaluate_models(
    series: pd.Series,
    models: tuple[str, ...] = (*BASELINES, *ML_MODELS),
    horizons: tuple[int, ...] = HORIZONS,
    min_train: int = DEFAULT_MIN_TRAIN,
    refit_every: int = DEFAULT_REFIT_EVERY,
    n_estimators: int = 200,
) -> list[ModelScore]:
    """Validação walk-forward de cada modelo em cada horizonte."""
    if len(series) < MIN_SERIES_WEEKS:
        return []
    log_y = np.log1p(series.to_numpy(dtype="float64"))
    dates = _week_dates(series)
    scores: list[ModelScore] = []
    naive_mae: dict[int, float] = {}
    ordered = ("naive", *[m for m in models if m != "naive"])
    for horizon in horizons:
        for name in ordered:
            pred, actual = _walk_forward(
                name, log_y, dates, horizon, min_train, refit_every, n_estimators
            )
            err = actual - pred
            mae = float(np.abs(err).mean())
            if name == "naive":
                naive_mae[horizon] = mae
            total = float(actual.sum())
            resid = np.log1p(actual) - np.log1p(pred)
            scores.append(
                ModelScore(
                    model=name,
                    horizon=horizon,
                    n=len(actual),
                    mae=mae,
                    rmse=float(np.sqrt((err**2).mean())),
                    wape=float(np.abs(err).sum() / total) if total else math.nan,
                    bias=float(err.mean()),
                    skill=1 - mae / naive_mae[horizon] if naive_mae[horizon] else math.nan,
                    coverage=_interval_coverage(resid, pred, actual),
                    residuals=resid,
                    predictions=pred,
                    actuals=actual,
                )
            )
    return [s for s in scores if s.model in models]


def summarize_scores(scores: list[ModelScore]) -> list[dict[str, Any]]:
    """Uma linha por modelo, com as médias entre horizontes, da melhor para a pior."""
    rows: list[dict[str, Any]] = []
    for name in dict.fromkeys(s.model for s in scores):
        mine = [s for s in scores if s.model == name]
        coverage = [s.coverage for s in mine if s.coverage is not None]
        rows.append(
            {
                "model": name,
                "label": MODEL_LABELS.get(name, name),
                "mae": round(float(np.mean([s.mae for s in mine])), 2),
                "rmse": round(float(np.mean([s.rmse for s in mine])), 2),
                "wape": round(float(np.mean([s.wape for s in mine])) * 100, 1),
                "skill": round(float(np.mean([s.skill for s in mine])) * 100, 1),
                "coverage": round(float(np.mean(coverage)) * 100, 1) if coverage else None,
                "by_horizon": [
                    {
                        "horizon": s.horizon,
                        "mae": round(s.mae, 2),
                        "wape": round(s.wape * 100, 1),
                        "skill": round(s.skill * 100, 1),
                    }
                    for s in mine
                ],
            }
        )
    return sorted(rows, key=lambda row: row["mae"])


# ------------------------------------------------------------------- previsão


def _interval(point: float, resid: np.ndarray) -> tuple[float, float]:
    if len(resid) < MIN_RESIDUALS_FOR_INTERVAL:
        return point, point
    lo_q, hi_q = (1 - INTERVAL_LEVEL) / 2, 1 - (1 - INTERVAL_LEVEL) / 2
    low = math.expm1(math.log1p(point) + float(np.quantile(resid, lo_q)))
    high = math.expm1(math.log1p(point) + float(np.quantile(resid, hi_q)))
    return max(0.0, low), max(point, high)


def forecast_next(
    series: pd.Series,
    scores: list[ModelScore],
    model: str | None = None,
    n_estimators: int = 300,
) -> dict[str, Any]:
    """Previsão das próximas semanas com o modelo escolhido (o de menor MAE, por padrão)."""
    if not scores:
        return {"model": None, "weeks": []}
    chosen = model or str(summarize_scores(scores)[0]["model"])
    log_y = np.log1p(series.to_numpy(dtype="float64"))
    y_counts = np.expm1(log_y)
    dates = _week_dates(series)
    origin = len(series) - 1
    weeks: list[dict[str, Any]] = []
    for horizon in sorted({s.horizon for s in scores}):
        if chosen in BASELINES:
            point = _baseline(chosen, y_counts, origin, horizon)
        else:
            x_all, y_all = _design(log_y, dates, horizon)
            fitted = _make_model(chosen, n_estimators)
            fitted.fit(x_all, y_all)
            row = np.array([_features(log_y, dates, origin, horizon)], dtype="float64")
            point = max(0.0, math.expm1(float(fitted.predict(row)[0])))
        resid = next(s.residuals for s in scores if s.model == chosen and s.horizon == horizon)
        low, high = _interval(point, resid)
        start = dates[origin] + timedelta(weeks=horizon)
        year, week = get_epi_week(start)
        weeks.append(
            {
                "horizon": horizon,
                "week_start": start.isoformat(),
                "epi_year": year,
                "epi_week": week,
                "forecast": round(point, 1),
                "low": round(low, 1),
                "high": round(high, 1),
            }
        )
    return {"model": chosen, "label": MODEL_LABELS.get(chosen, chosen), "weeks": weeks}


def build_forecast(
    df: pd.DataFrame,
    models: tuple[str, ...] = (*BASELINES, *ML_MODELS),
    min_train: int = DEFAULT_MIN_TRAIN,
    refit_every: int = DEFAULT_REFIT_EVERY,
    n_estimators: int = 200,
    drop_last: int = DEFAULT_DROP_LAST,
    on_score: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Série, validação de todos os modelos e previsão das próximas semanas."""
    series = weekly_series(df, drop_last=drop_last)
    if len(series) < MIN_SERIES_WEEKS:
        return {
            "status": "ready",
            "enough_history": False,
            "min_weeks": MIN_SERIES_WEEKS,
            "history_weeks": len(series),
            "models": [],
            "forecast": {"model": None, "weeks": []},
            "history": [],
        }
    scores = evaluate_models(series, models, HORIZONS, min_train, refit_every, n_estimators)
    if on_score:
        on_score("validação concluída")
    recent = series.iloc[-52:]
    return {
        "status": "ready",
        "enough_history": True,
        "min_weeks": MIN_SERIES_WEEKS,
        "history_weeks": len(series),
        "last_week": _week_dates(series)[-1].isoformat(),
        "validated_points": scores[0].n if scores else 0,
        "models": summarize_scores(scores),
        "forecast": forecast_next(series, scores),
        "history": [
            {"week_start": day.isoformat(), "cases": int(v)}
            for day, v in zip(_week_dates(recent), recent.to_numpy(), strict=True)
        ],
    }
