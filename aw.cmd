@echo off
setlocal DisableDelayedExpansion
rem Probe installed interpreters only. Avoid the Store stub and implicit runtime installs.
set "PYLAUNCHER_ALLOW_INSTALL="
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
for %%F in (python.exe) do set "aw_python=%%~$PATH:F"
if not defined aw_python goto :launcher
if /i "%aw_python%"=="%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe" goto :launcher
"%aw_python%" -I -X utf8 -B -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 goto :python
:launcher
set "aw_launcher="
for %%F in (py.exe) do set "aw_launcher=%%~$PATH:F"
if not defined aw_launcher goto :missing
"%aw_launcher%" -3 -I -X utf8 -B -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if errorlevel 1 goto :missing
"%aw_launcher%" -3 -I -X utf8 -B "%~dp0bin\aw" %*
exit /b %errorlevel%
:python
"%aw_python%" -I -X utf8 -B "%~dp0bin\aw" %*
exit /b %errorlevel%
:missing
echo Python 3.11+ required. See https://www.python.org/downloads/windows/
exit /b 2
