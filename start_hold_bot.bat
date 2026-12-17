@echo off
cd /d "%~dp0"
echo 1. Practice (everything except the Buy click)
echo 2. Live (really buys)
set /p c=Choose 1 or 2: 
if "%c%"=="2" (.venv\Scripts\python.exe hold_bot.py --live) else (.venv\Scripts\python.exe hold_bot.py)
pause
