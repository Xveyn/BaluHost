# Dev-Server standardmäßig nur auf Loopback (#908) — Implementierungsplan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Vite, Dev-Backend und Dev-WebDAV lauschen ohne Zutun nur auf Loopback; `python start_dev.py --lan` öffnet alle drei ins Netz.

**Architecture:** WebDAV bekommt eine Einstellung `webdav_host` (Voreinstellung `0.0.0.0`, Produktion unverändert). `start_dev.py` bestimmt aus dem Schalter `--lan` die drei Bind-Adressen, übergibt sie dem Uvicorn-Aufruf und setzt `VITE_DEV_HOST`/`WEBDAV_HOST` für die Kindprozesse. `vite.config.ts` liest `VITE_DEV_HOST`, Voreinstellung `localhost`.

**Tech Stack:** Python 3.13 (Launcher, Backend, pytest), pydantic-settings, Vite (TypeScript-Konfiguration), PowerShell-Skripte (nur Textänderungen).

**Spec:** `docs/superpowers/specs/2026-12-24-dev-server-loopback-design.md`

## Global Constraints

- Bind-Adressen ohne `--lan`: Backend `127.0.0.1`, Vite `localhost`, WebDAV `127.0.0.1`. Mit `--lan`: alle drei `0.0.0.0`.
- `start_dev.py` **überschreibt** `VITE_DEV_HOST` und `WEBDAV_HOST` in `os.environ` (kein `setdefault`).
- `webdav_host: str = "0.0.0.0"` in `Settings`, Umgebungsvariable `WEBDAV_HOST` (Settings ohne Präfix). Produktion und `baluhost-backend.service` bleiben unberührt.
- Vite: `host: process.env.VITE_DEV_HOST || 'localhost'`. Der Proxy-Default `http://localhost:8000` bleibt.
- Ausgaben von `start_dev.py` auf Englisch wie die bestehenden `[info]`-Zeilen.
- Tests auf BaluNode nur in der Sandbox, aus `backend/` des Worktrees: `bwrap --dev-bind / / --tmpfs /dev/shm --unshare-pid --proc /proc --die-with-parent --chdir "$PWD" -- /home/sven/projects/BaluHost/backend/.venv/bin/python -m pytest -q -o addopts= -p no:cacheprovider <Pfade>`. Ruff vor jedem Commit: `cd backend && /home/sven/projects/BaluHost/backend/.venv/bin/python -m ruff check .`. Kein `sudo`.
- `start_dev.py` als Ganzes wird auf BaluNode **nicht** gestartet: Ports 8000/8080 gehören der Produktion (#680).
- Auf BaluNode **nie** einen Dev-Server auf `0.0.0.0` starten, auch nicht zur Prüfung: Vite 7.3.7 ist verwundbar, solange #904 offen ist (GHSA-p4f5-76q4-ffq7).
- Commit-Nachrichten auf Deutsch, Conventional Commits, Abschluss `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **Vergessenes `export VITE_DEV_HOST=0.0.0.0` oder `WEBDAV_HOST=0.0.0.0`**, dann `start_dev.py` ohne `--lan` — muss auf Loopback landen. Tests: `test_stale_exports_do_not_expose`, `test_main_wires_hosts_into_backend_and_env` (Task 2).
2. **`DEV_FAST=1`** baut einen anderen Uvicorn-Aufruf (Workers statt `--reload`) — muss denselben Host bekommen. Test: `test_fast_mode_uses_the_same_host` (Task 2).
3. **`DEV_USE_HTTPS=true` ohne `--lan`** — auch mit `https` keine „Network:“-Zeile. Test: `test_no_network_line_without_lan` deckt beide Schemata ab (Task 2).
4. **`localhost` löst auf `::1` auf, Backend lauscht nur auf `127.0.0.1`** — der Vite-Proxy muss trotzdem durchkommen. Handprüfung mit Attrappe in Task 3, Schritt 4.
5. **Vite mit `localhost` und ein Client, der `http://localhost:5173` aufruft** (Playwright, Tauri) — muss antworten. Handprüfung in Task 3, Schritt 3; Mock-E2E in CI prüft es mit.

---

### Task 1: WebDAV-Bind-Adresse als Einstellung

**Files:**
- Modify: `backend/app/core/config.py:202-206` (Block „WebDAV configuration“)
- Modify: `backend/app/services/webdav_service.py:136-139` (`bind_addr`), `:162-165` (Log-Zeile „WebDAV server started“)
- Modify: `backend/app/api/routes/webdav.py:62`, `:90` (`connection_url`)
- Modify: `docs/network/WEBDAV_NETWORK_DRIVE.de.md:30-35`, `docs/network/WEBDAV_NETWORK_DRIVE.en.md:30-35` (Variablentabelle)
- Create: `backend/tests/services/test_webdav_bind_host.py`

**Interfaces:**
- Produces: `settings.webdav_host: str` (Voreinstellung `"0.0.0.0"`, Umgebungsvariable `WEBDAV_HOST`); `WebdavWorker.start()` übergibt `bind_addr=(settings.webdav_host, settings.webdav_port)`.
- Produces: `webdav_display_host(bind_host: str, local_ip: str) -> str` in `backend/app/services/webdav_service.py` — `local_ip` bei `"0.0.0.0"` oder `"::"`, sonst `bind_host`.

- [ ] **Step 1: Write the failing tests**

```python
def test_default_webdav_host_is_all_interfaces():
    # Feld-Default statt Settings(): unabhängig von .env und WEBDAV_HOST der Umgebung
    assert Settings.model_fields["webdav_host"].default == "0.0.0.0"

def test_worker_binds_to_configured_host(monkeypatch):
    # monkeypatch settings.webdav_host = "127.0.0.1", settings.webdav_port = 18080,
    # settings.webdav_ssl_enabled = False; patch app.services.webdav_service.wsgi.Server
    # (MagicMock), app.compat.webdav_asgi.create_webdav_standalone_app and
    # WebdavWorker._update_state; then WebdavWorker().start()
    assert server_cls.call_args.kwargs["bind_addr"] == ("127.0.0.1", 18080)

@pytest.mark.parametrize("bind_host", ["0.0.0.0", "::"])
def test_display_host_is_lan_ip_when_bound_everywhere(bind_host):
    assert webdav_display_host(bind_host, "192.168.1.5") == "192.168.1.5"

def test_display_host_is_bind_host_on_loopback():
    assert webdav_display_host("127.0.0.1", "192.168.1.5") == "127.0.0.1"
```

- [ ] **Step 2: Run tests to verify they fail**

Run (aus `backend/`, Sandbox siehe Global Constraints): `… -m pytest -q -o addopts= -p no:cacheprovider tests/services/test_webdav_bind_host.py`
Expected: FAIL — Import von `webdav_display_host` scheitert (`ImportError`); nach dessen Stub scheitern die Tests am fehlenden Feld `webdav_host` (`KeyError` bzw. Fehler beim Setzen) — beides aus dem richtigen Grund.

- [ ] **Step 3: Add `webdav_host: str = "0.0.0.0"` to `Settings`, bind to it in `WebdavWorker.start()`, implement `webdav_display_host` and use it in the worker log and both `connection_url`s**

Kommentar an der Einstellung: Dev-Launcher setzt `WEBDAV_HOST=127.0.0.1`, außer mit `--lan` (#908). In der Route: `webdav_display_host(settings.webdav_host, _get_local_ip())`.

- [ ] **Step 4: Run tests to verify they pass**

Run: wie Step 2, dazu `tests/test_webdav_provider_isolation.py` und alle Tests, deren Dateiname `webdav` enthält
Expected: PASS

- [ ] **Step 5: Doku, ruff, commit**

Tabellenzeile in beiden Sprachen: `WEBDAV_HOST` | `0.0.0.0` | Bind-Adresse; `start_dev.py` setzt `127.0.0.1`, außer mit `--lan`.

```bash
git add backend/app/core/config.py backend/app/services/webdav_service.py backend/app/api/routes/webdav.py backend/tests/services/test_webdav_bind_host.py docs/network/WEBDAV_NETWORK_DRIVE.de.md docs/network/WEBDAV_NETWORK_DRIVE.en.md
git commit -m "fix(webdav): Bind-Adresse als Einstellung webdav_host (#908)"
```

---

### Task 2: Schalter `--lan` in `start_dev.py`

**Files:**
- Modify: `start_dev.py` (Docstring Z. 1-10, neue Hilfsfunktionen vor `main()`, `main()` Z. 290 und Z. 338-377)
- Create: `backend/tests/test_start_dev_network.py` (Lade-Muster `_load_start_dev()` aus `backend/tests/test_start_dev_setup_env.py` übernehmen)
- Modify: `.claude/rules/development.md` (Abschnitt „Dev Mode“, „Common Issues & Solutions“)
- Modify: `docs/network/WEBDAV_NETWORK_DRIVE.de.md:40-46`, `docs/network/WEBDAV_NETWORK_DRIVE.en.md:40-46` (Abschnitt Entwicklung/Development)

**Interfaces:**
- Consumes: `WEBDAV_HOST` wirkt über `settings.webdav_host` (Task 1).
- Produces (alle in `start_dev.py`):
  - `class DevHosts(NamedTuple): backend: str; vite: str; webdav: str`
  - `resolve_dev_hosts(lan: bool) -> DevHosts`
  - `_configure_network_env(hosts: DevHosts, environ: Optional[MutableMapping[str, str]] = None) -> None` — setzt `VITE_DEV_HOST=hosts.vite`, `WEBDAV_HOST=hosts.webdav`, überschreibt vorhandene Werte; `environ=None` heißt `os.environ` (Muster `_configure_setup_env`).
  - `_backend_command(backend_python: str, host: str, fast_mode: bool) -> List[str]` — heutige zwei Varianten (Z. 352-363), Host statt fest `0.0.0.0`.
  - `_backend_url_lines(scheme: str, local_ip: str, lan: bool) -> List[str]` — `[info] - Local: {scheme}://localhost:8000`, mit `lan` zusätzlich `[info] - Network: {scheme}://{local_ip}:8000`.

- [ ] **Step 1: Write the failing tests**

```python
def test_default_is_loopback():
    assert sd.resolve_dev_hosts(False) == sd.DevHosts("127.0.0.1", "localhost", "127.0.0.1")

def test_lan_opens_all_three():
    assert sd.resolve_dev_hosts(True) == sd.DevHosts("0.0.0.0", "0.0.0.0", "0.0.0.0")

def test_env_carries_hosts_to_children():
    env = {}; sd._configure_network_env(sd.resolve_dev_hosts(True), env)
    assert env == {"VITE_DEV_HOST": "0.0.0.0", "WEBDAV_HOST": "0.0.0.0"}

def test_stale_exports_do_not_expose():
    env = {"VITE_DEV_HOST": "0.0.0.0", "WEBDAV_HOST": "0.0.0.0"}
    sd._configure_network_env(sd.resolve_dev_hosts(False), env)
    assert env == {"VITE_DEV_HOST": "localhost", "WEBDAV_HOST": "127.0.0.1"}

def test_backend_command_uses_host():            # fast_mode=False
    cmd = sd._backend_command("py", "127.0.0.1", False)
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1" and "--reload" in cmd

def test_fast_mode_uses_the_same_host():
    cmd = sd._backend_command("py", "127.0.0.1", True)
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1" and "--workers" in cmd

@pytest.mark.parametrize("scheme", ["http", "https"])
def test_no_network_line_without_lan(scheme):
    lines = sd._backend_url_lines(scheme, "192.168.1.5", False)
    assert lines == [f"[info] - Local: {scheme}://localhost:8000"]

def test_network_line_with_lan():
    assert "[info] - Network: http://192.168.1.5:8000" in sd._backend_url_lines("http", "192.168.1.5", True)

@pytest.mark.parametrize("argv, backend_host, vite_host", [
    (["start_dev.py"], "127.0.0.1", "localhost"),
    (["start_dev.py", "--lan"], "0.0.0.0", "0.0.0.0"),
])
def test_main_wires_hosts_into_backend_and_env(monkeypatch, argv, backend_host, vite_host):
    # Verdrahtung in main(), nicht nur die Helfer. monkeypatch.setenv/delenv für
    # NAS_MODE, NAS_QUOTA_BYTES, SKIP_SETUP, BALUHOST_LOCAL_LOOPBACK_FALLBACK,
    # VITE_DEV_HOST, WEBDAV_HOST, DEV_USE_HTTPS, DEV_FAST (main() schreibt in
    # os.environ). sys.argv = argv. Patchen: resolve_backend_python,
    # resolve_npm_binary, terminate_owned_processes, _print_dev_banner,
    # terminate_processes, time.sleep, socket.socket (nur mit --lan genutzt) und
    # start_process -> Fake mit poll() == 0, das die cmd-Listen sammelt.
    assert sd.main() == 0
    backend_cmd = started["backend"]
    assert backend_cmd[backend_cmd.index("--host") + 1] == backend_host
    assert os.environ["VITE_DEV_HOST"] == vite_host
    assert os.environ["WEBDAV_HOST"] == backend_host
```

- [ ] **Step 2: Run tests to verify they fail**

Run (aus `backend/`): `… -m pytest -q -o addopts= -p no:cacheprovider tests/test_start_dev_network.py`
Expected: FAIL — `AttributeError: module 'start_dev' has no attribute 'resolve_dev_hosts'`

- [ ] **Step 3: Implement the helpers and wire them into `main()`**

`lan = "--lan" in sys.argv` neben `setup_mode`; `_configure_network_env(...)` vor dem Start der Kindprozesse. Die lokale IP nur mit `--lan` ermitteln. Mit `--lan` nach den URL-Zeilen zwei Zeilen:
`[warning] --lan: backend, Vite and WebDAV are reachable from the whole network (dev seed accounts!)`
`[warning] Requests through the Vite proxy arrive from 127.0.0.1 and count as the local channel.`
Docstring-Zeile: `python start_dev.py --lan     Expose backend, Vite and WebDAV to the network (phone, other devices)`.

- [ ] **Step 4: Run tests to verify they pass**

Run: wie Step 2, dazu `tests/test_start_dev_setup_env.py tests/test_dev_process_cleanup.py`
Expected: PASS

- [ ] **Step 5: Dokumentieren in `.claude/rules/development.md`**

Unter „Dev Mode“: ein Punkt, dass Backend (`127.0.0.1:8000`), Vite (`localhost:5173`) und WebDAV (`127.0.0.1:8080`) nur lokal lauschen (#908), `python start_dev.py --lan` alle drei öffnet (Handy/BaluApp, anderes Gerät) und ein alleinstehendes `npm run dev` per `VITE_DEV_HOST=0.0.0.0` freigegeben wird. Dazu: Ein von Hand gestarteter `scripts/webdav_worker.py` bindet weiter `0.0.0.0`, wenn `WEBDAV_HOST` nicht gesetzt ist; mit `--lan` gelten Anfragen über den Vite-Proxy als Kanal „local“. Unter „Common Issues“: „**Phone or another device can't reach the dev server**: start with `python start_dev.py --lan`“. In `WEBDAV_NETWORK_DRIVE.{de,en}.md`, Abschnitt Entwicklung: `python start_dev.py` erreicht man nur lokal, für ein anderes Gerät `python start_dev.py --lan`.

- [ ] **Step 6: Ruff, commit**

```bash
git add start_dev.py backend/tests/test_start_dev_network.py .claude/rules/development.md docs/network/WEBDAV_NETWORK_DRIVE.de.md docs/network/WEBDAV_NETWORK_DRIVE.en.md
git commit -m "fix(dev): start_dev.py lauscht nur lokal, --lan öffnet ins Netz (#908)"
```

---

### Task 3: Vite liest `VITE_DEV_HOST`

**Files:**
- Modify: `client/vite.config.ts:97-98`
- Modify: `client/README.md` (Abschnitt „Start Development Server“, nach „App runs at …“)

**Interfaces:**
- Consumes: `VITE_DEV_HOST` aus der Umgebung (gesetzt von Task 2 oder von Hand).

- [ ] **Step 1: `host: process.env.VITE_DEV_HOST || 'localhost'`**

Kommentar statt „Expose to network“: nur lokal; `VITE_DEV_HOST=0.0.0.0` oder `python start_dev.py --lan` öffnet ins Netz (#908). `allowedHosts` bleibt.

- [ ] **Step 2: Abhängigkeiten im Worktree verfügbar machen**

Run: `ln -s /home/sven/projects/BaluHost/client/node_modules client/node_modules` (ignoriert von git; vor dem Commit prüfen, dass `git status` ihn nicht zeigt).

- [ ] **Step 3: Handprüfung der Bind-Adresse**

**Auf BaluNode nie `VITE_DEV_HOST=0.0.0.0`** — Vite 7.3.7 ist verwundbar, solange #904 offen ist, und der Proxy zeigte auf die Produktion. `127.0.0.2` beweist, dass die Variable gelesen wird, ohne freizugeben.

Run (aus `client/`): `npx vite --port 5199 --strictPort &`, dann `ss -ltn '( sport = :5199 )'` und `curl -s -o /dev/null -w '%{http_code}\n' http://localhost:5199/`; Prozess beenden. Danach dasselbe mit `VITE_DEV_HOST=127.0.0.2` und `curl … http://127.0.0.2:5199/`.
Expected: ohne Variable nur `[::1]:5199` oder `127.0.0.1:5199`, mit Variable `127.0.0.2:5199`; kein `0.0.0.0`/`*`; `curl` jeweils `200`.

- [ ] **Step 4: Handprüfung des Proxys gegen ein Backend nur auf `127.0.0.1`**

Run: `python3 -m http.server 8099 --bind 127.0.0.1 &` in einem leeren Scratch-Verzeichnis, Vite mit `VITE_DEV_API_TARGET=http://localhost:8099` auf Port 5199 starten, `curl -s -o /dev/null -w '%{http_code}\n' http://localhost:5199/api/x`; beide Prozesse beenden.
Expected: `404` von der Attrappe (nicht `502`/`ECONNREFUSED` im Vite-Log).

- [ ] **Step 5: Build**

Run (aus `client/`): `npm run build`
Expected: erfolgreich, keine Typfehler in `vite.config.ts`.

- [ ] **Step 6: `client/README.md` ergänzen, commit**

Nach „App runs at `http://localhost:5173`“: nur auf diesem Rechner; von einem anderen Gerät `VITE_DEV_HOST=0.0.0.0 npm run dev`, den ganzen Stack mit `python start_dev.py --lan`; `VITE_DEV_HOST` wirkt nur als echte Umgebungsvariable, nicht aus `client/.env*`; der Dev-Server ist für das Netz nicht gehärtet (#908).

```bash
git add client/vite.config.ts client/README.md
git commit -m "fix(client): Vite-Dev-Server lauscht nur lokal, VITE_DEV_HOST öffnet (#908)"
```

---

### Task 4: Windows-Skripte auf `--lan` umstellen

**Files:**
- Modify: `scripts/start_network.ps1:122,127` — `python start_dev.py --lan`
- Modify: `scripts/install_windows_service.ps1:78` — `& $nssmPath install $serviceName $pythonExe $startScript --lan`
- Modify: `scripts/diagnose.ps1:22,27,176` — „Loesung: python start_dev.py --lan starten“ statt „Server muss auf 0.0.0.0 binden“; Startbefehle mit `--lan`
- Modify: `scripts/heimnetz_fix.ps1:138,141` — Startbefehle mit `--lan`
- Modify: `scripts/configure_firewall.ps1:134` — `Run: python start_dev.py --lan`

**Interfaces:**
- Consumes: Schalter `--lan` (Task 2).

- [ ] **Step 1: Texte und Aufrufe ändern** (nur die genannten Zeilen, keine weiteren Umbauten)

- [ ] **Step 2: Prüfen, dass kein Startbefehl ohne `--lan` übrig ist**

Run (Python statt grep, Hook): alle `scripts/*.ps1` nach `start_dev.py` durchsuchen, Zeilen ohne `--lan` ausgeben.
Expected: nur `mount-dev-storage.ps1:34` (startet lokal, braucht kein Netz) und Kommentare.

- [ ] **Step 3: Commit**

```bash
git add scripts/start_network.ps1 scripts/install_windows_service.ps1 scripts/diagnose.ps1 scripts/heimnetz_fix.ps1 scripts/configure_firewall.ps1
git commit -m "chore(scripts): Windows-Heimnetz-Skripte starten start_dev.py --lan (#908)"
```

---

### Abschluss

- [ ] Volle Backend-Suite in der Sandbox (`-n 6 --no-cov`); einzig erwartete Fehlalarme im Worktree: `tests/plugins/sandbox/test_phase4_e2e.py` (`AF_UNIX path too long`).
- [ ] Symlink `client/node_modules` entfernen (`rm client/node_modules`, nur der Link).
- [ ] PR gegen `main`, Text mit „Closes #908“, Spec und Plan verlinken.
- [ ] Vor dem Merge **Mock-E2E grün** (`playwright-e2e.yml`, `mock-e2e`): einziger automatischer Beleg für Playwright gegen `localhost`, kein Pflicht-Check, eigene `ci-tests`-Freigabe.
