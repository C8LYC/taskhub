@echo off
rem ============================================================
rem  TaskHub portal: one page for all huts. ASCII-only, CRLF.
rem    Portal.bat                         start portal (http://127.0.0.1:8760)
rem    Portal.bat list                    list registered huts
rem    Portal.bat add PATH [--name N] [--port P]
rem    Portal.bat remove NAME
rem  Registry: %USERPROFILE%\.taskhub\huts.json
rem ============================================================
setlocal
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
python "%~dp0app\portal.py" %*
set "RC=%errorlevel%"
if "%~1"=="" pause
exit /b %RC%
