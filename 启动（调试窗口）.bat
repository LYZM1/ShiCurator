@echo off
chcp 936 >nul
cd /d "%~dp0"
title ShiCurator - 调试模式
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
if exist "logs\boot_error.log" del "logs\boot_error.log"

echo 调试模式：日志会直接刷在这个窗口里。面板仍会自动打开。
echo.
py -3 "%~dp0shicurator.py"
echo.
if exist "logs\boot_error.log" (
  echo ---------- 启动错误 ----------
  type "logs\boot_error.log"
)
pause
