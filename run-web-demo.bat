@echo off
setlocal
cd /d "%~dp0"

REM Force UTF-8 output and make sure this folder is importable
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONPATH=%~dp0;%PYTHONPATH%"

set "PY="
where python >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY (
  where py >nul 2>nul
  if not errorlevel 1 set "PY=py -3"
)
if not defined PY (
  echo [ERROR] Python 3.10+ not found in PATH.
  echo         Install it from https://www.python.org/downloads/
  echo         and tick "Add python.exe to PATH" during setup.
  echo.
  pause
  exit /b 1
)
title InferHub Pricer - Web Console ^(DEMO^)

%PY% -m inferhub_pricer.webapp --demo --open %*
if errorlevel 1 (
  echo.
  echo [ERROR] Failed to start. Read the messages above.
  pause
)
