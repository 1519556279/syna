@echo off
chcp 65001 >nul
rem Install Syna (通感) Skill / rule block into detected local AI agents
cd /d "%~dp0"
"%~dp0runtime\python\cpython-3.12-windows-x86_64-none\python.exe" "%~dp0desktop\agent_setup.py" install
echo.
pause
