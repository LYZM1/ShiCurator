@echo off
chcp 936 >nul
cd /d "%~dp0"
title 停止搬屎

echo ============================================
echo   停止 ShiCurator
echo ============================================
echo.

rem 按命令行精确匹配 shicurator.py，不会误杀你其它的 python 程序
powershell -NoProfile -Command "$p = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*shicurator.py*' }); if ($p.Count -eq 0) { Write-Host '   没有发现正在运行的搬屎进程，可能已经停了。' } else { foreach ($x in $p) { Write-Host ('   发现 PID ' + $x.ProcessId + '，正在停止...'); Stop-Process -Id $x.ProcessId -Force -ErrorAction SilentlyContinue }; Write-Host '   已停止。' }"

rem 强杀 python 不会跑 atexit：顺手把「由搬屎拉起的本地 VLM（llama-server）」也释放掉，
rem 不然显存一直被占着，下次启动还会被当成外部服务。只按 pid 文件认 llama-server，不误杀别的。
py -3 -c "import sc_models; sc_models.cleanup_stale()" >nul 2>nul

echo.
echo   数据库、图片、日志都还在，明天双击「启动搬屎.bat」就能接着跑。
echo   浏览器里的面板标签页直接关掉即可。
echo.
pause
