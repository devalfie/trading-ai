param([string]$TaskName = "TradingAI")
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Remove-Item (Join-Path $Root "data\appliance.stop") -ErrorAction SilentlyContinue
Enable-ScheduledTask -TaskName $TaskName | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Started '$TaskName'."
