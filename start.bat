@echo off
setlocal enabledelayedexpansion
title 3XUIStore - Запуск...

rem Start web_admin (waitress) in background window
echo Starting web_admin...
start "web_admin" cmd /c "cd /d "%~dp0web_admin" && call venv\Scripts\activate && python run.py"

rem Start xuiweb in background window
echo Starting xuiweb...
start "xuiweb" cmd /c "cd /d "%~dp0xuiweb" && call venv\Scripts\activate && python run.py"

rem Start bot in current window (or new window)
echo Starting bot...
start "bot" cmd /c "cd /d "%~dp0" && call venv\Scripts\activate && python main.py"

echo.
echo All services were started in separate windows.
echo Press any key to exit this launcher...
pause >nul
exit /b 0


