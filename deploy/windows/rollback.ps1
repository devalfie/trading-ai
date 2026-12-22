# Goes back to the version that ran before the last update.
[CmdletBinding()]
param([switch]$RestoreDatabase)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Run this from PowerShell started with 'Run as administrator'." }
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$arguments = @((Join-Path $PSScriptRoot "update.py"), "rollback")
if ($RestoreDatabase) { $arguments += "--restore-database" }
& $Python @arguments
exit $LASTEXITCODE
