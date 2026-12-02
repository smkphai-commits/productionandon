@echo off
title Install Outlook OAuth Support
echo.
echo Installing Microsoft Authentication Library (MSAL)...
echo.
python -m pip install --upgrade msal requests
if errorlevel 1 (
  echo.
  echo Installation failed.
  echo Make sure this BAT file is run from the same PC where the production system is installed.
  pause
  exit /b 1
)
echo.
echo Outlook OAuth support installed successfully.
echo You can now restart the Streamlit production system.
pause
