@echo off
rem Syna launcher: start tray + local service + open app window
cd /d "%~dp0"
start "" "%~dp0runtime\python\cpython-3.12-windows-x86_64-none\pythonw.exe" "%~dp0desktop\tray.py" --open
