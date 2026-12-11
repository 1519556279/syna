@echo off
setlocal
call "%~dp0知识库.cmd" restore %*
if errorlevel 1 exit /b %ERRORLEVEL%
call "%~dp0知识库.cmd" doctor --deep
exit /b %ERRORLEVEL%
