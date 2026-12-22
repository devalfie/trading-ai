# Gets the newest version. If it does not start properly, the old one is put back.
[CmdletBinding()]
param()
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Run this from PowerShell started with 'Run as administrator'." }
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$arguments = @((Join-Path $PSScriptRoot "update.py"), "update")
& $Python @arguments
exit $LASTEXITCODE
