@echo off
setlocal
cd /d "%~dp0"
if exist "%LOCALAPPDATA%\Framepick\runtime-py311\webview\__init__.py" (
    start "" pyw -3.11 -B app.py --desktop
    exit /b
)
where py >nul 2>nul
if errorlevel 1 goto python
py -3 -B app.py --browser
goto done
:python
python -B app.py --browser
:done
if errorlevel 1 pause
