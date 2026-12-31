@echo off
cd /d "%~dp0"
echo [AutoMusicCut] Stopping interrupts unfinished tasks.
".venv\Scripts\python.exe" app.py --stop
set "result=%errorlevel%"
pause
exit /b %result%
