@echo off
REM Build a signed release of the Android app and publish it on GitHub, where the phone
REM gets it from. RELEASE-APP.bat --build-only publishes nothing. See docs\android.md.
cd /d "%~dp0"
set PY=.venv\Scripts\python.exe
if not exist "%PY%" set PY=python
set WHAT=%*
if "%~1"=="" set WHAT=--publish
"%PY%" scripts\android_release.py %WHAT%
set CODE=%ERRORLEVEL%
pause
exit /b %CODE%
