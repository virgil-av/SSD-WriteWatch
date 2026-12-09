@echo off
setlocal EnableExtensions DisableDelayedExpansion
title SSD WriteWatch diagnostics

if /i "%~1"=="child" goto :main
if /i "%~1"=="admin" goto :main
cmd /k ""%~f0" child"
exit /b

:main
pushd "%~dp0"
set "SCRIPT=%~dp0ssd_write_monitor.py"
if exist "%SCRIPT%" goto :have_script
echo ERROR: ssd_write_monitor.py was not found next to this file.
echo If you opened this from inside a zip file, extract ALL files to a normal folder first.
goto :end

:have_script
net session >nul 2>&1
if not errorlevel 1 goto :run
if /i "%~1"=="admin" goto :run
echo Opening an Administrator window for accurate SMART results. Please accept the Windows prompt ...
set "WW_BAT=%~f0"
powershell -NoProfile -Command "Start-Process cmd.exe -ArgumentList ('/k ' + [char]34 + [char]34 + $env:WW_BAT + [char]34 + ' admin' + [char]34) -Verb RunAs"
if errorlevel 1 goto :noadmin
exit

:noadmin
echo The Administrator prompt was cancelled. Running without it, so SMART results will be limited.
echo.

:run
set "PY="
where py >nul 2>&1
if not errorlevel 1 set "PY=py -3"
if defined PY goto :have_py
where python >nul 2>&1
if not errorlevel 1 set "PY=python"
:have_py
if defined PY goto :go
echo ERROR: Python was not found. Install it from https://www.python.org/downloads/
goto :end

:go
%PY% "%SCRIPT%" --check
echo.
echo Copy this output if you need help. This window stays open.

:end
echo.
pause
