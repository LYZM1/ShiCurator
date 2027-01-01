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
echo    1  跑全部样本（云端模型 · 线上定稿）
echo    2  跑指定 cid（云端模型 · 线上定稿）
echo    3  跑全部样本（本地 VLM · 线上预筛）
echo    4  跑指定 cid（本地 VLM · 线上预筛）
echo    5  两者对比（全部样本：云端 + 本地 VLM）
echo    6  收录新样本（输入 cid，从 candidate_pool 拷图）
echo    7  查看样本清单
echo    0  退出
echo ------------------------------------------------------------
echo.
set /p pick=  请选择 [0-7]:
if "%pick%"=="1" goto runall_cloud
if "%pick%"=="2" goto runone_cloud
if "%pick%"=="3" goto runall_local
if "%pick%"=="4" goto runone_local
if "%pick%"=="5" goto compare
if "%pick%"=="6" goto addone
if "%pick%"=="7" goto listone
if "%pick%"=="0" exit /b 0
goto menu

:runall_cloud
cls
echo [跑全部样本] 云端模型判定中，稍等...
echo.
%PY% run_bench.py run --engine cloud
goto done

:runone_cloud
cls
set "CIDS="
set /p CIDS=  输入 cid（多个用空格分隔，如 2817 2792）:
if not defined CIDS goto menu
echo.
echo [跑指定样本] 云端模型：!CIDS!
echo.
%PY% run_bench.py run --engine cloud !CIDS!
goto done

:runall_local
cls
echo [跑全部样本] 本地 VLM 判定中，稍等（需先载入本地模型）...
echo.
%PY% run_bench.py run --engine local
goto done

:runone_local
cls
set "CIDS="
set /p CIDS=  输入 cid（多个用空格分隔，如 2817 2792）:
if not defined CIDS goto menu
echo.
echo [跑指定样本] 本地 VLM：!CIDS!
echo.
%PY% run_bench.py run --engine local !CIDS!
goto done

:compare
cls
echo [两者对比] 云端模型 + 本地 VLM 逐条对照，稍等...
echo.
%PY% run_bench.py run --engine both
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
