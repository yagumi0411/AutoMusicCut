@echo off
cd /d "%~dp0"
echo [AutoMusicCut] Checking active tasks before stopping...
".venv\Scripts\python.exe" app.py --stop
set "result=%errorlevel%"
pause
exit /b %result%
