@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PY=runtime\python\cpython-3.12-windows-x86_64-none\python.exe"
if not exist "%PY%" set "PY=py"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if "%~1"=="" (
  echo 通感 Syna MCP 接入 - 预览（未写盘）
  "%PY%" desktop\mcp_setup.py plan
  echo.
  echo 预览无误后，选择一种执行：
  echo    接入MCP.cmd install            只读接入（推荐）
  echo    接入MCP.cmd install --write    允许 Agent 沉淀经验到候选池
  echo    接入MCP.cmd install --targets claude,cursor
  echo    接入MCP.cmd uninstall          移除接入
  pause
  exit /b 0
)

"%PY%" desktop\mcp_setup.py %*
echo.
pause
