"""start_dev.py listens on loopback unless started with --lan (#908).

Without the switch the dev backend binds 127.0.0.1, Vite ``localhost`` and the
WebDAV worker 127.0.0.1; ``--lan`` opens all three. The launcher overwrites
``VITE_DEV_HOST`` and ``WEBDAV_HOST`` for its children, so a stale export
cannot expose a dev server behind the switch's back.
"""
import importlib.util
import os
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load_start_dev():
    # Same pattern as test_start_dev_setup_env.py: `python start_dev.py` has the
    # repo root on sys.path, loading the script by path does not.
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    spec = importlib.util.spec_from_file_location("start_dev", REPO_ROOT / "start_dev.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


sd = _load_start_dev()


def test_default_is_loopback() -> None:
    assert sd.resolve_dev_hosts(False) == sd.DevHosts("127.0.0.1", "localhost", "127.0.0.1")


def test_lan_opens_all_three() -> None:
    assert sd.resolve_dev_hosts(True) == sd.DevHosts("0.0.0.0", "0.0.0.0", "0.0.0.0")


def test_env_carries_hosts_to_children() -> None:
    env: dict = {}
    sd._configure_network_env(sd.resolve_dev_hosts(True), env)
    assert env == {"VITE_DEV_HOST": "0.0.0.0", "WEBDAV_HOST": "0.0.0.0"}


def test_stale_exports_do_not_expose() -> None:
    env = {"VITE_DEV_HOST": "0.0.0.0", "WEBDAV_HOST": "0.0.0.0"}
    sd._configure_network_env(sd.resolve_dev_hosts(False), env)
    assert env == {"VITE_DEV_HOST": "localhost", "WEBDAV_HOST": "127.0.0.1"}


def test_backend_command_uses_host() -> None:
    cmd = sd._backend_command("py", "127.0.0.1", False)
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert "--reload" in cmd


def test_fast_mode_uses_the_same_host() -> None:
    cmd = sd._backend_command("py", "127.0.0.1", True)
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert "--workers" in cmd


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_no_network_line_without_lan(scheme: str) -> None:
    lines = sd._backend_url_lines(scheme, "192.168.1.5", False)
    assert lines == [f"[info] - Local: {scheme}://localhost:8000"]


def test_network_line_with_lan() -> None:
    lines = sd._backend_url_lines("http", "192.168.1.5", True)
    assert "[info] - Network: http://192.168.1.5:8000" in lines


class _FinishedProcess:
    """Stands in for a child that exits at once, so main()'s loop returns."""

    def poll(self) -> int:
        return 0


class _FakeUdpSocket:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def connect(self, address) -> None:
        pass

    def getsockname(self):
        return ("192.168.1.5", 40000)

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    "argv, backend_host, vite_host",
    [
        (["start_dev.py"], "127.0.0.1", "localhost"),
        (["start_dev.py", "--lan"], "0.0.0.0", "0.0.0.0"),
    ],
)
def test_main_wires_hosts_into_backend_and_env(
    monkeypatch: pytest.MonkeyPatch, argv: list, backend_host: str, vite_host: str
) -> None:
    # main() writes these into os.environ; delenv makes monkeypatch restore them.
    for key in (
        "NAS_MODE", "NAS_QUOTA_BYTES", "SKIP_SETUP", "BALUHOST_LOCAL_LOOPBACK_FALLBACK",
        "VITE_DEV_HOST", "WEBDAV_HOST", "DEV_USE_HTTPS", "DEV_FAST",
    ):
        monkeypatch.delenv(key, raising=False)
    # A stale export must not survive the launcher.
    monkeypatch.setenv("VITE_DEV_HOST", "0.0.0.0")
    monkeypatch.setattr(sys, "argv", argv)

    started: dict = {}

    def fake_start_process(name, cmd, cwd):
        started[name] = cmd
        return _FinishedProcess()

    monkeypatch.setattr(sd, "start_process", fake_start_process)
    monkeypatch.setattr(sd, "resolve_backend_python", lambda: "py")
    monkeypatch.setattr(sd, "resolve_npm_binary", lambda: "npm")
    monkeypatch.setattr(sd, "terminate_owned_processes", lambda *a, **k: None)
    monkeypatch.setattr(sd, "terminate_processes", lambda processes: None)
    monkeypatch.setattr(sd, "_print_dev_banner", lambda: None)
    monkeypatch.setattr(sd.time, "sleep", lambda seconds: None)
    monkeypatch.setattr("socket.socket", _FakeUdpSocket)

    assert sd.main() == 0

    backend_cmd = started["backend"]
    assert backend_cmd[backend_cmd.index("--host") + 1] == backend_host
    assert os.environ["VITE_DEV_HOST"] == vite_host
    assert os.environ["WEBDAV_HOST"] == backend_host
