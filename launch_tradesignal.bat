@echo off
setlocal EnableExtensions
cd /d "%~dp0"

if "%PORT%"=="" set PORT=5000
set PYTHONUTF8=1
set PYTHONUNBUFFERED=1

REM 1. Locate Python (python or py -3); auto-install via winget if missing
set "PY_CMD="
where python >nul 2>&1 && set "PY_CMD=python"
if not defined PY_CMD (
    where py >nul 2>&1 && py -3 --version >nul 2>&1 && set "PY_CMD=py -3"
)

if not defined PY_CMD (
    echo Python not found. Attempting automatic install via winget...
    where winget >nul 2>&1
    if errorlevel 1 (
        echo ERROR: Python 3.12+ is required and winget is unavailable.
        echo Please install Python from https://www.python.org/downloads/ and check "Add Python to PATH".
        pause
        exit /b 1
    )
    winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
    for /f "delims=" %%P in ('dir /b /s "%LocalAppData%\Programs\Python\Python3*\python.exe" 2^>nul') do set "PY_CMD=%%P"
    if not defined PY_CMD (
        echo Python installed. Please close and re-run launch_tradesignal.bat so PATH refreshes.
        pause
        exit /b 0
    )
)

REM 2. Create virtual environment if missing
if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment in .venv...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo ERROR: Failed to create .venv.
        pause
        exit /b 1
    )
)

call ".venv\Scripts\activate.bat"

REM 3. Ensure all required dependencies are installed/up-to-date
echo Checking Python dependencies...
python -m pip install --disable-pip-version-check -q --upgrade pip
pip install --disable-pip-version-check -q -r requirements.txt pytz
if errorlevel 1 (
    echo ERROR: Failed to install dependencies from requirements.txt.
    pause
    exit /b 1
)

REM 4. Initialize .env if missing and template exists
if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo Created .env from .env.example. Add your Kite API keys in Settings or .env.
    )
)

REM 5. Start backend server and open browser
echo Starting TradeSignal backend on port %PORT%...
start "TradeSignal Backend" /B python "%~dp0app\backend\server.py" > "%~dp0server.log" 2>&1

timeout /t 3 /nobreak > nul
echo Opening http://localhost:%PORT%/ ...
start "" "http://localhost:%PORT%/"

echo TradeSignal is running. Logs: %~dp0server.log
echo Close this window or press Ctrl+C to stop.
pause > nul
