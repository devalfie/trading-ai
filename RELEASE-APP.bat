@echo off
REM Build a signed release of the Android app. See docs\android.md.
cd /d "%~dp0"
set PY=.venv\Scripts\python.exe
if not exist "%PY%" set PY=python
"%PY%" scripts\android_release.py %*
set CODE=%ERRORLEVEL%
pause
exit /b %CODE%
