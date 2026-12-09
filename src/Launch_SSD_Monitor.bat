@echo off
setlocal EnableExtensions DisableDelayedExpansion
title SSD WriteWatch launcher

rem ---------------------------------------------------------------------
rem This launcher re-runs itself inside a window that STAYS OPEN, so any
rem problem can always be read. On success the window closes by itself.
rem ---------------------------------------------------------------------
if /i "%~1"=="child" goto :main
cmd /k ""%~f0" child"
exit /b

:main
pushd "%~dp0"
set "SCRIPT=%~dp0ssd_write_monitor.py"
echo SSD WriteWatch launcher
echo Folder: %~dp0
echo.

echo [1/5] Looking for the program file ...
if exist "%SCRIPT%" goto :have_script
echo ERROR: ssd_write_monitor.py was not found next to this launcher.
echo If you opened this from inside a zip file, extract ALL files to a normal folder first.
goto :fail

:have_script
echo [2/5] Looking for Python ...
set "PY="
set "PYEXE="
set "PYW="
where py >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if defined PY goto :check_python
where python >nul 2>&1
if not errorlevel 1 set "PY=python"

:check_python
if not defined PY goto :nopython
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 3)" >nul 2>&1
if errorlevel 1 goto :nopython
for /f "usebackq delims=" %%I in (`%PY% -c "import sys; print(sys.executable)"`) do set "PYEXE=%%I"
for %%Q in ("%PYEXE%") do set "PYDIR=%%~dpQ"
set "PYW=%PYDIR%pythonw.exe"
if not exist "%PYW%" goto :nopythonw
echo       Using %PYEXE%

echo [3/5] Checking required packages ...
%PY% -c "import psutil, pystray, PIL, customtkinter, tkinter" >nul 2>&1
if not errorlevel 1 goto :deps_ok
echo       Installing or repairing packages. This can take a minute ...
%PY% -m pip install --upgrade psutil pystray pillow customtkinter
if errorlevel 1 goto :pipfail
%PY% -c "import psutil, pystray, PIL, customtkinter, tkinter"
if errorlevel 1 goto :depsstill
:deps_ok
echo       OK

echo [4/5] Optional SMART tool ...
if exist "%~dp0.smart_asked" goto :smart_done
where smartctl >nul 2>&1
if not errorlevel 1 goto :smart_done
if exist "%ProgramFiles%\smartmontools\bin\smartctl.exe" goto :smart_done
where winget >nul 2>&1
if errorlevel 1 goto :smart_done
echo.
echo Optional: smartmontools adds SMART support for SATA SSDs. NVMe drives do not need it.
choice /c YN /t 20 /d N /m "Install smartmontools now with winget"
if errorlevel 2 goto :smart_mark
winget install smartmontools --accept-source-agreements --accept-package-agreements
:smart_mark
echo asked> "%~dp0.smart_asked" 2>nul
:smart_done
echo       Done

echo [5/5] Starting SSD WriteWatch ...
set "WW_PYW=%PYW%"
set "WW_SCRIPT=%SCRIPT%"
set "WW_DIR=%~dp0"
net session >nul 2>&1
if not errorlevel 1 goto :start_direct
echo       Administrator rights are needed for SMART. Please accept the Windows prompt.
powershell -NoProfile -Command "Start-Process -FilePath $env:WW_PYW -ArgumentList ([char]34 + $env:WW_SCRIPT + [char]34) -WorkingDirectory $env:WW_DIR -Verb RunAs"
if errorlevel 1 goto :uac_failed
goto :started

:start_direct
start "" "%PYW%" "%SCRIPT%"

:started
echo.
echo Started. Look for the SSD WriteWatch icon in the system tray.
echo If no window or icon appears, run Diagnose_SSD_Monitor.bat and read its output.
timeout /t 6 >nul
exit

:uac_failed
echo.
echo The Administrator prompt was cancelled or failed.
choice /c YN /m "Start without Administrator rights instead"
if errorlevel 2 goto :fail
start "" "%PYW%" "%SCRIPT%"
goto :started

:nopython
echo.
echo ERROR: Python 3.8 or newer was not found.
echo Install it from https://www.python.org/downloads/ and tick the box Add python.exe to PATH.
echo If Windows opens the Microsoft Store instead, turn off the python.exe alias under
echo Settings - Apps - Advanced app settings - App execution aliases.
goto :fail

:nopythonw
echo.
echo ERROR: pythonw.exe was not found next to %PYEXE%
echo Repair or reinstall Python from https://www.python.org/downloads/
goto :fail

:pipfail
echo.
echo ERROR: Installing the required packages failed. Check your internet connection and read the messages above.
goto :fail

:depsstill
echo.
echo ERROR: A required component is still missing after installing, see the message above.
echo If it mentions tkinter, rerun the Python installer, choose Modify, and tick tcl/tk and IDLE.
goto :fail

:fail
echo.
echo The launcher stopped because of the problem above. This window stays open so you can read it.
pause
exit /b 1
