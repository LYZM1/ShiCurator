@echo off
chcp 936 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title ShiCurator
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

set "PYW="
for /f "delims=" %%I in ('py -3 -c "import sys,os;print(os.path.join(os.path.dirname(sys.executable),'pythonw.exe'))" 2^>nul') do set "PYW=%%I"
if not defined PYW for /f "delims=" %%I in ('where pythonw 2^>nul') do set "PYW=%%I"

if not defined PYW (
  echo.
  echo   [x] 没有找到 Python 3
  echo       请先安装 Python 3.10+ 并勾选 "Add python.exe to PATH"
  echo       下载：https://www.python.org/downloads/windows/
  echo.
  pause
  exit /b 1
)

"%PYW%" -c "import requests,yaml,websocket,PIL" 1>nul 2>nul
if errorlevel 1 (
  echo.
  echo   [!] 依赖不完整，先跑一次「安装依赖.bat」
  echo.
  pause
  exit /b 1
)

rem ==== SnowLuma 联动（可选，不想联动就把这一段整块删掉，删了不影响搬屎） ====
rem SnowLuma 安装目录（里面有 node.exe 和 config\）的找法，任选其一：
rem   1) 设环境变量 SNOWLUMA_DIR  2) 在本目录放 snowluma_dir.txt，第一行写安装目录
rem   3) 都不设 = 自动在常见位置找（%LOCALAPPDATA%\SnowLuma、各盘根目录/一级目录下的 SnowLuma）
if not defined SNOWLUMA_DIR if exist "%~dp0snowluma_dir.txt" set /p SNOWLUMA_DIR=<"%~dp0snowluma_dir.txt"
if not defined SNOWLUMA_DIR for /f "delims=" %%D in ('py -3 "%~dp0tools\sync_snowluma.py" --find-dir 2^>nul') do set "SNOWLUMA_DIR=%%D"
if defined SNOWLUMA_DIR if not exist "%SNOWLUMA_DIR%\index.mjs" set "SNOWLUMA_DIR="
if defined SNOWLUMA_DIR (
  set "SL_LAUNCHED=0"
  rem 1) 地址/令牌同步：以 SnowLuma 的 onebot 配置为准，自动写回 config.yaml
  py -3 "%~dp0tools\sync_snowluma.py" >nul 2>nul
  rem 2) 没在跑就拉起：静默无窗口 + 用 SnowLuma 自带 node.exe（系统 PATH 的 node 版本不够）
  powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 5099 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>nul
  if errorlevel 1 (
    set "SL_LAUNCHED=1"
    echo   [i] 正在启动 SnowLuma... QQ 登录在它的网页控制台：http://127.0.0.1:5099
    rem 静默启动：完全不显示窗口（vbs 不在就用旧的最小化写法兜底）
    if exist "%SNOWLUMA_DIR%\snowluma_hidden.vbs" (
      wscript //nologo "%SNOWLUMA_DIR%\snowluma_hidden.vbs" "%SNOWLUMA_DIR%"
    ) else (
      start "SnowLuma" /min cmd /c "cd /d %SNOWLUMA_DIR% && %SNOWLUMA_DIR%\node.exe index.mjs"
    )
  )
  rem 3) 等网页控制台就绪（最多 90 秒）；没等到也不拦着，搬屎的 OneBot 每 3 秒自动重连
  py -3 "%~dp0tools\sync_snowluma.py" --wait >nul 2>nul
  rem 4) 本次是刚拉起的 SnowLuma 就顺手打开网页控制台；本来就在跑的不重复弹网页
  if "!SL_LAUNCHED!"=="1" start "" "http://127.0.0.1:5099/"
) else (
  echo   [i] 没找到 SnowLuma（可在本目录 snowluma_dir.txt 里写一行安装目录），只启动搬屎
)

rem pythonw = 无控制台窗口；面板和浏览器由脚本自己拉起
start "" "%PYW%" "%~dp0shicurator.py"

rem ==== 崩溃守护（2026-12-26）：搬屎进程挂了自动拉起；面板「停止搬屎」时它自己会让路 ====
if exist "%~dp0tools\watchdog.py" (
  start "" "%PYW%" "%~dp0tools\watchdog.py"
)
exit /b 0
