# Says in plain words what works and what does not. Changes nothing.
param([string]$Python)
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $Python) { $Python = Join-Path $Root ".venv\Scripts\python.exe" }
& $Python (Join-Path $PSScriptRoot "configure.py") check
exit $LASTEXITCODE
