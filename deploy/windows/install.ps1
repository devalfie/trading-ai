<#
Installs the paper-trading appliance: virtual environment, Task Scheduler task
that starts at boot, and power settings so the laptop stays awake on mains.

Run from an elevated PowerShell in the repository:
    powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1

  -Python PATH   use this Python instead of creating .venv
  -NoPower       leave sleep and lid settings alone
  -NoStart       register the task but do not start it
#>
[CmdletBinding()]
param(
    [string]$Python,
    [switch]$NoPower,
    [switch]$NoStart,
    [string]$TaskName = "TradingAI"
)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$admin = ([Security.Principal.WindowsPrincipal]$identity).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Run this from PowerShell started with 'Run as administrator'." }

function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed ($LASTEXITCODE)" }
}

if (-not $Python) {
    $venv = Join-Path $Root ".venv"
    $Python = Join-Path $venv "Scripts\python.exe"
    if (-not (Test-Path $Python)) { Invoke-Checked "python" @("-m", "venv", $venv) }
    Invoke-Checked $Python @("-c", "import sys; assert (3, 11) <= sys.version_info < (3, 14), 'Python 3.11-3.13 is required'")
    # The exact, hash-checked versions the tests run with: a different patch release
    # of pandas alone has changed what the engine decides. Never install anything else.
    & $Python -m pip install --quiet --require-hashes -r (Join-Path $Root "requirements\deploy.lock")
    if ($LASTEXITCODE -ne 0) {
        throw ("The tested library versions could not be installed, so no other versions were " +
            "put in their place. Check the internet connection and run setup.ps1 again.")
    }
    Invoke-Checked $Python @("-m", "pip", "install", "--quiet", "--no-deps", "-e", $Root)
}
$Python = (Get-Command $Python).Source

# chmod does nothing on Windows, and a folder under C:\ is readable by every
# local account. Limit the database, backups, logs and .env to this user,
# SYSTEM and administrators.
function Protect-Path([string]$Path, [string]$Inherit) {
    Invoke-Checked "icacls" @($Path, "/inheritance:r", "/grant:r",
        "*S-1-5-18:${Inherit}F", "*S-1-5-32-544:${Inherit}F",
        "*$($identity.User.Value):${Inherit}F", "/q")
}
foreach ($name in "data", "logs") {
    $dir = Join-Path $Root $name
    New-Item -ItemType Directory -Force $dir | Out-Null
    Protect-Path $dir "(OI)(CI)"
}
# The task's repeating trigger can fire before start.ps1 is run. On a laptop with no
# database yet, hold the engine until then: setup.ps1 first brings over the record
# kept on GitHub, which can't be merged with a database the engine has made.
if ($NoStart -and -not (Test-Path (Join-Path $Root "data\trading.db"))) {
    Set-Content -Path (Join-Path $Root "data\appliance.stop") -Encoding ascii `
        -Value "waiting for start.ps1"
}
$envFile = Join-Path $Root ".env"
if (Test-Path $envFile) { Protect-Path $envFile "" }

$supervisor = Join-Path $PSScriptRoot "supervisor.py"
$action = New-ScheduledTaskAction -Execute $Python -Argument "`"$supervisor`"" -WorkingDirectory $Root
# At boot, and every minute as a watchdog for the supervisor itself
# (ignored while it is already running).
$boot = New-ScheduledTaskTrigger -AtStartup
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1)
# S4U: runs whether or not anyone is logged on, and no password is stored.
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($boot, $repeat) `
    -Principal $principal -Settings $settings -Force | Out-Null
Write-Host "Registered scheduled task '$TaskName'."

if (-not $NoPower) {
    Invoke-Checked "powercfg" @("/change", "standby-timeout-ac", "0")
    Invoke-Checked "powercfg" @("/change", "hibernate-timeout-ac", "0")
    # Closing the lid on mains power does nothing. Battery behaviour is unchanged.
    & powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
    & powercfg /setactive SCHEME_CURRENT
    Write-Host "Sleep and hibernate are off on mains power; closing the lid does nothing."
}

if (-not $NoStart) {
    & (Join-Path $PSScriptRoot "start.ps1") -TaskName $TaskName
}
Write-Host ""
Write-Host "Status:  powershell -ExecutionPolicy Bypass -File deploy\windows\status.ps1"
Write-Host "Phone:   tailscale serve --bg 8765   (see docs\windows.md)"
