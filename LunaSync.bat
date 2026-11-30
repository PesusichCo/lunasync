@echo off
rem Double-click fallback launcher for LunaSync.
rem Use this if double-clicking lunasync.pyw does not open the app
rem (that happens when .pyw files are not associated with Python).

where pyw.exe >nul 2>&1
if %errorlevel%==0 (
    start "" pyw.exe -3 "%~dp0lunasync.pyw"
    exit /b 0
)
where pythonw.exe >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw.exe "%~dp0lunasync.pyw"
    exit /b 0
)
echo Python was not found.
echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH".
pause
