@echo off
rem Shared by "Start Mnemosyne.bat" and "Update Mnemosyne.bat".
rem
rem   launch.bat start     set up if needed, then run Mnemosyne
rem   launch.bat update    pull the newest version, reinstall what it needs
rem
rem The real work is in mnemosyne\launcher.py. This file only finds a Python to
rem run it with, and keeps the window open whenever there is something to read.
rem
rem Two things here are deliberate:
rem   - No labels and no goto. cmd.exe mis-reads labels in a file saved with
rem     Unix line endings, which is how a ZIP download delivers this one.
rem   - The last step is one bracketed block ending in "exit". cmd.exe reads a
rem     batch file as it goes, and the update rewrites this very file; a block
rem     is read whole before it runs, so nothing is read after the rewrite.

setlocal EnableExtensions
title Mnemosyne
pushd "%~dp0.."

set "PYEXE="
set "PYARG="
rem Where winget puts Python 3.13: for this user, or for everyone.
set "WINGET_PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
set "WINGET_PY_ALL=%ProgramFiles%\Python313\python.exe"

rem The py launcher first: it picks the newest Python installed.
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PYEXE=py"
if defined PYEXE set "PYARG=-3"

if not defined PYEXE python -c "import sys" >nul 2>nul
if not defined PYEXE if not errorlevel 1 set "PYEXE=python"

if not defined PYEXE if exist "%WINGET_PY%" set "PYEXE=%WINGET_PY%"
if not defined PYEXE if exist "%WINGET_PY_ALL%" set "PYEXE=%WINGET_PY_ALL%"

if not defined PYEXE (
    echo.
    echo   Python is not installed on this computer, and Mnemosyne needs it.
    echo   Installing Python 3.13 now. This only happens once.
    echo.
    winget install --id Python.Python.3.13 -e --source winget --accept-package-agreements --accept-source-agreements
)
if not defined PYEXE if exist "%WINGET_PY%" set "PYEXE=%WINGET_PY%"
if not defined PYEXE if exist "%WINGET_PY_ALL%" set "PYEXE=%WINGET_PY_ALL%"

if not defined PYEXE (
    echo.
    echo   PROBLEM: Python could not be found, and installing it automatically
    echo   did not work. Any messages above say why.
    echo.
    echo   If the messages above say Python WAS installed, close this window
    echo   and double-click this file again.
    echo.
    echo   Otherwise install it from https://www.python.org/downloads/ - that
    echo   page is opening now. In the installer, tick "Add python.exe to PATH".
    echo   Then double-click this file again.
    echo.
    start "" "https://www.python.org/downloads/"
    echo   Press any key to close this window.
    pause >nul
    popd
    exit /b 1
)

(
    "%PYEXE%" %PYARG% -m mnemosyne.launcher %1
    if errorlevel 1 (
        echo.
        echo   Something went wrong. The details are above, and this window
        echo   stays open until you have read them.
        echo.
        echo   Press any key to close this window.
        pause >nul
        popd
        exit /b 1
    )
    if "%~1"=="update" (
        echo.
        echo   Press any key to close this window.
        pause >nul
    )
    popd
    exit /b 0
)
