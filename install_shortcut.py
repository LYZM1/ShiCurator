#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
install_shortcut —— 在桌面放一个「搬屎控制台」快捷方式

为什么不用 .bat 当快捷方式目标：
    .bat 双击时一定会闪一个黑窗口。直接把快捷方式指向 pythonw.exe，
    才是真正的「双击 → 静默启动 → 浏览器弹出」。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.abspath(__file__))


def find_pythonw() -> str:
    cands = [
        os.path.join(os.path.dirname(sys.executable), "pythonw.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python", "Python312", "pythonw.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python", "Python311", "pythonw.exe"),
        r"C:\Windows\pyw.exe",
    ]
    for c in cands:
        if c and os.path.exists(c):
            return c
    # 退一步：让 Python 启动器去找
    return "pythonw.exe"


def main() -> None:
    pythonw = find_pythonw()
    script = os.path.join(ROOT, "shicurator.py")
    if not os.path.exists(script):
        print(f"[x] 找不到 {script}")
        return
    ps = f"""
$ErrorActionPreference = 'Stop'
$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$path = Join-Path $desktop '搬屎控制台.lnk'
$lnk = $ws.CreateShortcut($path)
$lnk.TargetPath = '{pythonw}'
$lnk.Arguments = '"{script}"'
$lnk.WorkingDirectory = '{ROOT}'
$lnk.WindowStyle = 7
$lnk.IconLocation = '%SystemRoot%\\System32\\shell32.dll,167'
$lnk.Description = 'ShiCurator 搬屎控制台（本地优先 · 云端克制）'
$lnk.Save()
Write-Output $path
"""
    fd, tmp = tempfile.mkstemp(suffix=".ps1")
    os.close(fd)
    try:
        with open(tmp, "w", encoding="utf-8-sig") as f:
            f.write(ps)
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", tmp],
                           capture_output=True, text=True, timeout=60)
        out = (r.stdout or "").strip()
        err = (r.stderr or "").strip()
        if r.returncode == 0 and out:
            print("[OK] 快捷方式已创建：")
            print("     " + out)
            print()
            print("     双击它 = 静默启动引擎 + 自动打开浏览器面板。")
            print("     如果浏览器没弹出来，手动访问 http://127.0.0.1:8765")
            print("     （端口在面板「可视化面板」里可改）")
        else:
            print("[!] 创建失败：", err or out or f"退出码 {r.returncode}")
            print("    可以手动把「启动搬屎.bat」发送到桌面快捷方式作为替代。")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


if __name__ == "__main__":
    main()
