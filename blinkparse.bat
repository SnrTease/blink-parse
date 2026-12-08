@echo off
rem BlinkParse - the single entry point:
rem   1) AI browser: Chrome with a DEDICATED profile and CDP port 9222, one window per chat
rem      (DeepSeek, Gemini, Qwen, Kimi) tiled 2x2 on virtual desktop 2 (already running -> reused);
rem   2) server + UI as a chromeless window on the current desktop. Close the window to stop:
rem      the AI browser closes too and desktop 2 is removed (unless other windows are on it).
rem Options: --desktop 0 (chats on the current desktop)  --no-ai-browser  --keep-ai-browser
rem          --mode web|none  --port N    (AI_BROWSER_ON_EXIT=keep in .env = always keep)
rem Log in to the chats once from the Accounts panel; sessions stay in %LOCALAPPDATA%\BlinkParse\ai-browser.
rem SECURITY: while it runs, any local program can control the AI browser profile through port 9222.
rem Keep only AI chats in that profile - no banking, no mail.
cd /d "%~dp0"
if not exist ".env" if exist ".env.example" copy ".env.example" ".env" >nul
python -m app %*
if errorlevel 1 pause
