"""Congela el contrato de la entidad Alert (SDM) para el módulo risk."""
from datetime import date, datetime, timezone
from enum import Enum

from app.ngsi_shapes import without_empty_lists

ALERT_TYPE = "Alert"

class AlertCategory(str, Enum):
    WEATHER = "weather"
    AGRONOMIC = "agronomic"
    DISEASE = "disease"
    PEST = "pest"
    ROBOTIC = "robotic"
    ENERGY = "energy"
    SENSOR = "sensor"
    CROP = "crop"

class AlertSeverity(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

SEVERITY_THRESHOLDS = {"critical": 95, "high": 80, "medium": 60}

def severity_for_score(score: float) -> AlertSeverity:
    if score >= SEVERITY_THRESHOLDS["critical"]:
        return AlertSeverity.CRITICAL
    if score >= SEVERITY_THRESHOLDS["high"]:
        return AlertSeverity.HIGH
    if score >= SEVERITY_THRESHOLDS["medium"]:
        return AlertSeverity.MEDIUM
    return AlertSeverity.LOW

def alert_entity_id(tenant_id: str, alert_type: str, entity_id: str) -> str:
    short = entity_id.rsplit(":", 1)[-1] if ":" in entity_id else entity_id
    return f"urn:ngsi-ld:Alert:{tenant_id}:{alert_type}:{short}"

def frost_alert_id(tenant_id: str, entity_id: str, start: date) -> str:
    """Id de la Alert de helada de una racha: el id de siempre más la fecha de inicio."""
    return f"{alert_entity_id(tenant_id, 'frost', entity_id)}:{start:%Y%m%d}"

def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def build_alert_entity(*, tenant_id, entity_id, entity_type, alert_type,
                       category, severity, probability_score=None,
                       evaluation_data=None, confidence=1.0, context_url,
                       plain=None, urgency=None, action=None, alert_id=None) -> dict:
    e = {
        "@context": context_url,
        "id": alert_id or alert_entity_id(tenant_id, alert_type, entity_id),
        "type": ALERT_TYPE,
        "category": {"type": "Property", "value": category.value},
        "alertType": {"type": "Property", "value": alert_type},
        "severity": {"type": "Property", "value": severity.value},
        "refEntity": {"type": "Relationship", "object": entity_id},
        "refEntityType": {"type": "Property", "value": entity_type},
        "confidence": {"type": "Property", "value": confidence},
        # The broker refuses an empty array anywhere in a value: absent = none.
        "evaluationData": {"type": "Property", "value": without_empty_lists(evaluation_data or {})},
        "status": {"type": "Property", "value": "active"},
        # SDM Alert issue time (observedAt is a reserved NGSI-LD name; PND-591).
        "dateIssued": {"type": "Property", "value": {"@type": "DateTime", "@value": _now()}},
    }
    if probability_score is not None:
        e["probabilityScore"] = {"type": "Property", "value": probability_score}
    for name, value in (("plain", plain), ("urgency", urgency), ("action", action)):
        if value is not None:
            e[name] = {"type": "Property", "value": value}
    return e
