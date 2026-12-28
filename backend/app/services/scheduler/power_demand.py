"""Power demands of scheduler jobs, written straight into ``power_demands``.

The scheduler worker is a separate process. Instead of an HTTP loopback to the
API (which needed a per-process token and woke the NAS from soft sleep before
authentication), it writes its demand row directly; the primary applies it on
its next tick (<= 5 s).
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from app.schemas.power import PowerProfile, ServicePowerProperty
from app.services.power import config_store

logger = logging.getLogger(__name__)

SOURCE_PREFIX = "scheduler:"

# Power level per scheduler job. ``idle`` jobs register no demand:
# sync_check is one DB query every 5 min, auto_update returns immediately.
SCHEDULER_POWER_LEVELS: dict[str, str] = {
    "backup": "surge",
    "raid_scrub": "surge",
    "smart_scan": "medium",
    "sync_check": "idle",
    "notification_check": "idle",
    "upload_cleanup": "low",
    "auto_update": "idle",
    "cloud_sync": "medium",
    "file_activity_cleanup": "low",
    "plugin_update_check": "low",
}

DEMAND_TIMEOUT_S = 3600  # 1h safety timeout
DEMAND_REFRESH_S = 900  # extend the demand of a running job every 15 min
DEMAND_MAX_S = 24 * 3600  # stop extending after a day: the job probably hangs
_REFRESH_STOP_TIMEOUT_S = 10


def _level_for(name: str) -> str | None:
    level = SCHEDULER_POWER_LEVELS.get(name)
    if not level or level == "idle":
        return None
    return level


def _write_demand(name: str, level: str, *, registered_at: datetime, now: datetime) -> bool:
    """Insert or extend the row; it expires ``DEMAND_TIMEOUT_S`` after ``now``."""
    return config_store.upsert_demand(
        source=f"{SOURCE_PREFIX}{name}",
        level=PowerProfile(level),
        power_property=ServicePowerProperty(level),
        registered_at=registered_at,
        expires_at=now + timedelta(seconds=DEMAND_TIMEOUT_S),
        description=f"Scheduler job: {name}",
    )


def register_scheduler_demand(name: str) -> bool:
    """Write the demand row for a scheduler job.

    Returns False if the job needs no demand or the write failed.
    """
    level = _level_for(name)
    if level is None:
        return False
    now = datetime.now(timezone.utc)
    ok = _write_demand(name, level, registered_at=now, now=now)
    if ok:
        config_store.persist_demand_log(
            action="registered",
            source=f"{SOURCE_PREFIX}{name}",
            level=level,
            description=f"Scheduler job: {name}",
            resulting_profile="pending",
            timeout_seconds=DEMAND_TIMEOUT_S,
        )
    return ok


def unregister_scheduler_demand(name: str) -> None:
    """Remove the demand row of a scheduler job."""
    level = _level_for(name)
    if level is None:
        return
    source = f"{SOURCE_PREFIX}{name}"
    if config_store.delete_demand(source):
        config_store.persist_demand_log(
            action="unregistered",
            source=source,
            level=level,
            description=f"Scheduler job: {name}",
            resulting_profile="pending",
        )


@contextmanager
def keep_demand_alive(name: str) -> Iterator[None]:
    """Extend the job's demand periodically while the block runs (#891).

    Uses its own thread because the job blocks its caller, which for
    "run now" is the worker's main loop. The thread is joined on exit, so
    call ``unregister_scheduler_demand`` after the block: no late refresh can
    then bring the row back. Refreshes write no log row.
    """
    level = _level_for(name)
    if level is None:
        yield
        return

    registered_at = datetime.now(timezone.utc)
    stop = threading.Event()

    def refresh() -> None:
        while not stop.wait(DEMAND_REFRESH_S):
            now = datetime.now(timezone.utc)
            if now - registered_at > timedelta(seconds=DEMAND_MAX_S):
                logger.warning(
                    "Scheduler job %s still running after %d h - no longer "
                    "extending its power demand", name, DEMAND_MAX_S // 3600,
                )
                return
            _write_demand(name, level, registered_at=registered_at, now=now)

    thread = threading.Thread(
        target=refresh, name=f"demand-refresh-{name}", daemon=True
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(_REFRESH_STOP_TIMEOUT_S)
        if thread.is_alive():
            logger.warning("Demand refresh for %s is still writing", name)


def clear_orphaned_scheduler_demands() -> int:
    """Remove demands left behind by a killed worker (#890).

    Only call this at worker start: the worker is the only writer of the
    ``scheduler:`` namespace, and none of its jobs can be running yet.
    """
    removed = 0
    for demand in config_store.list_active_demands():
        if not demand.source.startswith(SOURCE_PREFIX):
            continue
        if config_store.delete_demand(demand.source):
            removed += 1
            config_store.persist_demand_log(
                action="unregistered",
                source=demand.source,
                level=demand.level.value,
                description="Orphaned by a scheduler worker restart",
                resulting_profile="pending",
            )
    return removed
