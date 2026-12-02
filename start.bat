@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\activate.bat" (
    call ".venv\Scripts\activate.bat"
) else if exist "venv\Scripts\activate.bat" (
    call "venv\Scripts\activate.bat"
)

set "PYTHON_CMD=python"
if not defined VIRTUAL_ENV (
    where py >nul 2>&1
    if %errorlevel%==0 (
        py -3.13 -c "import flask, yt_dlp" >nul 2>&1
        if %errorlevel%==0 set "PYTHON_CMD=py -3.13"
    )
)

echo Starting Local Video Saver at http://127.0.0.1:5000 ...
start "" cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:5000"
%PYTHON_CMD% app.py
if errorlevel 1 pause

