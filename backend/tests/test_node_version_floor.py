"""Eine Node.js-Untergrenze fuer CI, Deploy und Installer.

Bis Dezember 2026 liefen CI (``node:20-slim``) und Box (Debians ``nodejs``
20.19.2) zufaellig im Gleichschritt. i18next 27 und react-i18next 18 verlangen
Node >= 22, Debian 13 liefert aber nur 20. Ohne gemeinsame Untergrenze haette
die CI auf 22 gruen gemeldet, was der Deploy auf der Box mit 20 baut -- oder
umgekehrt.

Die Quelle der Wahrheit ist ``engines.node`` in ``client/package.json``. Alle
anderen Stellen muessen dazu passen:

- ``ci-deploy.sh`` (``MIN_NODE_MAJOR``) bricht in den Pre-Deploy-Checks ab,
  also vor Backup, Git-Update und Migration. Ein spaeterer Abbruch im
  Frontend-Build haette keinen Rollback: das Skript hat keinen ERR-Trap.
- ``deploy/install/lib/common.sh`` (``BALUHOST_MIN_NODE_MAJOR``) fuer Modul 02
  (Installation) und Modul 09 (Frontend-Build, auch vom Self-Update benutzt).
- die CI-Images und ``node-version``-Angaben der Workflows.

Modul 02 installiert ``nodejs``/``npm`` nicht mehr aus Debian: NodeSources
``nodejs`` hat ``Conflicts: npm``, ein erneuter Installer-Lauf haette apt also
Node 22 gegen Debians 20 zuruecktauschen lassen koennen.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PACKAGE_JSON = REPO / "client" / "package.json"
CI_DEPLOY = REPO / "deploy" / "scripts" / "ci-deploy.sh"
COMMON_SH = REPO / "deploy" / "install" / "lib" / "common.sh"
MODULE_02 = REPO / "deploy" / "install" / "modules" / "02-system-packages.sh"
MODULE_09 = REPO / "deploy" / "install" / "modules" / "09-frontend-build.sh"
RUN_UPDATE = REPO / "deploy" / "update" / "run-update.sh"
WORKFLOWS = REPO / ".github" / "workflows"
BOOTSTRAP_RUNNER = REPO / "scripts" / "bootstrap-ci-runner.sh"

BASH = shutil.which("bash")


def _floor() -> int:
    engines = json.loads(PACKAGE_JSON.read_text(encoding="utf-8")).get("engines", {})
    m = re.fullmatch(r">=\s*(\d+)", engines.get("node", ""))
    assert m, f'client/package.json braucht "engines": {{"node": ">=NN"}}, hat {engines!r}'
    return int(m.group(1))


def _constant(path: Path, name: str) -> int:
    m = re.search(rf"^{name}=(\d+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
    assert m, f"{path.name} definiert {name} nicht"
    return int(m.group(1))


# ─── Eine Zahl, ueberall dieselbe ────────────────────────────────────


def test_die_untergrenze_ist_mindestens_22():
    """22 ist der Grund fuer diese Datei (i18next 27). Wer sie senkt, sollte
    wissen, dass er damit diese Abhaengigkeiten ausschliesst."""
    assert _floor() >= 22


def test_ci_deploy_prueft_dieselbe_untergrenze():
    assert _constant(CI_DEPLOY, "MIN_NODE_MAJOR") == _floor()


def test_installer_prueft_dieselbe_untergrenze():
    assert _constant(COMMON_SH, "BALUHOST_MIN_NODE_MAJOR") == _floor()


def test_ci_images_und_setup_node_passen_zur_untergrenze():
    """CI und Box im Gleichschritt: jede Node-Angabe in Workflows und im
    Runner-Bootstrap nennt genau die Untergrenze."""
    floor = _floor()
    funde = []
    for path in [*sorted(WORKFLOWS.glob("*.yml")), BOOTSTRAP_RUNNER]:
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"node:(\d+)-slim", text):
            funde.append((path.name, "image", int(m.group(1))))
        for m in re.finditer(r"node-version:\s*['\"]?(\d+)", text):
            funde.append((path.name, "node-version", int(m.group(1))))
    # Schutz gegen einen vakuum-gruenen Test: ohne Fundstellen hiesse gruen nichts.
    assert any(art == "image" for _, art, _ in funde)
    assert any(art == "node-version" for _, art, _ in funde)
    abweichend = [f for f in funde if f[2] != floor]
    assert not abweichend, f"Node-Version weicht von engines (>={floor}) ab: {abweichend}"


# ─── Verhalten: ci-deploy.sh ─────────────────────────────────────────


def _fake_node(tmp_path: Path, version: str | None) -> Path:
    """Ein bin-Verzeichnis, dessen `node --version` die gegebene Version
    meldet -- oder gar kein node, wenn version None ist."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if version is not None:
        node = bin_dir / "node"
        node.write_text(f"#!/bin/sh\necho {version}\n", encoding="utf-8")
        node.chmod(0o755)
    return bin_dir


def _function_source(path: Path, name: str) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, z in enumerate(lines) if z.startswith(f"{name}() {{"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("}"))
    return "\n".join(lines[start:end + 1])


def _run_ci_deploy_check(tmp_path: Path, version: str | None) -> subprocess.CompletedProcess:
    if BASH is None:
        pytest.skip("bash nicht verfuegbar")
    bin_dir = _fake_node(tmp_path, version)
    harness = "\n".join([
        "set -euo pipefail",
        'log_info()  { echo "[INFO] $*"; }',
        'log_error() { echo "[ERROR] $*"; }',
        f"MIN_NODE_MAJOR={_constant(CI_DEPLOY, 'MIN_NODE_MAJOR')}",
        _function_source(CI_DEPLOY, "check_node_version"),
        "check_node_version",
        'echo "DEPLOY-CONTINUES"',
    ])
    # PATH nur mit dem Fake: das echte /usr/bin/node der Box darf nicht
    # durchscheinen. Die Funktion braucht ausser node nur Builtins.
    return subprocess.run(
        [BASH, "-c", harness], capture_output=True, text=True, encoding="utf-8",
        env={"PATH": bin_dir.as_posix()}, timeout=30,
    )


def test_ci_deploy_bricht_mit_node_20_ab(tmp_path):
    result = _run_ci_deploy_check(tmp_path, "v20.19.2")
    assert result.returncode != 0
    assert "DEPLOY-CONTINUES" not in result.stdout
    assert "v20.19.2" in result.stdout, "die Meldung nennt die gefundene Version"


def test_ci_deploy_nennt_den_weg_zur_neuen_version(tmp_path):
    """Debian 13 hat kein Node 22; die Meldung muss sagen, woher es kommt."""
    floor = _constant(CI_DEPLOY, "MIN_NODE_MAJOR")
    result = _run_ci_deploy_check(tmp_path, "v20.19.2")
    assert f"https://deb.nodesource.com/node_{floor}.x" in result.stdout
    assert "DEPLOYMENT" in result.stdout, "Verweis auf die ausfuehrliche Doku"


def test_ci_deploy_bricht_ohne_node_ab(tmp_path):
    result = _run_ci_deploy_check(tmp_path, None)
    assert result.returncode != 0
    assert "DEPLOY-CONTINUES" not in result.stdout


@pytest.mark.parametrize("version", ["v22.0.0", "v22.12.0", "v24.1.0"])
def test_ci_deploy_laeuft_mit_ausreichendem_node_weiter(tmp_path, version):
    result = _run_ci_deploy_check(tmp_path, version)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEPLOY-CONTINUES" in result.stdout


def test_ci_deploy_prueft_vor_backup_und_git_update():
    """Ein Abbruch im Frontend-Build kaeme nach der Migration und ohne
    Rollback. Der Check gehoert in die Pre-Deploy-Checks."""
    text = CI_DEPLOY.read_text(encoding="utf-8")
    pre = text.index('log_step "Pre-Deploy Checks"')
    backup = text.index('log_step "Database Backup"')
    aufruf = text.index("\ncheck_node_version\n")
    assert pre < aufruf < backup


# ─── Verhalten: Installer (lib/common.sh) ────────────────────────────


def _run_installer_check(tmp_path: Path, version: str | None) -> subprocess.CompletedProcess:
    if BASH is None:
        pytest.skip("bash nicht verfuegbar")
    bin_dir = _fake_node(tmp_path, version)
    harness = "\n".join([
        f'source "{COMMON_SH.as_posix()}"',
        "if require_node_version; then echo CHECK-OK; else echo CHECK-FAILED; fi",
    ])
    return subprocess.run(
        [BASH, "-c", harness], capture_output=True, text=True, encoding="utf-8",
        env={"PATH": bin_dir.as_posix()}, timeout=30,
    )


def test_installer_lehnt_node_20_mit_anleitung_ab(tmp_path):
    floor = _constant(COMMON_SH, "BALUHOST_MIN_NODE_MAJOR")
    result = _run_installer_check(tmp_path, "v20.19.2")
    assert "CHECK-FAILED" in result.stdout
    assert "v20.19.2" in result.stderr
    assert f"https://deb.nodesource.com/node_{floor}.x" in result.stderr
    assert "nodesource-repo.gpg.key" in result.stderr


def test_installer_lehnt_fehlendes_node_ab(tmp_path):
    result = _run_installer_check(tmp_path, None)
    assert "CHECK-FAILED" in result.stdout


@pytest.mark.parametrize("version", ["v22.0.0", "v24.1.0"])
def test_installer_akzeptiert_ausreichendes_node(tmp_path, version):
    result = _run_installer_check(tmp_path, version)
    assert "CHECK-OK" in result.stdout, result.stderr


def test_modul_02_installiert_node_nicht_aus_debian():
    """Debians nodejs ist 20, und sein npm-Paket kollidiert mit NodeSources
    nodejs (Conflicts: npm)."""
    text = MODULE_02.read_text(encoding="utf-8")
    m = re.search(r"^PACKAGES=\((.*?)^\)", text, re.MULTILINE | re.DOTALL)
    assert m, "PACKAGES-Liste in Modul 02 nicht gefunden"
    pakete = {z.strip() for z in m.group(1).splitlines() if z.strip() and not z.strip().startswith("#")}
    assert "git" in pakete, "Schutz gegen eine falsch geparste Liste"
    assert not pakete & {"nodejs", "npm"}


@pytest.mark.parametrize("modul", [MODULE_02, MODULE_09], ids=lambda p: p.name)
def test_installer_module_pruefen_die_node_version(modul):
    assert "require_node_version" in modul.read_text(encoding="utf-8")


def test_self_update_prueft_vor_dem_checkout():
    """Das Self-Update ruft Modul 09 erst nach Modul 08 (Migration) auf, und
    sein on_error rollt nur den Code zurueck (git checkout), nicht das Schema.
    Der Check muss deshalb vor jeder Aenderung laufen."""
    text = RUN_UPDATE.read_text(encoding="utf-8")
    aufruf = text.index("require_node_version")
    assert aufruf < text.index("git -C \"$INSTALL_DIR\" fetch")
    assert aufruf < text.index('run_module "05"')
