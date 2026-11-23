@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
rem Odds-API soft feed (this branch default). The TLS scanner keeps 8765; this one uses 8766.
rem ODDSAPI_KEY / PINNAPI_KEY / SUREBET_* are read from .env
rem Start run_pinnacle.bat first, then uncomment the hub source below.
if not defined SUREBET_SOFT_SOURCE set SUREBET_SOFT_SOURCE=oddsapi
if not defined SUREBET_PAGE_PORT set SUREBET_PAGE_PORT=8766
rem set SUREBET_PINNACLE_SOURCE=hub
python -m surebet_scanner
echo.
pause
