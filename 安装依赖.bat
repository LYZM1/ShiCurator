@echo off
chcp 936 >nul
cd /d "%~dp0"
title 安装依赖
set PYTHONUTF8=1

echo === ShiCurator 依赖安装 ===
echo.
py -3 -V
if errorlevel 1 (
  echo [x] 没找到 Python 3，先装 Python 3.10+ 再回来。
  pause & exit /b 1
)

py -3 -m pip install --upgrade pip
py -3 -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo [!] 默认源安装失败，改用清华镜像重试...
  py -3 -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
)

echo.
echo ---- 本地 OCR（很推荐，装完能省掉大部分视觉 token）----
set /p OCR=现在安装 rapidocr-onnxruntime 吗？[Y/n] 
if /i "%OCR%"=="n" goto done
py -3 -m pip install rapidocr-onnxruntime
if errorlevel 1 py -3 -m pip install rapidocr-onnxruntime -i https://pypi.tuna.tsinghua.edu.cn/simple

:done
echo.
py -3 -c "import requests,yaml,websocket,PIL;print('核心依赖 OK')"
py -3 selfcheck.py
echo.
pause
