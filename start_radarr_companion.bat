@echo off
REM Author: Jaco Smit & Google Gemini
REM Date: 2026-12-22
REM Radarr Companion Windows Launcher — Reliable Python Detection & Notification-Area Minimise

setlocal EnableExtensions EnableDelayedExpansion
title Radarr Companion — Log Console
cd /d "%~dp0"

set "PY_EXE="

REM 1. Prefer project virtual environment if present
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY_EXE=%~dp0.venv\Scripts\python.exe"
)

REM 2. Check standard per-user Python installations first (skips broken WindowsApps stubs)
if not defined PY_EXE (
    for %%P in (
        "%LOCALAPPDATA%\Python\bin\python.exe"
        "%LOCALAPPDATA%\Python\bin\python3.exe"
        "%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
        "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    ) do (
        if not defined PY_EXE if exist %%~P (
            "%%~P" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
            if !errorlevel! equ 0 set "PY_EXE=%%~P"
        )
    )
)

REM 3. Probe PATH for a real Python 3.10+ interpreter
if not defined PY_EXE (
    for %%N in (python.exe python3.exe) do (
        if not defined PY_EXE (
            for /f "delims=" %%P in ('where %%N 2^>nul') do (
                if not defined PY_EXE (
                    echo "%%P" | findstr /i "WindowsApps" >nul
                    if errorlevel 1 (
                        "%%P" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
                        if !errorlevel! equ 0 set "PY_EXE=%%P"
                    )
                )
            )
        )
    )
)

if not defined PY_EXE (
    echo [ERROR] No working Python 3.10+ interpreter was found.
    pause
    exit /b 1
)

echo [*] Starting Radarr Companion using: !PY_EXE!
echo [*] Log window will minimise to the Windows Notification Area once ready.
"!PY_EXE!" "%~dp0radarr_companion.py" %*
set "EXIT_CODE=!errorlevel!"

if not "!EXIT_CODE!"=="0" (
    echo.
    echo [ERROR] Radarr Companion stopped unexpectedly ^(exit code !EXIT_CODE!^).
    echo Check radarr_companion.log for details.
    pause
)
endlocal
exit /b %EXIT_CODE%
