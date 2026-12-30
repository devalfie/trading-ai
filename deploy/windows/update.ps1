# Gets the newest version that passed its automated checks. If it does not start properly, the old one is put back.
[CmdletBinding()]
param([switch]$Unchecked)      # -Unchecked: do not ask GitHub about the checks
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Run this from PowerShell started with 'Run as administrator'." }
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$arguments = @((Join-Path $PSScriptRoot "update.py"), "update")
if ($Unchecked) { $arguments += "--unchecked" }
& $Python @arguments
exit $LASTEXITCODE
