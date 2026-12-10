@echo off
chcp 65001 >nul
title BackSeat Beats
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto update

echo First-time setup - this takes a minute or two...
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -m venv .venv
) else (
    python -m venv .venv
)
if not exist ".venv\Scripts\python.exe" (
    echo.
    echo Python is needed. Install it from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" during setup, then run this again.
    pause
    exit /b 1
)

:update
echo Checking for updates (keeps YouTube downloads working)...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -U "yt-dlp[default]"

".venv\Scripts\python.exe" app.py
pause
