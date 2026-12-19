@echo off
chcp 936 >nul
cd /d "%~dp0"
title ShiCurator вт╪Л
set PYTHONUTF8=1
py -3 selfcheck.py --live
echo.
pause
