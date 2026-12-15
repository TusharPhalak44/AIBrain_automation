# AIBrain V5 — Windows VPS HTTPS-Only Service, Firewall & Nightly Backup Installer
# Run in an elevated PowerShell prompt on the Windows VPS hosting XM Global MT5.
# Prerequisites: Python 3.12 (.venv built), frontend/dist built, Caddy installed, NSSM installed.

param(
    [string]$InstallDir = "C:\AIBrain",
    [string]$CaddyExe = "C:\Program Files\Caddy\caddy.exe",
    [string]$NssmExe = "C:\Program Files\NSSM\nssm.exe",
    [string]$BackupTimeUtc = "02:30"
)

$ErrorActionPreference = "Stop"

Write-Host "[1/4] Enforcing Windows Firewall rules (HTTPS-only external access; block 3306 & 8000)..." -ForegroundColor Cyan
New-NetFirewallRule -DisplayName "AIBrain Allow HTTPS 443" -Direction Inbound -Protocol TCP -LocalPort 443 -Action Allow -ErrorAction SilentlyContinue | Out-Null
New-NetFirewallRule -DisplayName "AIBrain Allow HTTP ACME 80" -Direction Inbound -Protocol TCP -LocalPort 80 -Action Allow -ErrorAction SilentlyContinue | Out-Null
New-NetFirewallRule -DisplayName "AIBrain Block External Backend 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -RemoteAddress Any -Action Block -ErrorAction SilentlyContinue | Out-Null
New-NetFirewallRule -DisplayName "AIBrain Block External MySQL 3306" -Direction Inbound -Protocol TCP -LocalPort 3306 -RemoteAddress Any -Action Block -ErrorAction SilentlyContinue | Out-Null

Write-Host "[2/4] Registering AIBrain FastAPI Backend Windows Service (loopback 127.0.0.1:8000, NO --reload)..." -ForegroundColor Cyan
$PythonExe = Join-Path $InstallDir ".venv\Scripts\python.exe"
$LogDir = Join-Path $InstallDir "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

& $NssmExe install AIBrainBackend $PythonExe "-m uvicorn backend.app.api.server:app --host 127.0.0.1 --port 8000"
& $NssmExe set AIBrainBackend AppDirectory $InstallDir
& $NssmExe set AIBrainBackend AppStdout (Join-Path $LogDir "backend_stdout.log")
& $NssmExe set AIBrainBackend AppStderr (Join-Path $LogDir "backend_stderr.log")
& $NssmExe set AIBrainBackend AppRestartDelay 5000
& $NssmExe set AIBrainBackend Start SERVICE_AUTO_START

Write-Host "[3/4] Registering Caddy HTTPS Reverse Proxy Windows Service..." -ForegroundColor Cyan
$Caddyfile = Join-Path $InstallDir "deploy\windows_vps\Caddyfile"
& $NssmExe install AIBrainCaddy $CaddyExe "run --config `"$Caddyfile`" --adapter caddyfile"
& $NssmExe set AIBrainCaddy AppDirectory $InstallDir
& $NssmExe set AIBrainCaddy AppStdout (Join-Path $LogDir "caddy_stdout.log")
& $NssmExe set AIBrainCaddy AppStderr (Join-Path $LogDir "caddy_stderr.log")
& $NssmExe set AIBrainCaddy Start SERVICE_AUTO_START

Write-Host "[4/4] Registering Nightly MySQL + Parquet Backup Scheduled Task (retention=14)..." -ForegroundColor Cyan
$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "-m backend.scripts.backup_restore backup --retention 14" -WorkingDirectory $InstallDir
$Trigger = New-ScheduledTaskTrigger -Daily -At $BackupTimeUtc
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "AIBrain_Nightly_Backup" -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null

Write-Host "Setup complete. Start services with: Start-Service AIBrainBackend; Start-Service AIBrainCaddy" -ForegroundColor Green
