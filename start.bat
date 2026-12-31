@echo off
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Please install dependencies first.
    pause
    exit /b 1
)

echo [AutoMusicCut] Closing the browser keeps the server running.
echo Use status.bat to find the URL, or stop.bat to shut down.
".venv\Scripts\python.exe" app.py %*
if errorlevel 1 (
    pause
    exit /b 1
)
