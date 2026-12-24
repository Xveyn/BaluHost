"""write_status() in run-update.sh must always produce valid JSON (#900)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
RUN_UPDATE = REPO / "deploy" / "update" / "run-update.sh"

def _bash_with_python3() -> bool:
    bash = shutil.which("bash")
    if bash is None:
        return False
    try:
        result = subprocess.run(
            [bash, "-c", "command -v python3"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


pytestmark = pytest.mark.skipif(
    not _bash_with_python3(), reason="bash with python3 is required"
)

NASTY = 'say "hi" \\ back\nslash and newline'


def _write_status_source() -> str:
    text = RUN_UPDATE.read_text(encoding="utf-8")
    match = re.search(r"^write_status\(\) \{\n.*?^\}$", text, re.S | re.M)
    assert match, "write_status() not found in run-update.sh"
    return match.group(0)


def _run_write_status(tmp_path: Path, *args: str) -> dict:
    status_file = tmp_path / "status.json"
    env = {
        **os.environ,
        "UPDATE_ID": "7",
        "STATUS_FILE": str(status_file),
        "FROM_VERSION": "1.0.0",
        "TO_VERSION": "1.1.0",
        "FROM_COMMIT": "aaa111",
        "TO_COMMIT": "bbb222",
        "STARTED_AT": "2026-12-24T10:00:00+00:00",
    }
    script = _write_status_source() + '\nwrite_status "$@"\n'
    subprocess.run(
        ["bash", "-c", script, "bash", *args], env=env, check=True
    )
    return json.loads(status_file.read_text(encoding="utf-8"))


def test_write_status_plain_values(tmp_path):
    data = _run_write_status(tmp_path, "running", "40", "Building frontend")
    assert data["update_id"] == 7
    assert data["status"] == "running"
    assert data["progress_percent"] == 40
    assert data["current_step"] == "Building frontend"
    assert data["completed_at"] is None
    assert data["error_message"] is None
    assert data["rollback_commit"] is None


def test_write_status_special_characters_survive(tmp_path):
    data = _run_write_status(
        tmp_path,
        "failed",
        "55",
        NASTY,
        NASTY,
        "ccc333",
        "2026-12-24T10:05:00+00:00",
    )
    assert data["current_step"] == NASTY
    assert data["error_message"] == NASTY
    assert data["rollback_commit"] == "ccc333"
    assert data["completed_at"] == "2026-12-24T10:05:00+00:00"


def test_write_status_special_characters_in_versions(tmp_path):
    status_file = tmp_path / "status.json"
    env = {
        **os.environ,
        "UPDATE_ID": "7",
        "STATUS_FILE": str(status_file),
        "FROM_VERSION": NASTY,
        "TO_VERSION": NASTY,
        "FROM_COMMIT": "aaa111",
        "TO_COMMIT": "bbb222",
        "STARTED_AT": "2026-12-24T10:00:00+00:00",
    }
    script = _write_status_source() + '\nwrite_status running 10 step\n'
    subprocess.run(["bash", "-c", script], env=env, check=True)
    data = json.loads(status_file.read_text(encoding="utf-8"))
    assert data["from_version"] == NASTY
    assert data["to_version"] == NASTY