@echo off
setlocal

REM Start the existing SMK Production Andon system without changing its files/settings.
cd /d "C:\production_andon"
if errorlevel 1 (
    echo ERROR: Could not find C:\production_andon
    echo Please confirm the system is installed in that folder.
    pause
    exit /b 1
)

if not exist "venv\Scripts\python.exe" (
    echo ERROR: Python virtual environment was not found at:
    echo C:\production_andon\venv\Scripts\python.exe
    pause
    exit /b 1
)

if not exist "app.py" (
    echo ERROR: app.py was not found in C:\production_andon
    pause
    exit /b 1
)

echo Starting SMK Production Andon...
echo Keep this window open while the system is running.
echo Press Ctrl+C in this window to stop the system.
echo.
"C:\production_andon\venv\Scripts\python.exe" -m streamlit run app.py

if errorlevel 1 (
    echo.
    echo The system stopped or returned an error. Review the messages above.
    pause
)
endlocal
