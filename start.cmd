@echo off
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "TD_OPEN=1"
set "DSHPY=C:\Users\Administrator\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if exist "%DSHPY%" goto run_dsh
where py >nul 2>nul
if not errorlevel 1 goto run_py
where python >nul 2>nul
if not errorlevel 1 goto run_python
echo Python 3.10 or newer was not found.
pause
exit /b 1
:run_py
py server.py
exit /b %errorlevel%
:run_python
python server.py
exit /b %errorlevel%
:run_dsh
"%DSHPY%" server.py
exit /b %errorlevel%
