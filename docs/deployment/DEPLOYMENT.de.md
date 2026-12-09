# BaluHost Deployment Guide

Anleitung zur Installation von BaluHost auf einem Produktionsserver.

> **Unterstütztes OS:** Nur Debian 12 (bookworm) / 13 (trixie).
> Siehe [Feature-Abhängigkeiten](./FEATURE_DEPENDENCIES.de.md) für die Paket-
> Matrix pro Feature und die Aktivierung (interaktive Abfrage oder `ENABLE_*`-
> Config-Flags).

## Voraussetzungen

### Hardware
- **CPU:** 2+ Kerne (4+ empfohlen)
- **RAM:** 4 GB Minimum (8 GB+ empfohlen)
- **Speicher:** 100 GB+ (je nach Datenvolumen)
- **OS:** Nur Debian 12 (bookworm) oder 13 (trixie) (der Preflight des Installers lehnt andere Distributionen ab)

### Software
- Python 3.11+
- Node.js 22+ (für Frontend-Build; nicht aus Debian, siehe [Node.js 22](#nodejs-22))
- PostgreSQL 17+
- Nginx
- WireGuard (optional, für VPN)

## Installation

### 1. System vorbereiten

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3 python3-pip python3-venv \
  postgresql nginx git curl
```

#### Node.js 22

Der Frontend-Build braucht Node.js 22 oder neuer (`engines` in `client/package.json`).
Debian liefert ältere Versionen (12: Node 18, 13: Node 20), deshalb kommt Node.js
von NodeSource. Debians `npm`-Paket **nicht** zusätzlich installieren: NodeSources
`nodejs` bringt sein eigenes npm mit und erklärt einen Konflikt dazu.

```bash
sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
  -o /etc/apt/keyrings/nodesource.asc
# Schlüssel prüfen, bevor man ihm vertraut (braucht gnupg). Erwarteter Fingerprint:
#   6F71 F525 2828 41EE DAF8  51B4 2F59 B5F9 9B1B E0B4  (NSolid <nsolid-gpg@nodesource.com>)
gpg --show-keys /etc/apt/keyrings/nodesource.asc
echo 'deb [signed-by=/etc/apt/keyrings/nodesource.asc] https://deb.nodesource.com/node_22.x nodistro main' \
  | sudo tee /etc/apt/sources.list.d/nodesource.list
sudo apt update && sudo apt install -y nodejs
node --version   # v22.x
```

Installer (Modul 02), Frontend-Build (Modul 09, läuft auch beim Self-Update) und
`deploy/scripts/ci-deploy.sh` brechen mit älterem Node.js ab und geben genau diese
Befehle aus. Auf einer Box, die schon Debians Node 20 hat, aktualisieren dieselben
Befehle es; apt entfernt dabei Debians `npm`-Paket wegen des Konflikts.

### 2. Repository klonen

```bash
cd /opt
sudo git clone https://github.com/Xveyn/BaluHost.git baluhost
cd baluhost
```

### 3. Python-Umgebung einrichten

```bash
python3 -m venv venv
source venv/bin/activate
cd backend
pip install -e ".[prod]"
```

### 4. PostgreSQL einrichten

```bash
sudo -u postgres createuser baluhost
sudo -u postgres createdb baluhost -O baluhost
sudo -u postgres psql -c "ALTER USER baluhost PASSWORD 'sicheres-passwort';"
```

### 5. Umgebungsvariablen konfigurieren

Erstellen Sie `/opt/baluhost/.env.production`:

```env
NAS_MODE=prod
DATABASE_URL=postgresql://baluhost:sicheres-passwort@localhost:5432/baluhost
SECRET_KEY=<64-zeichen-zufallsstring>
TOKEN_SECRET=<64-zeichen-zufallsstring>
VPN_ENCRYPTION_KEY=<fernet-schlüssel>
LOG_LEVEL=INFO
LOG_FORMAT=json
```

Secrets generieren:
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 6. Datenbank-Migration

```bash
cd /opt/baluhost/backend
alembic upgrade head
```

### 7. Frontend bauen

```bash
cd /opt/baluhost/client
npm install
npm run build
sudo cp -r dist/* /var/www/baluhost/
```

### 8. Systemd-Services einrichten

**Backend-Service** (`/etc/systemd/system/baluhost-backend.service`):

```ini
[Unit]
Description=BaluHost Backend
After=network.target postgresql.service

[Service]
Type=simple
User=baluhost
WorkingDirectory=/opt/baluhost/backend
EnvironmentFile=/opt/baluhost/.env.production
ExecStart=/opt/baluhost/venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Services aktivieren:
```bash
sudo systemctl daemon-reload
sudo systemctl enable baluhost-backend
sudo systemctl start baluhost-backend
```

### 9. Nginx konfigurieren

```nginx
server {
    listen 80;
    server_name baluhost.local;

    root /var/www/baluhost;
    index index.html;

    # Frontend (SPA)
    location / {
        try_files $uri $uri/ /index.html;
    }

    # API Proxy
    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        limit_req zone=api burst=20 nodelay;
    }

    # WebSocket/SSE Support
    location /api/files/upload-progress/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_buffering off;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/baluhost /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

## Verwaltung

```bash
# Status prüfen
sudo systemctl status baluhost-backend

# Logs anzeigen
sudo journalctl -u baluhost-backend -f

# Neustart
sudo systemctl restart baluhost-backend

# Stoppen
sudo systemctl stop baluhost-backend
```

## Updates

```bash
cd /opt/baluhost
sudo git pull
source venv/bin/activate

# Backend
cd backend
pip install -e ".[prod]"
alembic upgrade head

# Frontend
cd ../client
npm install && npm run build
sudo cp -r dist/* /var/www/baluhost/

# Neustart
sudo systemctl restart baluhost-backend
```

## Sicherheit

- Secrets müssen mindestens 32 Zeichen lang sein (App verweigert Start mit schwachen Secrets)
- Standardpasswörter im Setup-Wizard sofort ändern
- Firewall: nur Port 80 (HTTP) und 51820/UDP (WireGuard) öffnen
- Zugang von außen nur über VPN empfohlen
- Für HTTPS siehe den SSL/TLS-Konfigurationsartikel

---

**Version:** 1.23.0  
**Letzte Aktualisierung:** April 2026
