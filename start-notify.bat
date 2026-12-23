@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
where pwsh >nul 2>nul
if errorlevel 1 goto :no_pwsh
pwsh -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\service-ctl.ps1" start
set "RC=%ERRORLEVEL%"
if /i not "%~1"=="--no-pause" pause
exit /b %RC%

:no_pwsh
echo [thermal-notify] 未找到 PowerShell 7 (pwsh)。请先安装 PowerShell 7 再运行。
if /i not "%~1"=="--no-pause" pause
exit /b 1