# Dev-Server standardmäßig nur auf Loopback (#908)

Issue: #908. Verwandt, bewusst **nicht** Teil dieser Arbeit: #680 (Backend-Port
in `start_dev.py` fest auf 8000).

## Warum

Die Dev-Dienste sind heute ohne Zutun im ganzen Netz erreichbar: Vite
(`client/vite.config.ts:98`, `host: '0.0.0.0'`), das Backend aus `start_dev.py`
(`--host 0.0.0.0`, Z. 355/362) und der WebDAV-Worker, den `start_dev.py`
mitstartet (`backend/app/services/webdav_service.py:138`, fest `0.0.0.0`). Ein
Dev-Server ist dafür nicht gehärtet, im Dev-Modus gibt es Seed-Konten mit
dokumentierten Passwörtern. GHSA-p4f5-76q4-ffq7 (Vite < 7.3.8, RCE per
HTTP-Anfrage) traf genau solche freigegebenen Dev-Server. Die Lücke selbst
schließt #904 (Vite 7.3.7 → 7.3.8), Stand 2026-12-24 noch **offen**: Bis zum
Merge ist jedes freigegebene Vite aus diesem Repo verwundbar. Die Voreinstellung
würde uns bei der nächsten Lücke wieder treffen. Auf BaluNode wiegt das
doppelt: Ein Dev-Server dort stünde neben der Produktion im Heimnetz.

`0.0.0.0` kam am 2025-12-09 mit der QR-Kopplung der Handy-App ins Projekt
(`9c5de099`): Das Handy musste den Dev-Server erreichen. Diesen Fall muss die
Freigabe weiter abdecken.

## Ziele

- Ohne Schalter lauschen Vite, Dev-Backend und Dev-WebDAV nur auf Loopback.
- **Ein Schalter** öffnet alle drei zugleich: `python start_dev.py --lan`.
- Ein alleinstehendes `npm run dev` lässt sich mit `VITE_DEV_HOST` freigeben
  (Muster wie `VITE_DEV_API_TARGET` in derselben Datei).
- Die Zeilen „Network: http://<ip>:…“ erscheinen nur mit `--lan`, dazu ein
  Warnhinweis, dass die Dev-Dienste im Netz stehen.

## Nicht-Ziele

- Produktion: `baluhost-backend.service` (`--host 0.0.0.0`) und WebDAV in
  Produktion bleiben, wie sie sind. Der neue WebDAV-Wert hat `0.0.0.0` als
  Voreinstellung.
- #680 (fester Port 8000), HTTPS im Dev-Modus, Löschen der alten
  Windows-Skripte.

## Anti-Ziele

- Playwright (`client/playwright.config.ts`, `http://localhost:5173`), Tauri
  (`devUrl`), der Vite-Proxy (`http://localhost:8000`) und die Mock-E2E in CI
  (Vite und Browser im selben Container) dürfen nicht brechen.
- Kein zweiter, versteckter Weg ins Netz: Ein noch exportiertes
  `VITE_DEV_HOST`/`WEBDAV_HOST` darf `start_dev.py` ohne `--lan` nicht
  unbemerkt freigeben.

## Ansätze

1. **Ein Schalter für alle Dev-Dienste** (gewählt): `--lan` setzt Backend,
   Vite und WebDAV auf `0.0.0.0`. Leicht zu merken; ein Handy-Test braucht
   ohnehin Vite und Backend zusammen. Nachteil: Wer nur WebDAV testen will,
   öffnet auch den Rest.
2. **Je Dienst eine Variable** (`VITE_DEV_HOST`, Backend-Host, WebDAV-Host):
   feiner, aber drei Schalter und mehr Doku. Verworfen.

Entscheidung: Ansatz 1, vom Besitzer am 2026-12-24 gewählt.

## Entwurf

- **`start_dev.py`:** neuer Schalter `--lan` (CLI wie `--setup`). Eine
  Hilfsfunktion bestimmt die Bind-Adressen aus dem Schalter: ohne `--lan`
  Backend `127.0.0.1`, Vite `localhost`, WebDAV `127.0.0.1`; mit `--lan` alle
  `0.0.0.0`. Eine zweite setzt daraus `VITE_DEV_HOST` und `WEBDAV_HOST` in die
  Umgebung der Kindprozesse. Banner: „Network:“-Zeilen und Warnung nur mit
  `--lan`.
- **`client/vite.config.ts`:** `host: process.env.VITE_DEV_HOST || 'localhost'`.
  `localhost` ist Vites eigene Voreinstellung und genau der Name, den
  Playwright, Tauri und der Proxy ansprechen.
- **WebDAV:** neue Einstellung `webdav_host: str = "0.0.0.0"` in
  `core/config.py` (Umgebungsvariable `WEBDAV_HOST`, die Settings haben kein
  Präfix), `webdav_service.py` bindet an sie statt an das feste `0.0.0.0`.
  Die angezeigte Verbindungsadresse (Worker-Log, `connection_url` in
  `api/routes/webdav.py`) folgt der Bind-Adresse: bei `0.0.0.0`/`::` wie heute
  die LAN-IP, sonst die Bind-Adresse selbst. Sonst zeigte die Oberfläche im
  Dev-Modus eine LAN-Adresse, unter der niemand lauscht. Das Backend erbt
  `WEBDAV_HOST` von `start_dev.py` wie der Worker.
- **Windows-Skripte:** `start_network.ps1` und `install_windows_service.ps1`
  starten `start_dev.py --lan`; die Hinweistexte in `diagnose.ps1`,
  `heimnetz_fix.ps1` und `configure_firewall.ps1` nennen `--lan` statt
  „muss auf 0.0.0.0 binden“. Mehr nicht.
- **Doku:** `.claude/rules/development.md` (Dev-Modus, „Handy erreicht den
  Dev-Server nicht“, von Hand gestarteter WebDAV-Worker bindet weiter
  `0.0.0.0`), `client/README.md` (Dev-Server, `VITE_DEV_HOST` nur als echte
  Umgebungsvariable, nicht aus `client/.env*`, weil die Config `process.env`
  liest) und `docs/network/WEBDAV_NETWORK_DRIVE.{de,en}.md` (Zeile
  `WEBDAV_HOST` in der Variablentabelle, `--lan` beim Dev-Start).

## Meine Entscheidungen (zur Prüfung)

- **`start_dev.py` überschreibt `VITE_DEV_HOST` und `WEBDAV_HOST`**, statt
  vorhandene Werte zu übernehmen (anders als `SKIP_SETUP`, das
  `setdefault` nutzt). Grund: Der Schalter soll die einzige Quelle sein, ein
  vergessenes `export` darf nicht freigeben (Anti-Ziel 2).
- **Backend `127.0.0.1` statt `localhost`:** Uvicorn bindet mit `--reload` über
  einen eigenen IPv4-Socket; `127.0.0.1` ist eindeutig. Der Vite-Proxy
  (`http://localhost:8000`) erreicht ihn, weil Node ab 20 bei `localhost` beide
  Adressfamilien probiert (Untergrenze ist Node 22).
- **WebDAV nur über `start_dev.py` eingeschränkt,** nicht abhängig vom
  `NAS_MODE`. Ein von Hand gestarteter Dev-Worker bindet weiter `0.0.0.0`, wie
  ein von Hand gestartetes Uvicorn mit `--host 0.0.0.0`. Eine Modusweiche wäre
  strenger, verändert aber das Verhalten von Setups, die den Dev-Modus als
  Heim-NAS nutzen, ohne dass sie `start_dev.py` aufrufen.

## Prüfung

- Tests für die Hilfsfunktionen in `start_dev.py` (Muster
  `backend/tests/test_start_dev_setup_env.py`), dazu ein Test, der `main()`
  mit gefälschten Prozessen durchläuft und prüft, dass Host und Umgebung
  wirklich ankommen. Tests dafür, dass `WebdavWorker.start()` an
  `settings.webdav_host` bindet und die angezeigte Adresse ihr folgt.
- Vite von Hand: ohne Variable und mit `VITE_DEV_HOST=127.0.0.2` starten,
  Adresse mit `ss -ltn` prüfen. **Auf BaluNode nie mit `0.0.0.0`:** das wäre
  genau der RCE-Fall, solange #904 offen ist, und der Proxy zeigte auf die
  Produktion. `127.0.0.2` beweist, dass die Variable gelesen wird, ohne
  freizugeben. `start_dev.py` als Ganzes läuft auf BaluNode nicht neben der
  Produktion (Ports 8000/8080, #680).
- Die Mock-E2E in CI ist der einzige automatische Beleg, dass Playwright gegen
  `localhost` weiter funktioniert. Sie ist kein Pflicht-Check, braucht eine
  eigene `ci-tests`-Freigabe und muss vor dem Merge grün sein.

## Bekannt, nicht Teil dieser Arbeit

Mit `--lan` erreichen Geräte im LAN das Backend über den Vite-Proxy als
`127.0.0.1`. `middleware/channel_marker.py:46-54` stuft sie dann als Kanal
„local“ ein, weil `start_dev.py` `BALUHOST_LOCAL_LOOPBACK_FALLBACK` setzt. Das
gilt heute für jeden Dev-Start; nach dieser Arbeit nur noch mit `--lan`. Die
`--lan`-Warnung nennt es; der eigentliche Fix (`xfwd` im Vite-Proxy) ist #913.
