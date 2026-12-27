@echo off
cd /d "%~dp0"
where pyw >nul 2>&1
if %errorlevel%==0 (
    start "" pyw gui_app.py
) else (
    start "" pythonw gui_app.py
)
