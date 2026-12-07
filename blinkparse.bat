@echo off
rem BlinkParse launcher: opens the UI as a chromeless window.
cd /d "%~dp0"
if not exist ".env" if exist ".env.example" copy ".env.example" ".env" >nul
python -m app %*
if errorlevel 1 pause
