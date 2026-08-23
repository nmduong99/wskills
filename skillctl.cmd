@echo off
setlocal
where python3 >nul 2>nul
if %ERRORLEVEL% EQU 0 (
  python3 "%~dp0skillctl.py" %*
) else (
  python "%~dp0skillctl.py" %*
)
exit /b %ERRORLEVEL%
