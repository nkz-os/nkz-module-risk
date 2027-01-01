"""Missing data never closes an active alert; a real reading below the limit does."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.worker import processor, sources
from app.worker.models.threshold_model import ThresholdRiskModel
from app.worker.models.water_stress_model import WaterStressRiskModel

PARCEL = "urn:ngsi-ld:AgriParcel:p1"
NOW = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)


def _c(attribute, operator, value, source="weather", **extra):
    return {"source": source, "attribute": attribute, "operator": operator, "value": value,
            "severity": "high", **extra}


LEACHING = {"conditions": [_c("precip_mm", ">", 25, aggregate="sum", duration_minutes=1440)]}
WATERLOGGING = {"conditions": [_c("soil_moisture_0_10cm", ">", 45, duration_minutes=2880)]}
HEAT = {"conditions": [_c("temp_avg", ">", 32)]}
FIRE = {"logical_operator": "COUNT>=2", "conditions": [
    _c("temp_avg", ">", 30), _c("humidity", "<", 30), _c("wind_speed_ms", ">", 8.3)]}
TWO_SOURCES = {"logical_operator": "OR", "conditions": [
    _c("hours", ">", 12, source="leaf_wetness"), _c("temp_avg", ">", 32)]}


def _risk(alert_type, model_type="threshold", config=None, srcs=("weather",)):
    return {"alert_type": alert_type, "category": "agronomic", "model_type": model_type,
            "target_sdm_type": "AgriParcel", "data_sources": list(srcs),
            "model_config": config or {}, "applicable_crop_groups": []}


def _run(risk, *, series=None, **data):
    """One pass over one parcel that has an active alert: (counts, published, states written)."""
    fetchers = {src: (lambda *_a, _s=src: data.get(_s)) for src in risk["data_sources"]}
    aid = processor.alert_entity_id("tenant-a", risk["alert_type"], PARCEL)
    existing = {aid: {"status": "active", "category": "agronomic", "alert_type": risk["alert_type"],
                      "observed_at": None, "state_at": None}}
    with patch.object(processor, "_get_catalog", return_value=[risk]), \
            patch.object(processor, "SyncOrionClient"), \
            patch.object(processor.lifecycle, "load_existing", return_value=existing), \
            patch.object(processor.lifecycle, "mark") as mark, \
            patch.object(processor, "_get_entities", return_value=[{"id": PARCEL, "type": "AgriParcel"}]), \
            patch.object(sources, "SOURCE_FETCHERS", fetchers), \
            patch.object(sources, "fetch_weather_series", return_value=series), \
            patch.object(WaterStressRiskModel, "_get_crop_health_assessment",
                         return_value=data.get("assessment")), \
            patch.object(processor, "publish_alert", return_value=True) as publish:
        counts = processor._evaluate_risks(MagicMock(), "tenant-a", include_crop_stress=False)
    assert counts["errors"] == 0
    return counts, publish, [c.args[2] for c in mark.call_args_list]


NOTHING = [
    _risk("nutrient_leaching", config=LEACHING), _risk("waterlogging", config=WATERLOGGING),
    _risk("heat_stress", config=HEAT), _risk("fire_30_30_30", config=FIRE),
    _risk("botrytis", config=TWO_SOURCES, srcs=("leaf_wetness", "weather")),
    _risk("powdery_mildew", "gubler_pm"), _risk("downy_mildew", "magarey_mildew"),
    _risk("apple_scab", "mills_scab"), _risk("alternaria", "tomcast_alternaria"),
    _risk("water_stress", "water_stress", srcs=("weather", "soil")),
    _risk("gdd_pest", "gdd_pest", srcs=("gdd", "weather")),
    _risk("wind_spray", "wind_spray"), _risk("spray_suitability", "spray_suitability"),
    _risk("weather_alert", "weather_alert", srcs=("weather_alerts",)),
]


@pytest.mark.parametrize("series", [None, []], ids=["no-series", "empty-series"])
@pytest.mark.parametrize("risk", NOTHING, ids=[r["alert_type"] for r in NOTHING])
def test_no_data_leaves_the_alert_as_it_is(risk, series):
    _, publish, states = _run(risk, series=series)
    publish.assert_not_called()
    assert states == []


CALM = {"temp_avg": 10.0, "humidity": 40.0, "wind_speed_ms": 1.0, "delta_t": 5.0, "precip_mm": 0.0,
        "eto_mm": 0.0, "soil_moisture_0_10cm": 25.0,
        "closed_day": {"precip_mm": 1.0, "eto_mm": 0.0}}


@pytest.mark.parametrize("risk", NOTHING, ids=[r["alert_type"] for r in NOTHING])
def test_calm_readings_resolve_the_alert(risk):
    _, publish, states = _run(risk, series=[(1.0, NOW), (1.0, NOW)], weather=CALM, soil={"awc": 1},
                              leaf_wetness={"hours": 0}, weather_alerts=[],
                              gdd={"gdd_season_total": 10.0, "days_accumulated": 30})
    publish.assert_not_called()
    assert states == ["resolved"]


def test_series_are_evaluated_without_a_current_reading():
    _, publish, _ = _run(_risk("nutrient_leaching", config=LEACHING), series=[(20.0, NOW), (30.0, NOW)])
    assert publish.call_args.kwargs["probability_score"] == 100.0


def test_one_sample_is_not_enough_to_resolve_a_sustained_condition():
    _, _, states = _run(_risk("waterlogging", config=WATERLOGGING), series=[(50.0, NOW)],
                        weather={"soil_moisture_0_10cm": 50.0})
    assert states == []


def test_one_of_two_sources_missing():
    risk = _risk("botrytis", config=TWO_SOURCES, srcs=("leaf_wetness", "weather"))
    assert _run(risk, weather={"temp_avg": 10.0})[2] == []
    assert _run(risk, weather={"temp_avg": 60.0})[1].called


def test_water_stress_from_the_sensor_needs_no_weather():
    risk = _risk("water_stress", "water_stress", srcs=("weather", "soil"))
    assert _run(risk, assessment={"cwsiValue": 0.95})[1].called


@pytest.mark.parametrize("op,weather,confidence", [
    ("AND", {"temp_avg": 10}, 1.0),                       # one is false: the other cannot matter
    ("AND", {"temp_avg": 40}, 0.0),
    ("OR", {"temp_avg": 10}, 0.0),
    ("COUNT>=2", {"temp_avg": 10, "humidity": 50}, 1.0),  # two false of three: 2 is out of reach
    ("COUNT>=2", {"temp_avg": 40, "humidity": 50}, 0.0),
])
def test_a_group_is_decided_only_when_the_missing_value_cannot_change_it(op, weather, confidence):
    r = ThresholdRiskModel("x", {**FIRE, "logical_operator": op}).evaluate(
        PARCEL, "AgriParcel", "tenant-a", {"weather": weather})
    assert (r["probability_score"], r["confidence"]) == (0.0, confidence)


def test_a_weak_match_does_not_end_an_alert_while_another_value_is_missing():
    """Just over its limit scores 4: the missing one could still reach the alert."""
    config = {"logical_operator": "OR", "conditions": [_c("temp_avg", ">", 32), _c("ec", ">", 2.5, source="soil")]}
    risk = _risk("custom", config=config, srcs=("weather", "soil"))
    assert _run(risk, soil={"ec": 2.6})[2] == []
    assert _run(risk, soil={"ec": 2.6}, weather={"temp_avg": 10.0})[2] == ["resolved"]
    assert _run(risk, soil={"ec": 5.0})[1].called


@pytest.mark.parametrize("series, states", [([(1010.0, NOW)], []), ([(1010.0, NOW), (1009.0, NOW)], ["resolved"])])
def test_one_sample_is_not_a_change_of_zero(series, states):
    risk = _risk("hail_proxy", config={"conditions": [_c("pressure_hpa", ">", 5, aggregate="delta", duration_minutes=360)]})
    assert _run(risk, series=series)[2] == states


@pytest.mark.parametrize("status,body,expected", [
    (200, {"alerts": []}, []), (200, {"error": "x"}, None), (503, {"alerts": []}, None),
])
def test_weather_alerts_tell_none_from_unknown(status, body, expected):
    with patch("app.worker.sources.requests.get") as get:
        get.return_value.status_code, get.return_value.text = status, ""
        get.return_value.json.return_value = body
        assert sources.fetch_weather_alerts("http://w", "tenant-a", PARCEL) == expected


def test_weather_alerts_are_unknown_when_the_service_is_down():
    with patch("app.worker.sources.requests.get", side_effect=requests.ConnectionError("down")):
        assert sources.fetch_weather_alerts("http://w", "tenant-a", PARCEL) is None


@pytest.mark.parametrize("severity,states", [(None, []), ("LOW", ["resolved"])])
def test_crop_stress_without_severity_is_left_as_it_is(severity, states):
    aid = processor.alert_entity_id("tenant-a", "crop_stress", PARCEL)
    with patch.object(processor, "_get_entities", return_value=[{"id": PARCEL}]), \
            patch.object(sources, "fetch_parcel_crop_health", return_value={"overall_severity": severity, "x": 1}), \
            patch.object(processor.lifecycle, "mark") as mark:
        processor._evaluate_crop_stress(MagicMock(), "tenant-a", MagicMock(), {aid: {"status": "active"}}, set(), NOW)
    assert [c.args[2] for c in mark.call_args_list] == states
