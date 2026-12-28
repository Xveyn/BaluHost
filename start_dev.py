"""Convenience launcher that starts the mocked Python backend and the Vite frontend.

Usage:
    Windows: python start_dev.py
    Linux:   python3 start_dev.py

    python start_dev.py --setup   Start with empty DB to test the setup wizard
    python start_dev.py --lan     Expose backend, Vite and WebDAV to the network (phone, other devices)

Without --lan every dev server listens on loopback only (#908).

Press Ctrl+C to stop both processes. The script ensures that the backend virtual
environment exists and uses it to run Uvicorn. Run it from the repository root.

Platform Support:
    - Windows: Full support with proper process group handling
    - Linux/Debian: Full support with python3, process groups via setsid
    - macOS: Full support with Unix process handling

Dev-Mode Reference (NAS_MODE=dev):
    This launcher is the authoritative reference for what happens in dev mode.
    Setting NAS_MODE=dev (done automatically here) triggers the following chain:

    1. config.py._apply_dev_defaults() configures SQLite, dev-storage paths, seed users
    2. Each service selects its backend at init time based on settings.is_dev_mode
       or platform detection (non-Linux → dev backend)

    Mocked services (Dev*Backend classes):
        RAID            → DevRaidBackend          (7 virtual disks, RAID1 sim)
        CPU Power       → DevCpuPowerBackend      (simulated frequency scaling)
        Fan Control     → DevFanControlBackend    (3 virtual fans)
        Sleep Mode      → DevSleepBackend         (no-op suspend/hibernate)
        Pi-hole DNS     → DevPiholeBackend        (mock query stats)
        Cloud Import    → DevCloudAdapter         (simulated cloud providers)
        Benchmark       → DevBenchmarkBackend     (fake fio results)
        Update Service  → DevUpdateBackend        (simulated update checks)
        VPN Keys        → Mock generation         (no wg command needed)
        SMART Data      → Mock sensor data        (simulated disk health)
        Samba/SMB       → No-op commands          (no smbpasswd/net needed)
        CPU Sensors     → Simulated temperatures  (no hwmon/lm-sensors)

    Real (cross-platform via psutil):
        CPU/RAM usage, Disk I/O counters, Network counters

    Override a single backend:
        Set <SERVICE>_FORCE_DEV_BACKEND=true (e.g. RAID_FORCE_DEV_BACKEND=true)
        to force the dev backend even in prod mode. These flags are opt-in.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, MutableMapping, NamedTuple, Optional, Tuple

from dev_process_cleanup import terminate_owned_processes

ROOT_DIR = Path(__file__).resolve().parent
BACKEND_DIR = ROOT_DIR / "backend"
CLIENT_DIR = ROOT_DIR / "client"
CERTS_DIR = ROOT_DIR / "dev-certs"

BACKEND_VENV = BACKEND_DIR / (".venv\\Scripts\\python.exe" if os.name == "nt" else ".venv/bin/python")

ProcessInfo = Tuple[str, subprocess.Popen]


def resolve_backend_python() -> str:
    """Resolve the Python executable for the backend virtual environment.

    Tries in order:
    1. Virtual environment Python (platform-specific path)
    2. python3 in venv (Linux/Debian fallback)
    3. python in venv (generic fallback)
    4. Current Python interpreter (sys.executable)
    """
    if BACKEND_VENV.exists():
        return str(BACKEND_VENV)

    # Linux/Debian: Try python3 in venv
    if os.name != "nt":
        python3_path = BACKEND_DIR / ".venv" / "bin" / "python3"
        if python3_path.exists():
            return str(python3_path)

    # Windows fallback
    if BACKEND_VENV.with_name("python").exists():
        return str(BACKEND_VENV.with_name("python"))
    if BACKEND_VENV.with_name("python.exe").exists():
        return str(BACKEND_VENV.with_name("python.exe"))

    # Fallback to current interpreter; user must ensure packages are available
    return sys.executable


def resolve_npm_binary() -> str:
    candidates = ["npm.cmd", "npm.exe", "npm"] if os.name == "nt" else ["npm"]
    for candidate in candidates:
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    raise FileNotFoundError(
        "npm executable not found. Please install Node.js and ensure npm is on PATH."
    )


def generate_self_signed_cert() -> tuple[Path | None, Path | None]:
    """Generate self-signed certificate for dev HTTPS using backend Python."""
    CERTS_DIR.mkdir(exist_ok=True)
    cert_file = CERTS_DIR / "cert.pem"
    key_file = CERTS_DIR / "key.pem"
    
    # Skip if certificates already exist and are recent (less than 30 days old)
    if cert_file.exists() and key_file.exists():
        cert_age = time.time() - cert_file.stat().st_mtime
        if cert_age < 30 * 24 * 3600:  # 30 days
            print("[info] Using existing dev certificates")
            return cert_file, key_file
    
    print("[info] Generating self-signed certificate for dev HTTPS...")
    backend_python = resolve_backend_python()
    
    # Use backend Python to generate certificate (has cryptography installed)
    gen_script = BACKEND_DIR / "scripts" / "generate_cert.py"
    try:
        result = subprocess.run(
            [backend_python, str(gen_script), str(cert_file), str(key_file)],
            check=True,
            capture_output=True,
            text=True
        )
        if "OK" in result.stdout:
            print("[info] Self-signed certificate generated successfully")
            return cert_file, key_file
        else:
            print(f"[warning] Certificate generation failed: {result.stdout}")
            return None, None
    except subprocess.CalledProcessError as e:
        print(f"[warning] Certificate generation failed: {e.stderr}")
        print("[warning] Falling back to HTTP mode")
        return None, None
    except Exception as e:
        print(f"[warning] Unexpected error: {e}")
        print("[warning] Falling back to HTTP mode")
        return None, None


def start_process(name: str, cmd: List[str], cwd: Path) -> subprocess.Popen:
    """Start a subprocess with platform-specific process group handling.

    On Linux: Creates new process group for clean subprocess termination
    On Windows: Uses CREATE_NEW_PROCESS_GROUP flag
    """
    print(f"[start] {name}: {' '.join(cmd)} (cwd={cwd})")

    if os.name == "nt":
        # Windows: Use creation flags
        return subprocess.Popen(
            cmd,
            cwd=cwd,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        # Linux/Unix: Use start_new_session for process group
        # Note: start_new_session=True calls setsid() internally, no need for preexec_fn
        return subprocess.Popen(
            cmd,
            cwd=cwd,
            start_new_session=True
        )


def terminate_processes(processes: List[ProcessInfo]) -> None:
    """Terminate all running processes gracefully, with fallback to kill.

    On Linux: Terminates entire process group to clean up child processes
    On Windows: Sends CTRL_BREAK_EVENT signal
    """
    for name, proc in processes:
        if proc.poll() is not None:
            continue
        print(f"[stop] {name}")
        try:
            if os.name == "nt":
                # Windows: Send CTRL_BREAK_EVENT
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                # Linux: Terminate entire process group to kill child processes
                if hasattr(os, 'killpg'):
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except ProcessLookupError:
                        # Process already terminated
                        pass
                else:
                    proc.terminate()

            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # Force kill if graceful termination fails
            print(f"[warning] {name} didn't terminate gracefully, forcing kill")
            if os.name != "nt" and hasattr(os, 'killpg'):
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                proc.kill()
        except Exception as e:
            print(f"[error] Failed to terminate {name}: {e}")
            proc.kill()


def _print_dev_banner() -> None:
    """Print a structured overview of the dev-mode configuration."""
    setup_mode = os.environ.get("SKIP_SETUP", "").lower() == "false"
    quota_gb = int(os.environ.get("NAS_QUOTA_BYTES", 0)) / (1024 ** 3)
    print("""
============================================
  BaluHost Dev Mode{setup_label}
============================================
  NAS_MODE    = dev
  Storage     = ./dev-storage (RAID1 sim, 2x5GB)
  Database    = SQLite (baluhost.db)
  Quota       = {quota:.1f} GB
  Seed Users  = {seed_info}

  Mocked Services:
    RAID .............. DevRaidBackend (7 mock disks)
    CPU Power ......... DevCpuPowerBackend
    Fan Control ....... DevFanControlBackend (3 fans)
    Sleep Mode ........ DevSleepBackend
    Pi-hole DNS ....... DevPiholeBackend
    Cloud Import ...... DevCloudAdapter
    Benchmark ......... DevBenchmarkBackend
    Update Service .... DevUpdateBackend
    VPN Keys .......... Mock generation
    SMART Data ........ Mock sensor data
    Samba/SMB ......... No-op commands
    CPU Sensors ....... Simulated temperatures

  Real (cross-platform via psutil):
    CPU/RAM, Disk I/O, Network counters
============================================
""".format(
        setup_label=" (Setup Wizard)" if setup_mode else "",
        quota=quota_gb,
        seed_info="NONE — setup wizard will create users" if setup_mode else "admin/DevMode2024 (+ demo users alex, maria / Demo1234)",
    ))


def _configure_setup_env(
    setup_mode: bool,
    environ: Optional[MutableMapping[str, str]] = None,
) -> None:
    """Configure the ``SKIP_SETUP`` env var for the chosen dev startup mode.

    ``Settings.skip_setup`` binds to ``SKIP_SETUP`` (there is no ``BALUHOST_``
    prefix on the settings model). Normal dev mode defaults it to ``"true"`` so
    the backend auto-creates the admin (admin/DevMode2024) and skips the
    first-run wizard — unless the caller already exported a value. ``--setup``
    mode forces ``"false"`` so the wizard appears.
    """
    env = os.environ if environ is None else environ
    if setup_mode:
        env["SKIP_SETUP"] = "false"
    else:
        env.setdefault("SKIP_SETUP", "true")


def _prepare_setup_mode() -> None:
    """Prepare the environment for setup wizard testing.

    Deletes the SQLite dev database so the server starts with zero users,
    triggering the setup wizard in the frontend. The ``SKIP_SETUP=false``
    toggle is applied separately by :func:`_configure_setup_env`.
    """
    db_path = BACKEND_DIR / "baluhost.db"
    if db_path.exists():
        db_path.unlink()
        print("[setup] Deleted dev database for fresh setup wizard experience")
    else:
        print("[setup] No existing dev database — clean start")
    print("[setup] SKIP_SETUP=false — setup wizard will appear")


class DevHosts(NamedTuple):
    """Bind addresses of the dev servers this launcher starts."""

    backend: str
    vite: str
    webdav: str


def resolve_dev_hosts(lan: bool) -> DevHosts:
    """Loopback unless --lan (#908); --lan opens all three at once.

    Vite gets ``localhost`` rather than an address: it is Vite's own default and
    the name Playwright, Tauri's devUrl and the browser use.
    """
    if lan:
        return DevHosts(backend="0.0.0.0", vite="0.0.0.0", webdav="0.0.0.0")
    return DevHosts(backend="127.0.0.1", vite="localhost", webdav="127.0.0.1")


def _configure_network_env(
    hosts: DevHosts,
    environ: Optional[MutableMapping[str, str]] = None,
) -> None:
    """Hand the bind addresses to the child processes.

    Overwrites on purpose (unlike SKIP_SETUP's setdefault): the switch is the
    only source, a forgotten ``export VITE_DEV_HOST=0.0.0.0`` must not expose
    a dev server without --lan.
    """
    env = os.environ if environ is None else environ
    env["VITE_DEV_HOST"] = hosts.vite
    env["WEBDAV_HOST"] = hosts.webdav


def _backend_command(backend_python: str, host: str, fast_mode: bool) -> List[str]:
    """Uvicorn command line; DEV_FAST trades --reload for two workers."""
    if fast_mode:
        return [
            backend_python, "-m", "uvicorn", "app.main:app",
            "--workers", "2",
            "--host", host, "--port", "8000",
        ]
    return [
        backend_python, "-m", "uvicorn", "app.main:app",
        "--reload",
        "--host", host, "--port", "8000",
    ]


def _backend_url_lines(scheme: str, local_ip: str, lan: bool) -> List[str]:
    """Where the backend can be reached; the network URL only with --lan."""
    lines = [f"[info] - Local: {scheme}://localhost:8000"]
    if lan:
        lines.append(f"[info] - Network: {scheme}://{local_ip}:8000")
    return lines


def main() -> int:
    setup_mode = "--setup" in sys.argv
    lan = "--lan" in sys.argv
    hosts = resolve_dev_hosts(lan)

    processes: List[ProcessInfo] = []
    backend_python = resolve_backend_python()

    # On Linux, terminate leftover dev processes of THIS checkout (orphans of a
    # crashed run, a hand-started server holding the port). Only processes that
    # belong to ROOT_DIR are touched - production on the same host is not (#763).
    if os.name != "nt":
        kill_patterns = ["uvicorn", "scheduler_worker", "webdav_worker", "monitoring_worker", "vite", "npm run dev", "node .*vite", "node .*@vite"]
        try:
            terminate_owned_processes(kill_patterns, ROOT_DIR, grace_seconds=3)
        except Exception as e:
            print(f"[warning] Failed to clean up existing processes: {e}")

    exit_codes: Dict[str, int] = {}

    try:
        # Ensure development-specific environment toggles are present during local runs
        os.environ.setdefault("NAS_MODE", "dev")
        os.environ.setdefault("NAS_QUOTA_BYTES", str(5 * 1024 * 1024 * 1024))  # 5 GB effektiv (RAID1: 2x5GB)

        # Enable loopback fallback for the local-channel gate so the Tauri
        # Companion can talk to the dev backend via plain HTTP without UDS.
        # This is dev-only — settings validator blocks it in production.
        os.environ.setdefault("BALUHOST_LOCAL_LOOPBACK_FALLBACK", "true")

        # Bind SKIP_SETUP correctly (the settings model has no BALUHOST_ prefix):
        # default ON in normal dev mode (auto-seed admin, skip wizard), OFF for --setup.
        _configure_setup_env(setup_mode)
        _configure_network_env(hosts)

        if setup_mode:
            _prepare_setup_mode()

        _print_dev_banner()

        npm_binary = resolve_npm_binary()
        
        # Generate self-signed certificates for HTTPS
        # Check if HTTP-only mode is requested (for mobile development)
        # Default to false for easier mobile development
        use_https = os.environ.get("DEV_USE_HTTPS", "false").lower() != "false"
        
        if use_https:
            cert_file, key_file = generate_self_signed_cert()
            use_https = cert_file is not None and key_file is not None
        else:
            cert_file, key_file = None, None
        
        # The LAN IP is only shown (and only looked up) when --lan exposes us.
        local_ip = "localhost"
        if lan:
            import socket
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                local_ip = s.getsockname()[0]
                s.close()
            except Exception:
                local_ip = "localhost"

        # DEV_FAST=1 disables --reload and uses multiple workers for performance
        fast_mode = os.environ.get("DEV_FAST", "").lower() in ("1", "true")
        backend_cmd = _backend_command(backend_python, hosts.backend, fast_mode)
        if fast_mode:
            print("[info] DEV_FAST mode: 2 workers, no hot-reload")

        if use_https:
            backend_cmd.extend([
                "--ssl-keyfile", str(key_file),
                "--ssl-certfile", str(cert_file),
            ])
            print("[info] Backend running with HTTPS")
        else:
            print("[info] Backend running with HTTP")
        for line in _backend_url_lines("https" if use_https else "http", local_ip, lan):
            print(line)
        if use_https:
            print("[info] You may need to accept the self-signed certificate")
        if lan:
            print("[warning] --lan: backend, Vite and WebDAV are reachable from the whole network (dev seed accounts!)")
            print("[warning] Requests through the Vite proxy arrive from 127.0.0.1 and count as the local channel.")

        # Start backend + frontend first, then workers after a delay.
        # Workers call init_db() which races with the backend's init_db() on a
        # fresh SQLite DB (--setup deletes it). Staggering avoids the
        # "database schema has changed" error from concurrent create_all().
        primary_commands: Dict[str, Dict[str, object]] = {
            "backend": {
                "cmd": backend_cmd,
                "cwd": BACKEND_DIR,
            },
            "frontend": {
                "cmd": [npm_binary, "run", "dev"],
                "cwd": CLIENT_DIR,
            },
        }

        worker_commands: Dict[str, Dict[str, object]] = {
            "monitoring": {
                "cmd": [backend_python, "scripts/monitoring_worker.py"],
                "cwd": BACKEND_DIR,
            },
            "scheduler": {
                "cmd": [backend_python, "scripts/scheduler_worker.py"],
                "cwd": BACKEND_DIR,
            },
            "webdav": {
                "cmd": [backend_python, "scripts/webdav_worker.py"],
                "cwd": BACKEND_DIR,
            },
        }

        # Critical processes — if these die, we shut everything down.
        # Worker crashes (monitoring, scheduler, webdav) are logged but tolerated.
        critical_processes = {"backend", "frontend"}

        for name, config in primary_commands.items():
            proc = start_process(name, config["cmd"], config["cwd"])  # type: ignore[arg-type]
            processes.append((name, proc))

        # Wait for backend to initialize DB before starting workers
        db_path = BACKEND_DIR / "baluhost.db"
        print("[info] Waiting for backend to initialize database...")
        for _ in range(40):  # up to ~4 seconds
            if db_path.exists() and db_path.stat().st_size > 0:
                break
            time.sleep(0.1)
        else:
            print("[warning] DB not detected after timeout — starting workers anyway")
        time.sleep(0.5)  # extra margin for schema creation to finish

        for name, config in worker_commands.items():
            proc = start_process(name, config["cmd"], config["cwd"])  # type: ignore[arg-type]
            processes.append((name, proc))

        while True:
            loop_break = False
            for name, proc in processes:
                retcode = proc.poll()
                if retcode is not None and name not in exit_codes:
                    exit_codes[name] = retcode
                    if name in critical_processes:
                        print(f"[info] {name} exited with code {retcode}")
                        loop_break = True
                        break
                    else:
                        print(f"[warning] {name} worker exited with code {retcode} (non-critical, continuing)")
            if loop_break:
                break
            time.sleep(0.5)
        return max(exit_codes.values()) if exit_codes else 0
    except FileNotFoundError as exc:
        print(f"[error] {exc}")
        return 1
    except KeyboardInterrupt:
        print("\n[info] Ctrl+C received, shutting down...")
        return max(exit_codes.values()) if exit_codes else 0
    finally:
        terminate_processes(processes)


if __name__ == "__main__":
    raise SystemExit(main())
