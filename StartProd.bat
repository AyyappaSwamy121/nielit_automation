@echo off
setlocal
cd /d "%~dp0"

set "DATA_DIR=%~dp0local_data"
if not exist "%DATA_DIR%\tmp" mkdir "%DATA_DIR%\tmp"
if not exist "%~dp0logs" mkdir "%~dp0logs"
if not exist "%~dp0staticfiles" mkdir "%~dp0staticfiles"

set "TEMP=%DATA_DIR%\tmp"
set "TMP=%DATA_DIR%\tmp"
set "PLAYWRIGHT_BROWSERS_PATH=%DATA_DIR%\ms-playwright"

if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY=%~dp0.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

"%PY%" manage.py collectstatic --noinput
if errorlevel 1 exit /b 1

"%PY%" manage.py migrate --noinput
if errorlevel 1 exit /b 1

echo Starting NIELIT_Django production server via Waitress (1 process, 4 threads) on 0.0.0.0:8000...
"%PY%" -m waitress --listen=0.0.0.0:8000 --threads=4 config.wsgi:application
