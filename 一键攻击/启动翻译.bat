@echo off
cd /d "%~dp0"
echo Starting WoW Translator...
echo Tip: Type /chatlog in game to enable chat logging.
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" "wow_translator.py"
) else (
    "C:\Users\vyanx\AppData\Local\Programs\Python\Python312\python.exe" "wow_translator.py"
)
if errorlevel 1 pause
