@echo off
setlocal EnableExtensions
chcp 65001 >nul
title transNote

rem One-click launcher for the transNote web UI.
rem Double-click this file. Close the window to stop the server.
cd /d "%~dp0"
set "ROOT=%CD%"
set "PYTHONPATH=%ROOT%\src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"

rem Prefer the project virtualenv, but allow a system Python if it is absent.
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" --version >nul 2>nul
if errorlevel 1 (
  echo.
  echo Python 3.11+ was not found.
  echo Run this one-time setup from the project folder:
  echo   python -m venv .venv
  echo   .venv\Scripts\python -m pip install -e ".[asr-whisper,web,docx]"
  echo.
  pause
  exit /b 1
)

rem A fresh checkout has no config.yaml; start from the example instead of failing.
if not defined TRANSNOTE_CONFIG if not exist "%ROOT%\config.yaml" (
  if exist "%ROOT%\config.example.yaml" (
    copy /y "%ROOT%\config.example.yaml" "%ROOT%\config.yaml" >nul
    echo Created config.yaml from config.example.yaml.
  ) else (
    echo config.yaml is missing and config.example.yaml was not found.
    pause
    exit /b 1
  )
)

rem The web server needs FastAPI and uvicorn. Give a readable error once.
"%PY%" -c "import fastapi, uvicorn" >nul 2>nul
if errorlevel 1 (
  echo.
  echo Web dependencies are missing.
  echo Run this once:
  echo   "%PY%" -m pip install -e ".[web]"
  echo.
  pause
  exit /b 1
)

rem Read the configured port, falling back to 8765 if the config is unreadable.
set "PORT="
set "PORTFILE=%TEMP%\transnote_port_%RANDOM%%RANDOM%.txt"
"%PY%" -c "from transnote.config import Config; print(Config.load().app.port)" > "%PORTFILE%" 2>nul
if exist "%PORTFILE%" set /p PORT=<"%PORTFILE%"
if exist "%PORTFILE%" del "%PORTFILE%" >nul 2>nul
if not defined PORT set "PORT=8765"
set "URL=http://127.0.0.1:%PORT%"

rem If transNote is already running, just open it; do not start a second server.
"%PY%" -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('%URL%/api/health', timeout=1).status == 200 else 1)" >nul 2>nul
if not errorlevel 1 (
  echo transNote is already running at %URL%
  if /i not "%TRANSNOTE_NO_BROWSER%"=="1" start "" "%URL%"
  exit /b 0
)

echo.
echo Starting transNote at %URL%
echo Close this window to stop the server.
echo.

rem Open the browser only after /api/health is ready.
if /i not "%TRANSNOTE_NO_BROWSER%"=="1" start "" /b powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "for($i=0;$i -lt 120;$i++){ try { $r=Invoke-WebRequest -UseBasicParsing -Uri '%URL%/api/health' -TimeoutSec 1; if($r.StatusCode -eq 200){ Start-Process '%URL%'; break } } catch {}; Start-Sleep -Milliseconds 500 }"

"%PY%" -m transnote.cli serve --port %PORT%
set "CODE=%ERRORLEVEL%"
if not "%CODE%"=="0" (
  echo.
  echo transNote stopped with exit code %CODE%.
  pause
)
exit /b %CODE%
