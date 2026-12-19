@echo off
chcp 936 >nul
cd /d "%~dp0"
title 安装本地 OCR
echo 正在安装 rapidocr-onnxruntime（约 20MB，含 onnxruntime）...
py -3 -m pip install rapidocr-onnxruntime
if errorlevel 1 (
  echo 默认源失败，改用清华镜像...
  py -3 -m pip install rapidocr-onnxruntime -i https://pypi.tuna.tsinghua.edu.cn/simple
)
echo.
py -3 -c "from rapidocr_onnxruntime import RapidOCR; print('OCR 组件安装成功')"
echo.
pause
