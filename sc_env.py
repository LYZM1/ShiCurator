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
    """nvidia-smi 拿型号和显存。多卡只取第一张（够用且不误导）。"""
    out = _run(["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free",
                "--format=csv,noheader,nounits"])
    if not out.strip():
        return {}
    line = out.strip().splitlines()[0]
    parts = [p.strip() for p in line.split(",")]
    if len(parts) < 4:
        return {}
    try:
        return {"name": parts[0], "total_mb": int(float(parts[1])),
                "used_mb": int(float(parts[2])), "free_mb": int(float(parts[3])),
                "free_gb": round(int(float(parts[3])) / 1024, 1)}
    except (ValueError, IndexError):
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


def _which_service(port: int) -> str:
    """1234/8080 上跑的到底是哪个：不能按端口号直接叫「LM Studio」。

    2026-12-27：面板把搬史自己拉起的 llama-server（:1234）显示成 LM Studio，
    用户一眼就问「我们不是 llama 吗」。用各服务自己的探针认：
      · llama.cpp 的 /props 有 build_info / model_path；
      · LM Studio 有 /api/v0/models。
    """
    import json as _json
    import urllib.request

    def _get(path: str):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=0.6) as r:
                return _json.loads((r.read(262144) or b"{}").decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return None

    if port == 11434:
        return "Ollama"
    d = _get("/props")
    if isinstance(d, dict) and (d.get("build_info") or d.get("model_path")):
        return "llama.cpp"
    d2 = _get("/api/v0/models")
    if isinstance(d2, dict) and "data" in d2:
        return "LM Studio"
    return "本地推理服务"


def services() -> dict:
    o, l, c = port_open(11434), port_open(1234), port_open(8080)
    detail = []
    if o:
        detail.append({"port": 11434, "name": "Ollama"})
    if l:
        detail.append({"port": 1234, "name": _which_service(1234)})
    if c:
        detail.append({"port": 8080, "name": _which_service(8080)})
    return {"ollama": o, "lmstudio": l, "llamacpp": c, "any": o or l or c, "detail": detail}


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
        # 2026-12-27：按真实服务名（llama.cpp / LM Studio / Ollama）写，不再把内部 key
        # 或 detail 字段拼成「lmstudio、detail」；且必须说清「在线 ≠ 已接管」。
        names = [str(x.get("name") or "") for x in (svc.get("detail") or []) if isinstance(x, dict)]
        where = "、".join(dict.fromkeys(n for n in names if n)) or "本地推理服务"
        try:
            import sc_models
            _act = bool(sc_models.manager(cfg).alive())
        except Exception:  # noqa: BLE001
            _act = False
        out.append(f"本地模型服务在线（{where}）" + ("" if _act else " · 尚未接管：去「本地模型」页点「接管当前模型」或「忽略」"))
    elif models:
        out.append("本地模型服务没在跑。面板「本地模型」页可以一键拉起，或在 LM Studio 里 Start Server")

    # 云端凭据现在只存在「视觉语言 API 池」里（一行一个地址+key），
    # 老的 deepseek_api_key 早已删掉。以前只查老键，结果配了智谱/DeepSeek 的
    # 用户也永远看到「没配云端 Key」这句假提醒。
    has_cloud = False
    try:
        import sc_vlmapi
        has_cloud = any(str(it.get("key") or "").strip() for it in sc_vlmapi.parse(cfg))
    except Exception:  # noqa: BLE001
        has_cloud = bool(str(cfg.get("deepseek_api_key") or "").strip())
    if not has_cloud:
        out.append("没配云端 Key，全程 0 token，只有分类和分数没有吐槽文案")
    return out
