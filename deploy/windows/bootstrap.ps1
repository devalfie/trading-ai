<#
One line on a new laptop (PowerShell, "Run as administrator"):

    irm https://raw.githubusercontent.com/devalfie/trading-ai/main/deploy/windows/bootstrap.ps1 | iex

Installs Git and Python if they are missing, downloads the project to
C:\trading-ai and runs setup.ps1. Running it again is safe.

TRADING_AI_FOLDER chooses another folder; TRADING_AI_UNATTENDED=1 asks nothing
and leaves power settings alone (used by the automated test).
#>
& {
    $ErrorActionPreference = "Stop"
    $folder = if ($env:TRADING_AI_FOLDER) { $env:TRADING_AI_FOLDER } else { "C:\trading-ai" }
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $admin) { throw "Start PowerShell with 'Run as administrator', then paste the line again." }

    function Update-Path {
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
            [Environment]::GetEnvironmentVariable("Path", "User")
    }
    function Find-Python {
        # The "py" launcher first: a bare "python" may be the Microsoft Store stub.
        foreach ($candidate in @(@("py", "-3.12"), @("py", "-3.13"), @("py", "-3.11"), @("python"))) {
            if (-not (Get-Command $candidate[0] -ErrorAction SilentlyContinue)) { continue }
            $rest = @($candidate | Select-Object -Skip 1)
            try {
                $path = & $candidate[0] @rest -c "import sys; print(sys.executable if (3,11) <= sys.version_info < (3,14) else '')" 2>$null
            } catch { continue }
            if ($LASTEXITCODE -eq 0 -and $path) { return $path }
        }
    }
    function Install-Package([string]$Id) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            throw "winget is missing. Install 'App Installer' from the Microsoft Store, then paste the line again."
        }
        Write-Host "Installing $Id ..."
        winget install --id $Id --exact --silent --accept-package-agreements --accept-source-agreements
        Update-Path
    }

    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Install-Package "Git.Git" }
    if (-not (Find-Python)) { Install-Package "Python.Python.3.12" }
    $python = Find-Python
    if (-not $python) { throw "Python is installed but not found. Close this window and paste the line again." }

    if (-not (Test-Path (Join-Path $folder ".git"))) {
        git clone https://github.com/devalfie/trading-ai $folder
        if ($LASTEXITCODE -ne 0) { throw "The download failed." }
    }
    $options = @("-BasePython", $python)
    if ($env:TRADING_AI_UNATTENDED -eq "1") { $options += "-NonInteractive", "-NoPower" }
    powershell -ExecutionPolicy Bypass -File (Join-Path $folder "deploy\windows\setup.ps1") @options
}
