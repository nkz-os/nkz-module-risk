"""Parcelas de helada sin dato en una pasada: cuenta, reintento con tope y salida del worker.

Sin dato no se publica ni se resuelve nada, así que volver a evaluar una parcela no duplica
avisos: el id de la Alert es el mismo y el estado se vuelve a leer del broker.
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Set, Tuple

import requests
from nkz_platform_sdk import SyncOrionClient

from app.worker import alert_lifecycle as lifecycle
from app.worker import frost_alerts

logger = logging.getLogger(__name__)

# Sin ellos la parcela no tendrá dato por mucho que se repita: se cuentan y no dan fallo.
NO_LOCATION = "no_location"
NO_PARCEL = "no_parcel"
UNCONFIGURED = "unconfigured_catalog"
NEVER = (NO_LOCATION, NO_PARCEL, UNCONFIGURED)

# Espera antes de cada vuelta y tope de todas ellas, para todos los tenants juntos.
WAITS_S = (30.0, 90.0)
BUDGET_S = 300.0
# Lo que puede tardar una parcela (el plazo de la petición): con menos no se empieza otra.
PARCEL_S = 30.0
OUT_OF_TIME = "out_of_time"
# La evaluación o la escritura de la Alert falló: había dato, pero el aviso no salió.
EVALUATION_FAILED = "evaluation_failed"


def has_location(entity: Dict[str, Any]) -> bool:
    """La parcela tiene una geometría de la que weather-api puede sacar un punto."""
    loc = entity.get("location")
    loc = loc.get("value", loc) if isinstance(loc, dict) else loc
    if not isinstance(loc, dict):
        return False
    return loc.get("type") in ("Point", "Polygon", "MultiPolygon") and bool(loc.get("coordinates"))


Key = Tuple[str, str, str]  # tenant, parcela, regla del catálogo


@dataclass
class FrostLedger:
    """Lo que una pasada sabe de la helada de cada parcela, sin nombres en el resumen."""

    parcels: Dict[str, Set[str]] = field(default_factory=dict)  # por tenant
    never: Dict[Key, str] = field(default_factory=dict)
    missing: Dict[Key, str] = field(default_factory=dict)
    risks: Dict[Key, Dict[str, Any]] = field(default_factory=dict)
    # Tenants cuya helada no se ha podido evaluar: ni siquiera se sabe cuántas parcelas faltan.
    unevaluated: Set[str] = field(default_factory=set)
    with_data: Set[Key] = field(default_factory=set)
    recovered: Set[Key] = field(default_factory=set)
    frost_rules: int = 0  # reglas de helada activas en el catálogo, que es común a todos

    def has_data(self, tenant_id: str, risk: Dict[str, Any], entity_id: str) -> None:
        """Evaluada con dato. Una parcela puede pasar dos veces si se repite su tenant entero."""
        key = (tenant_id, entity_id, risk["alert_type"])
        self.never.pop(key, None)
        if self.missing.pop(key, None) is not None:
            self.recovered.add(key)
        elif key not in self.recovered:
            self.with_data.add(key)

    def no_data(self, tenant_id: str, risk: Dict[str, Any], entity: Dict[str, Any], reason: str) -> None:
        key = (tenant_id, entity["id"], risk["alert_type"])
        self.missing.pop(key, None)
        self.never.pop(key, None)
        self.with_data.discard(key)
        self.recovered.discard(key)
        if reason == "weather_unavailable" and not has_location(entity):
            reason = NO_LOCATION
        if reason in NEVER:
            self.never[key] = reason
        else:
            self.missing[key] = reason
            self.risks[key] = risk

    def dark_by_catalog(self) -> Set[str]:
        """Tenants a oscuras porque el catálogo no está configurado: fallo nuestro, no de la parcela."""
        out = set()
        seen = {(t, p) for t, p, _ in self.with_data | self.recovered}
        for tenant_id in {t for (t, _, _), why in self.never.items() if why == UNCONFIGURED}:
            lost = {p for (t, p, _), why in self.never.items()
                    if t == tenant_id and why in (UNCONFIGURED, NO_PARCEL) and (t, p) not in seen}
            if lost >= self.parcels.get(tenant_id, set()):
                out.add(tenant_id)
        return out

    def failed(self) -> bool:
        return bool(self.unevaluated) or bool(self.missing) or bool(self.dark_by_catalog())

    def log_summary(self) -> None:
        why = Counter([*self.missing.values(), *self.never.values()])
        logger.log(
            logging.ERROR if self.failed() else logging.INFO,
            "frost_summary frost_rules=%d tenants_not_evaluated=%d parcels=%d with_data=%d recovered=%d "
            "missing=%d never=%d reasons=%s",
            self.frost_rules, len(self.unevaluated), sum(len(p) for p in self.parcels.values()),
            len(self.with_data), len(self.recovered), len(self.missing), len(self.never), dict(sorted(why.items())),
        )


def _rollback(conn) -> None:
    """Cierra la transacción abierta o rota. Si ni eso se puede, se anota y se sigue."""
    try:
        conn.rollback()
    except Exception as e:
        logger.error("frost retry rollback failed: %s", e)


def _retry_tenant(conn, settings, tenant_id: str, ledger: FrostLedger, left: Callable[[], float]) -> None:
    # Primero las que el freno dejó sin preguntar: si no, las que fallan taparían siempre al resto.
    keys = sorted((k for k in ledger.missing if k[0] == tenant_id),
                  key=lambda k: ledger.missing[k] != frost_alerts.REASON_BREAKER_OPEN)
    _rollback(conn)  # otro riesgo pudo dejarla rota
    breaker = frost_alerts.FrostBreaker()
    if any(ledger.missing[k] == frost_alerts.REASON_BREAKER_OPEN for k in keys):
        # El servicio no respondía: a la primera caída se deja el tenant para la vuelta siguiente.
        breaker.consecutive = frost_alerts.BREAKER_FAILURES - 1
    with SyncOrionClient(tenant_id, base_url=settings.orion_ld_url, context_url=settings.context_url) as orion:
        # Leído otra vez: entre medias la pasada cierra avisos y el usuario puede descartar otros.
        existing = lifecycle.load_existing(orion)
        for key in keys:
            if left() < PARCEL_S:
                return
            try:
                entity = orion.get_entity(key[1])
                outcome = frost_alerts.process_frost_parcel(
                    orion, conn, settings, tenant_id, ledger.risks[key], entity, existing, set(),
                    datetime.now(timezone.utc), breaker,
                )
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 404:
                    del ledger.missing[key]  # parcela borrada durante la pasada
                    ledger.parcels[tenant_id].discard(key[1])
                else:
                    logger.error("frost retry tenant=%s parcel_id=%s: %s", tenant_id, key[1], e)
                continue
            except Exception as e:
                logger.error("frost retry tenant=%s parcel_id=%s: %s", tenant_id, key[1], e)
                ledger.missing[key] = EVALUATION_FAILED
                _rollback(conn)
                continue
            if outcome == frost_alerts.NO_DATA:
                ledger.no_data(tenant_id, ledger.risks[key], entity,
                               breaker.no_data.get(key[1], ledger.missing[key]))
            else:
                ledger.has_data(tenant_id, ledger.risks[key], key[1])


def retry_missing(
    conn, settings, ledger: FrostLedger,
    evaluate_tenant: Callable[[str, Callable[[], bool]], None],
    clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Vuelve a evaluar lo que se quedó sin helada, con un solo reloj para todo.

    `evaluate_tenant(tenant_id, out_of_time)` repite la helada de un tenant que no se pudo
    evaluar; las parcelas sueltas sin dato se repiten una a una.
    """
    end = clock() + BUDGET_S
    left = lambda: end - clock()  # noqa: E731
    for wait in WAITS_S:
        if not (ledger.missing or ledger.unevaluated) or left() < wait + PARCEL_S:
            return
        _rollback(conn)  # sin transacción abierta durante la espera
        sleep(wait)
        tenants: List[str] = list(dict.fromkeys(t for t, _, _ in ledger.missing))
        for tenant_id in sorted(ledger.unevaluated):
            if left() < PARCEL_S:
                return
            try:
                evaluate_tenant(tenant_id, lambda: left() < PARCEL_S)
            except Exception as e:
                logger.error("frost retry tenant=%s: %s", tenant_id, e)
        for tenant_id in tenants:
            if left() < PARCEL_S:
                return
            try:
                _retry_tenant(conn, settings, tenant_id, ledger, left)
            except Exception as e:
                logger.error("frost retry tenant=%s: %s", tenant_id, e)
