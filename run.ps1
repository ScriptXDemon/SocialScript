# SocialV_1 - Windows launcher (non-Whonix dev mode)
# Run:  powershell -ExecutionPolicy Bypass -File run.ps1
#
# Creates a venv, installs deps, and starts the dashboard.

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

Write-Host "SocialV_1 - Windows dev launcher" -ForegroundColor Cyan

# 1. venv
if (-not (Test-Path "venv")) {
    Write-Host "[*] Creating virtualenv..."
    python -m venv venv
}
$py = Join-Path $Root "venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "[!] venv python not found. Install Python 3.11+ and retry." -ForegroundColor Red
    exit 1
}

# 2. deps
& $py -m pip install --upgrade pip
& $py -m pip install -r requirements.txt

# 3. browsers (first run only)
if (-not (Test-Path "$env:USERPROFILE\.cache\camoufox")) {
    Write-Host "[*] Installing Camoufox browser (first run)..."
    & $py -m camoufox fetch
}
& $py -m playwright install firefox

# 4. run dashboard
Write-Host "[*] Starting dashboard at http://127.0.0.1:8080  (Ctrl+C to stop)" -ForegroundColor Green
& $py dashboard.py
