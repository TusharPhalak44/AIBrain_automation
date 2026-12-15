# AIBrain V5 — HTTPS-Only Windows VPS Deployment Runbook

MetaTrader 5 (`terminal64.exe` + Python `MetaTrader5` DLL bridge) runs **exclusively on Windows**. Deploy AIBrain on a dedicated Windows Server VPS in the same region as XM Global's MT5 servers (e.g., London/Frankfurt) behind an HTTPS-only reverse proxy.

## 1. Security & Network Architecture
- **FastAPI Backend (`127.0.0.1:8000`)**: Strictly loopback-bound, **never** exposed to `0.0.0.0` or the public internet, and **never** run with `--reload` in production.
- **MySQL (`127.0.0.1:3306`)**: Strictly loopback-bound (`bind-address = 127.0.0.1` in `my.ini`) and blocked externally by Windows Firewall.
- **Caddy HTTPS Reverse Proxy (`:443` / `:80` ACME redirect)**: Terminates TLS 1.2/1.3 with automatic Let's Encrypt certificates, enforces HSTS + security headers, serves `frontend/dist`, and proxies `/api/*` and `/ws/*` to `127.0.0.1:8000`.
- **Secrets**: Stored strictly in `.env` (NTFS ACL restricted to the service account only) and encrypted in MySQL via `MASTER_ENCRYPTION_KEY`. Never commit `.env` or backup archives to git.

## 2. Pre-Flight Checklist
1. Copy `.env.example` to `.env` and fill in strong random values for `MASTER_ENCRYPTION_KEY` and `API_AUTH_TOKEN`, plus exact `CORS_ORIGINS=https://your-domain.com`.
2. Build the frontend production bundle:
   ```powershell
   cd C:\AIBrain\frontend
   npm ci
   npm run build
   ```
3. Edit `deploy\windows_vps\Caddyfile` with your real domain and email.
4. Configure XM Global MT5 terminal (`terminal64.exe`), attach `mt5_ea\PairChartBot.mq5` with `InpManagementMode = PROTECT_ONLY`, and set `MT5_FILES_DIR` in `.env` to your terminal's `MQL5\Files` path.
5. Install services, firewall rules, and nightly backup task (elevated PowerShell):
   ```powershell
   .\deploy\windows_vps\install_services.ps1 -InstallDir "C:\AIBrain"
   Start-Service AIBrainBackend
   Start-Service AIBrainCaddy
   ```

## 3. Backup & Restore Operations
- **Manual backup (MySQL + Parquet with SHA-256 manifest):**
  ```powershell
  .\.venv\Scripts\python.exe -m backend.scripts.backup_restore backup --retention 14
  ```
- **Verify backup checksums:**
  ```powershell
  .\.venv\Scripts\python.exe -m backend.scripts.backup_restore verify --path backend\app\data\backups\backup_YYYYMMDD_HHMMSS_utc
  ```
- **Restore backup (requires explicit `--allow-live-db` safety flag for `xm_trading_v2`):**
  ```powershell
  Stop-Service AIBrainBackend
  .\.venv\Scripts\python.exe -m backend.scripts.backup_restore restore --path backend\app\data\backups\backup_YYYYMMDD_HHMMSS_utc --allow-live-db
  Start-Service AIBrainBackend
  ```

## 4. Operational Monitoring
- Health probe: `GET https://your-domain.com/api/health`
- Hardening metrics (orders, rejects, gate hits, backups, RiskGovernor): `GET /api/system/metrics`
- Ledger-vs-Broker divergence audit (alerts Telegram on mismatch): `POST /api/system/divergence-check`
