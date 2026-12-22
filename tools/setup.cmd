@echo off
setlocal
cd /d "%~dp0.."
echo === Codex Account Switcher setup ===
where python >nul 2>nul
if errorlevel 1 (
  echo Python not found. Install Python 3.9-3.13 from https://www.python.org/downloads/ and check "Add python.exe to PATH".
  pause
  exit /b 1
)
python -c "import sys; raise SystemExit(0 if (3, 9) <= sys.version_info[:2] <= (3, 13) else 1)"
if errorlevel 1 (
  echo Python 3.9-3.13 is required ^(pywebview/pythonnet do not support 3.14 yet^).
  pause
  exit /b 1
)
echo Installing dependencies...
python -m pip install --user psutil requests websockets pywebview
if errorlevel 1 (
  echo pip install failed. Check internet/VPN and run: python -m pip install --user psutil requests websockets pywebview
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_startup.ps1"
if errorlevel 1 (
  echo Could not create the Windows startup shortcut.
  pause
  exit /b 1
)
call "%~dp0start_switcher.cmd"
echo.
echo Done. The switcher is running and will start with Windows.
echo The Codex Account Switcher window and tray icon should appear now.
pause
endlocal
