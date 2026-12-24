# Development

## Common Commands

### Combined Development Start
```bash
# Starts both backend (port 8000) and frontend (port 5173)
python start_dev.py
```

### Backend
```bash
cd backend

# Install dependencies
pip install -e ".[dev]"

# Run server (dev mode with auto-reload)
uvicorn app.main:app --reload --port 8000

# Run tests
python -m pytest
python -m pytest tests/test_permissions.py -v  # Specific test

# Run TUI
python -m baluhost_tui
# or
baluhost-tui  # if installed
```

### Frontend
```bash
cd client

# Install dependencies
npm install

# Development server
npm run dev

# Build for production
npm run build

# Run tests
npm run test        # Unit tests (placeholder)
npm run test:e2e    # E2E tests (placeholder)
```

### Database Migrations
```bash
cd backend

# Create migration
alembic revision --autogenerate -m "Description"

# Apply migrations
alembic upgrade head

# Rollback
alembic downgrade -1
```

## Development Modes

### Dev Mode (`NAS_MODE=dev`)
- Enabled by default in `start_dev.py`
- Listens on loopback only (#908): backend `127.0.0.1:8000`, Vite `localhost:5173`, WebDAV `127.0.0.1:8080`. `python start_dev.py --lan` opens all three to the network (phone/BaluApp, another device) and prints the network URLs plus a warning; a bare `npm run dev` is opened with `VITE_DEV_HOST=0.0.0.0` (a real environment variable, not a `client/.env` line). The launcher always overwrites `VITE_DEV_HOST` and `WEBDAV_HOST` for its children, so a stale export cannot expose anything without `--lan`. A hand-started `scripts/webdav_worker.py` still binds `0.0.0.0` unless `WEBDAV_HOST` is set. With `--lan`, requests through the Vite proxy reach the backend from `127.0.0.1` and count as the local channel (`BALUHOST_LOCAL_LOOPBACK_FALLBACK`, #913)
- Creates sandbox storage in `backend/dev-storage/` (2x5GB RAID1 simulated)
- Mock SMART data, RAID arrays, and system metrics
- Own SHM directory `/dev/shm/baluhost-dev/` instead of production's `/dev/shm/baluhost/` (#779) — decided by the mode in `services/monitoring/shm.py`, so a hand-started `uvicorn` or worker is separated too. `BALUHOST_SHM_DIR` overrides it (a real environment variable, not a `backend/.env` line; must be a `baluhost*` directory directly in `/dev/shm` or the temp dir, because the monitoring worker empties it); two dev checkouts running at once need it, they would otherwise share the dev directory. The test suite ignores the variable and always uses a temp directory of its own
- Automatic seed data (admin/DevMode2024, user/User123)
- Windows-compatible (no Linux dependencies required)
- Mock VPN key generation (no `wg` command needed)
- No logind sleep locks, no logind listener, no RTC write: `CoreUptimeInhibitor` and `CoreUptimeRtcGuard` are no-ops (#747). The gate is the mode, not the absence of `systemd-inhibit` — a dev instance on a systemd box would otherwise lock that box's suspend. The test suite additionally refuses to start `systemd-inhibit` at all (autouse fixture `forbid_real_logind_inhibitors` in `backend/tests/conftest.py`); a test of the spawn path mocks `subprocess.Popen` and sets `settings.is_dev_mode = False`, otherwise the gate returns before the spawn

### Production Mode (`NAS_MODE=prod`)
- Real mdadm RAID commands
- Actual smartctl disk health data
- System-wide file access
- PostgreSQL database (recommended)

## Development Tips

1. **Always use dev mode** for local development (`python start_dev.py`)
2. **Check logs** in terminal where `start_dev.py` is running
3. **API testing**: Use Swagger UI at `http://localhost:8000/docs`
4. **Database inspection**: Use SQLite browser on `backend/baluhost.db`
5. **Reset dev environment**: `python backend/scripts/debug/reset_dev_storage.py`
6. **Test a specific feature**: Write pytest test, then implement feature (TDD)
7. **Cleaning up leftovers**: `start_dev.py` and `kill_dev.py` end only processes that belong to *this checkout* (cwd or an absolute path under the repo root, see `dev_process_cleanup.py`) — never `/opt/baluhost` or other projects (#763). Linux only; without `/proc` the cleanup is skipped

## Common Issues & Solutions

**Backend won't start**: Check if port 8000 is already in use
**Frontend can't reach API**: Verify proxy config in `client/vite.config.ts`
**Phone or another device can't reach the dev server**: start with `python start_dev.py --lan` — without it everything listens on loopback only (#908)
**Permission denied on file operation**: Check file ownership in `.metadata.json`
**RAID commands fail**: Ensure dev mode is active or run on Linux with mdadm
**Tests fail**: Run `python -m pytest -v` to see detailed error messages
**Import errors**: Ensure virtual environment is activated and dependencies installed

## Documentation Structure

Repo root:
- `README.md` - Project overview, quick start
- `CONTRIBUTING.md` - Contribution guidelines
- `SECURITY.md` - Security policy
- `CHANGELOG.md` - Release history (the version number itself lives in `backend/pyproject.toml`)

Under `docs/`:
- `docs/TECHNICAL_DOCUMENTATION.md` - Complete feature documentation
- `docs/ARCHITECTURE.md` - System architecture and design decisions
- `docs/deployment/PRODUCTION_READINESS.{en,de}.md` - Production deployment checklist
- everything else under `docs/` - Feature-specific documentation (RAID, VPN, Mobile, etc.)
