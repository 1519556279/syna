@echo off
setlocal
set "ROOT=%~dp0"
set "PY="
for /d %%D in ("%ROOT%runtime\python\*") do if exist "%%D\python.exe" (
  set "PY=%%D\python.exe"
  goto run
)
echo [ERROR] Portable Python not found under %ROOT%runtime\python 1>&2
exit /b 2
:run
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONDONTWRITEBYTECODE=1"
"%PY%" "%ROOT%app\knowledge.py" %*
exit /b %ERRORLEVEL%
