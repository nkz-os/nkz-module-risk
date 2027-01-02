"""Worker: evalúa riesgos del catálogo (con fuentes de datos reales) y publica Alert.

Fase 3: `_prepare_data_sources` monta las fuentes agronómicas (weather, gdd,
telemetry, weather_alerts, soil, ndvi, crop_health) desde Orion-LD per-tenant
y TimescaleDB. Además, el estrés de cultivo (CropHealthAssessment de
crop-health) se consume como una alerta de categoría `crop`.
"""
import logging
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set

from nkz_platform_sdk import SyncOrionClient

from app.alerts.contract import alert_entity_id, severity_for_score
from app.config import get_settings
from app.worker import alert_lifecycle as lifecycle
from app.worker import frost_alerts, frost_retry, sources, weather_source
from app.worker.alert_publisher import publish_alert
from app.worker.models.base_model import ALERT_SCORE
from app.worker.models.factory import RiskModelFactory
from app.worker.models.threshold_model import series_requests

logger = logging.getLogger(__name__)

PUBLISH_THRESHOLD = ALERT_SCORE

# model_types de los modelos epidemiológicos del catálogo, que consumen series
# temporales (temperatura diaria + LWD + lluvia 48h) en vez de valores puntuales.
DISEASE_MODEL_TYPES = {"gubler_pm", "magarey_mildew", "mills_scab", "tomcast_alternaria"}


def _get_catalog(conn) -> List[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT alert_type, name, category, model_type, model_config, "
            "severity_levels, target_sdm_type, data_sources, applicable_crop_groups "
            "FROM risk.alert_catalog WHERE is_active = true"
        )
        return [dict(r) for r in cur.fetchall()]


def _frost_first(catalog: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """La helada, antes que el resto: los demás modelos no deben comerse su pasada."""
    return sorted(catalog, key=lambda r: r.get("model_type") != "frost")


def _get_entities(orion: SyncOrionClient, entity_type: str) -> List[Dict[str, Any]]:
    """Todas las entidades del tipo. Sin paginar, las más nuevas se perderían en silencio."""
    out: List[Dict[str, Any]] = []
    offset = 0
    while True:
        page = orion.query_entities(type=entity_type, limit=lifecycle._PAGE, offset=offset) or []
        out.extend(page)
        if len(page) < lifecycle._PAGE:
            return out
        offset += lifecycle._PAGE


def _parcel_crop_group(orion: SyncOrionClient, entity: Dict[str, Any]) -> str | None:
    """Resuelve el crop_group de una parcela desde hasAgriCrop -> AgriCrop.category."""
    rel = entity.get("hasAgriCrop")
    crop_id = rel.get("object") if isinstance(rel, dict) else rel
    if not crop_id or not isinstance(crop_id, str):
        return None
    try:
        crop = orion.get_entity(crop_id)
    except Exception:
        return None
    if not crop:
        return None
    category = crop.get("category")
    if isinstance(category, dict):
        category = category.get("value")
    return category or None


def _undecided(score: float, result: Dict[str, Any]) -> bool:
    """Confianza 0 bajo el umbral: al modelo le falta dato, no ha visto que la condición termine."""
    return score < PUBLISH_THRESHOLD and float(result.get("confidence", 1.0)) == 0.0


def _prepare_data_sources(tenant_id, risk, entity, orion, conn, settings) -> Dict[str, Any]:
    """Monta el dict de fuentes que el modelo consume, según risk.data_sources."""
    parcel_id = weather_source.resolve_parcel_id(entity)
    required = risk.get("data_sources") or []
    ctx = sources.build_fetch_context(orion, conn, settings, tenant_id)
    data: Dict[str, Any] = {}

    for src in required:
        if src == "telemetry":
            entity_id = entity.get("id", "")
            etype = entity.get("type", "")
            if "Device" in etype or "Vehicle" in etype:
                device_id = entity_id.split(":")[-1] if ":" in entity_id else entity_id
                for metric in ("batteryLevel", "battery", "powerLevel"):
                    val = sources.fetch_telemetry(conn, tenant_id, device_id, metric, hours=1)
                    if val:
                        data["telemetry"] = val
                        break
            continue
        fetcher = sources.SOURCE_FETCHERS.get(src)
        if fetcher and parcel_id:
            fetched = fetcher(ctx, parcel_id, risk)
            # Una fuente sin dato no entra en el dict: las series de abajo se añaden a él.
            if fetched is not None:
                data[src] = fetched

    # Series temporales para condiciones sostenidas (duration_minutes > 0).
    for (src, attr), minutes in series_requests(risk.get("model_config")).items():
        if src == "telemetry" or not parcel_id:
            continue
        series = sources.fetch_series(conn, tenant_id, parcel_id, src, attr, minutes)
        if series is not None:
            data.setdefault(src, {})[f"__series__{attr}"] = series
        else:
            logger.debug("no series for %s.%s (duration_minutes unsupported)", src, attr)

    # El balance de agua compara la lluvia y la ET0 de un mismo día ya cerrado.
    if risk.get("model_type") == "water_stress" and parcel_id:
        closed = weather_source.fetch_closed_day(settings.orion_ld_url, tenant_id, parcel_id)
        if closed:
            data.setdefault("weather", {})["closed_day"] = closed

    # Series para modelos epidemiológicos (temperatura diaria + LWD + lluvia 48h).
    if risk.get("model_type") in DISEASE_MODEL_TYPES and parcel_id:
        w = data.setdefault("weather", {})
        daily = sources.fetch_daily_temp_means(conn, tenant_id, parcel_id, days=5)
        if daily:
            w["daily_temp_means"] = daily
        lwd = sources.fetch_leaf_wetness(conn, tenant_id, parcel_id, window_hours=48)
        if lwd:
            w["lwd_hours"] = lwd["hours"]
        precip = sources.fetch_weather_series(conn, tenant_id, parcel_id, "precip_mm", 48 * 60)
        if precip:
            # Cada valor es mm de la hora precedente; el feed muestrea ~2h, así
            # que la suma infra-cuenta ~a la mitad. Escalar por el intervalo real.
            w["precip_48h"] = round(
                sum(v for v, _ in precip) * sources._average_interval_hours(precip), 1
            )

    return data


def _apply_lifecycle(orion, tenant_id, alert_type, entity_id, score,
                     existing, touched, now) -> bool:
    """Aplica el ciclo de vida; True si toca publicar la Alert."""
    aid = alert_entity_id(tenant_id, alert_type, entity_id)
    action = lifecycle.decide((existing.get(aid) or {}).get("status"), score, PUBLISH_THRESHOLD)
    if action == lifecycle.PUBLISH:
        touched.add(aid)
        return True
    if action == lifecycle.SKIP:
        touched.add(aid)
    elif action == lifecycle.RESOLVE:
        lifecycle.mark(orion, aid, "resolved", now)
        touched.add(aid)
    return False


def _evaluate_crop_stress(
    orion, tenant_id, settings,
    existing: Optional[Dict[str, Dict[str, Any]]] = None,
    touched: Optional[Set[str]] = None,
    now: Optional[datetime] = None,
) -> tuple[int, int]:
    """CropHealthAssessment (crop-health) → Alert(category=crop) si severidad alta."""
    existing = existing if existing is not None else {}
    touched = touched if touched is not None else set()
    now = now or datetime.now(timezone.utc)
    evaluated = errors = 0
    for parcel in _get_entities(orion, "AgriParcel"):
        parcel_id = parcel.get("id")
        if not parcel_id:
            continue
        ch = sources.fetch_parcel_crop_health(orion, parcel_id)
        if not ch:
            continue
        sev = str(ch.get("overall_severity") or "").upper()
        if not sev:
            continue  # sin severidad no se sabe si el estrés ha terminado
        alert_sev = "critical" if sev == "CRITICAL" else "high"
        score = {"CRITICAL": 90.0, "HIGH": 75.0}.get(sev, 0.0)
        if not _apply_lifecycle(orion, tenant_id, "crop_stress", parcel_id, score,
                                existing, touched, now):
            continue
        if publish_alert(
            orion_ld_url=settings.orion_ld_url,
            context_url=settings.context_url,
            tenant_id=tenant_id,
            entity_id=parcel_id,
            entity_type="AgriParcel",
            alert_type="crop_stress",
            category="crop",
            severity=alert_sev,
            probability_score=score,
            evaluation_data=ch,
            confidence=1.0,
        ):
            evaluated += 1
        else:
            logger.warning("crop publish failed for %s", parcel_id)
            errors += 1
    return evaluated, errors


def _evaluate_frost_risk(
    orion, conn, settings, tenant_id, risk, existing, touched, now, parcel_filter,
    ledger: Optional[frost_retry.FrostLedger] = None,
    out_of_time: Callable[[], bool] = lambda: False,
) -> Dict[str, int]:
    """Aviso de helada por noche: una evaluación por parcela, aislada de las demás."""
    ledger = ledger if ledger is not None else frost_retry.FrostLedger()
    counts = {"evaluated": 0, "errors": 0, "frost_no_data": 0, "frost_parcels": 0}
    breaker = frost_alerts.FrostBreaker()
    for entity in _get_entities(orion, risk["target_sdm_type"]):
        entity_id = entity.get("id")
        if not entity_id or (parcel_filter and entity_id != parcel_filter):
            continue
        applicable = risk.get("applicable_crop_groups") or []
        if applicable and _parcel_crop_group(orion, entity) not in applicable:
            continue
        counts["frost_parcels"] += 1
        ledger.parcels.setdefault(tenant_id, set()).add(entity_id)
        if out_of_time():
            counts["frost_no_data"] += 1
            ledger.no_data(tenant_id, risk, entity, frost_retry.OUT_OF_TIME)
            continue
        try:
            outcome = frost_alerts.process_frost_parcel(
                orion, conn, settings, tenant_id, risk, entity, existing, touched, now, breaker
            )
        except Exception as e:
            logger.error("frost eval tenant=%s parcel_id=%s: %s", tenant_id, entity_id, e)
            counts["errors"] += 1
            ledger.no_data(tenant_id, risk, entity, frost_retry.EVALUATION_FAILED)
            touched.update(frost_alerts.keep_ahead(existing, entity_id, now))
            continue
        if outcome == frost_alerts.NO_DATA:
            counts["frost_no_data"] += 1
            ledger.no_data(tenant_id, risk, entity, breaker.no_data.get(entity_id, "unknown"))
            continue
        ledger.has_data(tenant_id, risk, entity_id)
        if outcome == frost_alerts.PUBLISHED:
            counts["evaluated"] += 1
    if breaker.skipped:
        logger.error(
            "frost no_data tenant=%s reason=%s skipped=%d",
            tenant_id, frost_alerts.REASON_BREAKER_OPEN, breaker.skipped,
        )
    return counts


def _evaluate_risks(
    conn,
    tenant_id: str,
    parcel_filter: str | None = None,
    include_crop_stress: bool = True,
    ledger: Optional[frost_retry.FrostLedger] = None,
) -> Dict[str, int]:
    """Evalúa los riesgos del catálogo y publica Alert.

    `parcel_filter` (opcional) limita la evaluación a una única parcela — lo usa
    el handler de notificaciones (Fase 2) al asignar cultivo. `include_crop_stress`
    se desactiva en ese caso (el estrés de cultivo no lo dispara la asignación).
    """
    settings = get_settings()
    catalog = _get_catalog(conn)
    if not catalog:
        # Vacío es una avería, no «nada que evaluar»: el tenant sigue contado como sin evaluar.
        logger.error("tenant=%s alert catalogue is empty", tenant_id)
        return {"evaluated": 0, "errors": 0, "frost_no_data": 0, "frost_parcels": 0}

    evaluated = errors = frost_no_data = frost_parcels = 0
    now = datetime.now(timezone.utc)
    touched: Set[str] = set()
    with SyncOrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.context_url) as orion:
        try:
            existing = lifecycle.load_existing(orion)
        except Exception as e:
            # Sin el estado previo no se puede respetar un descarte: no se publica
            # nada antes que reabrir alertas que el usuario cerró.
            logger.error("Alert lifecycle: no se pudo leer el estado previo (%s); se omite el tenant", e)
            return {"evaluated": 0, "errors": 1, "frost_no_data": 0, "frost_parcels": 0}

        frost_left = sum(r.get("model_type") == "frost" for r in catalog)
        if ledger is not None:
            ledger.frost_rules = frost_left
        if ledger is not None and not frost_left:
            ledger.unevaluated.discard(tenant_id)  # sin regla de helada no hay nada que evaluar
        for risk in _frost_first(catalog):
            if risk.get("model_type") == "frost":
                fc = _evaluate_frost_risk(
                    orion, conn, settings, tenant_id, risk, existing, touched, now, parcel_filter,
                    ledger,
                )
                evaluated += fc["evaluated"]
                errors += fc["errors"]
                frost_no_data += fc["frost_no_data"]
                frost_parcels += fc["frost_parcels"]
                frost_left -= 1
                if ledger is not None and not frost_left:
                    ledger.unevaluated.discard(tenant_id)
                continue
            model = RiskModelFactory.create_model(
                risk["alert_type"], risk["category"], risk["model_config"], risk["model_type"]
            )
            if not model:
                logger.warning("Sin modelo para %s (model_type=%s)", risk["alert_type"], risk["model_type"])
                errors += 1
                continue

            for entity in _get_entities(orion, risk["target_sdm_type"]):
                entity_id = entity.get("id")
                if not entity_id:
                    continue

                if parcel_filter and entity_id != parcel_filter:
                    continue

                applicable = risk.get("applicable_crop_groups") or []
                if applicable:
                    crop_group = _parcel_crop_group(orion, entity)
                    if crop_group not in applicable:
                        continue

                try:
                    data_sources = _prepare_data_sources(tenant_id, risk, entity, orion, conn, settings)
                    result = model.evaluate(
                        entity_id=entity_id,
                        entity_type=risk["target_sdm_type"],
                        tenant_id=tenant_id,
                        data_sources=data_sources,
                    )
                    score = float(result.get("probability_score", 0.0))
                    if _undecided(score, result):
                        # Ni se publica ni se resuelve: la Alert activa caduca por su TTL.
                        logger.info("no data for %s/%s: left as it is", risk["alert_type"], entity_id)
                        continue
                    if not _apply_lifecycle(orion, tenant_id, risk["alert_type"], entity_id,
                                            score, existing, touched, now):
                        continue
                    severity = result.get("severity") or severity_for_score(score)
                    if publish_alert(
                        orion_ld_url=settings.orion_ld_url,
                        context_url=settings.context_url,
                        tenant_id=tenant_id,
                        entity_id=entity_id,
                        entity_type=risk["target_sdm_type"],
                        alert_type=risk["alert_type"],
                        category=risk["category"],
                        severity=severity,
                        probability_score=score,
                        evaluation_data=result.get("evaluation_data", {}),
                        confidence=result.get("confidence", 1.0),
                    ):
                        evaluated += 1
                    else:
                        logger.warning("publish failed for %s/%s", risk["alert_type"], entity_id)
                        errors += 1
                except Exception as e:
                    logger.error("eval %s/%s: %s", risk["alert_type"], entity_id, e)
                    errors += 1

        # ── Estrés de cultivo (crop-health) — fuente externa, sin modelo factory ──
        if include_crop_stress:
            try:
                ce, err = _evaluate_crop_stress(orion, tenant_id, settings, existing, touched, now)
                evaluated += ce
                errors += err
            except Exception as e:
                logger.warning("crop-stress evaluation skipped: %s", e)

        # Caducidad: solo en la pasada completa, no en la de una parcela.
        if parcel_filter is None:
            try:
                n = lifecycle.sweep_expired(
                    orion, existing, touched,
                    {r["alert_type"]: r.get("model_config") or {} for r in catalog}, now,
                )
                if n:
                    logger.info("tenant=%s expired_alerts=%d", tenant_id, n)
                purged = lifecycle.purge_closed(orion, existing, touched, now)
                if purged:
                    logger.info("tenant=%s purged_alerts=%d", tenant_id, purged)
            except Exception as e:
                logger.error("Alert lifecycle sweep failed for %s: %s", tenant_id, e)
                errors += 1

    return {"evaluated": evaluated, "errors": errors, "frost_no_data": frost_no_data,
            "frost_parcels": frost_parcels}


def _evaluate_frost_again(
    conn, tenant_id: str, ledger: frost_retry.FrostLedger, out_of_time: Callable[[], bool],
) -> None:
    """Solo la helada de un tenant que no se pudo evaluar; sin sus Alert leídas, lanza y no escribe."""
    settings = get_settings()
    conn.rollback()  # si lo que falló fue la base, la transacción sigue rota
    catalog = _get_catalog(conn)
    if not catalog:
        raise RuntimeError("alert catalogue is empty")
    rules = [r for r in catalog if r.get("model_type") == "frost"]
    ledger.frost_rules = len(rules)
    with SyncOrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.context_url) as orion:
        existing = lifecycle.load_existing(orion)
        for risk in rules:
            _evaluate_frost_risk(orion, conn, settings, tenant_id, risk, existing, set(),
                                 datetime.now(timezone.utc), None, ledger, out_of_time)
    ledger.unevaluated.discard(tenant_id)


def evaluate_risks_for_tenant(
    conn, tenant_id: str, ledger: Optional[frost_retry.FrostLedger] = None,
) -> Dict[str, int]:
    """Evalúa todos los riesgos activos del catálogo para un tenant (batch)."""
    return _evaluate_risks(conn, tenant_id, ledger=ledger)


def evaluate_risks_for_parcel(conn, tenant_id: str, parcel_id: str) -> Dict[str, int]:
    """Evalúa los riesgos del catálogo para UNA parcela (disparado por notificación)."""
    return _evaluate_risks(conn, tenant_id, parcel_filter=parcel_id, include_crop_stress=False)


def main() -> int:
    """CLI del worker (modo batch): evalúa todos los tenants activos una vez.

    Al final reintenta las parcelas que se quedaron sin dato de helada. Devuelve 1, para que
    el CronJob salga como fallido y se vea, si aún falta alguna que podría tenerlo, si la
    helada de un tenant no se ha podido evaluar (también con el catálogo vacío) o si la regla
    sin configurar deja a oscuras a un tenant; si no, 0. Una parcela sin ubicación se cuenta
    y no cambia la salida; las demás causas, tampoco.
    """
    from app.db import get_conn

    ledger = frost_retry.FrostLedger()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT tenant_id FROM module_tenant_plan "
                "WHERE status = 'active' AND tenant_id IS NOT NULL"
            )
            tenants = [r["tenant_id"] for r in cur.fetchall()]
        for tenant_id in tenants:
            ledger.unevaluated.add(tenant_id)  # hasta que acabe su helada
            try:
                conn.rollback()  # un fallo de la base en el tenant anterior no alcanza a este
                result = evaluate_risks_for_tenant(conn, tenant_id, ledger)
                logger.info("tenant=%s result=%s", tenant_id, result)
            except Exception as e:
                logger.error("tenant=%s failed: %s", tenant_id, e)
        frost_retry.retry_missing(
            conn, get_settings(), ledger,
            lambda tenant_id, out_of_time: _evaluate_frost_again(conn, tenant_id, ledger, out_of_time),
        )
    finally:
        conn.close()
    ledger.log_summary()
    return 1 if ledger.failed() else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main())
