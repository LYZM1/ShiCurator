#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载双轨器官检测模型（可选）。

默认一个都不下：程序在模型缺失时会自动退回 i3 / NudeNet320，不会崩。
想开「精准版」或「二次元轨道」时再按需下，避免一上手就多出 150MB。

用法：
  python tools/fetch_organ_models.py --list
  python tools/fetch_organ_models.py --only anime_censor_n
  python tools/fetch_organ_models.py --only nudenet640,hotscreen_anime
  python tools/fetch_organ_models.py --all

下载源走 hf-mirror（国内可达）。官方 GitHub Releases 需要登录，不做默认源。
"""
from __future__ import annotations

import argparse
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "third_party", ".models")

MIRROR = "https://hf-mirror.com"

# name -> (目标文件名, 下载地址, 最小字节, 说明)
SPECS = {
    "nudenet320": (
        "nudenet-320n.onnx",
        f"{MIRROR}/deepghs/nudenet_onnx/resolve/main/320n.onnx",
        11_000_000, "NudeNet 320n · 12MB · 真人轻量（默认）",
    ),
    "nudenet640": (
        "nudenet-640m.onnx",
        f"{MIRROR}/zhangsongbo365/nudenet_onnx/resolve/main/640m.onnx",
        100_000_000, "NudeNet 640m · 99MB · 真人精准",
    ),
    "anime_censor_n": (
        "censor_detect_v1.0_n.onnx",
        f"{MIRROR}/deepghs/anime_censor_detection/resolve/main/censor_detect_v1.0_n/model.onnx",
        10_000_000, "anime_censor Nano · 12MB · 二次元轻量（默认）",
    ),
    "anime_censor_s": (
        "censor_detect_v1.0_s.onnx",
        f"{MIRROR}/deepghs/anime_censor_detection/resolve/main/censor_detect_v1.0_s/model.onnx",
        40_000_000, "anime_censor Small · 43MB · 二次元精准",
    ),
    "hotscreen_anime": (
        "hs-real-anime-y11n-640-fp32.onnx",
        f"{MIRROR}/Perfectfox256/hotscreen-detection-models/resolve/main/yolo-07-2025/hs-real-anime-y11n-640-fp32.onnx",
        9_000_000, "Maskveil/hotscreen 二次元 · YOLO11n 16 类",
    ),
    "hotscreen_real": (
        "hs-real-y11n-640-fp32.onnx",
        f"{MIRROR}/Perfectfox256/hotscreen-detection-models/resolve/main/yolo-07-2025/hs-real-y11n-640-fp32.onnx",
        9_000_000, "Maskveil/hotscreen 真人 · YOLO11n 16 类",
    ),
}


def _human(n: int) -> str:
    return f"{n / 1048576:.1f}MB"


def _download(url: str, dest: str, min_bytes: int) -> str:
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": "banshi-organ-fetch/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if total:
                sys.stdout.write(f"\r  {_human(got)} / {_human(total)} "
                                 f"({got * 100 // max(total, 1)}%)")
                sys.stdout.flush()
    print()
    if os.path.getsize(tmp) < min_bytes:
        os.remove(tmp)
        raise RuntimeError(f"文件太小（{os.path.getsize(tmp)} 字节），多半是下到了错误页")
    os.replace(tmp, dest)
    return dest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="只列出可下载的模型")
    ap.add_argument("--only", default="", help="逗号分隔的模型名")
    ap.add_argument("--all", action="store_true", help="全部下载")
    a = ap.parse_args()

    if a.list or not (a.only or a.all):
        print(f"模型目录：{OUT}\n")
        for name, (fname, url, need, note) in SPECS.items():
            p = os.path.join(OUT, fname)
            state = f"已有 {_human(os.path.getsize(p))}" if os.path.isfile(p) else "未下载"
            print(f"  {name:16} {state:12} {note}")
        print("\n用 --only <名字> 或 --all 下载。")
        return 0

    names = list(SPECS) if a.all else [x.strip() for x in a.only.split(",") if x.strip()]
    bad = [n for n in names if n not in SPECS]
    if bad:
        print(f"不认识的模型：{', '.join(bad)}")
        return 2
    os.makedirs(OUT, exist_ok=True)
    fail = 0
    for name in names:
        fname, url, need, note = SPECS[name]
        dest = os.path.join(OUT, fname)
        if os.path.isfile(dest) and os.path.getsize(dest) >= need:
            print(f"[跳过] {name} 已有（{_human(os.path.getsize(dest))}）")
            continue
        print(f"[下载] {name} · {note}\n  {url}")
        try:
            _download(url, dest, need)
            print(f"[完成] {dest}（{_human(os.path.getsize(dest))}）")
        except Exception as exc:  # noqa: BLE001
            fail += 1
            print(f"[失败] {name}：{type(exc).__name__}: {exc}")
            print(f"        可手动下载后放到：{dest}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
