@echo off
title WoW auction house bot
cd /d "%~dp0"
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Python is not installed. Get it from https://www.python.org/downloads/
  pause
  exit /b 1
)
%PY% -c "import cv2, mss, pynput, keyboard, rapidocr_onnxruntime" >nul 2>&1 || %PY% -m pip install -r requirements.txt
if not exist ah_layout.json (
  echo First time: open the auction house and your bags in the game, then follow the steps.
  %PY% ah_bot.py calibrate
)
echo.
echo 1 = practice run (no real buying or listing)
echo 2 = LIVE run (really buys and lists)
echo 3 = check what the bot reads
echo 4 = calibrate again
set /p CHOICE=Choose 1-4: 
if "%CHOICE%"=="1" %PY% ah_bot.py run
if "%CHOICE%"=="2" %PY% ah_bot.py run --live
if "%CHOICE%"=="3" %PY% ah_bot.py check
if "%CHOICE%"=="4" %PY% ah_bot.py calibrate
pause
