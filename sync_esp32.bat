@echo off
cd /d "%~dp0"
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" "python\sync_esp32_env.py"
) else (
    py "python\sync_esp32_env.py"
)
echo.
pause
