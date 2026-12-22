# Removes the scheduled task. Data, backups, .env and .venv are left in place.
param([string]$TaskName = "TradingAI")
$ErrorActionPreference = "Stop"
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    & (Join-Path $PSScriptRoot "stop.ps1") -TaskName $TaskName
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed '$TaskName'."
}
