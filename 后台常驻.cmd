@echo off
rem Syna: run in background (tray resident, no window) - used by autostart
cd /d "%~dp0"
start "" "%~dp0runtime\python\cpython-3.12-windows-x86_64-none\pythonw.exe" "%~dp0desktop\tray.py"
