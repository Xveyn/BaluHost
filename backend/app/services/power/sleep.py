"""
Sleep mode service for BaluHost.

Provides a two-stage sleep system:
- Soft Sleep: Server reachable, CPU on IDLE, services reduced, disks spun down
- True Suspend: systemctl suspend, server unreachable (~1-2W)

Uses a state machine (AWAKE -> SOFT_SLEEP -> TRUE_SUSPEND) with auto-idle
detection, manual controls, and schedule support.
"""
from __future__ import annotations

import abc
import asyncio
import enum
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Optional

from sqlalchemy import select, func as sa_func, desc

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.sleep import SleepConfig as SleepConfigModel, SleepStateLog, CoreUptimeWindow as CoreUptimeWindowModel
from app.services.audit.logger_db import get_audit_logger_db
from app.services.power import core_uptime as core_uptime_helpers
from app.services.power import http_activity
from app.services.power import sleep_command_queue
from app.services.power import sleep_runtime_store
from app.services.power.core_uptime_inhibitor import CoreUptimeInhibitor
from app.services.power.core_uptime_rtc_guard import CoreUptimeRtcGuard
from app.services.power import reboot_state
from app.services.power import scheduled_reboot
from app.schemas.sleep import (
    SleepState,
    SleepTrigger,
    ScheduleMode,
    PresenceMode,
    ActivityMetrics,
    SleepStatusResponse,
    SleepConfigResponse,
    SleepConfigUpdate,
    SleepCapabilities,
    SleepHistoryEntry,
    SleepHistoryResponse,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Backend Abstraction
# ---------------------------------------------------------------------------


class SleepBackend(abc.ABC):
    """Abstract backend for sleep mode system operations."""

    @abc.abstractmethod
    async def spindown_disks(self, devices: list[str]) -> list[str]:
        """Spin down given disk devices. Returns list of successfully spun-down devices."""

    @abc.abstractmethod
    async def spinup_disks(self, devices: list[str]) -> list[str]:
        """Spin up given disk devices. Returns list of successfully spun-up devices."""

    @abc.abstractmethod
    async def suspend_system(self, wake_at: Optional[datetime] = None) -> bool:
        """Suspend the system. If *wake_at* is given, schedule an RTC alarm
        atomically (i.e. ``rtcwake -m mem``) so the system wakes at that time.
        Returns True on success."""

    @abc.abstractmethod
    async def schedule_rtc_wake(self, wake_at: datetime) -> bool:
        """Schedule an RTC wakeup. Returns True on success."""

    @abc.abstractmethod
    async def send_wol_packet(self, mac_address: str, broadcast_address: str) -> bool:
        """Send a Wake-on-LAN magic packet. Returns True on success."""

    @abc.abstractmethod
    async def get_wol_capability(self) -> list[str]:
        """Return list of network interfaces with WoL support."""

    @abc.abstractmethod
    async def get_data_disk_devices(self) -> list[str]:
        """Return list of data disk device paths (excludes OS disk)."""

    @abc.abstractmethod
    async def check_tool_available(self, tool: str) -> bool:
        """Check if a system tool is available (hdparm, rtcwake, systemctl)."""

    @abc.abstractmethod
    async def get_own_mac(self) -> Optional[str]:
        """Return the MAC address of the primary network interface, or None."""


# Re-export backend classes for backward compatibility
from app.services.power.sleep_backend_dev import DevSleepBackend  # noqa: E402, F401
from app.services.power.sleep_backend_linux import LinuxSleepBackend  # noqa: E402, F401


# ---------------------------------------------------------------------------
# Sleep Manager Service
# ---------------------------------------------------------------------------

class SleepActionStatus(str, enum.Enum):
    """Outcome of a requested sleep action (#823)."""
    DONE = "done"
    #: The primary's state machine said no (e.g. "wake" while awake).
    REFUSED = "refused"
    #: The action could not be handed to the primary, or its outcome is
    #: unknown (no pickup, timeout, stale, database error).
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class SleepActionResult:
    """What `request_soft_sleep()` / `request_wake()` / `request_suspend()` return."""
    status: SleepActionStatus
    detail: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status is SleepActionStatus.DONE

    @property
    def refused(self) -> bool:
        return self.status is SleepActionStatus.REFUSED

    @property
    def unavailable(self) -> bool:
        return self.status is SleepActionStatus.UNAVAILABLE


def record_http_request() -> None:
    """Count one HTTP request for idle detection (called by middleware)."""
    http_activity.record()


def get_http_requests_per_minute() -> float:
    """HTTP requests per minute, summed over all API processes (#823)."""
    return http_activity.requests_per_minute()


# A RUNNING scheduler row older than this no longer holds back a suspend.
SCHEDULER_JOB_MAX_AGE = timedelta(hours=24)


class SleepManagerService:
    """
    Manages the server sleep state machine.

    Coordinates power profiles, service pausing, disk spindown, and
    system suspend to implement a two-stage sleep system.
    """

    _instance: Optional["SleepManagerService"] = None
    _lock = asyncio.Lock()

    # How long a non-primary instance trusts the state it read from the store.
    _PUBLISHED_STATE_TTL_SECONDS = 2.0

    def __init__(self, backend: SleepBackend) -> None:
        self._backend = backend
        # "This instance runs the idle/schedule loops." Only that instance may
        # hold the logind block lock — the loop is the one place that ever
        # releases it (#817) — and only it publishes the sleep state for the
        # other API processes (#823). Set by `start(monitoring=True)`, cleared
        # by `stop()`. Fail-closed: an instance never told it is the primary
        # takes no lock and publishes nothing. Must be set before the first
        # `_current_state` assignment below.
        self._is_primary: bool = False
        self._state_publish_dirty: bool = False
        self._publish_since: Optional[datetime] = None
        self._published_cache: Optional[
            tuple[float, Optional[sleep_runtime_store.SleepRuntimeSnapshot]]
        ] = None
        # The details as last written successfully; see
        # `_publish_details_if_changed()` (#834).
        self._published_details: Optional[sleep_runtime_store.SleepRuntimeDetails] = None
        self._clock = time.monotonic
        self._current_state = SleepState.AWAKE
        self._state_since: Optional[datetime] = None
        self._idle_seconds: float = 0.0
        self._consecutive_idle_checks: int = 0
        self._paused_services: list[str] = []
        self._spun_down_disks: list[str] = []
        self._original_fan_modes: dict[str, str] = {}
        self._is_running = False
        self._was_in_core_uptime: bool = False  # edge-detection state; written by _schedule_check_loop (Task 6)
        # Armed when a core-uptime window ends and core_uptime_suspend_on_exit is on;
        # fires a true suspend on the next idle/unattended tick. In-memory only.
        self._core_uptime_exit_pending: bool = False
        # Set once the armed suspend had to wait for a running scheduler job:
        # logs the wait only once and lets the suspend fire from soft sleep,
        # which idle detection may enter in the meantime.
        self._exit_waited_for_job: bool = False
        self._idle_task: Optional[asyncio.Task] = None
        self._schedule_task: Optional[asyncio.Task] = None
        self._escalation_task: Optional[asyncio.Task] = None
        # Primary only: executes sleep actions forwarded by followers (#823).
        self._command_poll_task: Optional[asyncio.Task] = None
        self._soft_sleep_entered_at: Optional[datetime] = None
        # Name of the sleep action currently running in this process, or None.
        # See `_begin_action()` (#833).
        self._action_in_progress: Optional[str] = None
        self._started_at: Optional[datetime] = None
        self._error_count: int = 0
        self._last_error: Optional[str] = None
        self._last_error_at: Optional[datetime] = None
        # Logind block-sleep inhibitor — held while EITHER an active core-uptime
        # window OR an Always-Awake override is in effect. Both reasons block
        # third-party suspend (mate-screensaver, gnome-power-manager, logind
        # idle, manual `systemctl suspend`) at the logind layer. Reconciled
        # every schedule-loop tick by `_reconcile_sleep_inhibitor`, and held
        # by the primary only (`_is_primary`).
        self._core_uptime_inhibitor = CoreUptimeInhibitor()
        self._baluhost_suspend_in_progress: bool = False
        self._core_uptime_rtc_guard = CoreUptimeRtcGuard(
            next_core_start_provider=self._next_core_start_for_guard,
            is_baluhost_suspend_in_progress=lambda: self._baluhost_suspend_in_progress,
            on_arm_failed=self._clear_reboot_wakeup_claim,
        )

    # --- Local state, published by the primary (#823) ---

    @property
    def _current_state(self) -> SleepState:
        """This process's view of the state machine — what the machine runs on."""
        return self._local_state

    @_current_state.setter
    def _current_state(self, state: SleepState) -> None:
        # Every assignment goes through here, so no future transition can
        # bypass publishing. Non-primary instances (and tests that build the
        # service without starting it) never touch the database.
        self._local_state = state
        if self._is_primary:
            self._publish_state(state, datetime.now(timezone.utc))

    def _local_details(self) -> sleep_runtime_store.SleepRuntimeDetails:
        """What this process knows besides the state (#834)."""
        return sleep_runtime_store.SleepRuntimeDetails(
            idle_seconds=self._idle_seconds,
            paused_services=list(self._paused_services),
            spun_down_disks=list(self._spun_down_disks),
        )

    def _publish_state(self, state: SleepState, since: Optional[datetime]) -> bool:
        """Write *state* and the current details to the shared store. Never raises.

        A failure marks the state dirty; the schedule loop retries on its
        next tick (`_retry_state_publish`). The state machine must never
        notice a database problem here.
        """
        self._publish_since = since
        details = self._local_details()
        try:
            db = SessionLocal()
            try:
                ok = sleep_runtime_store.publish_state(db, state, since, details)
            finally:
                db.close()
        except Exception as exc:
            logger.warning("Publishing sleep state %s failed: %s", state, exc)
            ok = False
        self._state_publish_dirty = not ok
        if ok:
            self._published_details = details
        return ok

    def _publish_details_if_changed(self) -> None:
        """Republish when the details moved without a state change (primary only).

        Only the idle counter does that; the idle loop calls this once per
        tick. `paused_services` and `spun_down_disks` change inside a
        transition and travel with the state. Writes nothing while the
        published details are current, so an idle box costs no writes.
        """
        if not self._is_primary:
            return
        if self._local_details() != self._published_details:
            self._publish_state(self._local_state, self._publish_since)

    def _retry_state_publish(self) -> None:
        """Republish the local state if the last attempt failed (primary only)."""
        if self._is_primary and self._state_publish_dirty:
            self._publish_state(self._local_state, self._publish_since)

    def _read_published_snapshot(self) -> Optional[sleep_runtime_store.SleepRuntimeSnapshot]:
        """What the primary published, cached for a short TTL. Never raises."""
        now = self._clock()
        cached = self._published_cache
        if cached is not None and now - cached[0] < self._PUBLISHED_STATE_TTL_SECONDS:
            return cached[1]
        try:
            db = SessionLocal()
            try:
                value = sleep_runtime_store.read_snapshot(db)
            finally:
                db.close()
        except Exception as exc:
            logger.debug("Reading the published sleep state failed: %s", exc)
            value = None
        self._published_cache = (now, value)
        return value

    def effective_state(self) -> tuple[SleepState, Optional[datetime]]:
        """The sleep state this process should report, with its start time.

        - Primary: its own state — it runs the state machine.
        - Any other instance: the state the primary published, falling back
          to the local state when none is readable. A local state other than
          AWAKE still wins; since manual actions are forwarded to the primary
          (`request_*`, #823) a follower's own state machine no longer moves,
          so this only covers code that drives an instance directly.

        For readers only. The state machine itself keeps using
        `_current_state`.
        """
        local = self._local_state
        if self._is_primary or local != SleepState.AWAKE:
            return local, self._state_since
        published = self._read_published_snapshot()
        if published is None:
            return local, self._state_since
        return published.state, published.since

    def _effective_details(self) -> sleep_runtime_store.SleepRuntimeDetails:
        """Idle counter, paused services and spun-down disks to report (#834).

        Same rule as `effective_state()`: the primary reports its own, any
        other instance what the primary published — falling back to its own
        (empty) values when nothing is readable.
        """
        if self._is_primary or self._local_state != SleepState.AWAKE:
            return self._local_details()
        published = self._read_published_snapshot()
        if published is None:
            return self._local_details()
        return sleep_runtime_store.SleepRuntimeDetails(
            idle_seconds=published.idle_seconds,
            paused_services=published.paused_services,
            spun_down_disks=published.spun_down_disks,
        )

    @classmethod
    async def get_instance(cls, backend: Optional[SleepBackend] = None) -> "SleepManagerService":
        async with cls._lock:
            if cls._instance is None:
                if backend is None:
                    if settings.is_dev_mode or settings.nas_mode == "dev":
                        backend = DevSleepBackend()
                    else:
                        backend = LinuxSleepBackend()
                cls._instance = cls(backend)
            return cls._instance

    async def start(self, monitoring: bool = True) -> None:
        """Start the sleep manager.

        Args:
            monitoring: If True, start background tasks (primary worker).
                        If False, only initialize instance (secondary workers).
        """
        if self._is_running:
            return
        self._is_running = True
        self._started_at = datetime.now(timezone.utc)
        self._state_since = datetime.now(timezone.utc)

        # Load config from DB
        config = self._load_config()

        if monitoring:
            self._is_primary = True
            # Overwrite whatever an earlier primary left behind (crash,
            # restart) before anyone relies on it.
            self._publish_state(self._local_state, self._state_since)
            await self._core_uptime_rtc_guard.start()

            # Start idle detection loop
            self._idle_task = asyncio.create_task(self._idle_detection_loop())

            # Start schedule check loop
            self._schedule_task = asyncio.create_task(self._schedule_check_loop())

            # Execute the sleep actions followers hand over (#823)
            self._command_poll_task = asyncio.create_task(
                sleep_command_queue.run_poll_loop(self)
            )

            # If service starts INSIDE a core-uptime window OR with Always-Awake
            # active, immediately reconcile the logind inhibitor — the schedule
            # loop only fires in 60s and an idle desktop daemon could suspend us
            # before the first tick.
            try:
                master, windows = self._load_core_uptime()
                in_core = False
                if master:
                    in_core, _ = core_uptime_helpers.is_in_core_uptime(datetime.now(), windows)
                self._reconcile_sleep_inhibitor(config, in_core=in_core)
                if master and in_core:
                    self._was_in_core_uptime = True
            except Exception as exc:
                logger.warning("Initial sleep inhibitor reconcile failed: %s", exc)

        logger.info("Sleep manager started (monitoring=%s, auto_idle=%s, schedule=%s)",
                     monitoring,
                     config.auto_idle_enabled if config else False,
                     config.schedule_enabled if config else False)

    async def stop(self) -> None:
        """Stop the sleep manager and restore system to awake state."""
        await self._core_uptime_rtc_guard.stop()
        self._is_running = False

        # Cancel background tasks
        for task in [
            self._idle_task, self._schedule_task, self._escalation_task,
            self._command_poll_task,
        ]:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # If in soft sleep, wake up before stopping
        if self._current_state == SleepState.SOFT_SLEEP:
            await self._exit_soft_sleep("service_shutdown")

        # The last published word of a stopping primary is "awake": no loop
        # is left to correct anything else, and followers would otherwise
        # keep blocking syncs until the next primary starts. Explicit, because
        # `_exit_soft_sleep` refuses some states (e.g. ENTERING_SUSPEND).
        if self._is_primary:
            self._publish_state(SleepState.AWAKE, datetime.now(timezone.utc))

        # Always release the logind inhibitor on shutdown so suspend works
        # again after BaluHost goes down (e.g. system shutdown / reboot).
        # Primary role goes first: a request still running in this worker must
        # neither re-acquire a lock that no loop is left to release nor
        # publish a state that no loop is left to correct.
        self._is_primary = False
        self._core_uptime_inhibitor.release()

        self._idle_task = None
        self._schedule_task = None
        self._escalation_task = None
        self._command_poll_task = None
        logger.info("Sleep manager stopped")

    def _load_config(self) -> Optional[SleepConfigModel]:
        """Load sleep config from DB (sync, used in background loops)."""
        try:
            db = SessionLocal()
            try:
                config = db.execute(
                    select(SleepConfigModel).where(SleepConfigModel.id == 1)
                ).scalar_one_or_none()
                return config
            finally:
                db.close()
        except Exception as e:
            logger.warning("Failed to load sleep config: %s", e)
            return None

    def _is_always_awake(self, config) -> bool:
        """Return True if the always-awake override is currently in effect."""
        if not config or not config.always_awake_enabled:
            return False
        until = config.always_awake_until
        if until is None:
            return True
        # Normalize naive timestamps (legacy data) to UTC
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) < until

    def _clear_always_awake(self, reason: str) -> None:
        """Reset always-awake columns. Writes an audit-log event with the given reason.

        Reason values:
            - "always_awake_expired": auto-cleanup from schedule loop
            - "always_awake_cleared_by_sleep": cleared because user entered manual sleep/suspend
        """
        try:
            db = SessionLocal()
            try:
                row = db.execute(
                    select(SleepConfigModel).where(SleepConfigModel.id == 1)
                ).scalar_one_or_none()
                if row is None or not row.always_awake_enabled:
                    return
                row.always_awake_enabled = False
                row.always_awake_until = None
                db.commit()
                logger.info("Always-awake cleared (%s)", reason)
                get_audit_logger_db().log_security_event(
                    action=reason,
                    user="system",
                    resource="sleep_config",
                    details={},
                    success=True,
                    db=db,
                )
            finally:
                db.close()
        except Exception as e:
            logger.warning("Failed to clear always-awake: %s", e)

    def _load_core_uptime(self) -> tuple[bool, list]:
        """Return (master_enabled, list_of_enabled_windows). Empty list if master off."""
        config = self._load_config()
        if not config or not config.core_uptime_enabled:
            return False, []
        try:
            db = SessionLocal()
            try:
                rows = db.execute(
                    select(CoreUptimeWindowModel).where(CoreUptimeWindowModel.enabled.is_(True))
                ).scalars().all()
                # Detach so callers can read attributes after session close
                db.expunge_all()
                return True, list(rows)
            finally:
                db.close()
        except Exception as e:
            logger.warning("Failed to load core uptime windows: %s", e)
            return False, []

    def _reconcile_sleep_inhibitor(
        self,
        config,
        in_core: bool,
        gaming_active: Optional[bool] = None,
    ) -> None:
        """Converge the logind block-sleep inhibitor to the desired state.

        The inhibitor is held while ANY of these is in effect: an active
        core-uptime window, an active Always-Awake override, an active
        user presence (issue #214), or gaming activity. Gaming matters here
        beyond BaluHost's own guards: a gamepad in Big Picture never resets
        the Wayland idle timer, so KDE PowerDevil would otherwise suspend a
        live session all by itself. All four block third-party suspend
        (logind idle, desktop daemons, manual systemctl suspend) at the
        logind layer. Soft sleep is unaffected — the block lock only
        prevents kernel suspend. Releasing/acquiring is idempotent.

        Only the primary worker holds the lock. The manual sleep/suspend
        routes call this from whichever worker serves the request; a
        follower that acquired here kept the lock until the backend
        restarted, because the schedule loop — the only place that releases
        it — runs in the primary alone (#817). A follower therefore does
        nothing, and the primary converges on its next tick (<= 60 s).

        Args:
            config: SleepConfig row (or None — treated as nothing active).
            in_core: Whether we are currently inside a core-uptime window.
                     Caller passes the already-computed value to avoid
                     re-querying the DB on every tick.
            gaming_active: Result of an already-run gaming check. Async
                     callers pass the value from `_is_gaming_active_async`
                     so the `/proc` scan stays off the event loop; None
                     (sync callers) scans here.
        """
        if not self._is_primary:
            # A lock in a worker without the loop is orphaned by definition.
            if self._core_uptime_inhibitor.is_held():
                self._core_uptime_inhibitor.release()
            return

        core_active = bool(in_core)
        aa_active = self._is_always_awake(config)
        presence_active = self._is_user_present(config)
        if gaming_active is None:
            gaming_active = self._is_gaming_active(config)
        should_hold = core_active or aa_active or presence_active or gaming_active

        if not should_hold:
            if self._core_uptime_inhibitor.is_held():
                self._core_uptime_inhibitor.release()
            return

        parts = []
        if core_active:
            parts.append("core_uptime")
        if aa_active:
            parts.append("always_awake")
        if presence_active:
            parts.append("user_present")
        if gaming_active:
            parts.append("gaming")
        reason = "_and_".join(parts) + "_active"

        if self._core_uptime_inhibitor.is_held():
            # Keep the --why text current, not frozen at acquisition time:
            # `systemd-inhibit --list` is the one place this is visible from
            # outside, and a stale text there misled the #603 verification
            # (#604). No-op while the text is unchanged; the swap itself is
            # make-before-break, so the lock never lapses.
            self._core_uptime_inhibitor.update_reason(reason)
        else:
            self._core_uptime_inhibitor.acquire(reason)

    def _next_core_start_for_guard(self) -> Optional[datetime]:
        """Provider used by CoreUptimeRtcGuard. Returns None on any failure
        so the guard cleanly skips arming the RTC.

        Berücksichtigt den Neustart-Termin: sonst verschläft die Box ihn genau
        dann, wenn nicht BaluHost, sondern PowerDevil suspendiert hat — auf
        einer KDE-Gaming-Box kein Randfall. Der Rückgabewert bleibt eine naive
        server-lokale Zeit, weil der Guard darauf `.timestamp()` für
        `rtcwake -t <unix_ts>` aufruft.

        Setzt `claim_wakeup` dabei einen Anspruch und scheitert danach das
        `rtcwake`, räumt der Guard ihn über `_clear_reboot_wakeup_claim`
        wieder ab (Konstruktor-Argument `on_arm_failed`).
        """
        try:
            master, windows = self._load_core_uptime()
            next_core = None
            if master:
                next_core = core_uptime_helpers.next_core_uptime_start(
                    datetime.now(), windows
                )
            next_core_utc = (
                next_core.astimezone(timezone.utc) if next_core is not None else None
            )
            db = SessionLocal()
            try:
                claimed = reboot_state.claim_wakeup(db, next_core_utc, datetime.now())
            finally:
                db.close()
            if claimed is None:
                return None
            return claimed.astimezone().replace(tzinfo=None)
        except Exception as exc:
            logger.warning("RTC guard provider failed: %s", exc)
            return None

    def _clear_reboot_wakeup_claim(self) -> None:
        """Einen gesetzten `woke_for_reboot`-Anspruch wieder abräumen.

        Aufgerufen, wenn der Suspend bzw. das `rtcwake` nach der Klemmung nicht
        zustande kam. Ein stehengebliebenes Flag wäre gelogen und löste nach dem
        nächsten Neustart einen unnötigen Wieder-Suspend aus. Wirft nie.
        """
        try:
            db = SessionLocal()
            try:
                reboot_state.clear_wakeup_claim(db)
            finally:
                db.close()
        except Exception as exc:
            logger.warning("Neustart-Weckanspruch nicht abräumbar: %s", exc)

    def is_baluhost_suspend_in_progress(self) -> bool:
        """Public read-only accessor for the in-progress flag (for tests)."""
        return self._baluhost_suspend_in_progress

    def _log_state_change(
        self,
        previous: SleepState,
        new: SleepState,
        reason: str,
        triggered_by: SleepTrigger,
        details: Optional[dict] = None,
        duration_seconds: Optional[float] = None,
    ) -> None:
        """Log a state transition to the database."""
        try:
            db = SessionLocal()
            try:
                log_entry = SleepStateLog(
                    previous_state=previous.value,
                    new_state=new.value,
                    reason=reason,
                    triggered_by=triggered_by.value,
                    details_json=json.dumps(details) if details else None,
                    duration_seconds=duration_seconds,
                )
                db.add(log_entry)
                db.commit()
            finally:
                db.close()
        except Exception as e:
            logger.warning("Failed to log sleep state change: %s", e)

    def _get_activity_metrics(self) -> ActivityMetrics:
        """Collect current activity metrics from various services."""
        cpu_usage = 0.0
        disk_io = 0.0
        active_uploads = 0
        active_downloads = 0

        try:
            from app.services.telemetry import get_latest_cpu_usage
            cpu = get_latest_cpu_usage()
            if cpu is not None:
                cpu_usage = cpu
        except Exception:
            pass

        try:
            from app.services.disk_monitor import get_latest_disk_io
            io_stats = get_latest_disk_io()
            if io_stats:
                # Sum read + write MB/s across all devices
                for stats in io_stats.values():
                    if stats is not None:
                        disk_io += stats.get("read_mbps", 0.0) + stats.get("write_mbps", 0.0)
        except Exception:
            pass

        try:
            # Summed over all API processes: an upload runs in whichever
            # worker serves it, idle detection in the primary alone (#834).
            from app.services import upload_activity
            active_uploads = upload_activity.active_uploads()
        except Exception:
            pass

        http_rpm = get_http_requests_per_minute()

        return ActivityMetrics(
            cpu_usage_avg=cpu_usage,
            disk_io_avg_mbps=disk_io,
            active_uploads=active_uploads,
            active_downloads=active_downloads,
            http_requests_per_minute=http_rpm,
        )

    def _is_system_idle(self, config: SleepConfigModel, metrics: ActivityMetrics) -> bool:
        """Check if system is idle based on thresholds."""
        if metrics.cpu_usage_avg > config.idle_cpu_threshold:
            return False
        if metrics.disk_io_avg_mbps > config.idle_disk_io_threshold:
            return False
        if metrics.active_uploads > 0:
            return False
        if metrics.http_requests_per_minute > config.idle_http_threshold:
            return False
        return True

    def _is_user_present(self, config) -> bool:
        """True if presence is enabled and any session has a fresh heartbeat.

        Issue #214: presence is the third suspend suppressor next to
        always-awake and core-uptime. On DB errors this fails toward
        energy saving (returns False) — a DB outage must not block
        suspend forever; the inhibitor re-converges on the next tick.
        """
        # NOTE: getattr defaults + the falsy check make this safe for
        # SleepConfig objects constructed without the presence columns
        # (older tests build SleepConfig(...) directly; unset mapped
        # attributes are None, and None is treated as disabled here).
        if not config or not getattr(config, "presence_enabled", False):
            return False
        try:
            from app.services.power import presence
            timeout = getattr(config, "presence_timeout_minutes", 3) or 3
            return presence.is_anyone_present(int(timeout))
        except Exception as e:
            logger.warning("Presence check failed (failing open toward suspend): %s", e)
            return False

    def _is_gaming_active(self, config) -> bool:
        """True while gaming should suppress an automatic suspend.

        The fourth suppressor next to always-awake, core uptime and presence.
        Presence asks whether a human is in the web app; this asks whether one
        is at the box, playing — a question `_is_system_idle` cannot answer,
        because it measures NAS load and a game produces none of it.

        Fails toward energy saving (returns False) on any error, matching
        `_is_user_present`: a broken detector must not pin the box awake.
        """
        try:
            from app.services.power import gaming_presence
            return gaming_presence.blocks_suspend(config)
        except Exception as e:
            logger.warning("Gaming check failed (failing open toward suspend): %s", e)
            return False

    async def _is_gaming_active_async(self, config) -> bool:
        """`_is_gaming_active` for coroutines: the scan runs in a worker thread.

        The game detector reads `/proc/<pid>/cmdline` for every process
        (~45 ms on the production box), which stalled the event loop once per
        schedule tick (#797). The check only reads, so it is thread-safe.
        """
        return await asyncio.to_thread(self._is_gaming_active, config)

    def _foreign_inhibitor(self, kind: str):
        """A third-party logind block inhibitor covering *kind*, or None.

        Issue #602: BaluHost suspends via `rtcwake -m mem`, which bypasses
        logind, so inhibitors other programs hold are never enforced against
        us by the OS. We consult them ourselves and treat a foreign block as
        a suppressor — otherwise BaluHost silently overrules every other
        program's "do not sleep".

        *kind* is a segment of the inhibitor's `what` field: "sleep" for the
        true-suspend paths, "idle" for soft sleep.

        Fails toward energy saving (returns None), like the other suppressors.
        """
        try:
            from app.services.power import foreign_inhibitors
            return foreign_inhibitors.first_blocking(kind)
        except Exception as e:
            logger.warning(
                "Foreign inhibitor check failed (failing open toward suspend): %s", e
            )
            return None

    async def _idle_detection_loop(self) -> None:
        """Background loop that checks system idle status every 30 seconds."""
        check_interval = 30  # seconds
        while self._is_running:
            try:
                await asyncio.sleep(check_interval)
                if not self._is_running:
                    break

                config = self._load_config()
                if not config or not config.auto_idle_enabled:
                    self._consecutive_idle_checks = 0
                    self._idle_seconds = 0.0
                    continue

                # Only detect idle when AWAKE
                if self._current_state != SleepState.AWAKE:
                    continue

                if self._is_always_awake(config):
                    self._consecutive_idle_checks = 0
                    self._idle_seconds = 0.0
                    continue

                # Soft sleep locks the CPU to the IDLE profile — the last
                # thing a running game needs.
                if await self._is_gaming_active_async(config):
                    self._consecutive_idle_checks = 0
                    self._idle_seconds = 0.0
                    continue

                # A foreign `idle` block inhibitor means another program asked
                # for the machine to stay responsive (#602).
                foreign_idle = self._foreign_inhibitor("idle")
                if foreign_idle is not None:
                    logger.debug(
                        "Soft sleep suppressed by %s: %s",
                        foreign_idle.who, foreign_idle.why,
                    )
                    self._consecutive_idle_checks = 0
                    self._idle_seconds = 0.0
                    continue

                master, windows = self._load_core_uptime()
                if master:
                    in_core, _ = core_uptime_helpers.is_in_core_uptime(datetime.now(), windows)
                    if in_core:
                        self._consecutive_idle_checks = 0
                        self._idle_seconds = 0.0
                        continue

                metrics = self._get_activity_metrics()

                if self._is_system_idle(config, metrics):
                    self._consecutive_idle_checks += 1
                    self._idle_seconds = self._consecutive_idle_checks * check_interval
                    threshold_seconds = config.idle_timeout_minutes * 60

                    if self._idle_seconds >= threshold_seconds:
                        logger.info(
                            "Auto-idle threshold reached (%ds idle, threshold %ds). Entering soft sleep.",
                            self._idle_seconds, threshold_seconds
                        )
                        await self.enter_soft_sleep("auto_idle", SleepTrigger.AUTO_IDLE)
                        self._consecutive_idle_checks = 0
                else:
                    self._consecutive_idle_checks = 0
                    self._idle_seconds = 0.0

            except asyncio.CancelledError:
                break
            except Exception as e:
                self._error_count += 1
                self._last_error = str(e)
                self._last_error_at = datetime.now(timezone.utc)
                logger.warning("Error in idle detection loop: %s", e)
            finally:
                # Every way out of a tick (the many `continue`s included):
                # followers report the idle counter from the store (#834).
                self._publish_details_if_changed()

    async def _schedule_check_loop(self) -> None:
        """Check sleep schedule and core-uptime auto-wake every 60 seconds."""
        while self._is_running:
            try:
                await asyncio.sleep(60)
                if not self._is_running:
                    break

                self._retry_state_publish()

                now = datetime.now()
                config = self._load_config()

                # Clean up expired always-awake override
                if (
                    config
                    and config.always_awake_enabled
                    and config.always_awake_until is not None
                ):
                    until = config.always_awake_until
                    if until.tzinfo is None:
                        until = until.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) >= until:
                        self._clear_always_awake("always_awake_expired")
                        config = self._load_config()  # reload after cleanup

                # Presence housekeeping: GC sessions stale for > 24h (issue #214)
                try:
                    from app.services.power import presence as presence_service
                    presence_service.cleanup_expired()
                except Exception:
                    pass

                master, windows = self._load_core_uptime()
                in_core, _matched = (
                    core_uptime_helpers.is_in_core_uptime(now, windows)
                    if master else (False, None)
                )

                # Auto-wake edge: AWAY -> IN, while in soft sleep
                if master and in_core and not self._was_in_core_uptime \
                        and self._current_state == SleepState.SOFT_SLEEP:
                    logger.info("Core uptime started while in soft sleep — auto-waking")
                    await self.exit_soft_sleep("core_uptime_started")

                # Logind inhibitor management — converged to the desired state
                # every tick so a crashed inhibitor subprocess gets re-acquired,
                # a master-toggle-off promptly releases, and Always-Awake also
                # blocks third-party suspends.
                gaming_active = await self._is_gaming_active_async(config)
                self._reconcile_sleep_inhibitor(
                    config, in_core=in_core, gaming_active=gaming_active,
                )

                # Suspend-on-exit: arm on the falling edge of an active window,
                # fire a true suspend once the system is idle and unattended.
                falling_edge = master and self._was_in_core_uptime and not in_core
                if config and config.core_uptime_suspend_on_exit:
                    if falling_edge:
                        logger.info("Core uptime window ended — arming suspend-on-exit")
                        self._core_uptime_exit_pending = True
                        self._exit_waited_for_job = False
                    if in_core:
                        # A window is active again — disarm.
                        self._core_uptime_exit_pending = False
                else:
                    self._core_uptime_exit_pending = False

                if (
                    self._core_uptime_exit_pending
                    and (
                        self._current_state == SleepState.AWAKE
                        or (
                            self._exit_waited_for_job
                            and self._current_state == SleepState.SOFT_SLEEP
                        )
                    )
                    and not in_core
                    and config is not None
                    and not self._is_always_awake(config)
                    and not self._is_user_present(config)
                    and not gaming_active
                    and self._foreign_inhibitor("sleep") is None
                    and self._is_system_idle(config, self._get_activity_metrics())
                ):
                    # A low-load job (cloud_sync waiting for the network) looks
                    # idle. Stay armed and retry next tick (#878). Sync DB query
                    # -> off the event loop.
                    if await asyncio.to_thread(self._scheduler_job_running):
                        if not self._exit_waited_for_job:
                            logger.info(
                                "Suspend-on-exit: waiting for a running scheduler job"
                            )
                            self._exit_waited_for_job = True
                    else:
                        logger.info(
                            "Suspend-on-exit: system idle after core uptime — entering true suspend"
                        )
                        self._core_uptime_exit_pending = False
                        await self.enter_true_suspend(
                            "core_uptime_exit", SleepTrigger.CORE_UPTIME_EXIT, wake_at=None,
                        )

                # Track edge state regardless. When master is off we force False so
                # that re-enabling the toggle while inside an active window registers
                # as a fresh rising edge on the next tick and triggers auto-wake.
                if master:
                    self._was_in_core_uptime = in_core
                else:
                    self._was_in_core_uptime = False

                # Geplanter Systemneustart. Bewusst vor dem
                # `schedule_enabled`-Abbruch: das Feature hängt nicht am
                # Sleep-Zeitplan.
                try:
                    db = SessionLocal()
                    try:
                        scheduled_reboot.tick(
                            db, self,
                            awake=self._current_state == SleepState.AWAKE,
                        )
                        due, wake_at = scheduled_reboot.resuspend_target(db)
                    finally:
                        db.close()
                except Exception as exc:
                    logger.warning("Neustart-Tick fehlgeschlagen: %s", exc)
                    due, wake_at = False, None

                if (
                    due
                    and self._current_state == SleepState.AWAKE
                    and config is not None
                    and not self._is_always_awake(config)
                    and not self._is_user_present(config)
                    and not gaming_active
                    and self._foreign_inhibitor("sleep") is None
                    and self._is_system_idle(config, self._get_activity_metrics())
                ):
                    logger.info("Wieder-Suspend nach geplantem Neustart")
                    await self.enter_true_suspend(
                        "scheduled_reboot_resuspend",
                        SleepTrigger.SCHEDULED_REBOOT,
                        wake_at=wake_at,
                    )

                if not config or not config.schedule_enabled:
                    continue

                current_time = now.strftime("%H:%M")

                if self._current_state == SleepState.AWAKE:
                    if self._time_matches(current_time, config.schedule_sleep_time):
                        if self._is_always_awake(config):
                            logger.info(
                                "Schedule sleep trigger suppressed by always-awake override",
                            )
                            continue
                        if in_core:
                            logger.info(
                                "Schedule sleep trigger suppressed by active core uptime window",
                            )
                            continue
                        mode = config.schedule_mode
                        if mode == "suspend":
                            if self._is_user_present(config):
                                logger.info(
                                    "Schedule suspend trigger suppressed by user presence",
                                )
                                continue
                            wake_dt = self._next_occurrence(config.schedule_wake_time)
                            await self.enter_true_suspend(
                                "scheduled_suspend",
                                SleepTrigger.SCHEDULE,
                                wake_at=wake_dt,
                            )
                        else:
                            await self.enter_soft_sleep("scheduled_sleep", SleepTrigger.SCHEDULE)
                elif self._current_state == SleepState.SOFT_SLEEP:
                    if self._time_matches(current_time, config.schedule_wake_time):
                        await self.exit_soft_sleep("scheduled_wake")

            except asyncio.CancelledError:
                break
            except Exception as e:
                self._error_count += 1
                self._last_error = str(e)
                self._last_error_at = datetime.now(timezone.utc)
                logger.warning("Error in schedule check loop: %s", e)

    def _scheduler_job_running(self) -> bool:
        """Whether a scheduler job is running; fail-closed (True) on any error.

        The scheduled reboot does not count (#892): while armed it only waits,
        and its row stays RUNNING for hours. Neither does a row older than
        ``SCHEDULER_JOB_MAX_AGE``: one that was never closed would keep the box
        awake for good.
        """
        try:
            db = SessionLocal()
            try:
                return scheduled_reboot.another_scheduler_job_running(
                    db, ignore_reboot=True, max_age=SCHEDULER_JOB_MAX_AGE
                )
            finally:
                db.close()
        except Exception as exc:
            logger.warning(
                "Scheduler state unreadable - treating a job as running: %s", exc
            )
            return True

    async def _escalation_monitor(self) -> None:
        """Monitor soft sleep duration and escalate to suspend if configured."""
        try:
            config = self._load_config()
            if not config or not config.auto_escalation_enabled:
                return

            wait_seconds = config.escalation_after_minutes * 60
            await asyncio.sleep(wait_seconds)

            if self._current_state != SleepState.SOFT_SLEEP or not self._is_running:
                return

            # Skip escalation if always-awake override is in effect
            if self._is_always_awake(config):
                logger.info("Auto-escalation skipped: always-awake override is active")
                return

            # Skip escalation if currently in a core-uptime window
            master, windows = self._load_core_uptime()
            if master:
                in_core, _ = core_uptime_helpers.is_in_core_uptime(datetime.now(), windows)
                if in_core:
                    logger.info("Auto-escalation skipped: currently in core uptime window")
                    return

            # Skip escalation while a user is present (issue #214)
            if self._is_user_present(config):
                logger.info("Auto-escalation skipped: user presence active")
                return

            # Skip escalation while someone is gaming at the box
            if self._is_gaming_active(config):
                logger.info("Auto-escalation skipped: gaming activity")
                return

            # Skip escalation while another program blocks sleep (#602)
            foreign = self._foreign_inhibitor("sleep")
            if foreign is not None:
                logger.info(
                    "Auto-escalation skipped: %s blocks sleep (%s)",
                    foreign.who, foreign.why,
                )
                return

            # Skip escalation while a scheduler job runs (same gate as
            # suspend-on-exit). Sync DB query -> off the event loop.
            if await asyncio.to_thread(self._scheduler_job_running):
                logger.info("Auto-escalation skipped: scheduler job running")
                return

            logger.info("Auto-escalation: soft sleep -> true suspend after %d minutes",
                        config.escalation_after_minutes)
            await self.enter_true_suspend(
                "auto_escalation",
                SleepTrigger.AUTO_ESCALATION,
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning("Error in escalation monitor: %s", e)

    @staticmethod
    def _time_matches(current: str, target: str) -> bool:
        """Check if current HH:MM matches target HH:MM."""
        return current == target

    @staticmethod
    def _next_occurrence(time_str: str) -> datetime:
        """Get the next datetime for a given HH:MM time string."""
        now = datetime.now()
        hour, minute = map(int, time_str.split(":"))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target

    # --- Requested actions: routes and auto-wake (#823) ---
    #
    # Only the primary runs the state machine. A follower executing
    # `enter_soft_sleep()` & co. itself would run a second, private state
    # machine — the box half asleep, "wake" refused on every other worker.
    # So these three are what callers outside the loops use: the primary
    # executes directly, a follower forwards through `sleep_command_queue`.

    async def request_soft_sleep(self, reason: str) -> SleepActionResult:
        """Enter soft sleep (manual) — on the primary, wherever this is called."""
        if self._is_primary:
            return self._local_result(
                await self.enter_soft_sleep(reason, SleepTrigger.MANUAL)
            )
        return await self._forward(
            sleep_command_queue.COMMAND_SOFT, {"reason": reason}
        )

    async def request_wake(self, reason: str) -> SleepActionResult:
        """Exit soft sleep — on the primary, wherever this is called."""
        if self._is_primary:
            return self._local_result(await self.exit_soft_sleep(reason))
        return await self._forward(
            sleep_command_queue.COMMAND_WAKE, {"reason": reason}
        )

    async def request_suspend(
        self, reason: str, wake_at: Optional[datetime] = None,
    ) -> SleepActionResult:
        """True suspend (manual) — on the primary, wherever this is called.

        On a real box this returns after resume.
        """
        if self._is_primary:
            return self._local_result(
                await self.enter_true_suspend(reason, SleepTrigger.MANUAL, wake_at=wake_at)
            )
        return await self._forward(
            sleep_command_queue.COMMAND_SUSPEND,
            {
                "reason": reason,
                "wake_at": wake_at.isoformat() if wake_at is not None else None,
            },
        )

    @staticmethod
    def _local_result(ok: bool) -> SleepActionResult:
        return SleepActionResult(
            SleepActionStatus.DONE if ok else SleepActionStatus.REFUSED
        )

    async def _forward(self, command: str, payload: dict) -> SleepActionResult:
        """Hand *command* to the primary and map its answer. Never raises."""
        payload = {**payload, "issued_at": sleep_command_queue.issued_now()}
        try:
            ok, error = await sleep_command_queue.submit_command(command, payload)
        except Exception as exc:
            return SleepActionResult(
                SleepActionStatus.UNAVAILABLE, f"{type(exc).__name__}: {exc}"
            )
        finally:
            # Whatever the answer: the primary's state may have changed while
            # we waited (our command, or someone else's ahead of it). Don't
            # serve the old one from the published-state cache.
            self._published_cache = None
        if ok:
            return SleepActionResult(SleepActionStatus.DONE)
        if error == sleep_command_queue.REFUSED:
            return SleepActionResult(SleepActionStatus.REFUSED)
        return SleepActionResult(SleepActionStatus.UNAVAILABLE, error)

    # --- One action at a time (#833) ---
    #
    # Entering soft sleep, waking and suspending are long coroutines: disks
    # spin down and up, a suspend only returns after resume. Everything that
    # starts one — a request on the primary, a forwarded command, the idle,
    # schedule and escalation loops — goes through the three public methods
    # below, and those run one at a time. An action arriving while another
    # runs is REFUSED, never queued: a suspend that waited for its turn would
    # run after the box woke up again.
    #
    # The state alone cannot say "busy": after resume it is SOFT_SLEEP again
    # while the suspend is still finishing, and that is exactly the window in
    # which a second suspend would put the box straight back to sleep.

    def _begin_action(self, action: str, reason: str) -> bool:
        """Claim the state machine for *action*; False if another one runs.

        Check and claim happen without an await in between, so two coroutines
        cannot both get through. Pair with `_end_action()` in a `finally`.
        """
        if self._action_in_progress is not None:
            logger.warning(
                "Sleep action '%s' refused (reason=%s): '%s' is still in progress",
                action, reason, self._action_in_progress,
            )
            return False
        self._action_in_progress = action
        return True

    def _end_action(self) -> None:
        self._action_in_progress = None

    # --- Public API ---

    async def enter_soft_sleep(
        self,
        reason: str,
        trigger: SleepTrigger = SleepTrigger.MANUAL,
    ) -> bool:
        """
        Enter soft sleep mode.

        Sequence:
        1. Lock CPU to IDLE profile
        2. Pause configured services
        3. Set fans to silent
        4. Spin down data disks
        5. Log state change

        Returns False without touching anything if another sleep action is
        still running (#833).
        """
        if not self._begin_action("soft_sleep", reason):
            return False
        try:
            return await self._enter_soft_sleep(reason, trigger)
        finally:
            self._end_action()

    async def _enter_soft_sleep(
        self,
        reason: str,
        trigger: SleepTrigger = SleepTrigger.MANUAL,
    ) -> bool:
        """The soft-sleep sequence itself; the caller holds the action."""
        # Clear always-awake override if set: manual sleep ends the override.
        # Then reconcile the inhibitor synchronously so a manual sleep is not
        # blocked by our own logind lock during the gap before the next loop tick.
        # Effective in the primary only — a follower holds no lock (#817).
        config_check = self._load_config()
        if config_check and self._is_always_awake(config_check):
            self._clear_always_awake("always_awake_cleared_by_sleep")
            config_check = self._load_config()
            try:
                master, windows = self._load_core_uptime()
                in_core = False
                if master:
                    in_core, _ = core_uptime_helpers.is_in_core_uptime(datetime.now(), windows)
                self._reconcile_sleep_inhibitor(config_check, in_core=in_core)
            except Exception as exc:
                logger.warning("Post-clear inhibitor reconcile failed (soft sleep): %s", exc)

        if self._current_state != SleepState.AWAKE:
            logger.warning("Cannot enter soft sleep from state %s", self._current_state)
            return False

        prev_state = self._current_state
        self._current_state = SleepState.ENTERING_SOFT_SLEEP
        config = self._load_config()

        try:
            # 1. Lock CPU to IDLE profile
            try:
                from app.services.power.manager import get_power_manager
                from app.schemas.power import PowerProfile
                manager = get_power_manager()
                if manager:
                    await manager.register_demand(
                        source="sleep_mode",
                        level=PowerProfile.IDLE,
                        description="System in sleep mode",
                    )
                    logger.info("CPU locked to IDLE profile for sleep mode")
            except Exception as e:
                logger.warning("Could not lock CPU to IDLE: %s", e)

            # 2. Pause services
            paused = []
            from app.core.config import settings as _sleep_settings
            if not _sleep_settings.is_dev_mode:
                # Production: send command to monitoring_worker via SHM
                try:
                    from app.services.monitoring.shm import write_command
                    write_command(
                        "pause_monitoring",
                        pause_monitoring=bool(config and config.pause_monitoring),
                        pause_disk_io=bool(config and config.pause_disk_io),
                        reduced_telemetry_interval=config.reduced_telemetry_interval if config else None,
                    )
                    if config and config.pause_monitoring:
                        paused.append("monitoring_orchestrator")
                    if config and config.pause_disk_io:
                        paused.append("disk_io_monitor")
                    logger.info("Sent pause_monitoring command to monitoring_worker via SHM")
                except Exception as e:
                    logger.warning("Could not send pause command via SHM: %s", e)
            else:
                # Dev mode: direct in-process calls (like before)
                if config and config.pause_monitoring:
                    try:
                        from app.services.monitoring.orchestrator import stop_monitoring
                        await stop_monitoring()
                        paused.append("monitoring_orchestrator")
                        logger.info("Paused monitoring orchestrator for sleep mode")
                    except Exception as e:
                        logger.warning("Could not pause monitoring: %s", e)

                if config and config.pause_disk_io:
                    try:
                        from app.services import disk_monitor
                        disk_monitor.stop_monitoring()
                        paused.append("disk_io_monitor")
                        logger.info("Paused disk I/O monitor for sleep mode")
                    except Exception as e:
                        logger.warning("Could not pause disk I/O monitor: %s", e)

                # Reduce telemetry interval
                if config:
                    try:
                        from app.services import telemetry
                        await telemetry.stop_telemetry_monitor()
                        await telemetry.start_telemetry_monitor(
                            interval_seconds=config.reduced_telemetry_interval
                        )
                        logger.info("Telemetry interval reduced to %ss", config.reduced_telemetry_interval)
                    except Exception as e:
                        logger.warning("Could not adjust telemetry interval: %s", e)

            self._paused_services = paused

            # 3. Set fans to silent
            try:
                from app.services.power.fan_control import get_fan_control_service
                fan_service = get_fan_control_service()
                if fan_service and fan_service._is_running and fan_service._backend:
                    fans = await fan_service._backend.get_fans()
                    for fan_data in fans:
                        self._original_fan_modes[fan_data.fan_id] = fan_data.mode
                        await fan_service.apply_preset(fan_data.fan_id, "silent")
                    logger.info("Fans set to silent for sleep mode")
            except Exception as e:
                logger.warning("Could not set fans to silent: %s", e)

            # 4. Spin down data disks
            if config and config.disk_spindown_enabled:
                try:
                    devices = await self._backend.get_data_disk_devices()
                    if devices:
                        self._spun_down_disks = await self._backend.spindown_disks(devices)
                        logger.info("Spun down %d data disks", len(self._spun_down_disks))
                except Exception as e:
                    logger.warning("Could not spin down disks: %s", e)

            # 5. Finalize state
            self._current_state = SleepState.SOFT_SLEEP
            self._state_since = datetime.now(timezone.utc)
            self._soft_sleep_entered_at = datetime.now(timezone.utc)

            self._log_state_change(
                prev_state, SleepState.SOFT_SLEEP, reason, trigger,
                details={
                    "paused_services": paused,
                    "spun_down_disks": self._spun_down_disks,
                },
            )

            # Start escalation monitor if configured
            if config and config.auto_escalation_enabled:
                self._escalation_task = asyncio.create_task(self._escalation_monitor())

            logger.info("Entered soft sleep (reason=%s, trigger=%s)", reason, trigger.value)
            return True

        except Exception as e:
            self._current_state = SleepState.AWAKE
            self._error_count += 1
            self._last_error = str(e)
            self._last_error_at = datetime.now(timezone.utc)
            logger.error("Failed to enter soft sleep: %s", e)
            return False

    async def exit_soft_sleep(self, reason: str) -> bool:
        """Exit soft sleep and return to awake state.

        Returns False without touching anything if another sleep action is
        still running (#833) — including a soft sleep that is still being
        entered: waking alongside it would leave the box half asleep.
        """
        if not self._begin_action("wake", reason):
            return False
        try:
            return await self._exit_soft_sleep(reason)
        finally:
            self._end_action()

    async def _exit_soft_sleep(self, reason: str) -> bool:
        """
        Exit soft sleep mode; the caller holds the action (or is `stop()`).

        Reverse sequence: spin up disks, resume services, restore telemetry,
        restore fans, remove IDLE lock.

        ENTERING_SOFT_SLEEP is accepted on purpose: with one action at a time
        it can only be seen here when an entering was cancelled half way, and
        waking is what gets the box out of that.
        """
        if self._current_state not in (SleepState.SOFT_SLEEP, SleepState.ENTERING_SOFT_SLEEP):
            logger.warning("Cannot exit soft sleep from state %s", self._current_state)
            return False

        prev_state = self._current_state
        self._current_state = SleepState.WAKING
        config = self._load_config()

        # Cancel escalation monitor
        if self._escalation_task and not self._escalation_task.done():
            self._escalation_task.cancel()
            try:
                await self._escalation_task
            except asyncio.CancelledError:
                pass

        duration = None
        if self._soft_sleep_entered_at:
            duration = (datetime.now(timezone.utc) - self._soft_sleep_entered_at).total_seconds()

        try:
            # 1. Spin up disks
            if self._spun_down_disks:
                try:
                    await self._backend.spinup_disks(self._spun_down_disks)
                    logger.info("Spun up %d data disks", len(self._spun_down_disks))
                except Exception as e:
                    logger.warning("Could not spin up disks: %s", e)
                self._spun_down_disks = []

            # 2. Restore fans
            try:
                from app.services.power.fan_control import get_fan_control_service
                from app.schemas.fans import FanMode
                fan_service = get_fan_control_service()
                if fan_service and fan_service._is_running and self._original_fan_modes:
                    for fan_id, original_mode in self._original_fan_modes.items():
                        if original_mode == "auto":
                            await fan_service.set_fan_mode(fan_id, FanMode.AUTO)
                    logger.info("Fan modes restored")
            except Exception as e:
                logger.warning("Could not restore fan modes: %s", e)
            self._original_fan_modes = {}

            # 3+4. Restore telemetry + resume services
            from app.core.config import settings as _wake_settings
            if not _wake_settings.is_dev_mode:
                # Production: send resume command to monitoring_worker via SHM
                try:
                    from app.services.monitoring.shm import write_command
                    write_command("resume_monitoring")
                    logger.info("Sent resume_monitoring command to monitoring_worker via SHM")
                except Exception as e:
                    logger.warning("Could not send resume command via SHM: %s", e)
            else:
                # Dev mode: direct in-process calls (like before)
                if config:
                    try:
                        from app.services import telemetry
                        await telemetry.stop_telemetry_monitor()
                        await telemetry.start_telemetry_monitor()  # uses default interval
                        logger.info("Telemetry interval restored")
                    except Exception as e:
                        logger.warning("Could not restore telemetry interval: %s", e)

                if "disk_io_monitor" in self._paused_services:
                    try:
                        from app.services import disk_monitor
                        disk_monitor.start_monitoring()
                        logger.info("Resumed disk I/O monitor")
                    except Exception as e:
                        logger.warning("Could not resume disk I/O monitor: %s", e)

                if "monitoring_orchestrator" in self._paused_services:
                    try:
                        from app.services.monitoring.orchestrator import start_monitoring
                        from app.core.database import get_db
                        await start_monitoring(get_db)
                        logger.info("Resumed monitoring orchestrator")
                    except Exception as e:
                        logger.warning("Could not resume monitoring: %s", e)

            self._paused_services = []

            # 5. Remove IDLE lock
            try:
                from app.services.power.manager import get_power_manager
                manager = get_power_manager()
                if manager:
                    await manager.unregister_demand("sleep_mode")
                    logger.info("CPU IDLE lock removed")
            except Exception as e:
                logger.warning("Could not remove CPU IDLE lock: %s", e)

            # Finalize state. The idle counter is reset first: assigning the
            # state publishes it together with the details (#834).
            self._consecutive_idle_checks = 0
            self._idle_seconds = 0.0
            self._current_state = SleepState.AWAKE
            self._state_since = datetime.now(timezone.utc)
            self._soft_sleep_entered_at = None

            self._log_state_change(
                prev_state, SleepState.AWAKE, reason, SleepTrigger.AUTO_WAKE,
                duration_seconds=duration,
            )

            logger.info("Exited soft sleep (reason=%s, duration=%ss)", reason, duration)
            return True

        except Exception as e:
            self._current_state = SleepState.AWAKE
            self._error_count += 1
            self._last_error = str(e)
            self._last_error_at = datetime.now(timezone.utc)
            logger.error("Error exiting soft sleep: %s", e)
            return False

    async def enter_true_suspend(
        self,
        reason: str,
        trigger: SleepTrigger = SleepTrigger.MANUAL,
        wake_at: Optional[datetime] = None,
    ) -> bool:
        """
        Enter true suspend (systemctl suspend).

        If currently in soft sleep, stays there.
        If awake, enters soft sleep first.
        Then suspends the system.

        Returns False without touching anything if another sleep action is
        still running (#833). The action is held until the box has resumed
        AND woken up again, not just until the kernel suspend returns.
        """
        if not self._begin_action("suspend", reason):
            return False
        try:
            return await self._enter_true_suspend(reason, trigger, wake_at)
        finally:
            self._end_action()

    async def _enter_true_suspend(
        self,
        reason: str,
        trigger: SleepTrigger,
        wake_at: Optional[datetime],
    ) -> bool:
        """The suspend sequence itself; the caller holds the action."""
        # A suspend starts from a resting state only. Anything else means a
        # transition is under way or was cut off half way (a cancelled
        # action); suspending on top of that is never what was asked for.
        # Before the always-awake handling below: a refused suspend must not
        # end the override.
        if self._current_state not in (SleepState.AWAKE, SleepState.SOFT_SLEEP):
            logger.warning("Cannot suspend from state %s", self._current_state)
            return False

        # Clear always-awake override if set: manual suspend ends the override.
        # Then reconcile the inhibitor synchronously so a manual suspend reaches
        # the backend before the next loop tick (logind would otherwise refuse).
        # Effective in the primary only — a follower holds no lock (#817).
        config_check = self._load_config()
        if config_check and self._is_always_awake(config_check):
            self._clear_always_awake("always_awake_cleared_by_sleep")
            config_check = self._load_config()
            try:
                master, windows = self._load_core_uptime()
                in_core_after = False
                if master:
                    in_core_after, _ = core_uptime_helpers.is_in_core_uptime(datetime.now(), windows)
                self._reconcile_sleep_inhibitor(config_check, in_core=in_core_after)
            except Exception as exc:
                logger.warning("Post-clear inhibitor reconcile failed (true suspend): %s", exc)


        # Defense-in-depth: block all non-MANUAL suspend paths during an active
        # core-uptime window. Per-loop guards (idle/schedule/escalation) already
        # check this, but they can race or fail open on a transient DB error
        # (_load_core_uptime returns (False, []) on exception). This guard
        # ensures no automatic path can suspend regardless of caller. Manual
        # admin trigger (spec F8) remains allowed; wake_at is still clamped.
        #
        # The logind inhibitor's `is_held()` is used as a backup ground-truth
        # signal: it is acquired by `_schedule_check_loop` whenever core uptime
        # is active and would block the kernel suspend at the logind layer
        # anyway. If the DB query fails open but the inhibitor is still held,
        # emitting `lifecycle.suspend` here would produce a phantom push the
        # user sees while the system silently stays awake.
        master, windows = self._load_core_uptime()
        in_core_db = False
        if master:
            in_core_db, _ = core_uptime_helpers.is_in_core_uptime(datetime.now(), windows)
            next_core = core_uptime_helpers.next_core_uptime_start(datetime.now(), windows)
            if next_core is not None and (wake_at is None or next_core < wake_at):
                logger.info(
                    "wake_at clamped to next core uptime start: %s (was %s)",
                    next_core, wake_at,
                )
                wake_at = next_core

        inhibitor_held = self._core_uptime_inhibitor.is_held()
        if (in_core_db or inhibitor_held) and trigger != SleepTrigger.MANUAL:
            logger.info(
                "enter_true_suspend blocked: core uptime active "
                "(in_core_db=%s, inhibitor_held=%s, trigger=%s, reason=%s)",
                in_core_db, inhibitor_held, trigger.value, reason,
            )
            return False

        # Presence guard (issue #214): never auto-suspend while a user is
        # actively present in the web/mobile app. Manual suspend always wins.
        if trigger != SleepTrigger.MANUAL and self._is_user_present(config_check):
            logger.info(
                "enter_true_suspend blocked: user presence active (trigger=%s, reason=%s)",
                trigger.value, reason,
            )
            return False

        # Gaming guard: same shape as the presence guard above. A manual
        # suspend from the UI still wins — the admin can see the box.
        if trigger != SleepTrigger.MANUAL and self._is_gaming_active(config_check):
            logger.info(
                "enter_true_suspend blocked: gaming activity (trigger=%s, reason=%s)",
                trigger.value, reason,
            )
            return False

        # Foreign inhibitor guard (#602). rtcwake would sail straight past
        # logind, so this is the only place the refusal can happen.
        if trigger != SleepTrigger.MANUAL:
            foreign = self._foreign_inhibitor("sleep")
            if foreign is not None:
                logger.info(
                    "enter_true_suspend blocked: %s holds a sleep inhibitor (%s) "
                    "(trigger=%s, reason=%s)",
                    foreign.who, foreign.why, trigger.value, reason,
                )
                return False

        # Ein scharfer Neustart verdrängt einen automatischen Suspend. Die
        # Regel sitzt hier und nicht in einer der drei Schleifen, weil alle
        # drei suspendieren können. Sie LEHNT AB, statt selbst neu zu starten —
        # der nächste 60s-Tick führt den Neustart aus.
        if trigger != SleepTrigger.MANUAL:
            defer_for_reboot = False
            try:
                db = SessionLocal()
                try:
                    # NUR die Verdrängungsfrage. Das Zurücksetzen des
                    # Automaten gehört NICHT hierher: von hier bis zum
                    # Kernel-Suspend kann `enter_soft_sleep()` noch scheitern,
                    # und ein Termin, dessen Suspend nie stattfand, muss
                    # innerhalb seiner Frist nachholbar bleiben. Es steht
                    # deshalb unmittelbar vor `suspend_system()`.
                    defer_for_reboot = scheduled_reboot.should_defer_suspend(db, self)
                finally:
                    db.close()
            except Exception as exc:
                # Wie die anderen DB-Blöcke hier: ein Fehler darf den Suspend
                # nicht abreißen lassen. Im Zweifel wird nicht verdrängt.
                logger.warning("Neustart-Verdrängung nicht prüfbar: %s", exc)
                defer_for_reboot = False
            if defer_for_reboot:
                logger.info(
                    "enter_true_suspend abgelehnt: geplanter Neustart ist scharf "
                    "(trigger=%s, reason=%s)", trigger.value, reason,
                )
                return False

        # Enter soft sleep first if awake
        if self._current_state == SleepState.AWAKE:
            # The step, not the public method: this coroutine already holds
            # the action.
            ok = await self._enter_soft_sleep(reason, trigger)
            if not ok:
                return False

        self._current_state = SleepState.ENTERING_SUSPEND

        # 1. Persist the suspend event so cold-boot scenarios can compute downtime,
        #    AND so resume can read the trigger back from the DB.
        suspend_event_id: Optional[int] = None
        try:
            db = SessionLocal()
            try:
                from app.models.system_lifecycle import SystemLifecycleEvent
                ev = SystemLifecycleEvent(
                    event_type="suspend",
                    trigger=trigger.value,
                    details_json=json.dumps({"reason": reason}) if reason else None,
                )
                db.add(ev)
                db.commit()
                suspend_event_id = ev.id
            finally:
                db.close()
        except Exception as exc:
            logger.warning("Could not persist lifecycle suspend event: %s", exc)

        # 2. Emit push notification BEFORE kernel suspend (best-effort, 3s timeout).
        try:
            from app.services.notifications.events import emit_system_suspend
            await asyncio.wait_for(
                emit_system_suspend(trigger=trigger.value),
                timeout=3.0,
            )
        except asyncio.TimeoutError:
            logger.warning("Lifecycle suspend push timed out after 3s — proceeding with suspend anyway")
        except Exception as exc:
            logger.warning("Lifecycle suspend push failed: %s — proceeding", exc)

        self._log_state_change(
            SleepState.SOFT_SLEEP, SleepState.TRUE_SUSPEND, reason, trigger,
            details={"wake_at": wake_at.isoformat() if wake_at else None},
        )

        self._current_state = SleepState.TRUE_SUSPEND
        self._state_since = datetime.now(timezone.utc)
        suspend_started_at = datetime.now(timezone.utc)

        # 3. Suspend the system.  When *wake_at* is given the backend uses
        #    ``rtcwake -m mem`` which sets the RTC alarm and suspends atomically.
        # The flag tells CoreUptimeRtcGuard to skip its own rtcwake on the
        # PrepareForSleep signal (we already set wake_at via rtcwake -m mem).
        # Der Neustart-Termin darf die Weckzeit übernehmen — und merkt sich
        # dabei die verdrängte. Muss unmittelbar vor dem Backend-Aufruf
        # stehen, weil es danach keine Gelegenheit zum Schreiben mehr gibt.
        #
        # `wake_at` ist bis hierher naiv SERVER-LOKAL (so liefern es
        # `_next_occurrence` und `next_core_uptime_start`), `claim_wakeup`
        # rechnet und persistiert in UTC. Deshalb hin- und zurückkonvertieren —
        # symmetrisch zu `_next_core_start_for_guard`. Ungewandelt läge die
        # Klemm-Entscheidung um den UTC-Offset daneben und in
        # `resuspend_wake_at` stünde eine Ortszeit in einer UTC-Spalte.
        #
        # Findet trotz `armed` ein Suspend statt (Termin scharf, aber ein Gate
        # zu), wird der Automat hier zurückgesetzt — sonst zeigte `due_at` auf
        # gestern, während die Weckzeit schon auf den Termin nächster Woche
        # steht. Erst hier und nicht bei den Defensiv-Guards weiter oben: bis
        # zu dieser Stelle konnten der Inhibitor-Guard, die Verdrängung und
        # `enter_soft_sleep()` den Suspend noch abbrechen, und ein Termin,
        # dessen Suspend nie kam, muss innerhalb der Frist nachholbar bleiben
        # (Spec 6d knüpft das Verfallen an den tatsächlichen Suspend).
        # MUSS vor `claim_wakeup` stehen: `reset_to_idle` räumt
        # `woke_for_reboot` und `resuspend_wake_at` mit ab.
        dropped_reboot_message: Optional[str] = None
        try:
            db = SessionLocal()
            try:
                dropped_reboot_message = scheduled_reboot.reset_before_suspend(db)
            finally:
                db.close()
        except Exception as exc:
            logger.warning(
                "Zurücksetzen des Neustart-Termins vor dem Suspend fehlgeschlagen: %s",
                exc,
            )

        # Verworfenen Termin melden (#625): blockierende DB-/FCM-Aufrufe, also
        # im Thread und mit Timeout — der Suspend darf nicht daran hängen.
        if dropped_reboot_message:
            try:
                from app.services.notifications.events import emit_reboot_skipped_sync
                await asyncio.wait_for(
                    asyncio.to_thread(emit_reboot_skipped_sync, dropped_reboot_message),
                    timeout=3.0,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Meldung zum verworfenen Neustart-Termin nach 3s abgebrochen "
                    "— Suspend läuft trotzdem weiter"
                )
            except Exception as exc:
                logger.warning(
                    "Meldung zum verworfenen Neustart-Termin fehlgeschlagen: %s", exc
                )

        try:
            wake_at_utc = (
                wake_at.astimezone(timezone.utc) if wake_at is not None else None
            )
            db = SessionLocal()
            try:
                claimed = reboot_state.claim_wakeup(db, wake_at_utc, datetime.now())
            finally:
                db.close()
            wake_at = (
                claimed.astimezone().replace(tzinfo=None)
                if claimed is not None else None
            )
        except Exception as exc:
            logger.warning("Weckzeit-Klemmung auf den Neustart fehlgeschlagen: %s", exc)

        self._baluhost_suspend_in_progress = True
        try:
            ok = await self._backend.suspend_system(wake_at=wake_at)
        finally:
            self._baluhost_suspend_in_progress = False

        if not ok:
            # Der Suspend kam nicht zustande — ein gesetztes woke_for_reboot
            # wäre gelogen und würde nach dem Neustart einen unnötigen
            # Wieder-Suspend auslösen.
            self._clear_reboot_wakeup_claim()

        # When system resumes (or suspend failed), we'll be back here.
        # Revert to SOFT_SLEEP so _exit_soft_sleep accepts the transition.
        self._current_state = SleepState.SOFT_SLEEP
        self._state_since = datetime.now(timezone.utc)

        # 4. Persist resume event + emit resume notification (only on successful suspend).
        if ok:
            duration_seconds = (datetime.now(timezone.utc) - suspend_started_at).total_seconds()
            try:
                db = SessionLocal()
                try:
                    from app.models.system_lifecycle import SystemLifecycleEvent
                    resume_ev = SystemLifecycleEvent(
                        event_type="resume",
                        trigger=trigger.value,
                        details_json=json.dumps({
                            "duration_seconds": duration_seconds,
                            "suspend_event_id": suspend_event_id,
                        }),
                    )
                    db.add(resume_ev)
                    db.commit()
                finally:
                    db.close()
            except Exception as exc:
                logger.warning("Could not persist lifecycle resume event: %s", exc)

            try:
                from app.services.notifications.events import emit_system_resume
                await emit_system_resume(
                    trigger=trigger.value,
                    duration_seconds=duration_seconds,
                )
            except Exception as exc:
                logger.warning("Lifecycle resume push failed: %s", exc)

            logger.info("System resumed from suspend")
            await self._exit_soft_sleep("resume_from_suspend")

            # 5. Catch-up: send any device-expiration warnings whose window
            #    elapsed while the system was suspended (#229). Runs off the
            #    event loop so FCM I/O can't block; best-effort.
            try:
                from app.services.notifications.scheduler import NotificationScheduler

                def _expiry_catchup() -> None:
                    catch_db = SessionLocal()
                    try:
                        NotificationScheduler.check_and_send_warnings(catch_db)
                    finally:
                        catch_db.close()

                await asyncio.to_thread(_expiry_catchup)
            except Exception as exc:
                logger.warning("Expiration warning catch-up after resume failed: %s", exc)
        else:
            logger.error("System suspend failed, remaining in soft sleep")

        return ok

    async def send_wol(
        self,
        mac_address: Optional[str] = None,
        broadcast_address: Optional[str] = None,
        method: str = "local",
    ) -> bool:
        """Send a Wake-on-LAN magic packet."""
        if method == "fritzbox":
            from app.services.power.fritzbox_wol import get_fritzbox_wol_service
            service = get_fritzbox_wol_service()
            return await service.send_wol(mac=mac_address)

        config = self._load_config()

        mac = mac_address or (config.wol_mac_address if config else None)
        broadcast = broadcast_address or (config.wol_broadcast_address if config else None) or "255.255.255.255"

        if not mac:
            logger.warning("No MAC address configured for WoL")
            return False

        return await self._backend.send_wol_packet(mac, broadcast)

    def get_status(self) -> SleepStatusResponse:
        """Get current sleep mode status."""
        config = self._load_config()
        metrics = self._get_activity_metrics()

        idle_threshold = 0.0
        if config:
            idle_threshold = config.idle_timeout_minutes * 60

        # Core uptime status
        from app.schemas.sleep import CoreUptimeStatus
        master, windows = self._load_core_uptime()
        core_status = CoreUptimeStatus(enabled=master)
        if master:
            now = datetime.now()
            in_core, matched = core_uptime_helpers.is_in_core_uptime(now, windows)
            core_status.active = in_core
            if in_core and matched is not None:
                core_status.current_window_label = matched.label
                core_status.current_window_ends_at = core_uptime_helpers.current_window_end(now, matched)
            core_status.next_start = core_uptime_helpers.next_core_uptime_start(now, windows)

        # Always-awake status
        from app.schemas.sleep import AlwaysAwakeStatus
        always_awake_status = AlwaysAwakeStatus()
        if config and config.always_awake_enabled:
            always_awake_status.enabled = True
            until = config.always_awake_until
            if until is not None:
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                always_awake_status.until = until
                delta = (until - datetime.now(timezone.utc)).total_seconds()
                always_awake_status.expires_in_seconds = max(0.0, delta)

        # Presence status (issue #214)
        from app.schemas.sleep import PresenceStatus
        presence_status = PresenceStatus()
        if config is not None:
            presence_status.enabled = bool(config.presence_enabled)
            presence_status.mode = PresenceMode(config.presence_mode or "active")
            if config.presence_enabled:
                try:
                    from app.services.power import presence as presence_service
                    sessions = presence_service.get_present_sessions(
                        int(config.presence_timeout_minutes or 3)
                    )
                    presence_status.active_session_count = len(sessions)
                    presence_status.anyone_present = len(sessions) > 0
                    presence_status.suppressing_suspend = presence_status.anyone_present
                except Exception as e:
                    logger.warning("Presence status read failed: %s", e)

        # Gaming status — split so the UI can say "a game is running" rather
        # than only "something is keeping the box awake".
        from app.schemas.sleep import GamingStatus
        gaming_status = GamingStatus()
        try:
            from app.services.power import gaming_presence
            raw = getattr(config, "block_suspend_in_gaming_mode", None)
            gaming_status.block_in_gaming_mode = True if raw is None else bool(raw)
            gaming_status.game_running = gaming_presence.game_is_running()
            gaming_status.gaming_mode = gaming_presence.gaming_mode_on_screen()
            gaming_status.suppressing_suspend = gaming_status.game_running or (
                gaming_status.block_in_gaming_mode and gaming_status.gaming_mode
            )
        except Exception as e:
            logger.warning("Gaming status read failed: %s", e)

        # Foreign inhibitor status (#602) — names who is keeping us awake.
        from app.schemas.sleep import ForeignInhibitorStatus
        foreign_status = None
        foreign = self._foreign_inhibitor("sleep") or self._foreign_inhibitor("idle")
        if foreign is not None:
            foreign_status = ForeignInhibitorStatus(
                what=foreign.what, who=foreign.who, why=foreign.why, pid=foreign.pid,
            )

        current_state, state_since = self.effective_state()
        details = self._effective_details()

        return SleepStatusResponse(
            current_state=current_state,
            state_since=state_since,
            idle_seconds=details.idle_seconds,
            idle_threshold_seconds=idle_threshold,
            activity_metrics=metrics,
            paused_services=details.paused_services,
            spun_down_disks=details.spun_down_disks,
            auto_idle_enabled=config.auto_idle_enabled if config else False,
            schedule_enabled=config.schedule_enabled if config else False,
            escalation_enabled=config.auto_escalation_enabled if config else False,
            core_uptime=core_status,
            always_awake=always_awake_status,
            presence=presence_status,
            gaming=gaming_status,
            foreign_inhibitor=foreign_status,
        )

    def get_config(self) -> SleepConfigResponse:
        """Get sleep mode configuration."""
        config = self._load_config()
        if not config:
            return SleepConfigResponse()

        return SleepConfigResponse(
            auto_idle_enabled=config.auto_idle_enabled,
            idle_timeout_minutes=config.idle_timeout_minutes,
            idle_cpu_threshold=config.idle_cpu_threshold,
            idle_disk_io_threshold=config.idle_disk_io_threshold,
            idle_http_threshold=config.idle_http_threshold,
            auto_escalation_enabled=config.auto_escalation_enabled,
            escalation_after_minutes=config.escalation_after_minutes,
            schedule_enabled=config.schedule_enabled,
            schedule_sleep_time=config.schedule_sleep_time,
            schedule_wake_time=config.schedule_wake_time,
            schedule_mode=ScheduleMode(config.schedule_mode),
            wol_mac_address=config.wol_mac_address,
            wol_broadcast_address=config.wol_broadcast_address,
            pause_monitoring=config.pause_monitoring,
            pause_disk_io=config.pause_disk_io,
            reduced_telemetry_interval=config.reduced_telemetry_interval,
            disk_spindown_enabled=config.disk_spindown_enabled,
            core_uptime_enabled=config.core_uptime_enabled,
            core_uptime_suspend_on_exit=bool(config.core_uptime_suspend_on_exit),
            always_awake_enabled=bool(config.always_awake_enabled),
            always_awake_until=config.always_awake_until,
            # bool()/or-defaults: legacy SleepConfig objects constructed without
            # the presence columns carry None — treated as disabled, matching
            # _is_user_present (same precedent as always_awake_enabled above).
            presence_enabled=bool(config.presence_enabled),
            presence_mode=PresenceMode(config.presence_mode or "active"),
            presence_timeout_minutes=config.presence_timeout_minutes or 3,
            # None (column absent on a legacy object) means the database
            # default, which is True — unlike the presence flags above, where
            # None means "off". Reading it as False here would silently ship
            # the feature disabled.
            block_suspend_in_gaming_mode=(
                True if config.block_suspend_in_gaming_mode is None
                else bool(config.block_suspend_in_gaming_mode)
            ),
        )

    def update_config(self, update: SleepConfigUpdate) -> SleepConfigResponse:
        """Update sleep mode configuration."""
        try:
            db = SessionLocal()
            try:
                config = db.execute(
                    select(SleepConfigModel).where(SleepConfigModel.id == 1)
                ).scalar_one_or_none()

                if not config:
                    # Create default config
                    config = SleepConfigModel(id=1)
                    db.add(config)

                # Apply partial update
                update_data = update.model_dump(exclude_unset=True)

                # Captured BEFORE the always_awake_until pop below, and before any
                # field is applied: whether THIS request actually touched the
                # always-awake override. A write that only changes an unrelated
                # field (e.g. idle_timeout_minutes) must never re-evaluate a
                # pending override — see the spec's explicit non-goal.
                touched_override = (
                    "always_awake_until" in update_data
                    or update_data.get("always_awake_enabled") is True
                )

                # Special-case: always_awake_until accepts explicit None to clear.
                # The default loop drops None values to keep optional fields lenient.
                if "always_awake_until" in update_data:
                    config.always_awake_until = update_data.pop("always_awake_until")

                for field, value in update_data.items():
                    if value is not None:
                        setattr(config, field, value.value if hasattr(value, 'value') else value)

                # Disabling always-awake clears any pending expiry
                if update_data.get("always_awake_enabled") is False:
                    config.always_awake_until = None

                # Shorten a pending expiry that lands inside a FUTURE core-uptime
                # window: from that window's start on, core uptime keeps the system
                # awake anyway, so the manual override closes out there. An expiry
                # beyond the window's end survives untouched — it is still needed.
                # Gated on touched_override so an unrelated config write can't
                # silently re-evaluate an already-set override (and, via the route's
                # audit condition, would otherwise do so unaudited).
                if touched_override and config.always_awake_until is not None and config.core_uptime_enabled:
                    windows = db.execute(
                        select(CoreUptimeWindowModel).where(
                            CoreUptimeWindowModel.enabled.is_(True)
                        )
                    ).scalars().all()
                    if windows:
                        config.always_awake_until = (
                            core_uptime_helpers.clamp_to_core_uptime_start(
                                config.always_awake_until,
                                windows,
                                datetime.now(),
                            )
                        )

                db.commit()
                db.refresh(config)
                logger.info("Sleep config updated: %s", list(update_data.keys()))
            finally:
                db.close()
        except Exception as e:
            logger.error("Failed to update sleep config: %s", e)
            raise

        return self.get_config()

    def get_history(self, limit: int = 50, offset: int = 0) -> SleepHistoryResponse:
        """Get sleep state change history."""
        try:
            db = SessionLocal()
            try:
                total = db.execute(
                    select(sa_func.count(SleepStateLog.id))
                ).scalar() or 0

                rows = db.execute(
                    select(SleepStateLog)
                    .order_by(desc(SleepStateLog.timestamp))
                    .limit(limit)
                    .offset(offset)
                ).scalars().all()

                entries = []
                for row in rows:
                    details = None
                    if row.details_json:
                        try:
                            details = json.loads(row.details_json)
                        except json.JSONDecodeError:
                            pass

                    entries.append(SleepHistoryEntry(
                        id=row.id,
                        timestamp=row.timestamp,
                        previous_state=SleepState(row.previous_state),
                        new_state=SleepState(row.new_state),
                        reason=row.reason,
                        triggered_by=SleepTrigger(row.triggered_by),
                        details=details,
                        duration_seconds=row.duration_seconds,
                    ))

                return SleepHistoryResponse(entries=entries, total=total)
            finally:
                db.close()
        except Exception as e:
            logger.error("Failed to get sleep history: %s", e)
            return SleepHistoryResponse()

    async def get_capabilities(self) -> SleepCapabilities:
        """Check system capabilities for sleep features."""
        hdparm = await self._backend.check_tool_available("hdparm")
        rtcwake = await self._backend.check_tool_available("rtcwake")
        systemctl = await self._backend.check_tool_available("systemctl")
        wol_interfaces = await self._backend.get_wol_capability()
        data_disks = await self._backend.get_data_disk_devices()
        own_mac = await self._backend.get_own_mac()

        can_suspend = systemctl
        if not settings.is_dev_mode:
            # Query logind's CanSuspend over D-Bus. NOTE: `systemctl can-suspend`
            # is NOT a valid verb (systemd has no such command) — we must ask
            # logind directly. The service user has no active login session, so
            # polkit returns "challenge" rather than "yes"; but "challenge" still
            # means the system *supports* suspend (it only needs authorization,
            # which we have via `sudo systemctl suspend` NOPASSWD). Treat both
            # "yes" and "challenge" as capable; "no"/"na" mean not capable.
            try:
                import subprocess
                result = await asyncio.to_thread(
                    subprocess.run,
                    [
                        "busctl", "call", "org.freedesktop.login1",
                        "/org/freedesktop/login1",
                        "org.freedesktop.login1.Manager", "CanSuspend",
                    ],
                    capture_output=True, text=True, timeout=5,
                )
                out = result.stdout.lower()
                can_suspend = result.returncode == 0 and (
                    '"yes"' in out or '"challenge"' in out
                )
            except Exception:
                can_suspend = False

        return SleepCapabilities(
            hdparm_available=hdparm,
            rtcwake_available=rtcwake,
            systemctl_available=systemctl,
            can_suspend=can_suspend,
            wol_interfaces=wol_interfaces,
            data_disk_devices=data_disks,
            own_mac_address=own_mac,
        )


# ---------------------------------------------------------------------------
# Module-level functions (for main.py wiring)
# ---------------------------------------------------------------------------

_service: Optional[SleepManagerService] = None


def get_sleep_manager() -> Optional[SleepManagerService]:
    """Get the global sleep manager instance."""
    return _service


async def start_sleep_manager(monitoring: bool = True) -> None:
    """Initialize and start the sleep manager service.

    Args:
        monitoring: If True, start background tasks (primary worker).
                    If False, only initialize instance (secondary workers).
    """
    global _service
    _service = await SleepManagerService.get_instance()
    await _service.start(monitoring=monitoring)


async def stop_sleep_manager() -> None:
    """Stop the sleep manager service."""
    global _service
    if _service:
        await _service.stop()
        _service = None
        SleepManagerService._instance = None


def get_service_status() -> dict:
    """Get service status for the service registry."""
    if _service is None:
        return {"is_running": False}

    return {
        "is_running": _service._is_running,
        "started_at": _service._started_at.isoformat() if _service._started_at else None,
        "uptime_seconds": (
            (datetime.now(timezone.utc) - _service._started_at).total_seconds()
            if _service._started_at else None
        ),
        "sample_count": 0,
        "error_count": _service._error_count,
        "last_error": _service._last_error,
        "last_error_at": _service._last_error_at.isoformat() if _service._last_error_at else None,
        "interval_seconds": 30.0,
        "current_state": _service.effective_state()[0].value,
    }
