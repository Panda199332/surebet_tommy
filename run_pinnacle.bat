@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
rem One central Pinnacle collector. PINNAPI_KEY and SUREBET_PINNACLE_* are read from .env.
python -m surebet_scanner.pinnacle_hub
echo.
pause
