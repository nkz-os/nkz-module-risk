from app.alerts.contract import (
    ALERT_TYPE, AlertCategory, AlertSeverity,
    build_alert_entity, alert_entity_id,
)

def test_alert_type_is_sdm():
    assert ALERT_TYPE == "Alert"

def test_severity_values():
    assert {s.value for s in AlertSeverity} == {"low", "medium", "high", "critical"}

def test_category_values():
    assert {c.value for c in AlertCategory} == {
        "weather", "agronomic", "disease", "pest", "robotic", "energy", "sensor", "crop"}

def test_alert_entity_id_shape():
    assert alert_entity_id("t1", "frost", "urn:ngsi-ld:AgriParcel:abc") == \
        "urn:ngsi-ld:Alert:t1:frost:abc"

def test_build_alert_entity():
    e = build_alert_entity(
        tenant_id="t1", entity_id="urn:ngsi-ld:AgriParcel:abc",
        entity_type="AgriParcel", alert_type="frost",
        category=AlertCategory.AGRONOMIC, severity=AlertSeverity.HIGH,
        probability_score=82.5, evaluation_data={"temp": -2.0},
        context_url="http://ctx",
    )
    assert e["type"] == "Alert"
    assert e["severity"]["value"] == "high"
    assert e["probabilityScore"]["value"] == 82.5
    assert e["refEntity"]["object"] == "urn:ngsi-ld:AgriParcel:abc"
    assert e["status"]["value"] == "active"


def test_frost_alert_id_appends_start_date():
    from datetime import date
    from app.alerts.contract import frost_alert_id
    assert frost_alert_id("t1", "urn:ngsi-ld:AgriParcel:abc", date(2026, 11, 6)) == \
        "urn:ngsi-ld:Alert:t1:frost:abc:20261106"


def test_build_alert_entity_explicit_id():
    e = build_alert_entity(
        tenant_id="t1", entity_id="urn:ngsi-ld:AgriParcel:abc", entity_type="AgriParcel",
        alert_type="frost", category=AlertCategory.WEATHER, severity=AlertSeverity.LOW,
        context_url="http://ctx", alert_id="urn:ngsi-ld:Alert:t1:frost:abc:20261106",
    )
    assert e["id"].endswith(":20261106")


def _has_empty_list(value) -> bool:
    if isinstance(value, list):
        return not value or any(_has_empty_list(v) for v in value)
    if isinstance(value, dict):
        return any(_has_empty_list(v) for v in value.values())
    return False


def test_build_alert_entity_stores_no_empty_list():
    # The context broker refuses an empty array anywhere in an attribute value.
    data = {"announced": [], "nights": [{"day": "2026-11-07", "flags": []}], "factors": ["a"],
            "spell": {"start": "2026-11-07"}}
    e = build_alert_entity(
        tenant_id="t1", entity_id="urn:ngsi-ld:AgriParcel:abc", entity_type="AgriParcel",
        alert_type="frost", category=AlertCategory.WEATHER, severity=AlertSeverity.HIGH,
        evaluation_data=data, context_url="http://ctx")
    assert not _has_empty_list(e)
    assert e["evaluationData"]["value"] == {
        "nights": [{"day": "2026-11-07"}], "factors": ["a"], "spell": {"start": "2026-11-07"}}
    assert data["announced"] == []  # input unchanged


def test_build_alert_entity_issues_with_date_issued():
    # PND-591: observedAt is a reserved NGSI-LD name; SDM Alert uses dateIssued.
    e = build_alert_entity(
        tenant_id="t1", entity_id="urn:ngsi-ld:AgriParcel:abc", entity_type="AgriParcel",
        alert_type="frost", category=AlertCategory.WEATHER, severity=AlertSeverity.HIGH,
        context_url="http://ctx")
    assert "observedAt" not in e
    issued = e["dateIssued"]
    assert issued["type"] == "Property" and issued["value"]["@type"] == "DateTime"
    assert issued["value"]["@value"].endswith("Z")
