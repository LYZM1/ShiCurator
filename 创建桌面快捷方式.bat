@echo off
chcp 936 >nul
cd /d "%~dp0"
title 创建桌面快捷方式
py -3 "%~dp0install_shortcut.py"
echo.
pause
