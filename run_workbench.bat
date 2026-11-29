@echo off
setlocal
cd /d "%~dp0"
set "PY=python"
if exist "..\ok-bsg\.venv\Scripts\python.exe" set "PY=..\ok-bsg\.venv\Scripts\python.exe"
echo Starting workbench ... python = %PY%
"%PY%" -m workbench
if errorlevel 1 goto fail
endlocal & exit /b 0
:fail
echo.
echo Launch failed, see the error above.
pause
endlocal & exit /b 1
