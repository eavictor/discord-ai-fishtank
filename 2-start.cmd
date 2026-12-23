@echo off
rem Re-run this script in a cmd that starts in UTF-8 (code page 65001): switching the code page
rem halfway makes cmd misread the Chinese lines below. Keep everything up to :main plain ASCII.
if defined FISHTANK_UTF8 goto main
set "FISHTANK_OLDCP="
for /f "tokens=2 delims=:." %%C in ('chcp') do set /a "FISHTANK_OLDCP=%%C" 2>nul
set "FISHTANK_UTF8=1"
chcp 65001 >nul
cmd /d /c ""%~f0" %*"
set "FISHTANK_RC=%ERRORLEVEL%"
if defined FISHTANK_OLDCP chcp %FISHTANK_OLDCP% >nul
set "FISHTANK_UTF8="
exit /b %FISHTANK_RC%

:main
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo 還沒安裝。請先點兩下 1-install.cmd。
    pause
    exit /b 1
)
rem 套件缺了的話 pythonw 不會顯示錯誤，先檢查一下
".venv\Scripts\python.exe" -c "import discord, PySide6, yaml, sqlalchemy, openai, anthropic, mcp, av, yt_dlp" >nul 2>&1
if errorlevel 1 (
    echo 有套件沒裝好。請先點兩下 1-install.cmd。
    pause
    exit /b 1
)
rem 用 pythonw 開 GUI：不留黑色視窗；log 在 fishtank.log
start "" ".venv\Scripts\pythonw.exe" main.py %*
