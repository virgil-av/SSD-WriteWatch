@echo off
setlocal
cd /d "%~dp0"

rem ---- Settings -------------------------------------------------------
rem 1 = ask for Administrator rights (lets the monitor see ALL processes)
rem 0 = run as normal user (no UAC prompt; some system processes are hidden)
set "RUN_AS_ADMIN=1"
set "SCRIPT=%~dp0ssd_write_monitor_v3.py"
rem ---------------------------------------------------------------------

if not exist "%SCRIPT%" (
    echo Could not find ssd_write_monitor_v2.py next to this file.
    pause
    exit /b 1
)

rem ---- Elevate to Administrator if requested --------------------------
if "%RUN_AS_ADMIN%"=="1" (
    net session >nul 2>&1
    if errorlevel 1 (
        powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
        exit /b
    )
)

rem ---- Find Python ----------------------------------------------------
set "PY="
set "PYW="
where py >nul 2>&1 && (set "PY=py" & set "PYW=pyw")
if not defined PY (
    where python >nul 2>&1 && (set "PY=python" & set "PYW=pythonw")
)
if not defined PY (
    echo Python was not found. Install it from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" during setup.
    pause
    exit /b 1
)

rem ---- Install required packages on first run -------------------------
%PY% -c "import psutil, pystray, PIL, customtkinter" >nul 2>&1
if errorlevel 1 (
    echo Installing required packages: psutil pystray pillow customtkinter ...
    %PY% -m pip install --upgrade psutil pystray pillow customtkinter
    if errorlevel 1 (
        echo Package installation failed. Check your internet connection.
        pause
        exit /b 1
    )
)

rem ---- Launch with no console window ----------------------------------
start "" %PYW% "%SCRIPT%"
exit /b 0
