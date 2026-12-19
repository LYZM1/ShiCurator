@echo off
chcp 936 >nul
cd /d "%~dp0"
title 从旧版迁移数据
set "OLD=%~dp0..\banshi"
echo 旧版目录：%OLD%
echo.
echo 请先确认旧的 ShiCurator 已经完全退出（否则数据库会带着 WAL 一起复制，可能损坏）。
echo.
pause

if not exist "%OLD%\data" (
  echo [x] 没找到 %OLD%\data
  pause & exit /b 1
)
if not exist "data" mkdir "data"
if not exist "logs" mkdir "logs"

echo 复制数据库...
xcopy "%OLD%\data\shicurator.db" "data\" /Y /Q
echo 复制图片（可能很多，耐心等）...
xcopy "%OLD%\data\images" "data\images\" /E /I /Y /Q
echo 复制日志...
xcopy "%OLD%\logs" "logs\" /E /I /Y /Q

echo.
echo 完成。现在双击「启动搬屎.bat」就能看到历史数据了。
pause
