@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo 還沒安裝。請先點兩下 setup.cmd。
    pause
    exit /b 1
)
rem 套件缺了的話 pythonw 不會顯示錯誤，先檢查一下
".venv\Scripts\python.exe" -c "import discord, PySide6, yaml, sqlalchemy, openai, anthropic" >nul 2>&1
if errorlevel 1 (
    echo 有套件沒裝好。請先點兩下 setup.cmd。
    pause
    exit /b 1
)
rem 用 pythonw 開 GUI：不留黑色視窗；log 在 fishtank.log
start "" ".venv\Scripts\pythonw.exe" main.py %*
