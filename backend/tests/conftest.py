"""
Pytest configuration and fixtures for tests.

This module provides shared test fixtures including:
- Database session with automatic rollback
- Test client with dependency overrides
- User authentication helpers
"""
import os
import shlex
import subprocess
from typing import Callable, Generator, AsyncGenerator, cast

import fastapi.dependencies.models as _fastapi_dependency_models
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from httpx import AsyncClient
from uuid import uuid4
import tempfile
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

# Set test environment variables BEFORE importing app
os.environ.setdefault("NAS_MODE", "dev")
os.environ.setdefault("NAS_QUOTA_BYTES", str(10 * 1024 * 1024 * 1024))
# Prevent the application startup lifecycle from performing full DB init/seed during tests
# Tests create an in-memory DB and manage schema; skip app-level init to avoid touching production DB.
os.environ.setdefault("SKIP_APP_INIT", "1")
# Ensure existing tests see channel=local by default (Tauri-like environment).
# Tests that verify the local-channel gate use the `remote_client` fixture
# below, which monkeypatches settings.channel to "remote".
os.environ.setdefault("BALUHOST_CHANNEL", "local")
# Per-worker isolation for storage directories and the SQLite DB. xdist
# workers inherit env vars from the controller, so plain `setdefault` would
# keep all workers pointing at the controller's path and they'd race on the
# same `<temp>/baluhost.db`. We key on PYTEST_XDIST_WORKER (set inside
# workers, "main" otherwise) and force-override env in xdist workers so each
# worker gets its own tempdirs and DB file. Sequential runs keep the
# `setdefault` semantics so a user-supplied DATABASE_URL or NAS_STORAGE_PATH
# still wins.
_xdist_worker_id = os.environ.get("PYTEST_XDIST_WORKER", "main")
_force_isolation = _xdist_worker_id != "main"


def _setenv(key: str, value: str) -> None:
    if _force_isolation or key not in os.environ:
        os.environ[key] = value


_tmp_storage = tempfile.mkdtemp(prefix=f"baluhost_test_storage_{_xdist_worker_id}_")
_setenv("NAS_STORAGE_PATH", _tmp_storage)
_setenv("NAS_TEMP_PATH", tempfile.mkdtemp(prefix=f"baluhost_test_tmp_{_xdist_worker_id}_"))
_setenv("NAS_BACKUP_PATH", tempfile.mkdtemp(prefix=f"baluhost_test_backups_{_xdist_worker_id}_"))
# Override DATABASE_URL so tests that import `app.core.database.engine`
# directly (power command queue, GPU manager) get a worker-isolated SQLite
# file instead of the default `<temp>/baluhost.db` derived from
# `nas_storage_path.parent`. Place the DB in its OWN tempdir (not under
# NAS_STORAGE_PATH) so `scripts.debug.reset_dev_storage` — used by some
# tests to wipe storage between runs — doesn't try to unlink the file
# while SQLAlchemy holds it open (Windows: PermissionError).
_tmp_db_dir = tempfile.mkdtemp(prefix=f"baluhost_test_db_{_xdist_worker_id}_")
_setenv("DATABASE_URL", f"sqlite:///{_tmp_db_dir}/baluhost.db")
# The SHM directory is per host, not per install: without an override the
# suite would write into /dev/shm/baluhost-dev (shared with a running dev
# instance and across xdist workers) — and before #779 into production's
# /dev/shm/baluhost. Set unconditionally, NOT via _setenv: a value exported in
# the calling shell (the documented way to run a second dev checkout) would be
# the live directory of that instance. The name must start with "baluhost" and
# sit in the temp dir (resolve_shm_dir).
os.environ["BALUHOST_SHM_DIR"] = tempfile.mkdtemp(prefix=f"baluhost_test_shm_{_xdist_worker_id}_")
# By default disable strict rate limits during tests to avoid flakiness.
# Individual tests that need to assert rate-limit behavior should opt-in
# by setting `ENABLE_RATE_LIMITS_IN_TESTS=1` in their own fixture or runtime.
# Default to '0' so most tests don't hit real rate limits concurrently.
os.environ.setdefault("ENABLE_RATE_LIMITS_IN_TESTS", "0")

# Ensure any TestClient created anywhere in the test suite has a unique
# per-test header to avoid sharing the same rate-limit bucket.
try:
    _orig_testclient_init = TestClient.__init__

    def _init_with_test_header(self, *args, **kwargs):
        _orig_testclient_init(self, *args, **kwargs)
        try:
            self.headers.setdefault("X-Test-Client", str(uuid4()))
        except (AttributeError, TypeError):
            pass

    TestClient.__init__ = _init_with_test_header
except (AttributeError, TypeError):
    pass
try:
    _orig_asyncclient_init = AsyncClient.__init__

    def _async_init_with_test_header(self, *args, **kwargs):
        _orig_asyncclient_init(self, *args, **kwargs)
        try:
            self.headers.setdefault("X-Test-Client", str(uuid4()))
        except (AttributeError, TypeError):
            pass

    AsyncClient.__init__ = _async_init_with_test_header
except (AttributeError, TypeError):
    pass


def pytest_runtest_setup(item):
    """Pytest hook: enable strict rate limits only for rate-limiting tests.

    This avoids enforcing strict per-user limits for performance/integration
    tests while still allowing the dedicated rate-limiting test module to
    run with real limits.
    """
    try:
        # Enable limits only for the rate limiting test module
        if "test_rate_limiting.py" in str(item.fspath):
            os.environ["ENABLE_RATE_LIMITS_IN_TESTS"] = "1"
        else:
            os.environ["ENABLE_RATE_LIMITS_IN_TESTS"] = "0"
    except (AttributeError, OSError):
        pass
# Ensure a Fernet key is available for VPN/SSH encryption during tests
try:
    from cryptography.fernet import Fernet
    os.environ.setdefault("VPN_ENCRYPTION_KEY", Fernet.generate_key().decode())
except ImportError:
    # If cryptography isn't available in the environment, set a placeholder
    # (most tests will not exercise encryption if placeholder fails later).
    os.environ.setdefault("VPN_ENCRYPTION_KEY", "")

from app.main import app
from app.core.config import settings
from app.core.database import get_db, engine as _global_engine
from app.models.base import Base
from app.models.user import User
from app.models.file_metadata import FileMetadata
from app.schemas.user import UserCreate

# Create all tables on the per-worker global SQLite engine. Tests that import
# `app.core.database.engine` directly (power command queue, GPU manager) and
# bypass the function-scoped `db_session` fixture rely on the schema being
# present. In sequential local runs this happened by accident because the
# shared `<temp>/baluhost.db` accumulated tables across runs. With xdist each
# worker gets a fresh DB and we must create the schema explicitly.
Base.metadata.create_all(bind=_global_engine)
from app.services import users as user_service
from app.services.power import foreign_inhibitors as _foreign_inhibitors
from app.models.vpn import VPNClient
from app.services.vpn import VPNService


# ============================================================================
# Host Protection
# ============================================================================

_SYSTEMD_INHIBIT = "systemd-inhibit"
_inhibit_attempts: list[list[str]] = []
_real_popen = subprocess.Popen


def _argv_of(popen_args: object) -> list[str]:
    """Normalise the first `Popen` argument to a list of strings."""
    if isinstance(popen_args, (bytes, os.PathLike)):
        return [os.fsdecode(popen_args)]
    if isinstance(popen_args, str):
        try:
            return shlex.split(popen_args) or [popen_args]
        except ValueError:
            return [popen_args]
    try:
        return [os.fsdecode(part) for part in popen_args]  # type: ignore[union-attr]
    except TypeError:
        return []


def _starts_systemd_inhibit(argv: list[str], executable: object) -> bool:
    """True if this `Popen` call would run `systemd-inhibit`.

    Looks at argv[0] and at `executable=`, which replaces argv[0] as the
    program. Wrappers (`sudo systemd-inhibit`, `sh -c "..."`) are not parsed —
    the application starts the binary directly, by its `shutil.which` path.
    """
    programs = argv[:1]
    if isinstance(executable, (str, bytes, os.PathLike)):
        programs.append(os.fsdecode(executable))
    return any(os.path.basename(program) == _SYSTEMD_INHIBIT for program in programs)


# A subclass, not a function: tests build `MagicMock(spec=subprocess.Popen)`
# and asyncio's subprocess transport calls `subprocess.Popen(...)` too.
class _GuardedPopen(_real_popen):  # type: ignore[type-arg,misc,valid-type]
    def __init__(self, args, *rest, **kwargs):  # type: ignore[no-untyped-def]
        argv = _argv_of(args)
        if _starts_systemd_inhibit(argv, kwargs.get("executable")):
            _inhibit_attempts.append(argv)
            raise AssertionError(
                f"test tried to start a real logind lock: {argv!r} — "
                f"mock subprocess.Popen instead of spawning {_SYSTEMD_INHIBIT} (#747)"
            )
        super().__init__(args, *rest, **kwargs)


# Installed once for the whole session, not per test through `monkeypatch`:
# a test that calls `monkeypatch.undo()` would take a per-test guard down with
# it, and session fixtures or import-time code run outside any test's scope.
subprocess.Popen = _GuardedPopen  # type: ignore[misc]


@pytest.fixture(autouse=True)
def forbid_real_logind_inhibitors() -> Generator[list[list[str]], None, None]:
    """Fail any test that tried to start `systemd-inhibit` (#747).

    The lock holder is its own process: it survives the end of pytest, is
    adopted by the user manager and keeps blocking suspend on the machine the
    tests ran on — observed on the production box for three days. A test of
    the spawn path mocks `subprocess.Popen` itself (and leaves dev mode, where
    the application takes no lock at all); everything else must not reach the
    binary.

    Two layers, because the callers sit under broad `except Exception` blocks
    that would swallow the refusal: `_GuardedPopen` raises on the spot AND
    records the attempt, and a recorded attempt fails the test here at
    teardown. Yields the record so the guard's own tests can clear their
    deliberate attempts.
    """
    _inhibit_attempts.clear()
    yield _inhibit_attempts
    if _inhibit_attempts:
        attempts = list(_inhibit_attempts)
        _inhibit_attempts.clear()
        pytest.fail(
            f"test tried to start a real logind lock {len(attempts)}x: {attempts!r} — "
            f"mock subprocess.Popen instead of spawning {_SYSTEMD_INHIBIT} (#747)"
        )


_NO_INHIBITORS = '{"type":"a(ssssuu)","data":[[]]}'


def _no_host_inhibitors() -> str:
    """Stand-in for `foreign_inhibitors._run_busctl`: logind holds no locks."""
    return _NO_INHIBITORS


# Session-wide for the same reason as `_GuardedPopen` above: a per-test
# `monkeypatch` would be undone by a test's own `monkeypatch.undo()`. The
# filter logic is tested through the `runner=` parameter and never gets here;
# a test of the reader itself asks for `real_busctl_reader`.
_real_run_busctl = _foreign_inhibitors._run_busctl
_foreign_inhibitors._run_busctl = _no_host_inhibitors


@pytest.fixture
def real_busctl_reader() -> Callable[[], str]:
    """The unreplaced `foreign_inhibitors._run_busctl`, for tests of the reader.

    It runs the machine's `busctl` unless the test mocks `subprocess.run` (and
    `shutil.which`) in `foreign_inhibitors` first.
    """
    return _real_run_busctl


@pytest.fixture(autouse=True)
def isolate_foreign_inhibitors() -> Generator[None, None, None]:
    """Keep the host's logind inhibitor list out of every test (#771).

    `SleepManagerService` consults `foreign_inhibitors.first_blocking()`
    before each suspend (#602), and the default reader runs `busctl` against
    the real machine. On a box where another program holds a sleep block —
    the production box during an mdraid check — every test expecting a
    suspend to go through failed, eleven across five modules, while CI stayed
    green. The reader is replaced for the whole session (above); this fixture
    drops the module's four-second cache around each test, so a reading one
    test produced through `runner=` cannot answer the next test's question.

    A test that wants a foreign block patches `first_blocking` or passes its
    own `runner=`, as `test_sleep_foreign_inhibitor_integration.py` and
    `test_foreign_inhibitors.py` do.
    """
    _foreign_inhibitors.reset_cache()
    yield
    _foreign_inhibitors.reset_cache()


# FastAPI memoizes, per dependency callable, whether it is a generator or a
# coroutine, in module-level `lru_cache`s of 4096 entries each -- and the
# cache holds the callable. Production only ever has fixed functions there.
# This suite installs fresh override closures in nearly every test
# (`override_get_db` below, `lambda: mock_service`, ...), each capturing its
# test's Session, Engine and in-memory SQLite database. The caches kept up to
# 4096 of them alive per worker: past 1 GB each, and the 3 GB CI container
# into the OOM killer (#911). Collected by attribute rather than by name, so
# a renamed cache is still cleared; if FastAPI moves them to another module,
# tests/test_fastapi_callable_cache_release.py fails.
_FASTAPI_CALLABLE_CACHES = tuple(
    obj
    for obj in vars(_fastapi_dependency_models).values()
    if callable(getattr(obj, "cache_clear", None))
)


def release_fastapi_callable_caches() -> None:
    """Forget every callable FastAPI has classified, so overrides can be freed."""
    for cache in _FASTAPI_CALLABLE_CACHES:
        cache.cache_clear()


@pytest.fixture(autouse=True)
def _release_fastapi_callable_caches() -> Generator[None, None, None]:
    """Let each test's dependency overrides die with the test (#911)."""
    yield
    release_fastapi_callable_caches()


@pytest.fixture(autouse=True)
def _forget_reported_uploads() -> Generator[None, None, None]:
    """Drop this process's upload reports after each test (#834).

    Every upload session a test creates is reported to the process-wide
    `upload_activity` tracker and counts as running for ten minutes unless
    the test finishes it. Left there, a later test asking "is the system
    idle" or reading the status bar would see an upload nobody is making.
    """
    yield
    from app.services import upload_activity

    upload_activity._tracker.reset()


@pytest.fixture(autouse=True)
def _forget_published_sleep_state() -> Generator[None, None, None]:
    """Drop the primary's published sleep state after each test (#823).

    A test that runs a `SleepManagerService` as primary publishes its state
    into the per-worker global database. Left there, a later test's
    non-primary instance would read it through `effective_state()` and report
    a soft sleep nobody asked for.
    """
    yield
    from app.models.sleep import SleepRuntimeState

    # Read first: almost no test publishes anything, and a DELETE with its
    # commit after each of several thousand tests is measurable.
    table = SleepRuntimeState.__table__
    try:
        with _global_engine.connect() as conn:
            if conn.execute(table.select().limit(1)).first() is not None:
                conn.execute(table.delete())
                conn.commit()
    except Exception:
        pass


# ============================================================================
# Database Fixtures
# ============================================================================

@pytest.fixture(scope="function")
def db_session() -> Generator[Session, None, None]:
    """
    Create a new database session for a test with automatic rollback.
    
    This fixture:
    1. Creates an in-memory SQLite database
    2. Creates all tables
    3. Yields a session for the test
    4. Rolls back all changes after the test
    5. Drops all tables
    
    This ensures test isolation - each test gets a fresh database.
    """
    # Create in-memory SQLite database for testing
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    
    # Create all tables
    Base.metadata.create_all(bind=engine)
    
    # Create session
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    
    try:
        yield session
    finally:
        # Rollback any uncommitted changes
        session.rollback()
        session.close()
        
        # Drop all tables
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture(scope="function")
def db(db_session: Session) -> Generator[Session, None, None]:
    """
    Backwards-compatible alias for tests expecting a `db` fixture name.

    Returns the same Session instance as `db_session`.
    """
    yield db_session


@pytest.fixture(scope="function")
def client(db_session: Session) -> Generator[TestClient, None, None]:
    """
    Create a test client with database session override.
    
    This fixture overrides the get_db dependency to use our test database
    session, ensuring all API calls use the test database.
    """
    def override_get_db():
        try:
            yield db_session
        finally:
            pass  # Session cleanup handled by db_session fixture
    
    app.dependency_overrides[get_db] = override_get_db
    # Ensure admin user exists in the test database so tests that perform
    # a login without the `admin_user` fixture still succeed.
    from app.services import users as user_service
    from app.schemas.user import UserCreate
    from app.models.user import User as UserModel
    if not user_service.get_user_by_username(settings.admin_username, db=db_session):
        user_service.create_user(
            UserCreate(
                username=settings.admin_username,
                email=settings.admin_email,
                password=settings.admin_password,
                role=settings.admin_role,
            ),
            db=db_session,
        )
    # Ensure a regular test user exists for tests that login as `testuser`
    if not user_service.get_user_by_username("testuser", db=db_session):
        user_service.create_user(
            UserCreate(
                username="testuser",
                email="test@example.com",
                password="Testpass123!",
                role="user",
            ),
            db=db_session,
        )
    # Initialize telemetry mock data so dev-mode endpoints return expected values
    try:
        from app.services import telemetry as telemetry_service
        import time
        # For deterministic tests, override uptime and telemetry values
        telemetry_service.get_server_uptime = lambda: 4 * 3600.0
        telemetry_service.get_latest_cpu_usage = lambda: 18.5
        try:
            from app.schemas.system import MemoryTelemetrySample
            import time as _time
            telemetry_service.get_latest_memory_sample = lambda: MemoryTelemetrySample(
                timestamp=int(_time.time() * 1000),
                used=3 * 1024 ** 3,
                total=8 * 1024 ** 3,
                percent=round((3 * 1024 ** 3) / (8 * 1024 ** 3) * 100, 2),
            )
        except (ImportError, AttributeError):
            pass
    except ImportError:
        pass
    # Debug: list users present in the test DB
    try:
        users = db_session.query(UserModel).all()
        print("[TEST-DEBUG] users in db:", [u.username for u in users])
    except Exception as e:
        print(f"[TEST-DEBUG] could not list users: {e}")

    with TestClient(app) as test_client:
        # Assign a unique per-test header so rate limiting buckets are separated
        test_client.headers.setdefault("X-Test-Client", str(uuid4()))
        yield test_client

    # Clean up dependency overrides
    app.dependency_overrides.clear()


@pytest.fixture
def remote_client(client, monkeypatch):
    """TestClient with channel=remote — for verifying the local-channel gate.

    Uses the existing `client` fixture but monkeypatches settings.channel to
    'remote' for the lifetime of the test. Combine with `admin_headers` to
    verify that destructive endpoints return 403 local_channel_required when
    called via the (simulated) TCP path.
    """
    from app.core.config import settings as _settings
    monkeypatch.setattr(_settings, "channel", "remote")
    yield client


@pytest_asyncio.fixture
async def async_client(db_session: Session) -> AsyncGenerator[AsyncClient, None]:
    """Async test client for endpoints tested with async httpx AsyncClient."""
    def override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(app=app, base_url="http://testserver", headers={"X-Test-Client": str(uuid4())}) as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
def auth_headers(user_headers: dict) -> dict:
    """Backward-compatible alias for tests expecting `auth_headers`."""
    return user_headers


# ============================================================================
# User Fixtures
# ============================================================================

@pytest.fixture
def admin_user(db_session: Session) -> User:
    """Create and return admin user for testing."""
    existing = user_service.get_user_by_username(settings.admin_username, db=db_session)
    if existing:
        return existing

    return user_service.create_user(
        UserCreate(
            username=settings.admin_username,
            email=settings.admin_email,
            password=settings.admin_password,
            role="admin"
        ),
        db=db_session
    )


@pytest.fixture
def regular_user(db_session: Session) -> User:
    """Create and return regular user for testing."""
    existing = user_service.get_user_by_username("testuser", db=db_session)
    if existing:
        return existing

    return user_service.create_user(
        UserCreate(
            username="testuser",
            email="test@example.com",
            password="Testpass123!",
            role="user"
        ),
        db=db_session
    )


@pytest.fixture
def another_user(db_session: Session) -> User:
    """Create and return another regular user for testing."""
    existing = user_service.get_user_by_username("anotheruser", db=db_session)
    if existing:
        return existing

    return user_service.create_user(
        UserCreate(
            username="anotheruser",
            email="another@example.com",
            password="Anotherpass123",
            role="user"
        ),
        db=db_session
    )


@pytest.fixture
def test_user(regular_user: User) -> User:
    """Backward-compatible alias used by some tests expecting `test_user`."""
    return regular_user


@pytest.fixture
def test_admin(admin_user: User) -> User:
    """Backward-compatible alias used by some tests expecting `test_admin`."""
    return admin_user


# ============================================================================
# Authentication Helpers
# ============================================================================

def get_auth_headers(client: TestClient, username: str, password: str) -> dict[str, str]:
    """
    Login and return authentication headers.
    
    Args:
        client: Test client
        username: Username to login with
        password: Password to login with
    
    Returns:
        Dictionary with Authorization header
    """
    response = client.post(
        f"{settings.api_prefix}/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, f"Login failed: {response.json()}"
    token = response.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def vpn_client_factory(db_session: Session):
    """Return a factory that creates a VPNClient owned by a given user id."""
    def _create(user_id: int | str, device_name: str = "TestPhone") -> int:
        # Use VPNService to create a client config (ensures model and keys)
        try:
            resp = VPNService.create_client_config(
                db=db_session,
                user_id=int(user_id),
                device_name=device_name,
                server_public_endpoint="127.0.0.1",
            )
            # resp.client_id maps to the created VPNClient.id
            return resp.client_id
        except (ValueError, RuntimeError, ImportError):
            # Fallback: create a simple VPNClient row
            client = VPNClient(
                user_id=int(user_id),
                device_name=device_name,
                public_key="",
                preshared_key="",
                assigned_ip="10.8.0.250",
                is_active=True
            )
            db_session.add(client)
            db_session.commit()
            db_session.refresh(client)
            return cast(int, client.id)

    return _create


@pytest.fixture
def admin_headers(client: TestClient, admin_user: User) -> dict[str, str]:
    """Get authentication headers for admin user."""
    return get_auth_headers(client, settings.admin_username, settings.admin_password)


@pytest.fixture
def user_headers(client: TestClient, regular_user: User) -> dict[str, str]:
    """Get authentication headers for regular user."""
    return get_auth_headers(client, "testuser", "Testpass123!")


@pytest.fixture
def another_user_headers(client: TestClient, another_user: User) -> dict[str, str]:
    """Get authentication headers for another user."""
    return get_auth_headers(client, "anotheruser", "Anotherpass123")


# ============================================================================
# File Metadata Fixtures
# ============================================================================

@pytest.fixture
def sample_file_metadata(db_session: Session, regular_user: User) -> FileMetadata:
    """Create sample file metadata for testing."""
    metadata = FileMetadata(
        path="test_file.txt",
        name="test_file.txt",
        owner_id=regular_user.id,
        size_bytes=1024,
        is_directory=False,
        mime_type="text/plain"
    )
    db_session.add(metadata)
    db_session.commit()
    db_session.refresh(metadata)
    return metadata


@pytest.fixture
def sample_directory_metadata(db_session: Session, regular_user: User) -> FileMetadata:
    """Create sample directory metadata for testing."""
    metadata = FileMetadata(
        path="test_dir",
        name="test_dir",
        owner_id=regular_user.id,
        size_bytes=0,
        is_directory=True
    )
    db_session.add(metadata)
    db_session.commit()
    db_session.refresh(metadata)
    return metadata
