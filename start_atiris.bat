@echo off
cd /d "%~dp0"

echo ======================================
echo       ATIRIS TRUE FOODS
echo ======================================

set "PYTHON=%~dp0venv314\Scripts\python.exe"

if not exist "%PYTHON%" (
    echo ERROR: Python 3.14 environment not found.
    echo Please check the venv314 folder.
    pause
    exit /b 1
)

echo Checking indiapins package...

"%PYTHON%" -c "import indiapins" >nul 2>&1

if errorlevel 1 (
    echo Installing indiapins...
    "%PYTHON%" -m pip install indiapins==1.1.0
)

echo Starting Atiris website...
echo.

"%PYTHON%" app.py

pause
