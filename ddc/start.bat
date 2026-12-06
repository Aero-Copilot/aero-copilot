@echo off
setlocal
cd /d "%~dp0"
set "PY=%LOCALAPPDATA%\AeroCopilot\venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [ERROR] Python venv not found:
  echo   %PY%
  pause
  exit /b 1
)
echo [1/3] Starting ASR service on 127.0.0.1:8899 ...
start "AeroCopilot ASR" "%PY%" asr_app.py
echo [2/3] Starting web console on http://127.0.0.1 ...
start "AeroCopilot Web" node server.cjs
echo [3/3] Opening browser ...
ping -n 5 127.0.0.1 >nul
start "" http://127.0.0.1/
echo.
echo Done. Keep the two console windows open. Close them to stop.
exit /b 0
