@echo off
chcp 936 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 模型能力测试样本库 - 一键跑测
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

set "PY=C:\Users\LYZM1\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=py -3"

:menu
cls
echo ============================================================
echo    模型能力测试样本库  (tests\model_bench)
echo ============================================================
echo.
echo    1  跑全部样本（对比当前判定模型）
echo    2  跑指定 cid（可多个，空格分隔）
echo    3  收录新样本（输入 cid，从 candidate_pool 拷图）
echo    4  查看样本清单
echo    0  退出
echo ------------------------------------------------------------
echo.
set /p pick=  请选择 [0-4]:
if "%pick%"=="1" goto runall
if "%pick%"=="2" goto runone
if "%pick%"=="3" goto addone
if "%pick%"=="4" goto listone
if "%pick%"=="0" exit /b 0
goto menu

:runall
cls
echo [跑全部样本] 当前模型判定中，稍等...
echo.
%PY% run_bench.py run
goto done

:runone
cls
set "CIDS="
set /p CIDS=  输入 cid（多个用空格分隔，如 2817 2792）:
if not defined CIDS goto menu
echo.
echo [跑指定样本] !CIDS!
echo.
%PY% run_bench.py run !CIDS!
goto done

:addone
cls
set "CIDS="
set /p CIDS=  输入要收录的 cid（多个用空格分隔）:
if not defined CIDS goto menu
echo.
echo [收录新样本] !CIDS!
echo.
%PY% run_bench.py add !CIDS!
goto done

:listone
cls
echo [样本清单]
echo.
%PY% run_bench.py list
goto done

:done
echo.
echo ------------------------------------------------------------
pause
goto menu
