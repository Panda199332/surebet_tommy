@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
rem Goldbet collection mode: tls (direct request, browser fingerprint) or browser (Edge fetch)
set SUREBET_GOLDBET_FETCH=tls
cd /d "%~dp0"
rem OPENAI_API_KEY and SUREBET_LLM_* are read from .env (see env.example)
python -m surebet_scanner
echo.
pause
