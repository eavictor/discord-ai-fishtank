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
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title Discord AI 魚缸 - 解除安裝

rem 只移除 1-install 裝的東西和暫存檔；設定、資料庫、記憶、登入資料都留著
if not exist "main.py" (
    echo 這個檔案要放在魚缸的資料夾裡執行。
    goto fail
)

rem 程式還開著就不能刪
powershell -NoProfile -Command "$v = (Join-Path (Get-Location) '.venv') + '\'; if (Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($v, 'OrdinalIgnoreCase') }) { exit 1 }"
if errorlevel 1 (
    echo 魚缸程式還在執行（或有別的程式正在用 .venv）。請先關掉，再點一次。
    goto fail
)

echo 會移除：
echo   .venv\            程式用的 Python 套件
echo   __pycache__\      Python 自動產生的快取
echo   mcp_logs\         MCP 的錯誤紀錄
echo   魚缸的暫存檔
echo.
echo 會保留：
echo   config.yaml       你的設定（含 token 和 API key）
echo   fishtank.db       訊息和使用者記憶
echo   mcp_tokens.json   MCP 服務的登入
echo   fishtank.log      執行紀錄
echo.
set "ANS="
set /p "ANS=確定要移除嗎？[y/N]: "
if /i not "!ANS!"=="y" (
    echo 沒有移除任何東西。
    pause
    exit /b 0
)

set "LEFT="
if exist "%TEMP%\discord-ai-fishtank\" rmdir /s /q "%TEMP%\discord-ai-fishtank" 2>nul
for %%D in (".venv" "__pycache__" "mcp_logs") do (
    if exist "%%~D\" rmdir /s /q "%%~D"
    if exist "%%~D\" set "LEFT=1"
)
echo.
if defined LEFT (
    echo 有些檔案正在使用，沒有刪乾淨。請關掉相關程式，再點一次。
    goto fail
)
echo 解除安裝完成。想再用的話，點兩下 1-install.cmd。
echo 連設定和記憶都不要的話，直接刪掉整個資料夾。
echo Deno 可能有別的程式在用，所以沒有移除；不需要的話執行：winget uninstall DenoLand.Deno
pause
exit /b 0

:fail
echo.
echo 沒有完成解除安裝，請看上面的訊息。
pause
exit /b 1
