<#
Everything in one go: install, ask for the two settings, start, check.
Run again at any time; it keeps what is already there.

    powershell -ExecutionPolicy Bypass -File deploy\windows\setup.ps1
#>
[CmdletBinding()]
param(
    [string]$Python,
    [string]$BasePython,
    [switch]$NoPower,
    [switch]$NonInteractive
)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

# install.ps1 limits .env to this account. Creating it first means the keys typed
# below are written into a file that is already private.
$envFile = Join-Path $Root ".env"
if (-not (Test-Path $envFile)) { New-Item -ItemType File $envFile | Out-Null }
# install.ps1 builds .venv with "python": put the chosen one first.
if ($BasePython) { $env:Path = (Split-Path $BasePython) + ";" + $env:Path }

$install = @{ NoStart = $true }
if ($Python) { $install.Python = $Python }
if ($NoPower) { $install.NoPower = $true }
& (Join-Path $PSScriptRoot "install.ps1") @install
if (-not $Python) { $Python = Join-Path $Root ".venv\Scripts\python.exe" }
$configure = Join-Path $PSScriptRoot "configure.py"

if (-not $NonInteractive) {
    & $Python $configure configure
    if ($LASTEXITCODE -ne 0) { throw "The settings step did not finish. Run setup.ps1 again." }
}

# Days recorded on GitHub so far. Only on a laptop with no database yet, and
# before the engine creates one: the two can't be merged later.
& $Python (Join-Path $Root "scripts\forward_report.py") adopt
if ($LASTEXITCODE -ne 0) {
    if ($NonInteractive) { Write-Warning "Starting without the record kept on GitHub." }
    else {
        $answer = Read-Host "Start without it? The year of proof would begin again [y/N]"
        if ($answer -ne "y") { throw "Stopped. Check the internet connection and run setup.ps1 again." }
    }
}

# A second run must restart the engine so that new settings are used.
if (Test-Path (Join-Path $Root "data\supervisor.pid")) { & (Join-Path $PSScriptRoot "stop.ps1") }
& (Join-Path $PSScriptRoot "start.ps1")

Write-Host "Waiting for the engine to start (up to 5 minutes)..."
for ($i = 0; $i -lt 60; $i++) {
    try {
        Invoke-WebRequest http://127.0.0.1:8765/healthz -UseBasicParsing -TimeoutSec 3 | Out-Null
        break
    } catch { Start-Sleep -Seconds 5 }
}

if (-not $NonInteractive -and (Get-Command tailscale -ErrorAction SilentlyContinue)) {
    $answer = Read-Host "Let your own Tailscale devices reach the phone app service? [Y/n]"
    if ($answer -ne "n") { & tailscale serve --bg 8765 }
}

& $Python $configure check
