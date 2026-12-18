
@echo off
REM Trading AI — Windows Quick Start
REM Run this to launch the trading AI platform with one click!
REM
REM This script:
REM   1. Checks Python version
REM   2. Installs dependencies
REM   3. Runs the interactive launcher
REM
REM No configuration needed — everything is automated!

setlocal enabledelayedexpansion

echo.
echo ============================================================
echo   Trading AI - Windows Launcher
echo ============================================================
echo.

REM Check if Python is available
python --version >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python is not installed or not in PATH
    echo Download Python 3.11+ from https://www.python.org/downloads/
    echo Make sure to check "Add Python to PATH" during installation
    pause
    exit /b 1
)

REM Get Python version
for /f "tokens=2" %%i in ('python --version 2^>^&1') do set PYTHON_VERSION=%%i
echo Detected Python: %PYTHON_VERSION%
echo.

REM Run the launcher
echo Launching Trading AI...
python run.py

if errorlevel 1 (
    echo.
    echo ERROR: Launcher failed
    echo Try running manually:
    echo   python run.py
    pause
    exit /b 1
)

pause
