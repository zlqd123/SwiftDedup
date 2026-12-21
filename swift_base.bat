@echo off
REM SwiftDedup launcher with HUB_PROFILE=base (full chromium, risk-control fallback)
REM NOTE: keep ASCII-only (cmd parses .bat in ANSI codepage; UTF-8 breaks it)

cd /d %~dp0
set HUB_PROFILE=base
python main.py
set RC=%errorlevel%
if not exist "data\logs" mkdir "data\logs"
powershell -NoProfile -Command "Add-Content -Path 'data\logs\hub.log' -Value ('{0} | INFO     | [launcher] python main.py exited, code=%RC%' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')) -Encoding ASCII"
pause
