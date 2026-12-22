param([string]$TaskName = "TradingAI", [string]$Python)
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $Python) { $Python = Join-Path $Root ".venv\Scripts\python.exe" }
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($task) { Write-Host "Task '$TaskName': $($task.State)" } else { Write-Host "Task '$TaskName' is not installed." }
try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:8765/healthz" -UseBasicParsing -TimeoutSec 5
    Write-Host "Engine: $($r.Content)"
} catch {
    Write-Host "Engine: not answering on 127.0.0.1:8765"
}
Push-Location $Root
try { & $Python -m trading_ai.runtime.health } finally { Pop-Location }
