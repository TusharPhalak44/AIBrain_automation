# AIBrain V5 — One-Page Operator Runbook (`RUNBOOK.md`)

> **Golden Rules:** Backend binds strictly to `127.0.0.1:8000` (behind HTTPS Caddy on `:443`). Every `/api/*` route (except minimal `/api/health`) requires `Authorization: Bearer <API_AUTH_TOKEN>`. Startup always defaults to `DEMO` account. Never commit `.env` or secrets.

---

## 1. Emergency HALT & Panic Flatten

Use immediately if you see runaway losses, unexpected broker fills, or persistent ledger/broker divergence (`>2` reconcile passes auto-blocks new entries via `DIVERGENCE_LOCK`).

- **Telegram (fastest from phone):** Send `/halt` (blocks all new entries immediately) or `/panic` (flattens all open MT5 positions + switches `execution_mode=HALTED`). Admin chat ID verified.
- **Web UI:** Top header → click **HALT** (or **Panic Flatten** in Live Trading tab).
- **API (from VPS PowerShell):**
  ```powershell
  $H = @{ Authorization = "Bearer $env:API_AUTH_TOKEN"; "Content-Type" = "application/json" }
  Invoke-RestMethod -Method PATCH -Uri http://127.0.0.1:8000/api/settings -Headers $H -Body '{"execution_mode":"HALTED"}'
  # Optional: flatten all open MT5 positions immediately
  Invoke-RestMethod -Method POST -Uri http://127.0.0.1:8000/api/trades/panic-flatten -Headers $H
  ```
- **Independent EA Backstop:** If Python crashes while positions are open, `PairChartBot.mq5` detects missing `python_heartbeat.json` (>120s), tightens stops to emergency protection, and flattens at `daily_loss + 1%`.

---

## 2. Safe Restart (Zero-Orphan Procedure)

1. **Check open positions & halt new entries first:** Set `execution_mode=HALTED` (Section 1) so no order is mid-flight during restart.
2. **Restart Windows Services (or `start_24x7.bat`):**
   ```powershell
   Restart-Service AIBrainBackend
   Restart-Service AIBrainCaddy
   ```
3. **Verify Health, Startup Reconcile & Divergence (wait 15s):**
   - `GET http://127.0.0.1:8000/api/health` → `status: "HEALTHY"`, `mysql: true`, `mt5_bridge: true`, `watchdog: true`.
   - Startup reconciler automatically reconciles `SUBMITTING` rows (never re-sends; adopts matching `AB_` broker fills or marks orphaned rows `FAILED`) and checks ledger/broker divergence.
   - Run `POST /api/system/divergence-check` (or **Settings → Operational Hardening → Check Divergence Now**) → confirm `severity: "OK"`, `new_entries_blocked: false`.
4. **Resume Trading:** Confirm account is `DEMO` (or complete the 60s `LIVE <CODE>` challenge if switching to `LIVE`), then explicitly switch `execution_mode` back to `AUTO` / `COPILOT`.

---

## 3. Backup & Verified Restore (MySQL + Parquet + Off-VPS Copy)

Nightly scheduled task `AIBrain_Nightly_Backup` (02:30 UTC) creates a SHA-256-verified bundle in `backend/app/data/backups/` (keeping 14 days) and replicates it off-VPS to `BACKUP_OFFSITE_TARGET` (configured in `.env`: `rclone:b2:<bucket>`, `rclone:r2:<bucket>`, `s3://<bucket>/<prefix>`, or UNC/cloud-synced path).

1. **Stop backend before restoring live DB:** `Stop-Service AIBrainBackend`
2. **Pull bundle from off-VPS target (if VPS disk failed):**
   ```powershell
   rclone copy b2:aibrain-backups/backup_<STAMP>_utc C:\AIBrain\backend\app\data\backups\backup_<STAMP>_utc --checksum
   ```
3. **Verify every SHA-256 checksum first (MANDATORY — aborts on tamper/corruption):**
   ```powershell
   .\.venv\Scripts\python.exe -m backend.scripts.backup_restore verify --path backend\app\data\backups\backup_<STAMP>_utc
   ```
4. **Restore MySQL + Parquet (`--allow-live-db` required to overwrite `xm_trading_v2`):**
   ```powershell
   .\.venv\Scripts\python.exe -m backend.scripts.backup_restore restore --path backend\app\data\backups\backup_<STAMP>_utc --allow-live-db
   ```
5. **Start services & run Safe Restart verification** (Section 2).

---

## 4. Roll Back a Learning Change

Every Phase 6 learning mutation (rule promotion, parameter version, new combination) is versioned in `learning_change_log` with its exact `previous_state_json`.

1. **Inspect recent learning versions:**
   ```powershell
   Invoke-RestMethod -Uri http://127.0.0.1:8000/api/learning/changes -Headers $H
   ```
2. **Roll back target `version_number` (restores exact previous rule/param/combination state):**
   ```powershell
   Invoke-RestMethod -Method POST -Uri http://127.0.0.1:8000/api/learning/rollback/<VERSION_NUMBER> -Headers $H -Body '{"rolled_back_by":"operator"}'
   ```
3. **Verify:** Re-fetch `GET /api/learning/rules` and `GET /api/learning/changes` to confirm `rolled_back_at_utc` is populated and the prior rule/param version is active.
