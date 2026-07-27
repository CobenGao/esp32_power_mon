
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
set "UPLOAD_DEST=ai-server:/path/to/esp32_power_mon/server_analysis/data/"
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
rem SSH Tunnel: functional health check + auto-rebuild
rem
rem Old logic only ran "ss -tlnp | grep :8765" on the server,
rem which passes even when the tunnel is half-open / stale
rem (sshd still holds the LISTEN socket but forwarding is dead).
rem
rem New logic actually sends an HTTP request through the tunnel
rem and checks for a valid JSON response.
rem ============================================================
set "TUNNEL_OK=0"

rem -- Step 1: end-to-end health check through the tunnel --------
for /f "usebackq delims=" %%R in (`ssh -o ClearAllForwardings=yes -o ConnectTimeout=5 -o BatchMode=yes %SSH_HOST% "curl -s --connect-timeout 3 --max-time 5 http://127.0.0.1:%CONTROL_PORT%/health 2>/dev/null" 2^>nul`) do (
    echo %%R | findstr /C:"ok" >nul 2>nul && set "TUNNEL_OK=1"
)

if "!TUNNEL_OK!"=="1" (
    echo [i] SSH tunnel verified functional.
    goto :tunnel_done
)

echo [i] SSH tunnel not functional or absent, rebuilding...

rem -- Step 2: release stale port on server side -----------------
rem    fuser -k kills whichever sshd process holds the port.
rem    This also resets the TCP connection, causing the old
rem    local ssh.exe to exit on its own via ServerAliveInterval.
ssh -o ClearAllForwardings=yes -o ConnectTimeout=5 -o BatchMode=yes %SSH_HOST% "fuser -k %CONTROL_PORT%/tcp 2>/dev/null; sleep 1" >nul 2>nul

rem -- Step 3: best-effort cleanup of stale local ssh.exe --------
rem    Only targets ssh.exe whose command line contains our
rem    specific "-R 8765" forwarding spec.  Other SSH sessions
rem    (e.g. interactive login, RemoteForward 2222) are untouched.
rem    Failure here is non-fatal; Step 2 is the primary fix.
for /f "tokens=2 delims=," %%p in ('wmic process where "name='ssh.exe'" get commandline^,processid /format:csv 2^>nul ^| findstr /C:"-R %CONTROL_PORT%"') do (
    taskkill /pid %%p /f >nul 2>nul
)
timeout /t 1 /nobreak >nul

rem -- Step 4: start fresh tunnel --------------------------------
start "" /B ssh -o ClearAllForwardings=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o TCPKeepAlive=yes -N -R %CONTROL_PORT%:127.0.0.1:%CONTROL_PORT% %SSH_HOST%
echo [i] SSH tunnel starting...

rem -- Step 5: wait and verify (up to 5 attempts x 2s = 10s) ----
set "TUNNEL_OK=0"
for /L %%i in (1,1,5) do (
    if "!TUNNEL_OK!"=="0" (
        timeout /t 2 /nobreak >nul
        for /f "usebackq delims=" %%R in (`ssh -o ClearAllForwardings=yes -o ConnectTimeout=5 -o BatchMode=yes %SSH_HOST% "curl -s --connect-timeout 3 --max-time 5 http://127.0.0.1:%CONTROL_PORT%/health 2>/dev/null" 2^>nul`) do (
            echo %%R | findstr /C:"ok" >nul 2>nul && set "TUNNEL_OK=1"
        )
        if "!TUNNEL_OK!"=="1" (
            echo [i] SSH tunnel established and verified ^(attempt %%i^).
        )
    )
)
if "!TUNNEL_OK!"=="0" (
    echo [WARN] SSH tunnel could not be verified after 10s.
    echo [WARN] Remote control from server will likely fail.
    echo [WARN] Manual check:
    echo [WARN]   ssh %SSH_HOST% "curl -s http://127.0.0.1:%CONTROL_PORT%/health"
    echo [WARN]   ssh %SSH_HOST% "ss -tlnp ^| grep %CONTROL_PORT%"
)

:tunnel_done

rem ============================================================
rem Build arguments and launch pc_relay.py
rem ============================================================
set "ARGS=--esp32-host %ESP32_HOST% --out-dir "%OUT_DIR%" --flush-every %FLUSH_EVERY%"
if defined ESP32_IP set "ARGS=%ARGS% --esp32-ip %ESP32_IP%"
set "ARGS=%ARGS% --control-port %CONTROL_PORT% --compression %COMPRESSION%"
if defined UPLOAD_DEST set "ARGS=%ARGS% --upload-dest "%UPLOAD_DEST%""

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

