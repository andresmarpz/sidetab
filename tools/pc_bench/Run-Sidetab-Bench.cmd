@echo off
setlocal
set "HERE=%~dp0"
set "SIDETAB_NO_GPU_PROFILE=1"
set "SIDETAB_BIND_LOOPBACK=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
"%HERE%python\python.exe" "%HERE%runner\bench_runner.py" %*
set "RC=%ERRORLEVEL%"
if /I "%~1"=="--no-pause" goto :end
echo.
echo Press any key to close this window.
pause >nul
:end
exit /b %RC%
