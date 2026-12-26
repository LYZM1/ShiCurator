#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
watchdog —— 搬屎进程守护（2026-12-26）

背景：pythonw 是无窗口后台进程，一旦进程级崩溃（如 0xc0000142 DLL 初始化失败、
内存压力被系统杀掉），没有任何提示，日志停更，QQ 群就静悄悄断粮了。

职责：每 30 秒探一次面板端口；连续 2 次不通就认定挂了——清残留进程、重新拉起。
规则：
  · logs/watchdog.pause 存在 → 「用户故意停止」，不拉起（面板停止/急停时会写这个文件）
  · 主程序每次启动都会删掉 pause 文件，所以下次「启动搬屎」后守护自动恢复工作
  · 自身重复启动有 pid 锁（logs/watchdog.pid），不会出现两个守护
  · 动作写 logs/watchdog.log（超过 1MB 截一半），不往引擎日志里掺和
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(ROOT, "logs", "watchdog.log")
PAUSE = os.path.join(ROOT, "logs", "watchdog.pause")
PIDF = os.path.join(ROOT, "logs", "watchdog.pid")
PANEL = "http://127.0.0.1:8765/api/stats"
INTERVAL = 30          # 探测间隔（秒）
FAILS_TO_RESTART = 2   # 连续失败几次才动手（防止重启瞬间的误判）
PORT = 8765


def wlog(msg: str) -> None:
    line = f"{time.strftime('%m-%d %H:%M:%S')} {msg}"
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            with open(LOG, "r", encoding="utf-8", errors="replace") as f:
                data = f.read()
            with open(LOG, "w", encoding="utf-8") as f:
                f.write(data[-500_000:])
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-Process -Id {pid} -ErrorAction SilentlyContinue) -ne $null"],
            capture_output=True, text=True, timeout=15)
        return out.stdout.strip().lower() == "true"
    except Exception:  # noqa: BLE001
        return False


def acquire_lock() -> bool:
    """pid 锁：已有活着的守护就退出，保证全局只有一个。"""
    try:
        os.makedirs(os.path.dirname(PIDF), exist_ok=True)
        if os.path.exists(PIDF):
            try:
                old = int(open(PIDF).read().strip() or 0)
            except Exception:  # noqa: BLE001
                old = 0
            if old and old != os.getpid() and _pid_alive(old):
                return False
        with open(PIDF, "w") as f:
            f.write(str(os.getpid()))
        return True
    except Exception:  # noqa: BLE001
        return True  # 锁写不进去也别放弃守护


def panel_alive() -> bool:
    try:
        with urllib.request.urlopen(PANEL, timeout=4) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def kill_stale() -> None:
    """清掉挂在半路的搬屎进程（进程在、端口不通的那种）。"""
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' "
             "-and $_.CommandLine -like '*shicurator.py*' } | ForEach-Object { "
             f"if ($_.ProcessId -ne {os.getpid()}) {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }} }}"],
            capture_output=True, text=True, timeout=20)
    except Exception as exc:  # noqa: BLE001
        wlog(f"清残留进程失败（忽略）：{exc}")


def start_curator() -> None:
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable  # 实在没有就退回当前解释器（会带窗口，但总比死了强）
    try:
        subprocess.Popen([pyw, os.path.join(ROOT, "shicurator.py")],
                         cwd=ROOT, close_fds=True,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        wlog("已重新拉起 shicurator.py")
    except Exception as exc:  # noqa: BLE001
        wlog(f"拉起失败：{exc}")


def main() -> None:
    if not acquire_lock():
        sys.exit(0)
    wlog(f"守护启动（pid={os.getpid()}，每 {INTERVAL}s 探一次面板）")
    fails = 0
    while True:
        time.sleep(INTERVAL)
        try:
            if os.path.exists(PAUSE):
                fails = 0
                continue  # 用户故意停止中，别多管闲事
            if panel_alive():
                fails = 0
                continue
            fails += 1
            wlog(f"面板探活失败 {fails}/{FAILS_TO_RESTART}")
            if fails >= FAILS_TO_RESTART:
                wlog("判定服务挂了：清残留 → 重新拉起")
                kill_stale()
                time.sleep(2)
                start_curator()
                fails = 0
        except Exception as exc:  # noqa: BLE001
            wlog(f"守护循环异常（忽略继续）：{exc}")


if __name__ == "__main__":
    main()
