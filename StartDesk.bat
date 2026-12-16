@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\installed.ok" goto setup
if not exist ".venv\project_path.txt" goto setup
set /p OLD_PATH=<".venv\project_path.txt"
if /i not "%OLD_PATH%"=="%CD%" goto setup
".venv\Scripts\python.exe" -c "import django, openpyxl, playwright, PIL" >nul 2>&1
if errorlevel 1 goto setup
goto start
:setup
call install.bat || exit /b 1
:start
".venv\Scripts\python.exe" manage.py migrate || goto failure
".venv\Scripts\python.exe" manage.py check || goto failure
set "PORT=8765"
if not "%~1"=="" set "PORT=%~1"
echo Open http://127.0.0.1:%PORT%/ in your browser.
start "" "http://127.0.0.1:%PORT%/"
".venv\Scripts\python.exe" manage.py runserver 127.0.0.1:%PORT% --noreload --insecure
:failure
pause
