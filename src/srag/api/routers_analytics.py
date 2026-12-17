"""Analytical charts API ("Gráficos analíticos").

Every endpoint shares the dashboard filters (year, agent, bairro, base de
análise, gravidade, sintomas) so the charts always agree with the rest of
the app.
"""

# FastAPI resolve as anotações em runtime: estes imports não podem ir para TYPE_CHECKING.
# ruff: noqa: TC001

from typing import Annotated, Any, cast

import pandas as pd
from fastapi import APIRouter, HTTPException, Query

from srag.api.core import apply_surveillance_filters, get_df, sanitize_data
from srag.api.dependencies import CommonFilters, CommonFiltersDep
from srag.api.forecast_jobs import ForecastJobs
from srag.api.types import (
    AnimalContactResponse,
    AntiviralDelayByAgeResponse,
    AntiviralWindowsResponse,
    CovidImmunizationResponse,
    DiagnosticLethalityResponse,
    DiagnosticMethodsResponse,
    EndemicChannelResponse,
    FatalProfileResponse,
    ForecastResponse,
    HospitalStayResponse,
    IcuAccessResponse,
    ImagingSeverityResponse,
    LabPerformanceResponse,
    LethalityAgeAgentResponse,
    MaternalOutcomesResponse,
    NosocomialRiskResponse,
    NotificationDelayResponse,
    NotifyingUnitsResponse,
    OccupationProfileResponse,
    OddsRatioRow,
    RiskFactorLoadResponse,
    SamplePositivityResponse,
    SeverityByAgePoint,
    SeverityCascadeResponse,
    SymptomsByAgentResponse,
    UnitNotificationDelayResponse,
    VaccineJourneyResponse,
    WarningSignsResponse,
)
from srag.data.analytics import (
    ICU_GRANULARITIES,
    SIGNATURE_PROFILES,
    apply_global_filters,
    build_forecast,
    compute_animal_contact,
    compute_antiviral_delay_by_age,
    compute_antiviral_windows,
    compute_comorbidities_odds_ratio,
    compute_covid_dose_stage,
    compute_diagnostic_lethality,
    compute_diagnostic_methods,
    compute_endemic_channel,
    compute_fatal_profile,
    compute_hospital_stay,
    compute_icu_access,
    compute_imaging_severity,
    compute_lab_performance,
    compute_lethality_age_agent,
    compute_maternal_outcomes,
    compute_nosocomial_risk,
    compute_notification_delay,
    compute_notifying_units,
    compute_occupation_profile,
    compute_risk_factor_load,
    compute_sample_positivity,
    compute_severity_by_age,
    compute_severity_cascade,
    compute_symptoms_by_agent,
    compute_unit_notification_delay,
    compute_vaccine_journey,
    compute_vaccine_manufacturers,
    compute_warning_signs,
)
from srag.data.analytics.forecast import MIN_SERIES_WEEKS, weekly_series
from srag.data.analytics.territorial import normalize_territory_labels

router = APIRouter(prefix="/analytics", tags=["analytics"])


def _check_granularity(granularity: str) -> None:
    if granularity not in ICU_GRANULARITIES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"granularity '{granularity}' invalid, expected one of {list(ICU_GRANULARITIES)}"
            ),
        )


def _filtered_df(filters: CommonFiltersDep) -> pd.DataFrame:
    df = apply_global_filters(
        get_df(), filters.bairros, filters.base, filters.gravidade, filters.sintomas
    )
    return apply_surveillance_filters(df, filters.years, filters.agents, filters.classi)


@router.get("/endemic_channel")
def endemic_channel(filters: CommonFiltersDep) -> EndemicChannelResponse:
    """Casos por semana contra a faixa esperada dos anos anteriores (mín. 3 anos)."""
    df = apply_global_filters(
        get_df(), filters.bairros, filters.base, filters.gravidade, filters.sintomas
    )
    # O filtro de ano não recorta os dados: os anos anteriores formam a faixa.
    df = apply_surveillance_filters(df, None, filters.agents, filters.classi)
    reference_year = max(filters.years) if filters.years else None
    result = compute_endemic_channel(df, reference_year)
    return cast("EndemicChannelResponse", sanitize_data(result))


_forecast_jobs = ForecastJobs()


def _forecast_key(filters: CommonFilters, df: pd.DataFrame) -> tuple[object, ...]:
    last = pd.to_datetime(df["DT_SIN_PRI"], errors="coerce").max() if not df.empty else None
    return (
        tuple(filters.bairros or ()),
        filters.base,
        filters.gravidade,
        tuple(filters.sintomas or ()),
        tuple(filters.agents or ()),
        tuple(filters.classi or ()),
        len(df),
        str(last),
    )


@router.get("/forecast")
def forecast(filters: CommonFiltersDep) -> ForecastResponse:
    """Previsão de casos das próximas 4 semanas, com validação walk-forward dos modelos.

    A validação treina vários modelos e leva dezenas de segundos, então roda em segundo plano:
    enquanto isso a resposta traz ``status = "computing"`` (o front consulta de novo) e depois
    ``"ready"``, em cache por 30 minutos. O filtro de ano não recorta a série.
    """
    df = apply_global_filters(
        get_df(), filters.bairros, filters.base, filters.gravidade, filters.sintomas
    )
    df = apply_surveillance_filters(df, None, filters.agents, filters.classi)
    history_weeks = len(weekly_series(df))
    if history_weeks < MIN_SERIES_WEEKS:  # sem histórico não há o que treinar: resposta imediata
        return cast("ForecastResponse", sanitize_data(build_forecast(df)))

    result = _forecast_jobs.get(
        _forecast_key(filters, df),
        lambda: cast(
            "dict[str, Any]",
            sanitize_data(build_forecast(df, refit_every=13, n_estimators=100)),
        ),
    )
    if result is None:
        return {
            "status": "computing",
            "enough_history": True,
            "min_weeks": MIN_SERIES_WEEKS,
            "history_weeks": history_weeks,
            "models": [],
            "forecast": {"model": None, "weeks": []},
            "history": [],
        }
    return cast("ForecastResponse", result)


@router.get("/fatal_profile")
def fatal_profile(filters: CommonFiltersDep) -> FatalProfileResponse:
    """Idade mediana, % sem vacina e % com fator de risco de quem morre e de quem sobrevive."""
    result = compute_fatal_profile(_filtered_df(filters))
    return cast("FatalProfileResponse", sanitize_data(result))


@router.get("/antiviral_delay_by_age")
def antiviral_delay_by_age(filters: CommonFiltersDep) -> AntiviralDelayByAgeResponse:
    """Atraso entre os primeiros sintomas e o antiviral, por faixa etária."""
    result = compute_antiviral_delay_by_age(_filtered_df(filters))
    return cast("AntiviralDelayByAgeResponse", sanitize_data(result))


@router.get("/severity_cascade")
def severity_cascade(filters: CommonFiltersDep) -> SeverityCascadeResponse:
    """Casos que internam, vão à UTI e usam ventilação invasiva, com a letalidade de cada etapa."""
    result = compute_severity_cascade(_filtered_df(filters))
    return cast("SeverityCascadeResponse", sanitize_data(result))


@router.get("/warning_signs")
def warning_signs(filters: CommonFiltersDep) -> WarningSignsResponse:
    """Letalidade com e sem cada sinal de alerta respiratório."""
    result = compute_warning_signs(_filtered_df(filters))
    return cast("WarningSignsResponse", sanitize_data(result))


@router.get("/risk_factor_load")
def risk_factor_load(filters: CommonFiltersDep) -> RiskFactorLoadResponse:
    """Casos e letalidade por número de fatores de risco (nenhum, 1, 2, 3 ou mais)."""
    result = compute_risk_factor_load(_filtered_df(filters))
    return cast("RiskFactorLoadResponse", sanitize_data(result))


@router.get("/symptoms_by_agent")
def symptoms_by_agent(
    filters: CommonFiltersDep,
    profile: Annotated[str, Query()] = "all",
) -> SymptomsByAgentResponse:
    """Prevalência de cada sintoma em COVID-19, Influenza e VSR e o que diferencia cada agente."""
    if profile not in SIGNATURE_PROFILES:
        raise HTTPException(
            status_code=422,
            detail=f"profile '{profile}' invalid, expected one of {list(SIGNATURE_PROFILES)}",
        )
    result = compute_symptoms_by_agent(_filtered_df(filters), profile)
    return cast("SymptomsByAgentResponse", sanitize_data(result))


@router.get("/icu_access")
def icu_access(
    filters: CommonFiltersDep,
    granularity: Annotated[str, Query()] = "year",
) -> IcuAccessResponse:
    """Tempo entre a internação e a entrada na UTI, por ano, trimestre ou mês."""
    _check_granularity(granularity)
    result = compute_icu_access(_filtered_df(filters), granularity)
    return cast("IcuAccessResponse", sanitize_data(result))


@router.get("/diagnostic_methods")
def diagnostic_methods(
    filters: CommonFiltersDep,
    granularity: Annotated[str, Query()] = "year",
) -> DiagnosticMethodsResponse:
    """Como os casos foram confirmados (laboratório x clínico), por período."""
    _check_granularity(granularity)
    result = compute_diagnostic_methods(_filtered_df(filters), granularity)
    return cast("DiagnosticMethodsResponse", sanitize_data(result))


@router.get("/nosocomial_risk")
def nosocomial_risk(
    filters: CommonFiltersDep,
    granularity: Annotated[str, Query()] = "year",
) -> NosocomialRiskResponse:
    """Percentual de infecção hospitalar por período e letalidade por origem."""
    _check_granularity(granularity)
    result = compute_nosocomial_risk(_filtered_df(filters), granularity)
    return cast("NosocomialRiskResponse", sanitize_data(result))


@router.get("/diagnostic_lethality")
def diagnostic_lethality(filters: CommonFiltersDep) -> DiagnosticLethalityResponse:
    """Letalidade e tempo até o desfecho por método de confirmação."""
    result = compute_diagnostic_lethality(_filtered_df(filters))
    return cast("DiagnosticLethalityResponse", sanitize_data(result))


@router.get("/lab_performance")
def lab_performance(filters: CommonFiltersDep) -> LabPerformanceResponse:
    """Qualidade operacional do diagnóstico: resultado, coleta, latência e tempo de resposta."""
    result = compute_lab_performance(_filtered_df(filters))
    return cast("LabPerformanceResponse", sanitize_data(result))


@router.get("/sample_positivity")
def sample_positivity(filters: CommonFiltersDep) -> SamplePositivityResponse:
    """Positividade (RT-PCR ou antígeno) por tipo de amostra."""
    result = compute_sample_positivity(_filtered_df(filters))
    return cast("SamplePositivityResponse", sanitize_data(result))


@router.get("/antiviral_windows")
def antiviral_windows(filters: CommonFiltersDep) -> AntiviralWindowsResponse:
    """Cura e óbito conforme a rapidez do início do antiviral."""
    result = compute_antiviral_windows(_filtered_df(filters))
    return cast("AntiviralWindowsResponse", sanitize_data(result))


@router.get("/imaging_severity")
def imaging_severity(filters: CommonFiltersDep) -> ImagingSeverityResponse:
    """UTI e letalidade por resultado de Raio-X e de tomografia."""
    result = compute_imaging_severity(_filtered_df(filters))
    return cast("ImagingSeverityResponse", sanitize_data(result))


@router.get("/severity_by_age")
def severity_by_age(filters: CommonFiltersDep) -> list[SeverityByAgePoint]:
    """Gravidade por faixa etária: óbito, UTI (sobrevivente), enfermaria e suporte ventilatório."""
    rows = compute_severity_by_age(_filtered_df(filters))
    return cast("list[SeverityByAgePoint]", sanitize_data(rows))


@router.get("/lethality_age_agent")
def lethality_age_agent(filters: CommonFiltersDep) -> LethalityAgeAgentResponse:
    """Letalidade (CFR) de cada agente etiológico em cada faixa etária."""
    result = compute_lethality_age_agent(_filtered_df(filters))
    return cast("LethalityAgeAgentResponse", sanitize_data(result))


@router.get("/notification_delay")
def notification_delay(filters: CommonFiltersDep) -> NotificationDelayResponse:
    """Atraso entre os primeiros sintomas e a notificação, geral e por bairro."""
    df = normalize_territory_labels(_filtered_df(filters))
    return cast("NotificationDelayResponse", sanitize_data(compute_notification_delay(df)))


@router.get("/maternal_outcomes")
def maternal_outcomes(filters: CommonFiltersDep) -> MaternalOutcomesResponse:
    """Desfecho (cura, UTI sobrevivente, óbito) por grupo gestacional."""
    result = compute_maternal_outcomes(_filtered_df(filters))
    return cast("MaternalOutcomesResponse", sanitize_data(result))


@router.get("/occupation_profile")
def occupation_profile(filters: CommonFiltersDep) -> OccupationProfileResponse:
    """Ocupações (CBO) mais frequentes entre os casos notificados."""
    result = compute_occupation_profile(_filtered_df(filters))
    return cast("OccupationProfileResponse", sanitize_data(result))


@router.get("/animal_contact")
def animal_contact(filters: CommonFiltersDep) -> AnimalContactResponse:
    """Contato com aves, suínos ou outros animais."""
    result = compute_animal_contact(_filtered_df(filters))
    return cast("AnimalContactResponse", sanitize_data(result))


@router.get("/covid_immunization")
def covid_immunization(filters: CommonFiltersDep) -> CovidImmunizationResponse:
    """Fabricante da última dose e etapa vacinal mais avançada contra COVID-19."""
    df = _filtered_df(filters)
    result = {
        "manufacturers": compute_vaccine_manufacturers(df),
        "dose_stages": compute_covid_dose_stage(df),
    }
    return cast("CovidImmunizationResponse", sanitize_data(result))


@router.get("/notifying_units")
def notifying_units(filters: CommonFiltersDep) -> NotifyingUnitsResponse:
    """Unidades notificadoras com o desfecho dos seus casos."""
    result = compute_notifying_units(_filtered_df(filters))
    return cast("NotifyingUnitsResponse", sanitize_data(result))


@router.get("/unit_notification_delay")
def unit_notification_delay(filters: CommonFiltersDep) -> UnitNotificationDelayResponse:
    """Atraso entre os primeiros sintomas e a notificação, por unidade."""
    result = compute_unit_notification_delay(_filtered_df(filters))
    return cast("UnitNotificationDelayResponse", sanitize_data(result))


@router.get("/hospital_stay")
def hospital_stay(filters: CommonFiltersDep) -> HospitalStayResponse:
    """Tempo de internação dos casos encerrados em cura ou óbito."""
    result = compute_hospital_stay(_filtered_df(filters))
    return cast("HospitalStayResponse", sanitize_data(result))


@router.get("/vaccine_journey")
def vaccine_journey(filters: CommonFiltersDep) -> VaccineJourneyResponse:
    """Jornada hospitalar por etapa da vacinação contra COVID-19."""
    result = compute_vaccine_journey(_filtered_df(filters))
    return cast("VaccineJourneyResponse", sanitize_data(result))


@router.get("/comorbidity-lethality")
def comorbidity_lethality(filters: CommonFiltersDep) -> list[OddsRatioRow]:
    """Letalidade, Odds Ratio e IC 95% de cada comorbidade entre os casos com desfecho."""
    result = compute_comorbidities_odds_ratio(_filtered_df(filters))
    return cast("list[OddsRatioRow]", sanitize_data(result))
