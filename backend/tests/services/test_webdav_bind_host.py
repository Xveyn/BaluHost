"""The WebDAV worker binds to ``settings.webdav_host`` (#908).

Production keeps the default ``0.0.0.0`` (network drive for the LAN); the dev
launcher sets ``WEBDAV_HOST=127.0.0.1`` unless started with ``--lan``. The
address shown to users follows the bind address, so a loopback-only dev worker
is not advertised under a LAN IP nobody listens on.
"""

from unittest.mock import MagicMock

import pytest

from app.core.config import Settings, settings
from app.services import webdav_service
from app.services.webdav_service import WebdavWorker, webdav_display_host


def test_default_webdav_host_is_all_interfaces() -> None:
    # Field default instead of Settings(): independent of .env files and of a
    # WEBDAV_HOST in the environment running the tests.
    assert Settings.model_fields["webdav_host"].default == "0.0.0.0"


def test_worker_binds_to_configured_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "webdav_host", "127.0.0.1")
    monkeypatch.setattr(settings, "webdav_port", 18080)
    monkeypatch.setattr(settings, "webdav_ssl_enabled", False)
    server_cls = MagicMock()
    monkeypatch.setattr(webdav_service.wsgi, "Server", server_cls)
    monkeypatch.setattr(
        "app.compat.webdav_asgi.create_webdav_standalone_app", lambda: object()
    )
    monkeypatch.setattr(WebdavWorker, "_update_state", lambda self, **kwargs: None)

    WebdavWorker().start()

    assert server_cls.call_args.kwargs["bind_addr"] == ("127.0.0.1", 18080)


@pytest.mark.parametrize("bind_host", ["0.0.0.0", "::"])
def test_display_host_is_lan_ip_when_bound_everywhere(bind_host: str) -> None:
    assert webdav_display_host(bind_host, "192.168.1.5") == "192.168.1.5"


def test_display_host_is_bind_host_on_loopback() -> None:
    assert webdav_display_host("127.0.0.1", "192.168.1.5") == "127.0.0.1"
