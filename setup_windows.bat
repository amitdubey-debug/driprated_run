@echo off
setlocal EnableDelayedExpansion
title PersoneDrip — Setup

echo ============================================================
echo  PersoneDrip Browser Automation — Windows Setup
echo ============================================================
echo.

REM ── Check Python ──────────────────────────────────────────────
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found.
    echo         Download from: https://www.python.org/downloads/
    echo         Make sure to tick "Add Python to PATH" during install.
    pause
    exit /b 1
)
for /f "tokens=*" %%i in ('python --version') do echo [OK] %%i
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if errorlevel 1 (
    echo [ERROR] Python 3.10 or newer is required. Python 3.12 is recommended.
    pause
    exit /b 1
)

echo.
echo ── Creating virtual environment ──────────────────────────────
python -m venv venv
if errorlevel 1 (
    echo [ERROR] Failed to create virtual environment.
    pause
    exit /b 1
)
echo [OK] venv created

echo.
echo ── Activating virtual environment ────────────────────────────
call venv\Scripts\activate.bat

echo.
echo ── Installing Python dependencies ────────────────────────────
pip install --upgrade pip --quiet
if exist requirements.lock.txt (
    python -m pip install -r requirements.lock.txt
) else (
    python -m pip install -r requirements.txt
)
if errorlevel 1 (
    echo [ERROR] pip install failed.
    pause
    exit /b 1
)
echo [OK] Python packages installed

echo.
echo ── Browser requirement ─────────────────────────────────────
echo [INFO] This runner uses installed Google Chrome: BROWSER_CHANNEL=chrome.
echo [INFO] Install or update Google Chrome before the first run.
echo [INFO] The configured minimum Chrome version is checked at startup.

echo.
echo ── Creating data directories ─────────────────────────────────
if not exist data\profiles    mkdir data\profiles
if not exist data\logs        mkdir data\logs
if not exist data\screenshots mkdir data\screenshots
echo [OK] Directories ready

echo.
echo ── Creating .env from example ────────────────────────────────
if not exist .env (
    copy .env.example .env >nul
    echo [OK] .env created — edit it to add your proxy settings
) else (
    echo [OK] .env already exists — skipping
)

echo.
echo ============================================================
echo  Setup complete!
echo ============================================================
echo.
echo  Copy your private .env and residential_proxies.txt into this folder.
echo  Open this folder in VS Code and select venv\Scripts\python.exe.
echo  Read SETUP_OTHER_LAPTOP.md for commands and platform notes.
echo.
echo  Full help:
echo    python main.py --help
echo.
echo  Remember to activate venv in new terminals:
echo    venv\Scripts\activate
echo.
pause
