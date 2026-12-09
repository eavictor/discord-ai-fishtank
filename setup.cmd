@echo off
chcp 65001 >nul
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

echo.
echo 安裝完成。點兩下 run.cmd 開啟程式。
pause
exit /b 0

:fail
echo.
echo 安裝失敗，請看上面的錯誤訊息。
pause
exit /b 1
