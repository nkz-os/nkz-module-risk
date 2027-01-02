"""A reading that is no longer recent is not a reading: no alert is opened, renewed or ended on it."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.worker import processor, sources, weather_source
from app.worker.models.water_stress_model import WaterStressRiskModel
from tests.test_missing_sources import CALM, FIRE, HEAT, NOTHING, PARCEL, WATERLOGGING, _risk, _run

NOW = datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc)
FETCH = sources.SOURCE_FETCHERS["weather"]
CTX = {"settings": MagicMock(orion_ld_url="http://o"), "tenant_id": "tenant-a"}


def _stamp(at):
    return at.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _entity(at, **values):
    """An entity as the broker returns it; HOT opens the alerts below, MILD ends them."""
    out = {"id": "x", "type": "WeatherObserved", **{k: {"type": "Property", "value": v} for k, v in values.items()}}
    if at is not None:
        out["dateObserved"] = {"type": "Property", "value": {"@type": "DateTime", "@value": at}}
    return out


HOT = {"airTemperature": 55.0, "humidity": 5.0, "windSpeed": 15.0, "precipitation": 0.0, "et0": 9.0}
MILD = {"airTemperature": 10.0, "humidity": 40.0, "windSpeed": 1.0, "precipitation": 5.0, "et0": 0.0}


def _broker(entity):
    """Only the running entity exists; the forecast and the closed day do not."""
    return patch.object(weather_source, "_get_entity",
                        side_effect=lambda _u, _h, eid, _t: entity if eid.endswith("WeatherObserved:tenant-a:parcel-p1") else None)


def _weather(entity, now=NOW):
    with _broker(entity):
        return weather_source.fetch_parcel_weather("http://o", "tenant-a", PARCEL, now=now)


@pytest.mark.parametrize("age, used", [
    (timedelta(0), True), (timedelta(hours=6), True), (timedelta(hours=6, seconds=1), False),
    (timedelta(days=30), False), (timedelta(minutes=-10), True), (timedelta(minutes=-11), False),
    (timedelta(days=-1), False),
])
def test_only_a_recent_reading_is_used(age, used):
    assert (_weather(_entity(_stamp(NOW - age), **HOT)) is not None) is used


@pytest.mark.parametrize("at", [None, "", "yesterday", 5, {"a": 1}])
def test_a_reading_without_a_readable_date_is_not_recent(at):
    assert _weather(_entity(at, **HOT)) is None


@pytest.mark.parametrize("at", ["2026-07-16T12:00:00", "2026-07-16T14:00:00+02:00", "2026-07-16T12:00:00Z"])
def test_the_forms_of_a_date(at):
    assert _weather(_entity(at, **HOT))["temp_avg"] == 55.0


ALL = NOTHING + [_risk("agronomic", "agronomic")]


@pytest.mark.parametrize("values", [HOT, MILD], ids=["hot", "mild"])
@pytest.mark.parametrize("risk", ALL, ids=[r["alert_type"] for r in ALL])
def test_no_model_decides_on_an_old_reading(risk, values):
    old = datetime.now(timezone.utc) - timedelta(hours=7)
    with _broker(_entity(_stamp(old), **values)):
        _, publish, states = _run(risk, weather=FETCH(CTX, PARCEL, risk))
    publish.assert_not_called()
    assert states == []


@pytest.mark.parametrize("risk", [_risk("heat_stress", config=HEAT), _risk("fire_30_30_30", config=FIRE),
                                  _risk("wind_spray", "wind_spray")], ids=lambda r: r["alert_type"])
def test_the_same_reading_decides_while_it_is_recent(risk):
    for values, published, expected in ((HOT, True, []), (MILD, False, ["resolved"])):
        with _broker(_entity(_stamp(datetime.now(timezone.utc)), **values)):
            _, publish, states = _run(risk, weather=FETCH(CTX, PARCEL, risk))
        assert (publish.called, states) == (published, expected)


@pytest.mark.parametrize("age_h, issued_h, outcome", [
    (1, 1, "renewed"),     # the feed works and the soil is dry
    (7, 23, "untouched"),  # the feed stopped
    (7, 25, "expired"),
])
def test_an_alert_of_dry_soil_ends_when_the_feed_stops(age_h, issued_h, outcome):
    now = datetime.now(timezone.utc)
    risk = _risk("water_stress", "water_stress", srcs=("weather", "soil"))
    aid = processor.alert_entity_id("tenant-a", "water_stress", PARCEL)
    existing = {aid: {"status": "active", "category": "agronomic", "alert_type": "water_stress",
                      "observed_at": _stamp(now - timedelta(hours=issued_h)), "state_at": None}}
    dry = _entity(_stamp(now - timedelta(hours=age_h)), soilMoistureTop=0.05)
    settings = MagicMock(orion_ld_url="http://o")
    with _broker(dry), \
            patch.object(processor, "_get_catalog", return_value=[risk]), \
            patch.object(processor, "SyncOrionClient"), \
            patch.object(processor, "get_settings", return_value=settings), \
            patch.object(processor.lifecycle, "load_existing", return_value=existing), \
            patch.object(processor.lifecycle, "mark") as mark, \
            patch.object(processor, "_get_entities", return_value=[{"id": PARCEL, "type": "AgriParcel"}]), \
            patch.object(sources, "fetch_parcel_soil", return_value=None), \
            patch.object(WaterStressRiskModel, "_get_crop_health_assessment", return_value=None), \
            patch.object(processor, "publish_alert", return_value=True) as publish:
        counts = processor._evaluate_risks(MagicMock(), "tenant-a", include_crop_stress=False)
    assert counts["errors"] == 0
    assert publish.called is (outcome == "renewed")
    assert [c.args[2] for c in mark.call_args_list] == (["expired"] if outcome == "expired" else [])
