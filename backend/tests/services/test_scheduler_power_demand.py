"""Scheduler jobs write their power demand directly to the DB (no HTTP)."""
import inspect
import threading
from datetime import datetime, timedelta, timezone

import pytest
import requests

import app.services.scheduler.worker as worker_module
from app.core.database import SessionLocal, engine
from app.models.scheduler_history import SchedulerExecution
from app.models.scheduler_state import SchedulerState
from app.schemas.power import PowerProfile, ServicePowerProperty
from app.services.power import config_store
from app.services.power.config_store import list_active_demands
from app.services.scheduler.power_demand import (
    register_scheduler_demand,
    unregister_scheduler_demand,
)

pytestmark = pytest.mark.usefixtures("power_tables_in_global_db")


def _no_http(*a, **kw):
    raise AssertionError("Scheduler darf für Demands kein HTTP benutzen")


def test_register_writes_the_row_without_http(monkeypatch):
    monkeypatch.setattr(requests, "post", _no_http)
    monkeypatch.setattr(requests, "delete", _no_http)
    assert register_scheduler_demand("backup") is True
    d = {x.source: x for x in list_active_demands()}["scheduler:backup"]
    assert d.level == PowerProfile.SURGE
    assert d.expires_at - d.registered_at == timedelta(seconds=3600)


def test_unregister_removes_the_row():
    register_scheduler_demand("backup")
    unregister_scheduler_demand("backup")
    assert "scheduler:backup" not in {x.source for x in list_active_demands()}


def test_idle_and_unknown_jobs_register_nothing():
    for name in ("sync_check", "auto_update", "notification_check", "gibt_es_nicht"):
        assert register_scheduler_demand(name) is False
    assert list_active_demands() == []


def test_worker_has_no_http_loopback_for_demands():
    src = inspect.getsource(worker_module)
    assert "/api/power/demands" not in src and "X-Service-Token" not in src


def test_worker_methods_delegate(monkeypatch):
    calls = []
    monkeypatch.setattr(worker_module, "register_scheduler_demand", lambda n: calls.append(("reg", n)) or True)
    monkeypatch.setattr(worker_module, "unregister_scheduler_demand", lambda n: calls.append(("unreg", n)))
    w = worker_module.SchedulerWorker()
    w._register_power_demand("backup")
    w._unregister_power_demand("backup")
    assert calls == [("reg", "backup"), ("unreg", "backup")]


def test_failed_upsert_writes_no_registered_log_row(monkeypatch):
    import app.services.scheduler.power_demand as power_demand

    calls = []
    monkeypatch.setattr(power_demand.config_store, "upsert_demand", lambda **kw: False)
    monkeypatch.setattr(
        power_demand.config_store, "persist_demand_log", lambda **kw: calls.append(kw)
    )
    assert register_scheduler_demand("backup") is False
    assert calls == []


# --- Verwaiste Demands nach einem Worker-Neustart (#890) ---------------------


@pytest.fixture
def scheduler_tables():
    """Scheduler-Tabellen in der globalen Test-DB, hinterher wieder leer."""
    for model in (SchedulerExecution, SchedulerState):
        model.__table__.create(bind=engine, checkfirst=True)
    yield
    db = SessionLocal()
    try:
        db.query(SchedulerExecution).delete()
        db.query(SchedulerState).delete()
        db.commit()
    finally:
        db.close()


def _foreign_demand(source):
    now = datetime.now(timezone.utc)
    assert config_store.upsert_demand(
        source=source,
        level=PowerProfile.SURGE,
        power_property=ServicePowerProperty.SURGE,
        registered_at=now,
        expires_at=now + timedelta(hours=1),
        description=None,
    )


def test_recovery_removes_orphaned_scheduler_demands_only(scheduler_tables):
    register_scheduler_demand("backup")
    register_scheduler_demand("cloud_sync")
    _foreign_demand("manual-boost")

    worker_module.SchedulerWorker()._recover_stale_executions()

    assert {d.source for d in list_active_demands()} == {"manual-boost"}


# --- Auffrischen während langer Jobs (#891) ----------------------------------


def _wait_for(condition, timeout=5.0):
    """Wartet auf einen Zustand, den der Auffrisch-Thread herstellt."""
    tick = threading.Event()
    for _ in range(int(timeout / 0.01)):
        if condition():
            return True
        tick.wait(0.01)
    return False


def _backup_demand():
    return {d.source: d for d in list_active_demands()}.get("scheduler:backup")


def _run_scheduled_backup(monkeypatch, job):
    monkeypatch.setattr(worker_module, "log_scheduler_execution", lambda *a, **kw: 1)
    monkeypatch.setattr(worker_module, "complete_scheduler_execution", lambda *a, **kw: None)
    w = worker_module.SchedulerWorker()
    monkeypatch.setattr(w, "_set_executing_state", lambda *a: None)
    monkeypatch.setattr(w, "_dispatch_job", job)
    w._create_scheduled_callback("backup")()


def _run_requested_backup(monkeypatch, job):
    w = worker_module.SchedulerWorker()
    monkeypatch.setattr(w, "_set_executing_state", lambda *a: None)
    monkeypatch.setattr(w, "_dispatch_job", job)
    w._execute_job(4711, "backup")


@pytest.mark.parametrize("run", [_run_scheduled_backup, _run_requested_backup])
def test_long_job_keeps_its_demand_alive(monkeypatch, scheduler_tables, run):
    import app.services.scheduler.power_demand as power_demand

    monkeypatch.setattr(power_demand, "DEMAND_REFRESH_S", 0.02)
    seen = {}

    def job(name):
        demands = [_backup_demand()]
        for _ in range(2):
            seen["extended"] = _wait_for(
                lambda: (d := _backup_demand()) and d.expires_at > demands[-1].expires_at
            )
            demands.append(_backup_demand())
        # Auffrischen verlängert die Frist, setzt aber den Beginn nicht neu.
        seen["registered_at_kept"] = demands[1].registered_at == demands[2].registered_at

    run(monkeypatch, job)

    assert seen == {"extended": True, "registered_at_kept": True}
    # Nach dem Job ist die Zeile weg, und kein Nachzügler legt sie wieder an.
    assert _backup_demand() is None
    assert not [t for t in threading.enumerate() if t.name == "demand-refresh-backup"]


def test_refresh_restores_a_demand_that_expired_meanwhile(monkeypatch):
    """Nach einem Suspend mitten im Job hat der Primary die Zeile schon entfernt."""
    import app.services.scheduler.power_demand as power_demand

    monkeypatch.setattr(power_demand, "DEMAND_REFRESH_S", 0.02)
    with power_demand.keep_demand_alive("backup"):
        register_scheduler_demand("backup")
        config_store.delete_demand("scheduler:backup")
        assert _wait_for(lambda: _backup_demand() is not None)


def test_idle_job_starts_no_refresh_thread():
    from app.services.scheduler.power_demand import keep_demand_alive

    with keep_demand_alive("sync_check"):
        assert not [
            t for t in threading.enumerate() if t.name.startswith("demand-refresh-")
        ]


def test_refresh_gives_up_on_a_hung_job(monkeypatch, caplog):
    """Ein hängender Job darf SURGE nicht unbegrenzt halten."""
    import app.services.scheduler.power_demand as power_demand

    monkeypatch.setattr(power_demand, "DEMAND_REFRESH_S", 0.02)
    monkeypatch.setattr(power_demand, "DEMAND_MAX_S", 0)
    with caplog.at_level("WARNING"), power_demand.keep_demand_alive("backup"):
        assert _wait_for(
            lambda: not [
                t for t in threading.enumerate() if t.name == "demand-refresh-backup"
            ]
        )
    assert _backup_demand() is None
    assert "backup" in caplog.text
