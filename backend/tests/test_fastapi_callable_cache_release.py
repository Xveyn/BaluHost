"""Per-test dependency overrides must not outlive their test (#911).

FastAPI memoizes, per dependency callable, whether it is a generator or a
coroutine, in module-level ``lru_cache`` caches of 4096 entries each
(``fastapi.dependencies.models``). The cache holds the callable itself. In
production the callables are fixed functions; in this suite almost every test
installs fresh override closures (``override_get_db`` in ``conftest.py``,
``lambda: mock_service``, ...) that capture the test's Session, Engine and
in-memory SQLite database. Kept for thousands of tests, that grew each CI
worker past 1 GB and the 3 GB test container into the OOM killer.

``release_fastapi_callable_caches`` drops those references; an autouse fixture
in ``conftest.py`` runs it after every test.
"""

import gc
import weakref
from typing import Callable

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from tests.conftest import release_fastapi_callable_caches


class _Captured:
    """Stands in for what a real override captures: session, engine, database."""


def _dependency() -> object:  # pragma: no cover - always overridden here
    return None


def _probe_app() -> FastAPI:
    app = FastAPI()

    @app.get("/probe")
    def probe(value: object = Depends(_dependency)) -> dict[str, bool]:
        return {"overridden": value is not None}

    return app


def _make_override() -> tuple[Callable[[], _Captured], weakref.ref[_Captured]]:
    """Build the override the way the `client` fixture does: a closure over a
    local of a frame that has already returned. (Deleting a closed-over name
    in the test itself would empty the cell and prove nothing.)"""
    captured = _Captured()

    def override() -> _Captured:
        return captured

    return override, weakref.ref(captured)


def test_override_closure_is_freed_once_the_caches_are_released() -> None:
    app = _probe_app()
    override, captured_ref = _make_override()

    app.dependency_overrides[_dependency] = override
    with TestClient(app) as client:
        assert client.get("/probe").json() == {"overridden": True}
    app.dependency_overrides.clear()
    del client, override

    release_fastapi_callable_caches()
    gc.collect()

    assert captured_ref() is None, (
        "a removed dependency override is still referenced after "
        "release_fastapi_callable_caches(); FastAPI probably caches callables "
        "somewhere the helper does not clear"
    )


def test_caches_are_released_after_every_test(request: pytest.FixtureRequest) -> None:
    assert "_release_fastapi_callable_caches" in request.fixturenames
