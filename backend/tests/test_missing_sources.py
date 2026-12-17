"""A parcel without weather: series still evaluate, and no data never closes an alert."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.worker import processor, sources

PARCEL = "urn:ngsi-ld:AgriParcel:p1"
NOW = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
LEACHING = {"conditions": [{"source": "weather", "attribute": "precip_mm", "operator": ">", "value": 25,
                            "aggregate": "sum", "duration_minutes": 1440, "severity": "high"}]}
HEAT = {"conditions": [{"source": "weather", "attribute": "temp_avg", "operator": ">", "value": 32,
                        "severity": "high"}]}


def _risk(alert_type="nutrient_leaching", config=None, model_type="threshold", srcs=("weather",)):
    return {"alert_type": alert_type, "category": "agronomic", "model_type": model_type,
            "target_sdm_type": "AgriParcel", "data_sources": list(srcs),
            "model_config": LEACHING if config is None else config, "applicable_crop_groups": []}


def _run(risk, *, weather=None, series=None, alerts=None):
    """One evaluation over one parcel with an active alert; returns (counts, published, lifecycle calls)."""
    fetchers = {"weather": lambda *_: weather, "weather_alerts": lambda *_: alerts}
    with patch.object(processor, "_get_catalog", return_value=[risk]), \
            patch.object(processor, "SyncOrionClient"), \
            patch.object(processor.lifecycle, "load_existing", return_value={}), \
            patch.object(processor.lifecycle, "sweep_expired", return_value=0), \
            patch.object(processor.lifecycle, "purge_closed", return_value=0), \
            patch.object(processor, "_get_entities", return_value=[{"id": PARCEL, "type": "AgriParcel"}]), \
            patch.object(sources, "SOURCE_FETCHERS", fetchers), \
            patch.object(sources, "fetch_weather_series", return_value=series), \
            patch.object(processor, "_apply_lifecycle", return_value=True) as life, \
            patch.object(processor, "publish_alert", return_value=True) as publish:
        counts = processor._evaluate_risks(MagicMock(), "tenant-a", include_crop_stress=False)
    return counts, publish, life


def test_series_are_evaluated_without_a_current_reading():
    counts, publish, _ = _run(_risk(), series=[(20.0, NOW), (30.0, NOW)])
    assert counts["errors"] == 0 and counts["evaluated"] == 1
    assert publish.call_args.kwargs["probability_score"] == 100.0


@pytest.mark.parametrize("series", [None, []])
@pytest.mark.parametrize("risk", [
    _risk(), _risk("heat_stress", HEAT), _risk("downy_mildew", {}, "magarey"),
], ids=["series", "threshold", "disease"])
def test_no_data_neither_publishes_nor_resolves(risk, series):
    if risk["alert_type"] == "downy_mildew":
        risk["model_type"] = sorted(processor.DISEASE_MODEL_TYPES)[0]
    counts, publish, life = _run(risk, series=series)
    assert counts["errors"] == 0 and counts["evaluated"] == 0
    publish.assert_not_called()
    life.assert_not_called()


def test_a_reading_below_the_limit_still_reaches_the_lifecycle():
    _, _, life = _run(_risk("heat_stress", HEAT), weather={"temp_avg": 10.0})
    assert life.call_args.args[4] == 0.0


def test_an_empty_list_of_weather_alerts_is_an_answer():
    risk = _risk("hail", {"k": 1}, "weather_alert", ("weather_alerts",))
    with patch.object(processor.RiskModelFactory, "create_model") as create:
        create.return_value.evaluate.return_value = {"probability_score": 0.0}
        _, _, life = _run(risk, alerts=[])
    life.assert_called_once()
