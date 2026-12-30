<#
Checks buying, selling, stop-losses and the emergency stop on your Alpaca PAPER
account. Run it once after saving the paper keys, while the US market is open
(14:30 to 21:00 UK time most of the year), before the engine has bought anything.

It stops the engine, buys and sells about $15 of one stock in practice money,
and starts the engine again. The result is also kept in logs\alpaca-check.txt.
#>
[CmdletBinding()]
param([string]$TaskName = "TradingAI")
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Run this from PowerShell started with 'Run as administrator'." }
$Python = Join-Path $Root ".venv\Scripts\python.exe"

# If you had stopped the engine yourself, it stays stopped afterwards.
$wasStopped = Test-Path (Join-Path $Root "data\appliance.stop")
$code = 1
Push-Location $Root          # .env is read from here
try {
    & (Join-Path $PSScriptRoot "stop.ps1") -TaskName $TaskName
    $env:PYTHONUTF8 = "1"
    $env:PYTHONUNBUFFERED = "1"
    & $Python (Join-Path $Root "scripts\check_alpaca_paper.py") --run |
        Tee-Object -FilePath (Join-Path $Root "logs\alpaca-check.txt")
    $code = $LASTEXITCODE
} finally {
    Pop-Location
    if (-not $wasStopped) { & (Join-Path $PSScriptRoot "start.ps1") -TaskName $TaskName }
}
exit $code
