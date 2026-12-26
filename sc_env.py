#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_env —— 本机体检

给面板提供"这台机器能跑什么"的实时答案，替代写死的建议文案。

  · GPU 型号 / 总显存 / 空闲显存（nvidia-smi，失败则空）
  · CPU 核数、物理内存
  · 常见本地模型端口是否在线（11434 Ollama / 1234 LM Studio / 8080 llama.cpp）
  · 模型库里的 gguf 概览

全部 try/except：探测失败返回 None，绝不让面板显示空白或抛错。
"""
from __future__ import annotations

import ctypes
import os
import socket
import subprocess


def _run(cmd: list, timeout: float = 6.0) -> str:
    """跑一个命令拿 stdout。始终带 CREATE_NO_WINDOW，绝不弹黑窗。"""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return (r.stdout or b"").decode(enc)
            except UnicodeDecodeError:
                continue
    except Exception:  # noqa: BLE001
        pass
    return ""


def gpu() -> dict:
    """nvidia-smi 拿型号和显存。多卡只取第一张（够用且不误导）。

    2026-12-26：长驻服务进程里 nvidia-smi 子进程偶尔会静默失败（句柄紧张/路径解析
    异常），导致明明有独显却显示「未检测到」。这里做了三层兜底：
      ① 用 PATH 里的 nvidia-smi；② 用 System32 绝对路径；③ 用 nvidia-smi.exe 全名。
    任一成功即返回；全失败才空。
    """
    query = ["--query-gpu=name,memory.total,memory.used,memory.free",
             "--format=csv,noheader,nounits"]
    cands = [
        ["nvidia-smi"] + query,
        [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                      "nvidia-smi.exe")] + query,
        ["nvidia-smi.exe"] + query,
    ]
    for cmd in cands:
        out = _run(cmd)
        if not out.strip():
            continue
        line = out.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            return {"name": parts[0], "total_mb": int(float(parts[1])),
                    "used_mb": int(float(parts[2])), "free_mb": int(float(parts[3])),
                    "free_gb": round(int(float(parts[3])) / 1024, 1)}
        except (ValueError, IndexError):
            continue
    return {}


def memory_gb() -> float:
    """物理内存总量（GB）。Windows 用 GlobalMemoryStatusEx，其他平台读 /proc。"""
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return round(st.ullTotalPhys / (1024 ** 3), 1)
    except Exception:  # noqa: BLE001
        pass
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / (1024 ** 2), 1)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.35) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def services() -> dict:
    o, l, c = port_open(11434), port_open(1234), port_open(8080)
    return {"ollama": o, "lmstudio": l, "llamacpp": c, "any": o or l or c}


def scan_all(cfg: dict | None = None, models: list | None = None) -> dict:
    """一次拿全。models 可以由调用方传入，避免重复扫盘。"""
    cfg = cfg or {}
    g = gpu()
    lm = cfg.get("local_model") or {}
    return {
        "gpu": g,
        "cpu_cores": os.cpu_count() or 0,
        "mem_gb": memory_gb(),
        "services": services(),
        "models_root": str(lm.get("models_root") or ""),
        "models": models or [],
        "vram_free_gb": float(g.get("free_gb") or 0.0),
    }


def advice(env: dict, cfg: dict | None = None) -> list:
    """按当前环境给出具体建议（替代写死的文案）。每条都是一句人话。"""
    cfg = cfg or {}
    out = []
    g = env.get("gpu") or {}
    svc = env.get("services") or {}
    models = env.get("models") or []

    if g:
        free = g.get("free_gb", 0)
        out.append(f"显卡 {g.get('name')}，空闲显存 {free}G（总 {g.get('total_mb', 0) / 1024:.0f}G）")
        # 用真正的显存估算判断，别只看文件大小（KV cache 能差 1G 以上）
        try:
            import sc_models
            fit = []
            for m in models:
                meta = {"n_layer": m.get("n_layer"), "ctx_train": m.get("ctx_train")}
                p = sc_models.plan(meta, m.get("size_gb", 99), free)
                if p.get("full_offload"):
                    fit.append((m, p))
            if fit:
                best = sorted(fit, key=lambda t: (not t[0].get("vision"), -t[0].get("size_gb", 0)))[0]
                m0, p0 = best
                out.append(f"其中 {m0['name']} 能全量 offload（ctx {p0['ctx']}，约需 {p0['est_vram']}G）")
            elif models:
                small = sorted(models, key=lambda m: m.get("size_gb", 99))[0]
                out.append(f"显存偏紧，连最小的 {small['name']}（{small['size_gb']}G）也要部分 offload，会慢")
        except Exception:  # noqa: BLE001
            pass
    else:
        out.append(f"没探测到独立显卡（nvidia-smi 不可用）。CPU {env.get('cpu_cores')} 核、"
                   f"内存 {env.get('mem_gb')}G — 本地模型能跑但很慢，建议直接用启发式")

    if svc.get("any"):
        where = "、".join(k for k, v in svc.items() if v and k != "any")
        out.append(f"本地模型服务在线（{where}）")
    elif models:
        out.append("本地模型服务没在跑。面板「本地模型」页可以一键拉起，或在 LM Studio 里 Start Server")

    if not (cfg.get("deepseek_api_key") or "").strip():
        out.append("没配云端 Key，全程 0 token，只有分类和分数没有吐槽文案")
    return out
