@echo off
rem ============================================================
rem  TaskHub launcher. Keep this file ASCII-only: cmd.exe on Windows 10
rem  mis-parses UTF-8 batch files that contain CJK text after chcp 65001.
rem  Menu, prompts and agent startup live in app\launcher.py.
rem    TaskHub.bat                      menu
rem    TaskHub.bat open                 panel (this PC only)
rem    TaskHub.bat mobile               panel + paired phones
rem    TaskHub.bat agent ROLE [NAME]    wake an agent (remote control on)
rem    TaskHub.bat agent-local ROLE     wake an agent (no remote control)
rem    TaskHub.bat help                 open README
rem ============================================================
setlocal
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0.."
python "%~dp0app\launcher.py" %*
exit /b %errorlevel%
