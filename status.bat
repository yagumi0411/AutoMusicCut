@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" app.py --status
set "result=%errorlevel%"
pause
exit /b %result%
