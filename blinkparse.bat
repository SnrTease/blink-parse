@echo off
rem BlinkParse - the single entry point:
rem   1) AI browser: Chrome with a DEDICATED profile and CDP port 9222, one window per chat
rem      (DeepSeek, Gemini, Qwen, Kimi) tiled 2x2 on virtual desktop 2 (already running -> reused);
rem   2) server + UI as a chromeless window on the current desktop. Close the window to stop.
rem Options: --desktop 0 (chats on the current desktop)  --no-ai-browser  --mode web|none  --port N
rem Log in to the chats once from the Accounts panel; sessions stay in %LOCALAPPDATA%\BlinkParse\ai-browser.
rem SECURITY: while it runs, any local program can control the AI browser profile through port 9222.
rem Keep only AI chats in that profile - no banking, no mail.
cd /d "%~dp0"
if not exist ".env" if exist ".env.example" copy ".env.example" ".env" >nul
python -m app %*
if errorlevel 1 pause
