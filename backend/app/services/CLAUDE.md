# Services

Business logic layer. Routes delegate to services — services contain the actual implementation. Organized as top-level files for simple services and subdirectories for complex feature domains.

## Structure

### Top-level Services
| File | Purpose |
|---|---|
| `auth.py` | JWT auth, login/register, password change, token decode |
| `users.py` | User CRUD, admin ensure, home directory management |
| `permissions.py` | `is_privileged()`, `ensure_owner_or_privileged()` — ownership checks |
| `telemetry.py` | System metrics collection (CPU, RAM, network) on interval |
| `disk_monitor.py` | Real-time disk I/O sampling |
| `mobile.py` | Mobile device registration, QR code pairing |
| `service_status.py` | Background service health registry for admin dashboard. `start_service`/`stop_service`/`restart_service` report `success` from what the service's own status function says afterwards, not from the control function returning without an exception (#764) — many services swallow their errors |
| `network_discovery.py` | mDNS/Bonjour local network discovery. Skipped in dev mode unless `MDNS_FORCE_ENABLED=true` (#678) — a dev instance would otherwise announce the production hostname. `start()`/`stop()` are blocking and **must not run in the event-loop thread** (zeroconf raises `EventLoopBlocked` with an empty message); async callers use `async_start()`/`async_stop()` (#714) |
| `jobs.py` | SMART health check every 300 s, primary worker only, off the event loop (`asyncio.to_thread`); refreshes the primary's SMART cache and runs the SMART notification check (#872) |
| `websocket_manager.py` | WebSocket connections; publish methods build envelopes for `ws_bus`, `deliver_local()` is the only code that writes to sockets (#685). `is_admin` is a connect-time snapshot: after a role/`is_active` change or deletion the user routes call `close_user_connections()` (bus kind `close_user`), the client reconnects and gets a fresh one (#468) |
| `ws_bus.py` | Cross-process broadcast bus over Postgres LISTEN/NOTIFY; one listener connection per API process, outside the pool. Not durable by design |
| `ws_bus_publisher.py` | Publish-only bus wiring for `monitoring_worker` / `scheduler_worker` (no sockets there), plus the `set_event_loop()` call those processes never made |
| `file_activity.py` | File activity tracking (uploads, downloads, deletes) |
| `desktop_pairing.py` | Desktop client device-code pairing flow. An approved pairing first revokes every token of that user on that `device_id` (`repaired`) — the tray reuses the machine-id, and a sliding chain would otherwise outlive a re-pair (#847) |
| `upload_progress.py` | SSE-based upload progress tracking; per-process state. Every session event is reported to `upload_activity` (`touch` while uploading, `finish` on completion or failure). Sessions always end: routes call `fail_unfinished()` in a `finally`, and an `uploading` session nobody touched for `STALLED_AFTER_SECONDS` (1 h) is dropped when the next one starts (#834) |
| `upload_activity.py` | Which uploads are running, across all API processes — read by idle detection (`sleep.py`) and the status bar pill. Each process writes `{upload_id: [timestamp, active]}` to `shm.SHM_DIR/upload_activity_<pid>.json` (a new upload or a finish at once, a refresh at most every 2 s); the reader merges per upload, latest report wins, a finish beats a touch of the same instant — so a chunked upload served by three workers counts once and ends everywhere when one of them finishes it. A report counts for `ACTIVE_WINDOW_SECONDS` (10 min) only: an upload nobody finished must not hold off idle sleep until the next restart. SHM on purpose, not the upload directory — the status endpoint reads this on every poll and must not spin up the data disks. Never raises (#834) |
| `shm_process_files.py` | File mechanics behind the per-process SHM counters (`power/http_activity.py`, `upload_activity.py`): atomic write of `<prefix><pid>.json`, reading every *other* process's file, removing files of processes that are gone, never following symlinks. Knows nothing about the payload; never raises |
| `api_key_service.py` | API key CRUD, validation, usage tracking |
| `totp_service.py` | TOTP 2FA setup, verification, backup codes |
| `recovery_code_service.py` | Password recovery codes — generate/verify/consume single-use codes (hash+encrypt at rest), timing-equalized username verify |
| `token_service.py` | Refresh token management, rotation |
| `refresh_rotation.py` | Device refresh tokens (#847): `issue_device_refresh_token()` is the one issuing path (pairing + rotation); `use_refresh_token()` validates a presented token (reuse check before the generic revoked check; first use of a successor revokes its predecessor as `rotated`) and never rotates; `rotate_if_due()` — called only by `/auth/refresh` with `rotate=true` — issues a successor in the second half of a device token's lifetime — desktop pairings only (a `SyncState` row for user + device; mobile tokens keep their admin-set lifetime), the old one stays valid until the successor is used ("lazy revoke"), an unused earlier successor becomes `superseded`, and the first use of one of two concurrently issued successors revokes its unused siblings as `superseded`. A `rotated` or `superseded` token presented again revokes every token of that device *of that user* (`revoke_device_tokens(..., user_id=...)`, `reuse_detected`) — `device_id` is not globally unique |
| `session_handoff.py` | One-time handoff codes tray → web UI (#847): `issue_code()` (30 s, `secrets.token_urlsafe(32)`, stored only as SHA-256 in `token_hash`; purges rows expired > 1 day on every issue), `redeem_code()` (one atomic guarded `UPDATE`, `rowcount == 1`; inactive user → `None`). Caller checks — LAN gate, device refresh token via `use_refresh_token`, account PIN — live in `routes/auth.py:issue_session_handoff()`. `_now()` is the test seam for expiry |
| `plugin_service.py` | Plugin install/uninstall/toggle operations |
| `plugin_enablement.py` | Single source of truth for "which plugins are enabled" across the four Uvicorn workers (#448) — TTL-cached DB read (`refresh()`/`enabled_plugins()`/`is_enabled()`) plus `reconcile_worker()`, which aligns THIS worker's loaded plugins (`PluginManager._enabled`) with the DB on the next request via `Depends(deps.reconciled_plugin_state)`. Single-flight per worker; a plugin whose `enable_plugin()` fails is backed off `FAILED_RETRY_SECONDS` (60s) until `invalidate()` (called after a local toggle) clears the backoff early |
| `power_permissions.py` | Per-user power action permissions (get, update, check), incl. `can_toggle_desktop` and `can_launch_games` (Steam game launch; implies neither unlock nor desktop toggle). UI name: "System Permissions / Systemberechtigungen"; backend identifiers stay `power_permissions` (deliberate — no rename/migration). |
| `samba_service.py` | Samba/SMB share management |
| `webdav_service.py` | WebDAV server lifecycle control |
| `rate_limit_config.py` | DB-backed rate limit configuration |
| `system.py` | System info (OS, hardware, storage) |
| `seed.py` | Dev-mode seed data (test users, demo files) |
| `log_buffer.py` | In-memory ring buffer for SSE log streaming |
| `env_config.py` | Runtime environment variable management |
| `docs.py` | Documentation article serving from markdown files |
| `storage_breakdown.py` | Per-user storage usage calculation |
| `server_profile_service.py` | Server connection profiles for login screen |
| `ssh_service.py` | SSH key management |
| `snapshot_export.py` | Shutdown snapshot for BaluPi handoff |
| `version_tracker.py` | App version history tracking — one count per service start (primary worker only, called from `lifespan._record_version_if_primary()`); the write itself is safe under concurrent starts (#715) |
| `user_metadata_cache.py` | Cached user metadata for file operations |
| `balupi_handshake.py` | BaluPi companion device startup/shutdown notifications |
| `dashboard_panel_bridge.py` | Plugin dashboard panel SHM-to-WebSocket bridge |
| `plugin_marketplace.py` | `MarketplaceService`: fetches upstream `index.json`, fail-closed ed25519 signature gate (Track C), drives install/uninstall via `PluginInstaller` |
| `plugin_storage_service.py` | Sandboxed plugin KV storage with per-plugin quota enforcement |
| `plugin_update_check.py` | Plugin update checker — compares installed versions against marketplace index |
| `auth_policy.py` | Auth policy CRUD and evaluation (per-user/per-route policy rules) |
| `nfs_service.py` | NFS share management (export config, mount lifecycle) |
| `notification_routing.py` | Notification routing rules — maps event types to per-user delivery channels |
| `pin_service.py` | Device PIN management (set, verify, clear) |
| `step_up.py` | Second-factor re-verification (fresh TOTP code or backup code, else current password) before a service-interrupting action a valid token alone shouldn't cover — used by `restart-all`'s step-up |
| `system_restart.py` | Restarts the five BaluHost systemd units via `sudo systemctl restart`, backend last (its own restart ends the calling process) |
| `unit_drift.py` | Deploy smoke-check (`python -m app.services.unit_drift`, run by `ci-deploy.sh` after the health check, always exit 0): installed units + effective `ExecStart` from `systemctl show` vs. the rendered templates, plus drop-ins and `NeedDaemonReload`. Since #689 the deploy renders the units itself (step 6b, `deploy/scripts/install-systemd-units.sh`); this stays as the independent second measurement — it also catches drop-ins and boxes where 6b could only warn. The local channel's pair (`baluhost-backend-local.service` + `.socket`, `OPTIONAL_UNIT_FILES`) is checked where it is installed and skipped where it is not; a socket has no `ExecStart` to compare (#717) |
| `nginx_perms.py` | Deploy smoke-check (`python -m app.services.nginx_perms`, run by `ci-deploy.sh` step 8d, always exit 0; `--strict` for `verify-install.sh` exits 1 on a finding): owner and mode of every entry under `/etc/nginx`. A finding is anything not owned by root, writable by a non-root group, or world-writable — the service user may `reload nginx`, so a config file it can write is the configuration of a root process (#862). Never asks who the service user is; the rule is "root only". A link pointing outside the directory is judged by its target and reported at the link, without a `chown` suggestion. Not checked: files the config only refers to (certificates, web root) |

### Service Subdirectories

**`files/`** — File operations, the core of the NAS
- `operations.py` — Upload, download, delete, rename, move, copy
- `shares.py` — Public/user file sharing
- `metadata.py` / `metadata_db.py` — File metadata (JSON + DB)
- `ownership.py` — File ownership tracking
- `chunked_upload.py` — Chunked upload sessions, shared by every API process: a session is three files in `<storage>/.tmp/uploads/` — `<upload_id>` (data), `<upload_id>.json` (session, replaced atomically per chunk), `<upload_id>.lock` (`flock` for the length of one operation, so index check + append + progress are one step across processes and an abort waits for a running write). Any worker can serve any step; sessions survive a restart. `ChunkedUploadSession` objects are snapshots — read again with `get_session()` (blocking: `asyncio.to_thread` from async code). **The session file is input, not a credential** (the directory is group-writable, and the admins' Samba share covers the whole storage root, `.tmp/uploads` included): only a canonical lower-case UUID becomes a path, every field is type-checked on load, every open of a session's files goes through `_open_regular()` (no symlink followed, no waiting on a named pipe, only a regular file accepted — do not add a bare `os.open`/`open` on those paths), and `routes/chunked_upload.py` checks the authenticated user at every step and validates target and file name again in `complete`. `complete_session_checked()` pins the data file it verified and hashed (`CompletedUpload`: device + inode); `move_completed_upload()` moves that file or nothing and sets the mode on the open file — never move a completed upload by its bare path (`shutil.move`, `chmod`), the path can name something else by then. The checksum comes from a per-process running hash when that process received every chunk, otherwise from one read of the file at `complete`. `_cleanup_stale()` (started by the primary in `lifespan`, first run a minute after start, then hourly) removes sessions without a chunk for `SESSION_MAX_AGE` (24 h) and leftover files of that age; `shutdown()` leaves sessions alone
- `folder_size.py` — Recursive folder size calculation
- `storage.py` — Storage info, mountpoints, quota
- `storage_permissions.py` — POSIX permission management
- `path_utils.py` — Path normalization utilities
- `access.py` — File access control helpers

**`hardware/raid/`** — RAID management (mdadm)
- `protocol.py` — Abstract backend interface
- `dev_backend.py` — Simulated RAID for dev mode (7 mock disks)
- `mdadm_backend.py` — Real mdadm commands for production
- `api.py` — Public API functions (auto-selects backend)
- `parsing.py` — `/proc/mdstat` parser
- `confirmation.py` — Destructive operation confirmation tokens
- `scrub.py` — RAID scrub scheduling

**`hardware/smart/`** — Disk health monitoring (smartctl)

**`monitoring/`** — Unified monitoring system
- `orchestrator.py` — Starts/stops all collectors
- `cpu_collector.py`, `memory_collector.py`, `network_collector.py`, `disk_io_collector.py` — Metric collectors
- `process_tracker.py` — BaluHost process monitoring
- `retention_manager.py` — Old sample cleanup
- `worker_service.py` — Separate monitoring worker process (prod)
- `shm.py` — Shared memory (JSON files) for inter-process communication. Directory `SHM_DIR`: `/dev/shm/baluhost/` in production, `/dev/shm/baluhost-dev/` in dev mode (#779 — `/dev/shm` is per host, a dev instance used to wipe and overwrite production's files), `%TEMP%/baluhost-shm/` on Windows; `BALUHOST_SHM_DIR` overrides (process environment only, not `backend/.env`; a dev aid — production's unit `ExecStopPost` and `start_prod.py` clean the fixed path; must be a `baluhost*` directory directly in `/dev/shm` or the temp dir). **Not** under `/tmp`, so `PrivateTmp` does not affect it. `cleanup_shm()` runs when the monitoring worker starts and stops and deletes **every** file in the directory — including those the web workers put there (`power_status.json`, `gpu_status.json`)

**`power/`** — CPU frequency scaling, fan control, energy, sleep
- `manager.py` — PowerManager: demand-based CPU profile selection
- `db_command_queue.py` — `DbCommandQueue`: the shared mechanics of a DB-backed command queue from secondary workers to the primary. One instance = one table + a log label + a dispatch function; it knows nothing about what is commanded, so a fix here covers every queue (#313). Row life cycle `pending → running → applied | failed`. Guarantees (#829): a row carries its caller's deadline (`expires_at`) and is never claimed after it — the deadline is part of the claiming UPDATE (a command already `running` is not bounded; a dispatch that must not act late has to check for itself); claim and cancel are both guarded updates out of `pending`, exactly one wins (at most once, also after a primary crash); a caller whose timeout fires while the command runs waits `running_grace_s` and then reports "outcome unknown" without touching the row; a caller that cannot read the DB reports "unknown", never "not found" or "timed out"; a primary stopped mid-command marks the row interrupted, and the next poll loop does the same for rows a crashed primary left `running`; the queue opens no session on the event loop; the poll loop purges finished rows older than `retention_s` (24 h); a claim that keeps failing is logged at WARNING once per distinct error
- `command_queue.py`, `gpu/command_queue.py` — Two of the instances (`QUEUE`; the third is `sleep_command_queue.py`): table (`power_commands` / `gpu_power_commands`) and `_dispatch` into the manager's `_primary_*` helpers. Followers hand a command over with `await submit_command(...)` — enqueue + wait under one timeout, no queue session on the event loop. `enqueue_command()` / `wait_for_completion()` remain for callers that need the two halves apart (tests); `enqueue_command()` is synchronous
- `fan_control.py` — Temperature-based fan speed control with curves. Each Uvicorn worker has its own `TempSourceRegistry`; the DB-backed part (composites `mix:*`, sensor labels) is pulled in by `sync_registry_from_db()` — once per control cycle in the primary and in every fan route that reads the registry (incl. `get_status()`). Content signature, applied only on change, targeted (never `clear()`), fail-soft on DB errors (#708). hwmon/gpu come only from `_rebuild_registry()` at startup; disk:* (SMART summary in SHM) is additionally refreshed by `_refresh_disk_sources()` in the same control cycle and in the sensor-list route
- `fan_identity.py` — Derives stable chip-level fan/sensor identities (`<chip>-<bus>-<adresse>:pwm<N>`) that survive hwmon renumbering; ships with `derive_chip_identity()`, `derive_all()`, `build_fan_id()`, `build_sensor_id()`, `encode_pci_address()`, `encode_platform_address()`, `format_chip_name()`, and hwmon-index fallback for unsupported buses (i2c, spi, scsi, hid, drivetemp)
- `fan_reconcile.py` — One-time identity reconciliation at backend startup; matches legacy `fan_id`/sensor labels/composite sources to stable equivalents, enforces fail-safe on mismatch (no default config creation). A legacy `hwmonN_tempM` was written under an unknown past numbering (#658): on a fan row it is only translated when it sits on the fan's own chip (same `N` as the row's legacy `fan_id`), otherwise the row gets today's CPU default; labels and composite sources are translated via today's numbering but listed as `unverified_sensors` in the audit entry. A label that stays behind under its legacy key — because the stable id already carries one, or a younger legacy row won it in the same run — is listed as `dropped_labels` (#662); nothing is deleted, so it is listed again on every start until someone removes it. Does NOT create configs for newly-visible fans — that anlage-loop lives in `fan_control.py:_load_fan_configs()` (primary worker only)
- `fan_restore.py` — Decision rule for handing fan control back to the board automation (#534): `is_observation()`, `resolve_restore_value()`, `needs_release()`. Pure — no sysfs and no DB access. Only a self-observed `pwm_enable` value (>= 2) is ever written back; there is deliberately no driver fallback
- `fan_gpu_acoustics.py` — Reads/writes the four AMD GPU acoustic scalars under `gpu_od/fan_ctrl/` (#516): `parse_node()` (positional, not by key name — the driver's own labels are inconsistent), `find_fan_ctrl_dir()`, `read_acoustics()` (enumerates whatever nodes exist, doesn't hardcode names), `write_acoustic()` (range-check, write, commit, read back to confirm). Stateless — no DB access, no baseline logic
- `fan_gpu_acoustics_store.py` — Singleton-row/JSON persistence for the GPU acoustics config (`desired` + observed `baseline`), same pattern as the GPU power config store. Two load paths on purpose: `load_acoustics_config()` raises `AcousticsConfigUnreadable` so a **write** path never builds on a failed read (that would put empty defaults over the real baseline), `load_acoustics_config_fail_soft()` is the start/display path. `capture_baseline()` (set-only-if-empty) and `store_desired()` (field-wise merge) re-read the row inside their own session, so a stale snapshot from another Uvicorn worker can neither contaminate the baseline with BaluHost's own write nor lose a concurrent `desired` change
- `sleep.py` — Soft/hard sleep modes with idle detection. `_is_primary` (set by `start(monitoring=True)`, cleared by `stop()`) marks the one instance that runs the idle/schedule loops: only it holds the logind block lock (`CoreUptimeInhibitor`; `_reconcile_sleep_inhibitor()` is a no-op elsewhere, because the schedule loop — the one place that releases the lock — runs in the primary alone, #817), and only it publishes its state. `_current_state` is a property whose setter publishes via `sleep_runtime_store` (primary only, fail-soft, retried on the next schedule tick). Readers outside the state machine (`get_status()`, `get_service_status()`, `require_sync_allowed`, sync preflight, auto-wake middleware) use `effective_state()`, which on a non-primary returns the published state unless the local one is not AWAKE (#823). Actions go through `request_soft_sleep()` / `request_wake()` / `request_suspend()` (routes and auto-wake): the primary executes them directly, a follower forwards them via `sleep_command_queue` and returns a `SleepActionResult` (`done` / `refused` / `unavailable`; routes map to 200 / 409 / 503). `enter_soft_sleep()` & co. are the primary-side implementation — never call them from a request path. They run **one at a time** (#833): `enter_soft_sleep()`, `exit_soft_sleep()` and `enter_true_suspend()` claim `_action_in_progress` before doing anything and return False if another action holds it — refused, never queued, because a suspend that waited for its turn would run after the box woke up. A suspend holds the action until the box has resumed *and* woken up again; the state alone cannot say "busy", it is `SOFT_SLEEP` again right after resume. Every caller is covered by construction (primary-side `request_*`, the queue dispatch, the idle/schedule/escalation loops). Inside an action use the unguarded steps `_enter_soft_sleep()` / `_exit_soft_sleep()` / `_enter_true_suspend()` — calling a public one from there refuses itself. A suspend additionally starts only from `AWAKE` or `SOFT_SLEEP`. The primary's `start(monitoring=True)` also runs the queue's poll loop (`_command_poll_task`). Auto-escalation is skipped and suspend-on-exit waits while a scheduler job is running (`_scheduler_job_running()`; fail-closed; ignores the `system_reboot` row and rows older than 24 h, unlike the scheduled reboot's own gate).
- `sleep_command_queue.py` — Third `DbCommandQueue` instance (`sleep_commands`, #823): `soft` / `wake` / `suspend` from followers to the primary. 5 s to be picked up (`PICKUP_TIMEOUT_S`), then up to 60 s for the result (`RUNNING_GRACE_S`, waking spins disks up). `_dispatch` drops any command whose `issued_at` (caller's UTC wall clock) is missing or older than 15 s (`STALE_AFTER_S`) — the queue does not bound a claimed command, and a suspend must never run late after a freeze between claim and dispatch. A state-machine refusal comes back as `(False, REFUSED)`
- `sleep_runtime_store.py` — Singleton row `sleep_runtime_state`: `publish_state()` (primary) / `read_state()` (None = unknown, not awake) (#823). The row also carries what only the primary knows besides the state — `idle_seconds`, `paused_services`, `spun_down_disks` (`details_json`, #834): every publish writes the whole snapshot, `read_snapshot()` returns it, and an unreadable details value costs the details, not the state. `SleepManagerService` publishes on every state change and, for the idle counter, once per idle tick if it changed (`_publish_details_if_changed()`); `get_status()` on a non-primary reports them via `_effective_details()`
- `http_activity.py` — HTTP requests/min for idle detection, summed over all API processes: per-process 10-s buckets in `shm.SHM_DIR/http_activity_<pid>.json`, written at most every 2 s; never raises (#823). File mechanics in `services/shm_process_files.py`, shared with `services/upload_activity.py` — the second figure idle detection sums over all processes (#834)
- `scheduled_reboot.py` — Scheduled weekly system reboot: the four gates (core uptime, displays on, another scheduler job running, system idle), the `idle`/`armed`/`executing`/`resuspend_pending` state machine, and the `systemctl reboot` execution itself. Driven by the 60s tick in `sleep.py`'s `SleepManagerService._schedule_check_loop()`, not by the scheduler worker — the gates and the `wake_at` clamp both need `SleepManagerService`, which the worker process doesn't have
- `reboot_schedule.py` — Pure schedule math for the reboot feature: next occurrence and "still-catchable" occurrence within a retry window. No DB, no I/O; naive server-local `datetime` throughout
- `reboot_state.py` — Reboot state/config persistence; the one place that converts between `reboot_schedule.py`'s naive-local math and UTC-aware DB storage, and owns the repeat-lock (`last_completed_due_at`) that stops a completed reboot from re-arming itself after the box comes back up
- `presence.py` — user-presence tracker (heartbeats → presence_sessions table; blocks auto true-suspend, issue #214)
- `energy.py` — Power consumption tracking and cost estimation
- `cpu_protocol.py` / `cpu_dev_backend.py` / `cpu_linux_backend.py` — Platform abstraction
- `presets.py` — Saved power configuration presets
- `fritzbox_wol.py` — Wake-on-LAN via FritzBox TR-064

**`vpn/`** — WireGuard VPN: key management, client config, Fernet encryption

**`cloud/`** — Cloud import/export (rclone, iCloud, OAuth), adapter pattern

**`backup/`** — Backup/restore with scheduling

**`sync/`** — Desktop sync client coordination, sync schedules, bandwidth limits. `progressive.py` no longer does uploads: the `/api/sync/upload/*` routes were removed in #632 (no client, no ownership check, no destination-path validation); it keeps the bandwidth-limit API and the expiry cleanup for leftover `chunked_uploads` rows. Chunked uploads go through `/api/files` (`routes/chunked_upload.py`)

**`scheduler/`** — Unified scheduler: config, execution history, worker process
- `power_demand.py` — Scheduler jobs register power demands by writing `power_demands` directly; the primary applies them on its next 5 s tick. No HTTP, no token — scheduler jobs never wake soft sleep. A running job extends its demand every 15 min (`keep_demand_alive`, for at most 24 h); worker start removes demands a killed worker left behind

**`notifications/`** — Firebase push notifications, in-app events
- `labels.py` — German display names for scheduler job ids and backup types; `events.py` applies them in the `emit_scheduler_*` / `emit_backup_*` helpers so templates never show `sync_check` or `database_only`. A new scheduler or backup type needs an entry here (a test enforces it)

**`audit/`** — Audit logging (DB-backed), admin DB inspection with column redaction

**`versioning/`** — File versioning (VCL): version tracking, blob storage, reconciliation

**`pihole/`** — Pi-hole DNS integration: API client, query analytics, ad discovery, failover

**`cache/`** — SSD file caching with LRU eviction

**`benchmark/`** — Disk benchmarking (fio backend + dev mock)

**`update/`** — Self-hosted update mechanism with rollback

**`status_bar/`** — Topbar status strip: catalog-driven collectors and strip service

**`setup/`** — First-run setup wizard: detection, step tracking, completion
- `service.py` — Setup required detection, completed step tracking, completion flag

**`game_libraries/`** — Game library storage usage (Steam now, provider-extensible)
- `provider.py` — `GameLibraryProvider` protocol + registry seam
- `steam.py` — Steam discovery via `libraryfolders.vdf` + `appmanifest_*.acf` (metadata only)
- `vdf.py` — minimal Valve KeyValues parser (stdlib)
- `service.py` — aggregate across providers, dev-mode mock

## Key Patterns

- **Dev/Prod backends**: Hardware services use a protocol/interface with separate `dev_backend` (mocks) and `linux_backend` (real commands). Selected based on `settings.is_dev_mode`
- **Singletons**: Long-running services use `_instance` class attribute with `get_instance()` classmethod
- **Background tasks**: Started via `asyncio.create_task()` in lifespan, stopped via cancellation
- **Inter-process comms**: Monitoring worker writes JSON to `shm.SHM_DIR` (`/dev/shm/baluhost/` in production, `/dev/shm/baluhost-dev/` in dev mode), web workers read it (`monitoring/shm.py`)
- **DB access in services**: Use `SessionLocal()` with try/finally for standalone calls, or accept `db: Session` parameter when called from routes
