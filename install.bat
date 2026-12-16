@echo off
setlocal
cd /d "%~dp0"
set "PYTHON=py -3"
%PYTHON% -c "import sys; assert (3,10) <= sys.version_info[:2] <= (3,14)" >nul 2>&1
if errorlevel 1 set "PYTHON=python"
%PYTHON% -c "import sys; assert (3,10) <= sys.version_info[:2] <= (3,14)" >nul 2>&1
if errorlevel 1 goto python_error
if not exist ".venv\Scripts\python.exe" goto create_env
".venv\Scripts\python.exe" -c "import sys,pathlib; assert pathlib.Path(sys.prefix).resolve()==pathlib.Path('.venv').resolve()" >nul 2>&1
if errorlevel 1 goto recreate_env
if not exist ".venv\project_path.txt" goto recreate_env
set /p OLD_PATH=<".venv\project_path.txt"
if /i not "%OLD_PATH%"=="%CD%" goto recreate_env
goto install_packages
:recreate_env
echo Recreating the local virtual environment for this folder.
rmdir /s /q ".venv"
if exist ".venv" goto failure
:create_env
%PYTHON% -m venv ".venv" || goto failure
>".venv\project_path.txt" echo %CD%
:install_packages
if not exist "local_data" mkdir "local_data"
if not exist ".venv\_tmp" mkdir ".venv\_tmp"
set "TEMP=%CD%\.venv\_tmp"
set "TMP=%CD%\.venv\_tmp"
set "PLAYWRIGHT_BROWSERS_PATH=%CD%\local_data\ms-playwright"
".venv\Scripts\python.exe" -m pip install --no-cache-dir -r requirements.txt || goto failure
".venv\Scripts\python.exe" -m playwright install chromium || goto failure
rmdir /s /q ".venv\_tmp" >nul 2>&1
".venv\Scripts\python.exe" manage.py migrate || goto failure
".venv\Scripts\python.exe" manage.py check || goto failure
".venv\Scripts\python.exe" manage.py collectstatic --noinput || goto failure
".venv\Scripts\python.exe" manage.py shell -c "from django.contrib.auth import get_user_model; import sys; sys.exit(0 if get_user_model().objects.filter(is_superuser=True).exists() else 1)" >nul 2>&1
if errorlevel 1 (
    echo Create your local administrator account.
    ".venv\Scripts\python.exe" manage.py createsuperuser || goto failure
)
echo Installation complete. Double-click StartDesk.bat.
>".venv\installed.ok" echo ready
exit /b 0
:python_error
echo Install 64-bit Python 3.11, 3.12 or 3.13 from python.org and enable PATH.
:failure
echo Installation failed. Check the messages above.
pause
exit /b 1
