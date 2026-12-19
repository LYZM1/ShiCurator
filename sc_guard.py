#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sc_guard —— 进程级资源看门狗：在爆内存/爆显存之前，先把能卸的模型卸掉。

为什么还要这一层（原来不是有看门狗吗）
----------------------------------------
`sc_models.Server._watch` 只管**自己拉起来的 llama-server**：显存被抢就 kill 自己。
但实际最常走的是 attach 路径（Ollama / LM Studio 已经在跑，搬屎只是连上去）——
那条路根本没有看门狗，出事的顺序是：

  本地 VLM 常驻 + 视觉子进程（SigLIP 2~3G）+ 图库/NSFW/器官检测（几百 M）
  → 用户开游戏 / 开浏览器 → 系统开始换页 → 整机卡死，只能强关电源

这一层不猜「谁占了多少」，只看两个硬指标：**系统可用内存**和**空闲显存**。
低于保留线就按优先级卸：视觉子进程最占内存，先杀它；然后卸主进程里那几个
onnx 模型；最后把本地 VLM 从搬屎「卸载」（只断开，不动外部服务，也不删模型）。

为什么不做成「一超线就全卸」
----------------------------
卸完重载 SigLIP 要 20 秒。整台机器只是短暂紧张（比如刚好在解压一个大文件）时，
全卸等于把队列拖死。所以：先卸一级 → 等 1.5 秒重新采样 → 还低才卸下一级；
并且有冷却时间，避免在阈值边缘反复横跳。
"""
from __future__ import annotations

import os
import threading
import time

_LOCK = threading.Lock()
_STATE = {
    "started": False, "last_at": 0.0, "last": {},
    "events": [], "fired_at": 0.0, "cool_until": 0.0,
    "targets": [], "error": "",
}
_MAX_EVENTS = 20


def opts(cfg: dict | None = None) -> dict:
    g = ((cfg or {}).get("guard") or {})
    return {
        "enabled": bool(g.get("enabled", True)),
        "interval_s": max(1.0, float(g.get("interval_s", 5) or 5)),
        # 系统可用内存低于这条线就动手。800MB 的依据：Windows 在可用内存
        # 低于 ~500MB 时会明显卡顿并开始疯狂换页，留 300MB 余量。
        "mem_floor_mb": max(100, int(g.get("mem_floor_mb", 800) or 800)),
        # 空闲显存低于这条线也动手（0 = 不查显存）。
        "vram_floor_mb": max(0, int(g.get("vram_floor_mb", 600) or 0)),
        "cooldown_s": max(5, int(g.get("cooldown_s", 120) or 120)),
        # 每轮最多卸几级：1 = 只卸视觉子进程，2 = 连带主进程 onnx，3 = 再断本地 VLM
        "max_steps": max(1, min(3, int(g.get("max_steps", 2) or 2))),
    }


# ---------------------------------------------------------------- 采样
def _mem_windows() -> tuple:
    import ctypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return 0, 0
    return st.ullAvailPhys / 1048576.0, st.ullTotalPhys / 1048576.0


def _mem_linux() -> tuple:
    try:
        info = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                k, _, v = line.partition(":")
                info[k.strip()] = int(v.strip().split()[0])
        total = info.get("MemTotal", 0) / 1024.0
        avail = info.get("MemAvailable", info.get("MemFree", 0)) / 1024.0
        return avail, total
    except Exception:  # noqa: BLE001
        return 0, 0


def _rss_mb() -> float:
    """本进程常驻内存。只用于展示，不参与判定。"""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            h = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                return pmc.WorkingSetSize / 1048576.0
        except Exception:  # noqa: BLE001
            return 0.0
    try:
        import resource
        return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0
    except Exception:  # noqa: BLE001
        return 0.0


def sample(cfg: dict | None = None) -> dict:
    o = opts(cfg)
    avail, total = _mem_windows() if os.name == "nt" else _mem_linux()
    vram_free = 0.0
    try:
        import sc_env
        vram_free = float((sc_env.gpu() or {}).get("free_gb") or 0) * 1024.0
    except Exception:  # noqa: BLE001
        vram_free = 0.0
    out = {"at": time.time(), "mem_free_mb": round(avail), "mem_total_mb": round(total),
           "mem_pct": round((1 - avail / total) * 100, 1) if total else 0.0,
           "vram_free_mb": round(vram_free), "rss_mb": round(_rss_mb()),
           "mem_floor_mb": o["mem_floor_mb"], "vram_floor_mb": o["vram_floor_mb"]}
    out["low_mem"] = bool(total and avail < o["mem_floor_mb"])
    out["low_vram"] = bool(o["vram_floor_mb"] and vram_free and
                           vram_free < o["vram_floor_mb"])
    return out


# ---------------------------------------------------------------- 卸载目标
def register(name: str, priority: int, fn) -> None:
    """priority 越小越先卸。fn 不抛异常（抛了也只记一笔，不打断别的）。"""
    with _LOCK:
        _STATE["targets"] = [t for t in _STATE["targets"] if t[0] != name]
        _STATE["targets"].append((name, int(priority), fn))
        _STATE["targets"].sort(key=lambda x: x[1])


def _fire(reason: str, max_steps: int) -> list:
    done = []
    with _LOCK:
        targets = list(_STATE["targets"])
    for name, _pri, fn in targets[:max_steps]:
        try:
            fn()
            done.append(name)
        except Exception as exc:  # noqa: BLE001
            done.append(f"{name}（失败：{type(exc).__name__}）")
        time.sleep(1.5)
        s = sample()
        _STATE["last"] = s
        if not (s["low_mem"] or s["low_vram"]):
            break
    ev = {"at": time.time(), "reason": reason, "done": done}
    with _LOCK:
        _STATE["events"] = (_STATE["events"] + [ev])[-_MAX_EVENTS:]
        _STATE["fired_at"] = ev["at"]
    return done


def check(cfg: dict | None = None, force: bool = False) -> dict:
    """跑一次检查。返回 {fired, reason, done, sample}。"""
    o = opts(cfg)
    s = sample(cfg)
    with _LOCK:
        _STATE["last"] = s
        _STATE["last_at"] = s["at"]
    if not o["enabled"] and not force:
        return {"fired": False, "reason": "未启用", "done": [], "sample": s}
    reason = ""
    if s["low_mem"]:
        reason = (f"可用内存 {s['mem_free_mb']}MB 低于保留线 {o['mem_floor_mb']}MB")
    elif s["low_vram"]:
        reason = (f"空闲显存 {s['vram_free_mb']}MB 低于保留线 {o['vram_floor_mb']}MB")
    if not reason:
        return {"fired": False, "reason": "", "done": [], "sample": s}
    now = time.time()
    with _LOCK:
        cool = _STATE["cool_until"]
    if not force and now < cool:
        return {"fired": False, "reason": f"{reason}（冷却中，不重复卸）",
                "done": [], "sample": s}
    done = _fire(reason, o["max_steps"])
    with _LOCK:
        _STATE["cool_until"] = time.time() + o["cooldown_s"]
    # 卸完可能还是低（比如游戏已经吃满），但那不是模型的问题了，如实记下来
    after = sample(cfg)
    return {"fired": True, "reason": reason, "done": done, "sample": after}


def _loop(cfg_getter, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            cfg = cfg_getter()
            o = opts(cfg)
            check(cfg)
            wait = o["interval_s"]
        except Exception as exc:  # noqa: BLE001
            with _LOCK:
                _STATE["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            wait = 10.0
        stop_event.wait(wait)


def start(cfg_getter, targets=None) -> dict:
    """起后台线程。cfg_getter 是「现读配置」的函数（热更新才生效）。"""
    with _LOCK:
        if _STATE["started"]:
            return {"ok": True, "already": True}
        _STATE["started"] = True
    for name, pri, fn in (targets or []):
        register(name, pri, fn)
    ev = threading.Event()
    t = threading.Thread(target=_loop, args=(cfg_getter, ev), name="res-guard", daemon=True)
    t.start()
    _STATE["stop"] = ev
    return {"ok": True, "already": False}


def stop() -> None:
    with _LOCK:
        ev = _STATE.get("stop")
        _STATE["started"] = False
    if ev:
        ev.set()


def status(cfg: dict | None = None) -> dict:
    o = opts(cfg)
    with _LOCK:
        return {"enabled": o["enabled"], "started": _STATE["started"],
                "interval_s": o["interval_s"], "mem_floor_mb": o["mem_floor_mb"],
                "vram_floor_mb": o["vram_floor_mb"], "max_steps": o["max_steps"],
                "targets": [t[0] for t in _STATE["targets"]],
                "last": _STATE["last"], "last_at": _STATE["last_at"],
                "events": list(_STATE["events"])[-8:],
                "error": _STATE["error"]}
