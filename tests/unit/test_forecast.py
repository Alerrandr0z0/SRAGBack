"""Testes da previsão semanal: série, validação walk-forward e ausência de vazamento."""

from __future__ import annotations

import threading

import numpy as np
import pandas as pd
import pytest

from srag.data.analytics.forecast import (
    MIN_SERIES_WEEKS,
    build_forecast,
    evaluate_models,
    forecast_next,
    summarize_scores,
    weekly_series,
)


def _cases_df(counts: list[int], start: str = "2022-01-02") -> pd.DataFrame:
    """Um DataFrame com ``counts[i]`` casos na semana i (começando no domingo ``start``)."""
    sundays = pd.date_range(start, periods=len(counts), freq="7D")
    rows = [
        d + pd.Timedelta(days=2) for d, n in zip(sundays, counts, strict=True) for _ in range(n)
    ]
    return pd.DataFrame({"DT_SIN_PRI": rows})


def _seasonal_counts(weeks: int, seed: int = 0) -> list[int]:
    rng = np.random.default_rng(seed)
    t = np.arange(weeks)
    lam = 15 + 10 * np.sin(2 * np.pi * t / 52.18)
    return [int(x) for x in rng.poisson(lam)]


class TestWeeklySeries:
    def test_counts_by_week_and_fills_gaps(self) -> None:
        df = _cases_df([3, 0, 2, 4, 1, 1])
        series = weekly_series(df, drop_last=0)
        assert series.tolist() == [3.0, 0.0, 2.0, 4.0, 1.0, 1.0]
        assert series.index[0] == pd.Timestamp("2022-01-02")

    def test_drops_the_incomplete_last_weeks(self) -> None:
        series = weekly_series(_cases_df([3, 2, 4, 1, 1]), drop_last=2)
        assert series.tolist() == [3.0, 2.0, 4.0]

    def test_empty(self) -> None:
        assert weekly_series(pd.DataFrame()).empty
        assert weekly_series(pd.DataFrame({"DT_SIN_PRI": [None]})).empty


class TestEvaluation:
    def test_needs_two_years(self) -> None:
        series = weekly_series(_cases_df(_seasonal_counts(MIN_SERIES_WEEKS - 3)), drop_last=0)
        assert evaluate_models(series) == []
        result = build_forecast(_cases_df(_seasonal_counts(60)))
        assert result["enough_history"] is False
        assert result["forecast"]["weeks"] == []

    def test_scores_and_forecast(self) -> None:
        series = weekly_series(_cases_df(_seasonal_counts(170)), drop_last=0)
        scores = evaluate_models(
            series, ("naive", "media_4s", "ridge", "random_forest"), (1, 4), n_estimators=20
        )
        assert {(s.model, s.horizon) for s in scores} == {
            (m, h) for m in ("naive", "media_4s", "ridge", "random_forest") for h in (1, 4)
        }
        naive = next(s for s in scores if s.model == "naive" and s.horizon == 1)
        assert naive.skill == pytest.approx(0.0)
        assert all(np.isfinite(s.mae) and s.n > 0 for s in scores)
        assert (np.concatenate([s.predictions for s in scores]) >= 0).all()

        table = summarize_scores(scores)
        assert table == sorted(table, key=lambda row: row["mae"])

        forecast = forecast_next(series, scores, n_estimators=20)
        assert [w["horizon"] for w in forecast["weeks"]] == [1, 4]
        for week in forecast["weeks"]:
            assert week["low"] <= week["forecast"] <= week["high"]
        last = series.index[-1]
        assert pd.Timestamp(forecast["weeks"][0]["week_start"]) == last + pd.Timedelta(weeks=1)

    def test_seasonal_signal_beats_naive(self) -> None:
        """Com sazonalidade clara e pouco ruído, o modelo deve vencer o piso (skill > 0)."""
        series = weekly_series(_cases_df(_seasonal_counts(260, seed=3)), drop_last=0)
        scores = evaluate_models(series, ("naive", "ridge"), (4,))
        ridge = next(s for s in scores if s.model == "ridge")
        assert ridge.skill > 0

    @pytest.mark.parametrize("model", ["naive", "seasonal_naive", "media_4s", "ridge"])
    def test_no_future_leakage(self, model: str) -> None:
        """A previsão de uma origem não pode mudar se as semanas seguintes mudarem."""
        counts = _seasonal_counts(180, seed=5)
        full = weekly_series(_cases_df(counts), drop_last=0)
        cut = full.iloc[:150]
        altered = full.copy()
        altered.iloc[150:] = altered.iloc[150:] * 10 + 100  # futuro completamente diferente
        a = evaluate_models(cut, (model,), (2,))[0]
        b = evaluate_models(altered.iloc[:170], (model,), (2,))[0]
        common = len(a.predictions)
        assert np.allclose(a.predictions, b.predictions[:common])


class TestForecastJobs:
    def test_runs_in_background_and_caches(self) -> None:
        import threading

        from srag.api.forecast_jobs import ForecastJobs

        jobs = ForecastJobs()
        release = threading.Event()
        calls: list[int] = []

        def compute() -> dict[str, int]:
            release.wait(5)
            calls.append(1)
            return {"value": 7}

        key: tuple[object, ...] = ("a",)
        assert jobs.get(key, compute) is None  # dispara e devolve "calculando"
        assert jobs.get(key, compute) is None  # ainda rodando: não dispara outra
        release.set()
        result = None
        for _ in range(100):
            result = jobs.get(key, compute)
            if result is not None:
                break
            threading.Event().wait(0.05)
        assert result == {"value": 7}
        assert jobs.get(key, compute) == {"value": 7}  # cache
        assert len(calls) == 1

    def test_failure_is_raised_and_retried(self) -> None:
        from srag.api.forecast_jobs import ForecastJobs

        jobs = ForecastJobs()
        jobs.inline = False
        attempts: list[int] = []

        def broken() -> dict[str, int]:
            attempts.append(1)
            msg = "boom"
            raise RuntimeError(msg)

        key: tuple[object, ...] = ("b",)
        assert jobs.get(key, broken) is None
        with pytest.raises(RuntimeError):
            for _ in range(100):
                jobs.get(key, broken)
                threading.Event().wait(0.05)
        assert len(attempts) == 1
        assert jobs.get(key, broken) is None  # a chave foi liberada: tenta de novo
