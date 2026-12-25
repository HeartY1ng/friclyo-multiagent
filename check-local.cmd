@echo off
setlocal
chcp 65001 >nul
call "%~dp0aw.cmd" local doctor
set "result=%errorlevel%"
echo.
pause
exit /b %result%
