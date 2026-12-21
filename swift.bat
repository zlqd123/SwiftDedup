@echo off
REM SwiftDedup launcher (Windows, default shell profile) - live console output
REM NOTE: keep ASCII-only (cmd parses .bat in ANSI codepage; UTF-8 breaks it)

cd /d %~dp0
python main.py
set RC=%errorlevel%
if not exist "data\logs" mkdir "data\logs"
powershell -NoProfile -Command "Add-Content -Path 'data\logs\hub.log' -Value ('{0} | INFO     | [launcher] python main.py exited, code=%RC%' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')) -Encoding ASCII"
pause
