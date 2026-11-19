@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
rem Odds-API soft feed (this branch default). Port 8766 so a main Goldbet scanner can keep 8765.
rem ODDSAPI_KEY / PINNAPI_KEY / SUREBET_* are read from .env
if not defined SUREBET_SOFT_SOURCE set SUREBET_SOFT_SOURCE=oddsapi
if not defined SUREBET_PAGE_PORT set SUREBET_PAGE_PORT=8766
python -m surebet_scanner
echo.
pause
