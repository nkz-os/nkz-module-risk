"""La pasada de helada: qué la da por fallida y el reintento de las parcelas sin dato."""
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.worker import frost_alerts as fa
from app.worker import frost_retry as fr
from app.worker import processor, sources
from app.worker.frost_spell import Night

CONFIG = {
    "thresholds_by_lead": [{"max_lead": 4, "tmin_c": 3.5}, {"max_lead": 7, "tmin_c": 4.5}],
    "near_nights": 4, "horizon_nights": 7,
}
RISK = {"alert_type": "frost", "category": "agronomic", "model_type": "frost", "severity_levels": {},
        "data_sources": [], "applicable_crop_groups": [], "name": "frost",
        "target_sdm_type": "AgriParcel", "model_config": CONFIG}
PLACE = {"type": "GeoProperty", "value": {"type": "Point", "coordinates": [1.0, 2.0]}}
DOWN = sources.WeatherOutage("status 503")


def parcel(name, place=True):
    return {"id": f"urn:ngsi-ld:AgriParcel:{name}", "type": "AgriParcel", **({"location": PLACE} if place else {})}


def forecast(cold=None, without=()):
    today = datetime.now(timezone.utc).date()
    return sources.FrostNights(
        [Night(today + timedelta(days=i), None if i in without else (cold if i == 2 and cold is not None else 10.0),
               "forecast" if i else "running") for i in range(8)],
        today, None, 12)


class Broker:
    """Un tenant: parcelas y Alert guardadas; lo publicado se ve en la lectura siguiente."""

    def __init__(self, parcels, alerts=()):
        self.parcels, self.alerts = {p["id"]: p for p in parcels}, {a["id"]: a for a in alerts}
        self.marked = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def query_entities(self, type=None, offset=0, **_):
        found = {"AgriParcel": self.parcels, "Alert": self.alerts}.get(type, {})
        return [] if offset else list(found.values())

    def get_entity(self, entity_id, **_):
        if entity_id not in self.parcels:
            raise requests.HTTPError(response=MagicMock(status_code=404))
        return self.parcels[entity_id]


def worker(tenants, fetch, config=CONFIG, slow=0.0, publish=None, rules=None, catalogue_fails=0):
    """Corre `main` de verdad; `fetch(tenant, parcel, n)` responde a la llamada n de esa parcela."""
    clock, calls, published, waits = [0.0], [], [], []
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    rules = [{**RISK, "model_config": config}] if rules is None else rules
    fails, broken = [catalogue_fails], [False]
    conn.rollback.side_effect = lambda: broken.__setitem__(0, False)

    def fetchall():
        if "module_tenant_plan" in cur.execute.call_args[0][0]:
            return [{"tenant_id": t} for t in tenants]
        if fails[0]:
            fails[0] -= 1
            broken[0] = True
        if broken[0]:  # como PostgreSQL: nada más hasta deshacer la transacción
            raise RuntimeError("database")
        return rules

    cur.fetchall.side_effect = fetchall
    cur.fetchone.return_value = None

    def answer(url, tenant, parcel_id, horizon, **_):
        name = parcel_id.split(":")[-1]
        calls.append((tenant, name))
        clock[0] += slow
        out = fetch(tenant, name, calls.count((tenant, name)))
        if isinstance(out, Exception):
            raise out
        return out

    def write(tenant_id, entity_id, alert_id, **kw):
        ok = publish(len(published) + 1) if publish else True
        published.append((entity_id.split(":")[-1], alert_id, ok))
        if ok:
            tenants[tenant_id].alerts[alert_id] = {
                "id": alert_id, "type": "Alert", "status": {"value": "active"}, "alertType": {"value": "frost"},
                "refEntity": {"object": entity_id}, "evaluationData": {"value": kw["evaluation_data"]},
                "dateIssued": {"value": datetime.now(timezone.utc).isoformat()}}
        return ok

    def rest(s):
        waits.append(s)
        clock[0] += s

    def mark(orion, aid, status, now):
        orion.marked.append((aid, status))

    def broker(tenant, **_):
        return tenants[tenant]

    real = fr.retry_missing
    with patch("app.db.get_conn", return_value=conn), \
            patch.object(processor, "SyncOrionClient", side_effect=broker), \
            patch.object(fr, "SyncOrionClient", side_effect=broker), \
            patch.object(sources, "fetch_frost_nights", side_effect=answer), \
            patch.object(fa, "publish_alert", side_effect=write), \
            patch.object(fa.lifecycle, "mark", side_effect=mark), \
            patch.object(processor.sources, "fetch_parcel_crop_health", return_value=None), \
            patch.object(fr, "retry_missing", side_effect=lambda c, s, led, again: real(c, s, led, again, lambda: clock[0], rest)):
        code = processor.main()
    return MagicMock(code=code, calls=calls, published=published, waits=waits, seconds=clock[0])


def summary(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("frost_summary")][-1]


@pytest.fixture(autouse=True)
def _logs(caplog):
    caplog.set_level(logging.INFO)


def test_all_with_data_is_green_and_does_not_wait(caplog):
    out = worker({"acme": Broker([parcel("a"), parcel("b")])}, lambda *a: forecast())
    assert (out.code, out.waits, len(out.calls)) == (0, [], 2)
    assert "parcels=2 with_data=2 recovered=0 missing=0 never=0" in summary(caplog)


def test_one_parcel_without_data_among_others_is_red(caplog):
    out = worker({"acme": Broker([parcel("a"), parcel("b")])}, lambda t, p, n: None if p == "b" else forecast())
    assert out.code == 1 and out.waits == [30.0, 90.0]
    assert out.calls.count(("acme", "a")) == 1 and out.calls.count(("acme", "b")) == 3
    assert "missing=1" in summary(caplog) and "'weather_unavailable': 1" in summary(caplog)
    assert "acme" not in summary(caplog) and "urn" not in summary(caplog)


@pytest.mark.parametrize("answers_at, code, waits", [(2, 0, [30.0]), (3, 0, [30.0, 90.0]), (4, 1, [30.0, 90.0])])
def test_a_passing_failure_is_recovered_within_two_rounds(answers_at, code, waits):
    out = worker({"acme": Broker([parcel("a")])}, lambda t, p, n: forecast(1.0) if n >= answers_at else DOWN)
    assert (out.code, out.waits) == (code, waits)
    assert len(out.published) == (1 if code == 0 else 0)


def test_a_parcel_without_location_is_counted_and_never_red(caplog):
    out = worker({"acme": Broker([parcel("a", place=False)])}, lambda *a: None)
    assert (out.code, out.waits, len(out.calls)) == (0, [], 1)
    assert "missing=0 never=1" in summary(caplog) and "'no_location': 1" in summary(caplog)


def test_an_outage_with_a_parcel_without_location_still_shows_the_others():
    out = worker({"acme": Broker([parcel("a", place=False), parcel("b")])}, lambda *a: None)
    assert out.code == 1


def test_an_unconfigured_catalogue_stays_red_without_waiting(caplog):
    out = worker({"acme": Broker([parcel("a"), parcel("b", place=False)])}, lambda *a: forecast(), config={})
    assert (out.code, out.waits, out.calls) == (1, [], [])
    assert "'unconfigured_catalog': 2" in summary(caplog)


@pytest.mark.parametrize("without, reason", [((2,), "incomplete_nights"), ((6,), "partial")])
def test_missing_nights_are_red_with_their_reason(without, reason, caplog):
    out = worker({"acme": Broker([parcel("a")])}, lambda *a: forecast(without=without))
    assert out.code == 1 and f"'{reason}': 1" in summary(caplog)


def test_every_tenant_is_evaluated_before_the_first_wait():
    out = worker({"acme": Broker([parcel("a")]), "demo-coop": Broker([parcel("b")])},
                 lambda t, p, n: forecast(1.0) if t == "demo-coop" or n == 2 else DOWN)
    assert [t for t, _ in out.calls] == ["acme", "demo-coop", "acme"]
    assert out.code == 0 and [p for p, _, _ in out.published] == ["b", "a"]


def test_a_recovered_parcel_is_not_published_twice():
    broker = Broker([parcel("a"), parcel("b")])
    first = worker({"acme": broker}, lambda t, p, n: forecast(1.0))
    assert [p for p, _, _ in first.published] == ["a", "b"]
    again = worker({"acme": broker}, lambda t, p, n: DOWN if p == "b" and n == 1 else forecast(1.0))
    assert again.code == 0 and {p for p, _, _ in again.published} <= {"a", "b"}
    assert len(broker.alerts) == 2  # el mismo aviso, no otro


def test_the_alert_of_a_parcel_still_without_data_is_left_alone():
    broker = Broker([parcel("a")])
    worker({"acme": broker}, lambda *a: forecast(1.0))
    out = worker({"acme": broker}, lambda *a: DOWN)
    assert out.code == 1 and out.published == [] and broker.marked == []
    # Control: con dato y sin frío, ese mismo aviso sí se cierra.
    worker({"acme": broker}, lambda t, p, n: DOWN if n == 1 else forecast())
    assert [s for _, s in broker.marked] == ["resolved"]


def test_what_the_user_dismissed_meanwhile_is_read_again():
    broker = Broker([parcel("a")])
    worker({"acme": broker}, lambda *a: forecast(1.0))
    alert = next(iter(broker.alerts.values()))

    def fetch(t, p, n):
        if n == 1:
            alert["status"] = {"value": "dismissed"}
            return DOWN
        return forecast(1.0)

    assert worker({"acme": broker}, fetch).published == []


def test_an_open_breaker_asks_once_per_round_until_it_answers(caplog):
    names = [f"p{i}" for i in range(6)]
    out = worker({"acme": Broker([parcel(n) for n in names])}, lambda *a: DOWN)
    assert len(out.calls) == 3 + 1 + 1 and out.code == 1
    # En cada vuelta, una que no se había preguntado.
    assert [p for _, p in out.calls] == ["p0", "p1", "p2", "p3", "p4"]
    assert "'breaker_open': 5, 'weather_unavailable': 1" in summary(caplog)


def test_one_parcel_that_always_fails_does_not_hide_the_others(caplog):
    names = [f"p{i}" for i in range(20)]
    # Las tres primeras abren el freno; p0 no contesta nunca.
    out = worker({"acme": Broker([parcel(n) for n in names])},
                 lambda t, p, n: DOWN if p == "p0" or (p in ("p1", "p2") and n == 1) else forecast(1.0))
    assert out.code == 1 and len(out.published) == 19
    assert "recovered=19 missing=1" in summary(caplog)


def test_five_minutes_in_all_whatever_the_number_of_tenants():
    tenants = {f"tenant-{i}": Broker([parcel(f"p{i}")]) for i in range(30)}
    out = worker(tenants, lambda *a: DOWN, slow=30.0)
    assert out.code == 1
    assert out.seconds - 30 * 30.0 <= 300
    assert len(out.calls) > 30


def test_five_minutes_also_inside_one_tenant():
    # Contestan sin dato: el freno no se abre y solo el reloj puede parar.
    out = worker({"acme": Broker([parcel(f"p{i}") for i in range(30)])}, lambda *a: None, slow=29.0)
    assert out.code == 1 and out.seconds - 30 * 29.0 <= 300


def test_a_parcel_deleted_meanwhile_is_not_missing():
    broker = Broker([parcel("a")])

    def fetch(*a):
        broker.parcels.clear()
        return DOWN

    assert worker({"acme": broker}, fetch).code == 0


@pytest.mark.parametrize("fails, code", [(1, 0), (99, 1)])
def test_a_rejected_write_is_retried_and_red_if_it_never_works(fails, code, caplog):
    out = worker({"acme": Broker([parcel("a")])}, lambda *a: forecast(1.0), publish=lambda n: n > fails)
    assert out.code == code and len({aid for _, aid, _ in out.published}) == 1
    assert ("'evaluation_failed': 1" in summary(caplog)) is bool(code)


def test_a_parcel_without_location_behind_the_breaker_ends_as_never(caplog):
    broker = Broker([parcel(n) for n in ("a", "b", "c")] + [parcel("d", place=False)])
    out = worker({"acme": broker}, lambda t, p, n: None if p == "d" else DOWN if n == 1 else forecast())
    assert out.code == 0 and "recovered=3 missing=0 never=1" in summary(caplog)


def test_one_tenant_breaking_the_retry_does_not_stop_the_next():
    a, b = Broker([parcel("a")]), Broker([parcel("b")])

    def fetch(t, p, n):
        a.query_entities = MagicMock(side_effect=RuntimeError("down"))
        return DOWN if n == 1 else forecast(1.0)

    assert [p for p, _, _ in worker({"acme": a, "demo-coop": b}, fetch).published] == ["b"]


def test_the_database_failing_in_one_tenant_does_not_reach_the_next():
    out = worker({"acme": Broker([parcel("a")]), "demo-coop": Broker([parcel("b")])},
                 lambda *a: forecast(1.0), catalogue_fails=1)
    assert out.code == 0 and [p for p, _, _ in out.published] == ["b", "a"]


def test_a_failed_publish_in_a_retry_is_tried_again():
    out = worker({"acme": Broker([parcel("a")])}, lambda t, p, n: DOWN if n == 1 else forecast(1.0), publish=lambda n: n > 1)
    assert out.code == 0 and [ok for _, _, ok in out.published] == [False, True]


def test_a_broker_down_in_the_retry_is_red_and_does_not_break_the_pass():
    broker = Broker([parcel("a")])
    with patch.object(broker, "get_entity", side_effect=RuntimeError("down")):
        assert worker({"acme": broker}, lambda *a: DOWN).code == 1


class Deaf(Broker):
    """Falla al leer `kind` las primeras `times` veces."""

    def __init__(self, parcels, kind, times, alerts=()):
        super().__init__(parcels, alerts)
        self.kind, self.times = kind, times

    def query_entities(self, type=None, offset=0, **_):
        if type == self.kind and self.times:
            self.times -= 1
            raise RuntimeError("broker")
        return super().query_entities(type, offset)


@pytest.mark.parametrize("kind", ["Alert", "AgriParcel"])
def test_a_tenant_that_could_not_be_evaluated_is_red_and_the_others_go_first(kind, caplog):
    deaf = Deaf([parcel("a")], kind, times=99)
    out = worker({"acme": deaf, "demo-coop": Broker([parcel("b")])}, lambda *a: forecast(1.0))
    assert out.code == 1 and out.waits == [30.0, 90.0]
    assert [p for p, _, _ in out.published] == ["b"]
    assert "tenants_not_evaluated=1 parcels=1 with_data=1 recovered=0 missing=0" in summary(caplog)


@pytest.mark.parametrize("kind", ["Alert", "AgriParcel"])
def test_it_is_evaluated_again_and_green_when_the_broker_answers(kind, caplog):
    out = worker({"acme": Deaf([parcel("a")], kind, times=1)}, lambda *a: forecast(1.0))
    assert (out.code, out.waits) == (0, [30.0]) and [p for p, _, _ in out.published] == ["a"]
    assert "tenants_not_evaluated=0" in summary(caplog)


def test_without_the_alerts_nothing_is_written_or_closed():
    stored = Broker([parcel("a"), parcel("b")])
    worker({"acme": stored}, lambda *a: forecast(1.0))
    deaf = Deaf([parcel("a"), parcel("b")], "Alert", 99, alerts=stored.alerts.values())
    # Una parcela sin frío (cerraría su aviso) y otra con frío (lo reescribiría o publicaría).
    answer = lambda t, p, n: forecast() if p == "a" else forecast(-5.0)  # noqa: E731
    out = worker({"acme": deaf}, answer)
    assert out.code == 1 and out.published == [] and deaf.marked == []
    # Control: con los avisos leídos, hace las dos cosas.
    deaf.times = 0
    out = worker({"acme": deaf}, answer)
    assert out.code == 0 and [p for p, _, _ in out.published] == ["b"] and len(deaf.marked) == 1


def test_a_database_failure_is_rolled_back_and_tried_again():
    out = worker({"acme": Broker([parcel("a")])}, lambda *a: forecast(1.0), catalogue_fails=1)
    assert out.code == 0 and len(out.published) == 1


def test_a_failure_of_another_risk_does_not_change_the_result():
    other = {**RISK, "alert_type": "other", "model_type": "threshold", "target_sdm_type": "Device"}
    broker = Deaf([parcel("a")], "Device", times=99)
    out = worker({"acme": broker}, lambda *a: forecast(1.0), rules=[other, RISK])
    assert (out.code, out.waits) == (0, []) and len(out.published) == 1


@pytest.mark.parametrize("rules", [[], [{**RISK, "alert_type": "other", "model_type": "none"}]])
def test_without_a_frost_rule_there_is_nothing_to_evaluate(rules):
    out = worker({"acme": Broker([parcel("a")])}, lambda *a: forecast(), rules=rules)
    assert (out.code, out.waits, out.calls) == (0, [], [])


def test_evaluating_a_tenant_again_also_stops_at_five_minutes(caplog):
    deaf = Deaf([parcel(f"p{i}") for i in range(40)], "Alert", times=1)
    out = worker({"acme": deaf}, lambda *a: forecast(), slow=29.0)
    assert out.code == 1 and out.seconds <= 300
    assert "'out_of_time':" in summary(caplog)


def test_two_frost_rules_are_both_retried():
    rules = [{**RISK, "alert_type": "frost"}, {**RISK, "alert_type": "frost_late"}]
    out = worker({"acme": Broker([parcel("a")])}, lambda t, p, n: DOWN if n <= 2 else forecast(), rules=rules)
    assert out.code == 0 and len(out.calls) == 4


@pytest.mark.parametrize("location, usable", [
    (PLACE, True), ({"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [0, 1]]]}, True), (None, False),
    ({"value": {"type": "Point", "coordinates": []}}, False), ({"value": {"type": "LineString", "coordinates": [[0, 0]]}}, False),
    ("x", False)])
def test_has_location(location, usable):
    assert fr.has_location({"location": location}) is usable
