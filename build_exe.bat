@echo off
rem Builds a single LunaSync.exe that runs on PCs without Python.
rem Run this on a Windows machine that has Python 3.9+ installed
rem (python.org installer, with "tcl/tk and IDLE" ticked).
cd /d "%~dp0"
python -m pip install --upgrade pyinstaller || goto :fail
python -m PyInstaller --noconfirm --clean --onefile --windowed --name LunaSync lunasync.pyw || goto :fail
echo.
echo Done. The executable is dist\LunaSync.exe
pause
exit /b 0
:fail
echo.
echo Build failed. Make sure Python is installed and on PATH.
pause
exit /b 1
