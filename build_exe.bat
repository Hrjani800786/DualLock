@echo off
REM ============================================================
REM  Builds DualLock.exe  -  put this file next to dual_lock.py
REM  and double-click it. Needs Python 3.9+ (python.org, tick
REM  "Add Python to PATH"). Python 3.11-3.13 is the safest choice.
REM ============================================================
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo Python was not found. Install it from python.org and tick "Add Python to PATH".
    pause
    exit /b 1
)

echo [1/3] Installing the libraries DualLock needs...
python -m pip install --upgrade pip
python -m pip install pillow customtkinter pystray pyinstaller
if errorlevel 1 goto :fail

echo [2/3] Creating the app icon...
python dual_lock.py --make-icon
if errorlevel 1 goto :fail

echo [3/3] Building DualLock.exe (this takes a minute or two)...
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name DualLock --icon DualLock.ico --collect-all customtkinter --hidden-import pystray._win32 dual_lock.py
if errorlevel 1 goto :fail

echo.
echo ==========================================================
echo  Done!  Your program is here:  %~dp0dist\DualLock.exe
echo ==========================================================
pause
exit /b 0

:fail
echo.
echo Something went wrong. Scroll up to read the red error text and send it to me.
pause
exit /b 1
