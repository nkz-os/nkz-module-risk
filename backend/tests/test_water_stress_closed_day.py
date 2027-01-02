"""The water balance compares rain and ET0 of one finished day, whatever the hour."""
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from app.worker import processor, weather_source
from app.worker.models.water_stress_model import WaterStressRiskModel

PARCEL = "urn:ngsi-ld:AgriParcel:p1"
TODAY = date(2026, 7, 16)


def _daily(**changes):
    entity = {"dateObserved": {"type": "Property", "value": {"@type": "DateTime", "@value": "2026-07-15T00:00:00Z"}},
              "precipitation": {"value": 2.0}, "et0": {"value": 6.0}}
    entity.update(changes)
    return {k: v for k, v in entity.items() if v is not None}


def _fetch(entity):
    with patch.object(weather_source, "_get_entity", return_value=entity) as get:
        out = weather_source.fetch_closed_day("http://o", "tenant-a", PARCEL, today=TODAY)
    assert get.call_args.args[2] == "urn:ngsi-ld:WeatherObserved:tenant-a:parcel-p1-daily"
    return out


def test_the_last_finished_day_is_read():
    assert _fetch(_daily()) == {"date": "2026-07-15", "precip_mm": 2.0, "eto_mm": 6.0}


@pytest.mark.parametrize("day, used", [("2026-07-14", True), ("2026-07-13", False), ("2026-07-17", False), ("x", False)])
def test_an_old_or_impossible_day_is_not_used(day, used):
    assert bool(_fetch(_daily(dateObserved=f"{day}T00:00:00Z"))) is used


@pytest.mark.parametrize("entity", [None, _daily(et0=None), _daily(precipitation=None), _daily(dateObserved=None)])
def test_half_a_day_is_not_a_balance(entity):
    assert _fetch(entity) == {}


def _evaluate(**weather):
    with patch.object(WaterStressRiskModel, "_get_crop_health_assessment", return_value=None):
        return WaterStressRiskModel("water_stress", {}).evaluate(PARCEL, "AgriParcel", "tenant-a", {"weather": weather})


def test_the_running_day_does_not_count():
    """In the morning nothing has fallen yet and the ET0 of the whole day is known."""
    running = {"precip_mm": 0.0, "eto_mm": 6.0}
    assert _evaluate(**running, closed_day={"precip_mm": 9.0, "eto_mm": 6.0})["probability_score"] == 5.0
    assert _evaluate(precip_mm=20.0, eto_mm=1.0, closed_day={"precip_mm": 0.0, "eto_mm": 6.0})["probability_score"] == 68.0
    assert _evaluate(**running)["confidence"] == 0.0


@pytest.mark.parametrize("soil, score, decided", [(25.0, 5.0, False), (12.0, 65.0, True), (5.0, 90.0, True)])
def test_soil_alone_warns_but_does_not_end_a_stress(soil, score, decided):
    r = _evaluate(soil_moisture_0_10cm=soil)
    assert (r["probability_score"], r["confidence"] > 0) == (score, decided)


@pytest.mark.parametrize("rain, et0, soil, score, decided", [
    (3.0, 6.0, None, 35.0, False),  # a dry soil would make it a stress
    (3.0, 6.0, 25.0, 26.0, True),
    (3.0, 6.0, 5.0, 51.5, True),
    (9.0, 6.0, None, 5.0, True),    # no soil could
    (0.0, 8.0, None, 68.0, True),   # what is known warns
])
def test_the_balance_alone_does_not_end_what_a_dry_soil_would_keep(rain, et0, soil, score, decided):
    r = _evaluate(closed_day={"precip_mm": rain, "eto_mm": et0}, **({} if soil is None else {"soil_moisture_0_10cm": soil}))
    assert (r["probability_score"], r["confidence"] > 0) == (score, decided)


def test_the_closed_day_is_read_only_for_this_model():
    closed = {"date": "2026-07-15", "precip_mm": 2.0, "eto_mm": 6.0}
    with patch.object(weather_source, "fetch_closed_day", return_value=closed) as fetch:
        for model, calls in (("threshold", 0), ("water_stress", 1)):
            data = processor._prepare_data_sources(
                "tenant-a", {"model_type": model, "data_sources": [], "model_config": {}},
                {"id": PARCEL, "type": "AgriParcel"}, MagicMock(), MagicMock(), MagicMock())
            assert fetch.call_count == calls
    assert data["weather"]["closed_day"] == closed
