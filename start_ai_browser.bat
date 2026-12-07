@echo off
rem Starts the "AI browser" for BlinkParse: Chrome (or Edge) with a CDP port and a DEDICATED profile,
rem one window per chat (DeepSeek, Gemini, Qwen, Kimi) tiled 2x2 on virtual desktop 2.
rem Options: --desktop 0 (current desktop)  --stay (stay on desktop 2)  --arrange (re-tile a running browser)
rem Log in to the chats once in these windows; sessions are kept in %LOCALAPPDATA%\BlinkParse\ai-browser.
rem SECURITY: while it runs, any local program can control this browser profile through port 9222.
rem Keep only AI chats in this profile - no banking, no mail.
cd /d "%~dp0"
python -m app.ai_browser %*
if errorlevel 1 pause
