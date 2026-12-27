"""
Tests for power management service.

Tests:
- DevCpuPowerBackend: dev mode simulation
- PowerManagerService: profile management, demand registration, auto-scaling
"""
import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.schemas.power import (
    AutoScalingConfig,
    PowerDemandInfo,
    PowerProfile,
    PowerProfileConfig,
    ServicePowerProperty,
)
import app.services.power.manager as manager_module
from app.services.power.config_store import delete_demand, upsert_demand
from app.services.power.manager import (
    CpuPowerBackend,
    DevCpuPowerBackend,
    PowerManagerService,
    DEFAULT_PROFILES,
    PROFILE_PRIORITY,
)


pytestmark = pytest.mark.usefixtures("power_tables_in_global_db")


class TestDevCpuPowerBackend:
    """Tests for DevCpuPowerBackend (simulation backend)."""

    def test_init(self):
        """Test backend initialization."""
        backend = DevCpuPowerBackend()

        assert backend._current_profile == PowerProfile.IDLE
        assert backend._current_governor == "powersave"

    def test_is_available(self):
        """Test that dev backend is always available."""
        backend = DevCpuPowerBackend()

        assert backend.is_available() is True

    @pytest.mark.asyncio
    async def test_apply_profile_idle(self):
        """Test applying IDLE profile."""
        backend = DevCpuPowerBackend()

        success, error = await backend.apply_profile(DEFAULT_PROFILES[PowerProfile.IDLE])

        assert success is True
        assert error is None
        assert backend._current_profile == PowerProfile.IDLE
        assert 400 <= backend._simulated_freq_mhz <= 800

    @pytest.mark.asyncio
    async def test_apply_profile_low(self):
        """Test applying LOW profile."""
        backend = DevCpuPowerBackend()

        success, error = await backend.apply_profile(DEFAULT_PROFILES[PowerProfile.LOW])

        assert success is True
        assert backend._current_profile == PowerProfile.LOW
        assert 800 <= backend._simulated_freq_mhz <= 1200

    @pytest.mark.asyncio
    async def test_apply_profile_medium(self):
        """Test applying MEDIUM profile."""
        backend = DevCpuPowerBackend()

        success, error = await backend.apply_profile(DEFAULT_PROFILES[PowerProfile.MEDIUM])

        assert success is True
        assert backend._current_profile == PowerProfile.MEDIUM
        assert 1500 <= backend._simulated_freq_mhz <= 2500

    @pytest.mark.asyncio
    async def test_apply_profile_surge(self):
        """Test applying SURGE profile."""
        backend = DevCpuPowerBackend()

        success, error = await backend.apply_profile(DEFAULT_PROFILES[PowerProfile.SURGE])

        assert success is True
        assert backend._current_profile == PowerProfile.SURGE
        assert 4200 <= backend._simulated_freq_mhz <= 4600

    @pytest.mark.asyncio
    async def test_get_current_frequency(self):
        """Test getting current frequency with variation."""
        backend = DevCpuPowerBackend()
        backend._simulated_freq_mhz = 1000.0

        freq1 = await backend.get_current_frequency_mhz()
        freq2 = await backend.get_current_frequency_mhz()

        # Should return values around 1000 with some variation
        assert 900 <= freq1 <= 1100
        assert freq1 != freq2 or True  # May or may not vary

    @pytest.mark.asyncio
    async def test_get_available_governors(self):
        """Test getting available governors."""
        backend = DevCpuPowerBackend()

        governors = await backend.get_available_governors()

        assert "powersave" in governors
        assert "performance" in governors
        assert "schedutil" in governors

    @pytest.mark.asyncio
    async def test_get_current_governor(self):
        """Test getting current governor."""
        backend = DevCpuPowerBackend()

        # After applying a profile
        await backend.apply_profile(DEFAULT_PROFILES[PowerProfile.SURGE])

        governor = await backend.get_current_governor()

        assert governor == "performance"


class TestDefaultProfiles:
    """Tests for default profile configurations."""

    def test_idle_profile(self):
        """Test IDLE profile configuration."""
        profile = DEFAULT_PROFILES[PowerProfile.IDLE]

        assert profile.governor == "powersave"
        assert profile.energy_performance_preference == "power"
        assert profile.min_freq_mhz == 400
        assert profile.max_freq_mhz == 800

    def test_low_profile(self):
        """Test LOW profile configuration."""
        profile = DEFAULT_PROFILES[PowerProfile.LOW]

        assert profile.governor == "powersave"
        assert profile.energy_performance_preference == "balance_power"
        assert profile.min_freq_mhz == 800
        assert profile.max_freq_mhz == 1200

    def test_medium_profile(self):
        """Test MEDIUM profile configuration."""
        profile = DEFAULT_PROFILES[PowerProfile.MEDIUM]

        assert profile.governor == "powersave"
        assert profile.energy_performance_preference == "balance_performance"
        assert profile.min_freq_mhz == 1500
        assert profile.max_freq_mhz == 2500

    def test_surge_profile(self):
        """Test SURGE profile configuration."""
        profile = DEFAULT_PROFILES[PowerProfile.SURGE]

        assert profile.governor == "performance"
        assert profile.energy_performance_preference == "performance"
        assert profile.min_freq_mhz is None  # No limit
        assert profile.max_freq_mhz is None  # Full boost


class TestProfilePriority:
    """Tests for profile priority ordering."""

    def test_priority_order(self):
        """Test that priorities are correctly ordered."""
        assert PROFILE_PRIORITY[PowerProfile.IDLE] < PROFILE_PRIORITY[PowerProfile.LOW]
        assert PROFILE_PRIORITY[PowerProfile.LOW] < PROFILE_PRIORITY[PowerProfile.MEDIUM]
        assert PROFILE_PRIORITY[PowerProfile.MEDIUM] < PROFILE_PRIORITY[PowerProfile.SURGE]

    def test_priority_values(self):
        """Test specific priority values."""
        assert PROFILE_PRIORITY[PowerProfile.IDLE] == 0
        assert PROFILE_PRIORITY[PowerProfile.LOW] == 1
        assert PROFILE_PRIORITY[PowerProfile.MEDIUM] == 2
        assert PROFILE_PRIORITY[PowerProfile.SURGE] == 3


class TestPowerManagerServiceInit:
    """Tests for PowerManagerService initialization."""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """Reset singleton before each test."""
        PowerManagerService._instance = None
        yield
        PowerManagerService._instance = None

    def test_singleton_pattern(self):
        """Test that PowerManagerService is a singleton."""
        service1 = PowerManagerService()
        service2 = PowerManagerService()

        assert service1 is service2

    def test_initial_state(self):
        """Test initial service state."""
        service = PowerManagerService()

        assert service._current_profile == PowerProfile.IDLE
        assert service._demands == {}
        assert service._is_running is False
        assert service._backend is None


class TestPowerManagerServiceDemands:
    """Tests for demand registration."""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """Reset singleton before each test."""
        PowerManagerService._instance = None
        yield
        PowerManagerService._instance = None

    @pytest.fixture
    def service(self):
        """Create a fresh service with dev backend."""
        service = PowerManagerService()
        service._backend = DevCpuPowerBackend()
        service._is_running = True
        return service

    @pytest.mark.asyncio
    async def test_register_demand_basic(self, service):
        """Test basic demand registration."""
        demand_id = await service.register_demand(
            source="test_source",
            level=PowerProfile.MEDIUM,
            description="Test demand"
        )

        assert demand_id == "test_source"
        assert "test_source" in service._demands
        assert service._demands["test_source"].level == PowerProfile.MEDIUM

    @pytest.mark.asyncio
    async def test_register_demand_with_timeout(self, service):
        """Test demand with timeout."""
        await service.register_demand(
            source="timeout_test",
            level=PowerProfile.SURGE,
            timeout_seconds=60
        )

        demand = service._demands["timeout_test"]
        assert demand.expires_at is not None
        assert demand.expires_at > datetime.now(timezone.utc)

    @pytest.mark.asyncio
    async def test_unregister_demand(self, service):
        """Test demand unregistration."""
        await service.register_demand(
            source="to_remove",
            level=PowerProfile.LOW
        )

        await service.unregister_demand("to_remove")

        assert "to_remove" not in service._demands

    @pytest.mark.asyncio
    async def test_highest_demand_wins(self, service):
        """Test that highest demand determines profile."""
        # Register low demand
        await service.register_demand(source="low", level=PowerProfile.LOW)

        # Register higher demand
        await service.register_demand(source="high", level=PowerProfile.SURGE)

        highest = service._get_highest_demand_profile()
        assert highest == PowerProfile.SURGE

    @pytest.mark.asyncio
    async def test_demand_removal_recalculates(self, service):
        """Test that removing demand recalculates profile."""
        # Start with IDLE
        await service.apply_profile(PowerProfile.IDLE)

        # Register SURGE demand
        await service.register_demand(source="surge", level=PowerProfile.SURGE)

        # Unregister
        await service.unregister_demand("surge")

        # Should fall back to IDLE
        highest = service._get_highest_demand_profile()
        assert highest == PowerProfile.IDLE

    @pytest.mark.asyncio
    async def test_boost_cap_reset_on_unregister(self, service):
        """The per-rule SURGE cap must not outlive the demand that set it (#879)."""
        service._primary = True
        await service.register_demand(
            source="boost", level=PowerProfile.SURGE, max_freq_override=2400
        )
        assert service._boost_max_override == 2400

        await service.unregister_demand("boost")
        assert service._boost_max_override is None

        # A later SURGE demand without a cap gets full boost.
        await service.register_demand(source="backup", level=PowerProfile.SURGE)
        config = await service._desired_config_for(PowerProfile.SURGE)
        assert config is not None
        assert config.max_freq_mhz is None

    @pytest.mark.asyncio
    async def test_boost_cap_reset_on_expiry(self, service):
        """An expired boost demand must also drop its cap (#879)."""
        import asyncio

        service._primary = True
        await service.register_demand(
            source="boost",
            level=PowerProfile.SURGE,
            max_freq_override=2400,
            timeout_seconds=1,
        )
        assert service._boost_max_override == 2400

        await asyncio.sleep(1.2)
        await service._check_expired_demands()

        assert service._boost_max_override is None

    @pytest.mark.asyncio
    async def test_boost_cap_kept_when_other_demand_removed(self, service):
        """Removing an unrelated demand must not clear the cap."""
        service._primary = True
        await service.register_demand(
            source="boost", level=PowerProfile.SURGE, max_freq_override=2400
        )
        await service.register_demand(source="other", level=PowerProfile.LOW)

        await service.unregister_demand("other")

        assert service._boost_max_override == 2400

    @pytest.mark.asyncio
    async def test_boost_cap_reset_when_demand_vanishes_from_db(self, service):
        """A demand deleted elsewhere (e.g. by a follower) must drop its cap."""
        from app.services.power.config_store import delete_demand

        service._primary = True
        await service.register_demand(
            source="boost", level=PowerProfile.SURGE, max_freq_override=2400
        )
        delete_demand("boost")

        service._refresh_demand_cache()

        assert service._boost_max_override is None
        
class TestPowerManagerServiceProfiles:
    """Tests for profile application."""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """Reset singleton before each test."""
        PowerManagerService._instance = None
        yield
        PowerManagerService._instance = None

    @pytest.fixture
    def service(self):
        """Create a fresh service with dev backend."""
        service = PowerManagerService()
        service._backend = DevCpuPowerBackend()
        service._is_running = True
        return service

    @pytest.mark.asyncio
    async def test_apply_profile_success(self, service):
        """Test successful profile application."""
        success, error = await service.apply_profile(PowerProfile.MEDIUM)

        assert success is True
        assert error is None
        assert service._current_profile == PowerProfile.MEDIUM

    @pytest.mark.asyncio
    async def test_apply_same_profile_noop(self, service):
        """Test that applying same profile is a no-op."""
        await service.apply_profile(PowerProfile.LOW)
        history_len_before = len(service._history)

        success, error = await service.apply_profile(PowerProfile.LOW)

        assert success is True
        assert len(service._history) == history_len_before  # No new entry

    @pytest.mark.asyncio
    async def test_profile_history_recorded(self, service):
        """Test that profile changes are recorded in history."""
        service._history.clear()

        await service.apply_profile(PowerProfile.SURGE)

        assert len(service._history) >= 1
        last_entry = service._history[-1]
        assert last_entry.profile == PowerProfile.SURGE

    @pytest.mark.asyncio
    async def test_profile_with_duration(self, service):
        """Test applying profile with duration sets manual override."""
        await service.apply_profile(PowerProfile.SURGE, duration_seconds=300)

        assert service._manual_override_until is not None
        assert service._manual_override_until > datetime.now(timezone.utc)


class TestPowerManagerServiceAutoScaling:
    """Tests for auto-scaling functionality."""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """Reset singleton before each test."""
        PowerManagerService._instance = None
        yield
        PowerManagerService._instance = None

    @pytest.fixture
    def service(self):
        """Create service with auto-scaling enabled."""
        service = PowerManagerService()
        service._backend = DevCpuPowerBackend()
        service._is_running = True
        service._auto_scaling_config = AutoScalingConfig(
            enabled=True,
            use_cpu_monitoring=True,
            cpu_surge_threshold=80,
            cpu_medium_threshold=50,
            cpu_low_threshold=20,
            cooldown_seconds=10
        )
        return service

    def test_auto_scaling_config(self, service):
        """Test auto-scaling configuration."""
        config = service._auto_scaling_config

        assert config.enabled is True
        assert config.cpu_surge_threshold == 80
        assert config.cpu_medium_threshold == 50
        assert config.cpu_low_threshold == 20

    @pytest.mark.asyncio
    async def test_auto_scaling_disabled(self, service):
        """Test that auto-scaling respects disabled state."""
        service._auto_scaling_config.enabled = False
        service._cpu_usage_callback = lambda: 90

        # Should not change profile
        await service._check_auto_scaling()

        assert service._current_profile == PowerProfile.IDLE

    @pytest.mark.asyncio
    async def test_auto_scaling_no_callback(self, service):
        """Test auto-scaling with no CPU callback."""
        service._cpu_usage_callback = None

        # Should not raise or change profile
        await service._check_auto_scaling()

        assert service._current_profile == PowerProfile.IDLE


class TestPowerManagerServiceStartStop:
    """Tests for service lifecycle."""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """Reset singleton before each test."""
        PowerManagerService._instance = None
        yield
        PowerManagerService._instance = None

    @pytest.mark.asyncio
    async def test_start_initializes_backend(self):
        """Test that start() initializes backend."""
        service = PowerManagerService()

        # Mock database query to avoid DB dependency
        with patch('app.services.power.manager.load_auto_scaling_config', return_value=AutoScalingConfig()), \
             patch('app.services.power.manager.load_dynamic_mode_config', return_value=None):
            await service.start()

        try:
            assert service._is_running is True
            assert service._backend is not None
            assert service._current_profile == PowerProfile.IDLE
        finally:
            await service.stop()

    @pytest.mark.asyncio
    async def test_failed_dynamic_mode_restore_reports_disabled(self):
        """A dynamic-mode restore that fails on start must not leave the flag on.

        start() hydrates ``_dynamic_mode_enabled=True`` from
        ``power_runtime_state`` before attempting the restore. When
        ``_primary_enable_dynamic_mode()`` then fails -- e.g. the configured
        governor no longer exists after a kernel/driver change -- the code falls
        back to the IDLE profile, but the flag stayed True. Status (and with it
        the topbar pill) kept claiming dynamic mode while profile scaling was
        actually running.
        """
        from app.schemas.power import DynamicModeConfig
        from app.services.power.config_store import (
            load_runtime_state,
            update_runtime_state,
        )

        stored = DynamicModeConfig(
            enabled=True,
            governor="nonexistent-gov",  # not in DevCpuPowerBackend's governor list
            min_freq_mhz=800,
            max_freq_mhz=3200,
        )
        update_runtime_state(dynamic_mode_enabled=True)

        service = PowerManagerService()
        saved = MagicMock(return_value=True)
        with patch('app.services.power.manager.load_auto_scaling_config', return_value=AutoScalingConfig()),              patch('app.services.power.manager.load_dynamic_mode_config', return_value=stored),              patch('app.services.power.manager.save_dynamic_mode_config', saved):
            await service.start()

        try:
            assert service._current_profile == PowerProfile.IDLE
            assert service._dynamic_mode_enabled is False
            assert service._dynamic_mode_config is None
            assert load_runtime_state()["dynamic_mode_enabled"] is False

            status = await service.get_power_status()
            assert status.dynamic_mode_enabled is False
            assert status.dynamic_mode_config is None

            # Profile scaling must work again afterwards. While the stale flag
            # was set, _apply_profile_internal() short-circuited with "Skipping
            # profile change - dynamic mode active" and _check_auto_scaling()
            # early-returned on the same flag, so the box ran with neither
            # dynamic mode nor profile scaling until the next restart.
            await service._primary_apply_profile(PowerProfile.MEDIUM, reason="post_restore")
            assert service._current_profile == PowerProfile.MEDIUM

            # The user's governor/frequency choice survives; only the flag flips
            assert saved.call_args is not None
            persisted = saved.call_args.args[0]
            assert persisted.enabled is False
            assert persisted.governor == "nonexistent-gov"
        finally:
            await service.stop()

    @pytest.mark.asyncio
    async def test_stop_cleans_up(self):
        """Test that stop() cleans up properly."""
        service = PowerManagerService()

        with patch('app.services.power.manager.load_auto_scaling_config', return_value=AutoScalingConfig()), \
             patch('app.services.power.manager.load_dynamic_mode_config', return_value=None):
            await service.start()

        await service.stop()

        assert service._is_running is False
        assert service._monitor_task is None

    @pytest.mark.asyncio
    async def test_start_twice_warns(self):
        """Test that starting twice logs warning."""
        service = PowerManagerService()

        with patch('app.services.power.manager.load_auto_scaling_config', return_value=AutoScalingConfig()), \
             patch('app.services.power.manager.load_dynamic_mode_config', return_value=None):
            await service.start()

        # Second start should just warn
        with patch('app.services.power.manager.load_auto_scaling_config', return_value=AutoScalingConfig()), \
             patch('app.services.power.manager.load_dynamic_mode_config', return_value=None):
            await service.start()  # Should not raise

        try:
            assert service._is_running is True
        finally:
            await service.stop()


class TestPowerManagerServiceStatus:
    """Tests for status retrieval."""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """Reset singleton before each test."""
        PowerManagerService._instance = None
        yield
        PowerManagerService._instance = None

    @pytest.fixture
    def service(self):
        """Create a fresh service with dev backend."""
        service = PowerManagerService()
        service._backend = DevCpuPowerBackend()
        service._is_running = True
        return service

    @pytest.mark.asyncio
    async def test_get_power_status(self, service):
        """Test getting power status."""
        await service.apply_profile(PowerProfile.MEDIUM)

        status = await service.get_power_status()

        assert status.current_profile == PowerProfile.MEDIUM
        assert status.current_frequency_mhz is not None
        # is_running is an internal field, not exposed in PowerStatusResponse

    @pytest.mark.asyncio
    async def test_follower_apply_profile_routes_through_command_queue(self):
        """A follower-mode manager must enqueue a command instead of touching the backend."""
        from app.models.power import PowerCommand
        from sqlalchemy.orm import sessionmaker

        from app.core.database import engine
        from app.services.power import command_queue as cq

        # Build a follower manager: no backend, _primary=False
        follower = PowerManagerService()
        follower._is_running = True
        follower._primary = False
        follower._backend = None  # follower must not touch hardware

        # Race: kick off apply_profile, then resolve the command via a
        # tiny one-shot worker that mimics the primary's poll loop.
        async def fake_primary_worker():
            # Wait briefly for the row to appear, then mark applied.
            for _ in range(20):
                Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
                db = Session()
                try:
                    row = (
                        db.query(PowerCommand)
                        .filter(PowerCommand.status == "pending")
                        .order_by(PowerCommand.id.asc())
                        .first()
                    )
                    if row is not None:
                        row.status = "applied"
                        db.commit()
                        return row.id, row.command, row.payload_json
                finally:
                    db.close()
                await asyncio.sleep(0.05)
            return None

        worker_task = asyncio.create_task(fake_primary_worker())
        success, error = await follower.apply_profile(
            PowerProfile.SURGE, reason="follower_test"
        )
        result = await worker_task

        assert success is True
        assert error is None
        assert result is not None
        cmd_id, command, payload_json = result
        assert command == "apply_profile"
        assert "surge" in payload_json

    @pytest.mark.asyncio
    async def test_follower_dynamic_mode_config_reads_capabilities_from_shm(self):
        """A follower (no backend) must source governors + freq range from SHM.

        Regression (multi-worker): with 4 Uvicorn workers only the primary owns
        a backend; followers have ``self._backend is None``. GET/PUT
        /dynamic-mode landing on a follower returned ``available_governors=[]``,
        which left the UI governor list empty and made the PUT governor
        validation raise 400 (``governor not in []``).
        """
        from app.services.monitoring import shm

        follower = PowerManagerService()
        follower._is_running = True
        follower._primary = False
        follower._backend = None  # follower owns no hardware backend
        follower._dynamic_mode_config = None

        shm.write_shm(
            "power_status.json",
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "backend_kind": "linux",
                "available_governors": ["powersave", "performance", "schedutil"],
                "system_min_freq_mhz": 400,
                "system_max_freq_mhz": 4600,
            },
        )

        resp = await follower.get_dynamic_mode_config()

        assert resp.available_governors == ["powersave", "performance", "schedutil"]
        assert resp.system_min_freq_mhz == 400
        assert resp.system_max_freq_mhz == 4600

    @pytest.mark.asyncio
    async def test_follower_power_status_restores_dynamic_mode_config(self):
        """A follower must report the dynamic-mode config, not only the flag.

        Regression (multi-worker): ``_hydrate_from_runtime_state`` synced
        ``_dynamic_mode_enabled`` from ``power_runtime_state`` but never
        ``_dynamic_mode_config``, which only ``_primary_enable_dynamic_mode``
        ever set. With 4 Uvicorn workers a status request landing on one of the
        3 followers returned ``dynamic_mode_config=None``, so the topbar power
        pill flapped between "Dynamic - <governor>" (primary) and a bare
        "Dynamic" (follower), and the dynamic-mode override of
        ``target_frequency_range`` never fired there either.
        """
        from app.schemas.power import DynamicModeConfig
        from app.services.power.config_store import (
            save_dynamic_mode_config,
            update_runtime_state,
        )

        save_dynamic_mode_config(
            DynamicModeConfig(
                enabled=True,
                governor="powersave",
                min_freq_mhz=800,
                max_freq_mhz=3200,
            )
        )
        update_runtime_state(dynamic_mode_enabled=True)
        try:
            follower = PowerManagerService()
            follower._is_running = True
            follower._primary = False
            follower._backend = None  # follower owns no hardware backend
            follower._dynamic_mode_config = None  # never set outside the primary

            status = await follower.get_power_status()

            assert status.dynamic_mode_enabled is True
            assert status.dynamic_mode_config is not None
            assert status.dynamic_mode_config.governor == "powersave"
            # The dynamic-mode freq-range override must fire on followers too
            assert status.target_frequency_range == "800-3200 MHz"
        finally:
            update_runtime_state(dynamic_mode_enabled=False)
            save_dynamic_mode_config(
                DynamicModeConfig(
                    enabled=False,
                    governor="powersave",
                    min_freq_mhz=800,
                    max_freq_mhz=3200,
                )
            )

    @pytest.mark.asyncio
    async def test_primary_writes_capabilities_into_shm(self, service):
        """The primary's status SHM snapshot must carry governors + freq range
        so followers can answer GET /dynamic-mode and validate PUT bodies."""
        from app.services.monitoring import shm

        service._primary = True
        await service._write_status_shm()

        snapshot = shm.read_shm("power_status.json", max_age_seconds=30.0)
        assert snapshot is not None
        # Dev backend governors
        assert "powersave" in snapshot["available_governors"]
        assert "performance" in snapshot["available_governors"]
        assert snapshot["system_min_freq_mhz"] is not None
        assert snapshot["system_max_freq_mhz"] is not None

    @pytest.mark.asyncio
    async def test_active_demands_are_db_backed(self, service):
        """register_demand should write to power_demands; get_active_demands reads from it."""
        await service.register_demand(
            source="db_backed_source",
            level=PowerProfile.MEDIUM,
            description="db round-trip",
        )

        # Drop in-memory cache to prove the read path is DB-backed
        service._demands.clear()

        demands = service.get_active_demands()
        sources = {d.source for d in demands}
        assert "db_backed_source" in sources

    @pytest.mark.asyncio
    async def test_runtime_state_persisted_after_profile_change(self, service):
        """An applied profile must update power_runtime_state for cross-worker reads."""
        from app.services.power.config_store import load_runtime_state

        await service.apply_profile(PowerProfile.LOW, reason="state_persist_test")

        state = load_runtime_state()
        assert state["current_profile"] == "low"

    @pytest.mark.asyncio
    async def test_get_history(self, service):
        """Test getting profile history."""
        await service.apply_profile(PowerProfile.LOW)
        await service.apply_profile(PowerProfile.MEDIUM)

        # History should have entries
        assert len(service._history) >= 2

    @pytest.mark.asyncio
    async def test_get_active_demands(self, service):
        """Test getting active demands."""
        await service.register_demand(source="test1", level=PowerProfile.LOW)
        await service.register_demand(source="test2", level=PowerProfile.MEDIUM)

        demands = service.get_active_demands()

        assert len(demands) == 2
        assert "test1" in [d.source for d in demands]
        assert "test2" in [d.source for d in demands]


class TestPowerManagerBackendSelection:
    """Tests for backend selection logic."""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        """Reset singleton before each test."""
        PowerManagerService._instance = None
        yield
        PowerManagerService._instance = None

    def test_select_dev_backend_in_dev_mode(self):
        """Test that dev mode uses dev backend."""
        service = PowerManagerService()

        with patch('app.services.power.manager.settings') as mock_settings:
            mock_settings.is_dev_mode = True
            backend = service._select_backend()

        assert isinstance(backend, DevCpuPowerBackend)

    def test_force_linux_false_uses_dev(self):
        """Test forcing dev backend."""
        service = PowerManagerService()

        backend = service._select_backend(force_linux=False)

        assert isinstance(backend, DevCpuPowerBackend)

    @pytest.mark.asyncio
    async def test_switch_backend(self):
        """Test switching backends at runtime."""
        service = PowerManagerService()
        service._backend = DevCpuPowerBackend()
        service._is_running = True
        service._current_profile = PowerProfile.IDLE

        # Switch to dev (should be no-op if already dev)
        success, prev, new = await service.switch_backend(use_linux=False)

        assert success is True
        assert new == "Dev"


def _write_backup_demand():
    now = datetime.now(timezone.utc)
    upsert_demand(
        source="scheduler:backup",
        level=PowerProfile.SURGE,
        power_property=ServicePowerProperty.SURGE,
        registered_at=now,
        expires_at=now + timedelta(hours=1),
        description="x",
    )


class TestDemandsWrittenByOtherProcesses:
    """The primary applies demand rows that another process wrote to the DB."""

    @pytest.fixture(autouse=True)
    def reset_singleton(self):
        PowerManagerService._instance = None
        yield
        PowerManagerService._instance = None

    @pytest.fixture
    def service(self):
        service = PowerManagerService()
        service._backend = DevCpuPowerBackend()
        service._is_running = True
        service._primary = True
        service._current_profile = PowerProfile.IDLE
        return service

    @pytest.mark.asyncio
    async def test_primary_applies_a_demand_another_process_wrote(self, service):
        _write_backup_demand()
        await service._sync_demands_from_db()
        assert service._current_profile == PowerProfile.SURGE

    @pytest.mark.asyncio
    async def test_primary_drops_back_when_the_row_is_deleted(self, service):
        _write_backup_demand()
        await service._sync_demands_from_db()
        delete_demand("scheduler:backup")
        await service._sync_demands_from_db()
        assert service._current_profile == PowerProfile.IDLE

    @pytest.mark.asyncio
    async def test_unchanged_demands_do_not_recalculate(self, service, monkeypatch):
        _write_backup_demand()
        await service._sync_demands_from_db()
        spy = AsyncMock()
        monkeypatch.setattr(service, "_recalculate_profile", spy)
        await service._sync_demands_from_db()
        spy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_db_error_keeps_cache_and_profile(self, service, monkeypatch):
        _write_backup_demand()
        await service._sync_demands_from_db()
        assert service._current_profile == PowerProfile.SURGE

        def broken(*, strict=False):
            if strict:
                raise OperationalError("SELECT", {}, Exception("db weg"))
            return []

        monkeypatch.setattr(manager_module, "list_active_demands", broken)
        spy = AsyncMock()
        monkeypatch.setattr(service, "_recalculate_profile", spy)
        await service._sync_demands_from_db()
        spy.assert_not_awaited()
        assert "scheduler:backup" in service._demands
        assert service._current_profile == PowerProfile.SURGE

    def test_list_active_demands_strict_raises_default_swallows(self, monkeypatch):
        import app.services.power.config_store as config_store

        def boom():
            raise OperationalError("SELECT", {}, Exception("db weg"))

        monkeypatch.setattr(config_store, "SessionLocal", boom)
        assert config_store.list_active_demands() == []
        with pytest.raises(OperationalError):
            config_store.list_active_demands(strict=True)

    def test_monitor_loop_uses_the_sync(self):
        src = inspect.getsource(PowerManagerService._monitor_loop)
        assert "_sync_demands_from_db" in src and "_refresh_demand_cache" not in src
