@echo off
rem ffkit (FFmpeg 工具包) 启动脚本
chcp 65001 >nul
set "DIR=%~dp0"

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%DIR%gui.py"
    exit /b
)

python "%DIR%gui.py"
if %errorlevel% neq 0 pause
