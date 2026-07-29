@echo off
setlocal EnableExtensions EnableDelayedExpansion
rem ============================================================
rem start_pc_relay.bat - One-click launch for PC data relay
rem ============================================================
set "SCRIPT_DIR=%~dp0"
set "OUT_DIR=%SCRIPT_DIR%data"
set "ESP32_HOST=powermon.local"
set "ESP32_IP="
set "FLUSH_EVERY=1000"
set "CONDA_ENV=pmon"
set "CONTROL_PORT=8765"

rem Point to the public transit directory on the Linux server (ensure SSH alias 'AI' is configured)
set "UPLOAD_DEST=ai-server:/path/to/shared_power_traces/"

set "COMPRESSION=gzip"
set "SSH_HOST=ai-server"

cd /d "%SCRIPT_DIR%" || ( echo [ERR] cd failed & pause & exit /b 1 )
if not exist "%SCRIPT_DIR%pc_relay.py" ( echo [ERR] pc_relay.py missing & pause & exit /b 1 )
if not exist "%OUT_DIR%" mkdir "%OUT_DIR%"

rem -- Conda environment --
set "CONDA_BASE="
where conda >nul 2>nul && for /f "delims=" %%i in ('conda info --base') do set "CONDA_BASE=%%i"
if not defined CONDA_BASE (
    for %%p in ("C:\ProgramData\miniconda3" "%USERPROFILE%\miniconda3" "%USERPROFILE%\anaconda3") do (
        if exist "%%~p\Scripts\activate.bat" set "CONDA_BASE=%%~p"
    )
)
if defined CONDA_BASE if exist "!CONDA_BASE!\Scripts\activate.bat" (
    call "!CONDA_BASE!\Scripts\activate.bat" %CONDA_ENV% >nul 2>nul
)
where python >nul 2>nul || ( echo [ERR] python not in PATH & pause & exit /b 1 )

rem ============================================================
rem Build arguments and launch pc_relay.py
rem ============================================================
set "ARGS=--esp32-host %ESP32_HOST% --out-dir "%OUT_DIR%" --flush-every %FLUSH_EVERY%"
if defined ESP32_IP set "ARGS=%ARGS% --esp32-ip %ESP32_IP%"
set "ARGS=%ARGS% --control-port %CONTROL_PORT% --compression %COMPRESSION%"
if defined UPLOAD_DEST set "ARGS=%ARGS% --upload-dest "%UPLOAD_DEST%""
if defined SSH_HOST set "ARGS=%ARGS% --ssh-tunnel-host %SSH_HOST%"

echo.
echo ============================================================
echo pc_relay.py - ESP32 Power Monitor Relay
echo ============================================================
echo.
python pc_relay.py %ARGS%

echo.
echo [i] Exit code: %ERRORLEVEL%.
pause
endlocal
