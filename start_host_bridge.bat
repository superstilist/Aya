@echo off
REM Start the Aya host browser bridge — Aya's OWN browser (Camoufox).
REM Camoufox is a separate Firefox build with its own profile in .aya_camoufox,
REM so Aya never touches your Chrome/Edge profile, tabs or history.

cd /d "%~dp0"

set "TOKEN="
for /f "tokens=2 delims==" %%a in ('findstr /b "AYA_HOST_BRIDGE_TOKEN=" .env 2^>nul') do set "TOKEN=%%a"

if "%TOKEN%"=="" (
    echo WARNING: AYA_HOST_BRIDGE_TOKEN is not set in .env
    echo          Anyone on your network could drive this browser.
    echo.
)

if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

echo Checking Aya's browser (Camoufox)...
"%PY%" -c "from camoufox.pkgman import installed_verstr" >nul 2>&1
if errorlevel 1 (
    echo   Camoufox is not installed yet. Installing it now, this is a one-time
    echo   download of about 150 MB.
    echo.
    "%PY%" -m pip install "camoufox[geoip]"
    "%PY%" -m camoufox fetch
    echo.
)

echo Starting Aya host browser bridge...
echo   Aya reaches it at http://host.docker.internal:9334
echo   Aya's browser window is hers alone; yours stays untouched.
echo   Close this window to stop it.
echo.

"%PY%" host_bridge.py
pause
