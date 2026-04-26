@echo off
setlocal EnableExtensions

cd /d C:\Users\dylan\portfolio-auditor

set "LOG_DIR=C:\Users\dylan\portfolio-auditor\.cache"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set "STAMP=%%i"
if "%STAMP%"=="" set "STAMP=run"

set "LOG_FILE=%LOG_DIR%\run_audit_%STAMP%.log"
set "LATEST_LOG=%LOG_DIR%\run_audit_latest.log"

> "%LOG_FILE%" echo [start] %DATE% %TIME%

>> "%LOG_FILE%" 2>&1 (
    echo [step] ensuring OpenClaw gateway
    tasklist /FI "IMAGENAME eq node.exe" 2>nul | find /I "node.exe" > nul
    if errorlevel 1 (
        echo [info] gateway not running, starting it
        start "OpenClaw Gateway" /MIN cmd /c "openclaw gateway"
        powershell -NoProfile -Command "Start-Sleep -Seconds 25"
    ) else (
        echo [info] gateway already running
    )

    echo [step] ensuring Ollama
    tasklist /FI "IMAGENAME eq ollama.exe" 2>nul | find /I "ollama.exe" > nul
    if errorlevel 1 (
        echo [info] ollama not running, starting it
        start "Ollama" /MIN ollama serve
        powershell -NoProfile -Command "Start-Sleep -Seconds 8"
    ) else (
        echo [info] ollama already running
    )

    echo [step] running main.py
    python main.py
    set MAIN_EXIT=!ERRORLEVEL!
    echo [done] main.py exit code = %ERRORLEVEL%
)

copy /Y "%LOG_FILE%" "%LATEST_LOG%" > nul

exit /b 0
