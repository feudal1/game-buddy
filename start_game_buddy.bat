@echo off
rem 手动启动陪玩字幕（开机随工作助手 t.ps1 自动拉起，本脚本用于单独启动/调试）
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" /b pythonw app\main.py %*
) else (
    start "" /b python app\main.py %*
)
