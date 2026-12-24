# Stops the engine cleanly (positions are kept) and keeps it stopped, also
# after a reboot, until start.ps1.
param([string]$TaskName = "TradingAI")
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$data = Join-Path $Root "data"
New-Item -ItemType Directory -Force $data | Out-Null
Set-Content -Path (Join-Path $data "appliance.stop") -Value "stopped by stop.ps1" -Encoding ascii
$pidFile = Join-Path $data "supervisor.pid"
for ($i = 0; $i -lt 90 -and (Test-Path $pidFile); $i++) { Start-Sleep -Seconds 1 }
# The pid file goes just before the process ends. While the task still counts as
# running, start.ps1 is ignored and nothing restarts until the next watchdog run.
for ($i = 0; $i -lt 30 -and (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue).State -eq "Running"; $i++) {
    Start-Sleep -Seconds 1
}
Disable-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null
if (Test-Path $pidFile) {
    Stop-ScheduledTask -TaskName $TaskName
    Write-Warning "The supervisor did not stop by itself; the task was ended."
} else {
    Write-Host "Stopped."
}
