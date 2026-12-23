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
title Discord AI 魚缸 - 安裝

rem 找 Python：先用 py 啟動器，再用 python
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not exist ".venv\Scripts\python.exe" (
    if not defined PY (
        echo 找不到 Python。請先到 https://www.python.org/downloads/ 安裝 Python 3，安裝時勾選「Add python.exe to PATH」。
        goto fail
    )
    echo 建立虛擬環境 .venv ...
    %PY% -m venv .venv || goto fail
)

echo 更新 pip ...
".venv\Scripts\python.exe" -m pip install --upgrade pip || goto fail
echo 安裝 / 更新套件（requirements.txt）...
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto fail

rem Deno：yt-dlp 讀 YouTube 時建議要有。裝不成不影響其他功能，所以不算安裝失敗
where deno >nul 2>&1 && goto done
where winget >nul 2>&1 || goto nodeno
echo 安裝 Deno（看 YouTube 影片連結用）...
winget install --id DenoLand.Deno -e --source winget && goto done
winget list --id DenoLand.Deno -e >nul 2>&1 && goto done

:nodeno
echo.
echo 沒有裝到 Deno，其他功能不受影響；YouTube 影片連結看不了時，再到 https://deno.com/ 安裝。

:done
echo.
echo 安裝完成。點兩下 2-start.cmd 開啟程式。
pause
exit /b 0

:fail
echo.
echo 安裝失敗，請看上面的錯誤訊息。
pause
exit /b 1
