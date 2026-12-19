#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_models —— 本地模型零配置载入

目标：把一个 .gguf 丢进 models_root，剩下的程序自己算。

  · 读 GGUF 头部拿真实参数（不靠文件名猜）：架构、训练上下文、层数、KV 头数、量化
  · 自动配 mmproj（同目录 / 体积远小于主模型 / 名字含 mmproj|projector|vision）
  · 按本机空闲显存倒推 ctx 和 n_gpu_layers，放不下就自动降档
  · 找空闲端口（不再所有模型都挤 1234）
  · 兼容已有的 models.json（LLM Launcher / LM Studio 那种），用户填的值优先
  · 启动 llama-server（找不到就生成一条可复制命令，不强求）

只依赖标准库。网络/进程相关的失败一律降级，不抛异常给主流程。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time

# GGUF 值类型 → 字节数（array 单独处理）
_GGUF_SCALAR = {
    0: ("<B", 1), 1: ("<b", 1), 2: ("<H", 2), 3: ("<h", 2),
    4: ("<I", 4), 5: ("<i", 4), 6: ("<f", 4), 7: ("<?", 1),
    10: ("<Q", 8), 11: ("<q", 8), 12: ("<d", 8),
}

# 我们关心的键 → 归一化后的字段名
_WANT = {
    "general.architecture": "arch",
    "general.name": "name",
    "general.file_type": "file_type",
    "general.quantization_version": "quant_ver",
}


def _read_str(f) -> str:
    n = struct.unpack("<Q", f.read(8))[0]
    return f.read(n).decode("utf-8", errors="replace")


def read_gguf_meta(path: str, max_kv: int = 4096) -> dict:
    """只读 metadata 区，不碰 tensors。失败返回 {}，绝不抛异常。"""
    meta: dict = {}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return {}
            ver = struct.unpack("<I", f.read(4))[0]
            if ver < 2:
                return {}
            f.read(8)  # tensor_count
            kv_count = struct.unpack("<Q", f.read(8))[0]
            for _ in range(min(int(kv_count), max_kv)):
                key = _read_str(f)
                vtype = struct.unpack("<I", f.read(4))[0]
                if vtype == 8:                      # string
                    val = _read_str(f)
                elif vtype == 9:                    # array
                    etype = struct.unpack("<I", f.read(4))[0]
                    cnt = struct.unpack("<Q", f.read(8))[0]
                    step = _GGUF_SCALAR.get(etype)
                    if step:
                        # 定长元素：按字节数跳过，不解析内容
                        f.seek(step[1] * int(cnt), os.SEEK_CUR)
                        val = f"<array:{cnt}>"
                    else:
                        # 字符串数组没有固定步长：小数组（tags/languages）逐个跳过，
                        # 大数组（词表，十几万条）直接放弃——架构键全在词表之前。
                        if int(cnt) > 512:
                            break
                        for _ in range(int(cnt)):
                            _read_str(f)
                        val = f"<strs:{cnt}>"
                elif vtype in _GGUF_SCALAR:
                    fmt, size = _GGUF_SCALAR[vtype]
                    val = struct.unpack(fmt, f.read(size))[0]
                else:
                    break                             # 未知类型，别再往下读了
                meta[key] = val
    except Exception:  # noqa: BLE001
        return meta

    out = {v: meta[k] for k, v in _WANT.items() if k in meta}
    arch = out.get("arch") or ""
    if arch:
        for suffix, field in (
            ("context_length", "ctx_train"),
            ("block_count", "n_layer"),
            ("embedding_length", "emb_dim"),
            ("attention.head_count", "n_head"),
            ("attention.head_count_kv", "n_head_kv"),
            ("expert_count", "n_expert"),
        ):
            key = f"{arch}.{suffix}"
            if key in meta:
                out[field] = meta[key]
    out["_kv_count"] = len(meta)
    out["_raw_keys"] = [k for k in meta if k.startswith("general.")][:12]
    return out


def _quant_of(path: str, meta: dict) -> str:
    """量化等级：优先从文件名认（Q4_K_M / Q8_0 / F16），认不出再按 file_type 兜底。"""
    up = os.path.basename(path).upper()
    for tag in ("Q2_K", "Q3_K_S", "Q3_K_M", "Q3_K_L", "Q4_0", "Q4_K_S", "Q4_K_M",
                "Q5_0", "Q5_K_S", "Q5_K_M", "Q6_K", "Q8_0", "F16", "BF16", "F32"):
        if tag in up:
            return tag
    ft = meta.get("file_type")
    return {0: "F32", 1: "F16", 2: "Q4_0", 7: "Q8_0", 15: "Q4_K_M"}.get(
        ft if isinstance(ft, int) else -1, "?")


def _is_mmproj(name: str) -> bool:
    low = name.lower()
    return ("mmproj" in low) or ("projector" in low) or ("vision" in low and low.endswith(".gguf"))


def _kv_bytes_per_token(meta: dict) -> int:
    """每 token 的 KV cache 字节数（按 F16 估算）。算不出来给个保守值。"""
    n_layer = int(meta.get("n_layer") or 32)
    n_kv = int(meta.get("n_head_kv") or meta.get("n_head") or 32)
    emb = int(meta.get("emb_dim") or 4096)
    n_head = int(meta.get("n_head") or 32)
    head_dim = max(1, emb // max(1, n_head))
    return 2 * n_layer * n_kv * head_dim * 2      # K+V × F16


def estimate_vram_gb(meta: dict, file_gb: float, ctx: int, ngl_ratio: float = 1.0) -> float:
    kv = _kv_bytes_per_token(meta) * ctx / (1024 ** 3)
    weights = file_gb * max(0.0, min(1.0, ngl_ratio))
    compute = 0.55 + ctx / 8192 * 0.25
    return round(weights + kv + compute, 2)


def plan(meta: dict, file_gb: float, vram_free_gb: float, ctx_max: int = 32768) -> dict:
    """按空闲显存倒推 ctx 和 offload 比例。先保上下文，再保全量 offload。"""
    ctx_train = int(meta.get("ctx_train") or 8192)
    best = None
    for ctx in (8192, 4096, 2048):
        c = min(ctx, ctx_max, ctx_train)
        need = estimate_vram_gb(meta, file_gb, c, 1.0)
        if need <= vram_free_gb:
            best = {"ctx": c, "ngl": 99, "est_vram": need, "full_offload": True}
            break
    if best is None:
        c = min(2048, ctx_max, ctx_train)
        kv = _kv_bytes_per_token(meta) * c / (1024 ** 3)
        room = max(0.3, vram_free_gb - kv - 0.6)
        ratio = max(0.05, min(0.95, room / max(0.1, file_gb)))
        n_layer = int(meta.get("n_layer") or 32)
        best = {"ctx": c, "ngl": max(1, int(n_layer * ratio)),
                "est_vram": estimate_vram_gb(meta, file_gb, c, ratio), "full_offload": False}
    return best


def scan(models_root: str, max_depth: int = 3) -> list:
    """扫模型库。一个含主 gguf 的目录 = 一个模型；同目录的 mmproj 自动配对。"""
    out = []
    root = models_root or ""
    if not root or not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        depth = dirpath[len(root):].count(os.sep)
        if depth > max_depth:
            dirnames[:] = []
            continue
        ggufs = [f for f in filenames if f.lower().endswith(".gguf")]
        if not ggufs:
            continue
        # 分片：xxx-00001-of-00003.gguf 只取第一片
        mains = [f for f in ggufs if not _is_mmproj(f)]
        if not mains:
            continue
        mains.sort(key=lambda x: ("-00001-of-" not in x, x))
        main = mains[0]
        mmproj = next((f for f in ggufs if _is_mmproj(f)), "")
        # mmproj 也可能是同目录里体积远小于主模型的另一个 gguf
        if not mmproj and len(mains) > 1:
            main_size = os.path.getsize(os.path.join(dirpath, main))
            small = [f for f in mains[1:]
                     if os.path.getsize(os.path.join(dirpath, f)) < main_size / 5]
            mmproj = small[0] if small else ""

        main_path = os.path.join(dirpath, main)
        file_gb = os.path.getsize(main_path) / (1024 ** 3)
        meta = read_gguf_meta(main_path)
        out.append({
            "name": os.path.basename(dirpath) or main,
            "dir": dirpath,
            "file": main,
            "path": main_path,
            "mmproj": os.path.join(dirpath, mmproj) if mmproj else "",
            "vision": bool(mmproj) or "vl" in os.path.basename(dirpath).lower(),
            "size_gb": round(file_gb, 2),
            "quant": _quant_of(main, meta),
            "ctx_train": int(meta.get("ctx_train") or 0),
            "n_layer": int(meta.get("n_layer") or 0),
            "arch": str(meta.get("arch") or ""),
            "meta_ok": bool(meta),
        })
    out.sort(key=lambda x: (not x["vision"], x["size_gb"]))
    return out


def load_override(path: str) -> dict:
    """读已有的 models.json（LLM Launcher / LM Studio 那种），按 path 建索引。"""
    idx = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001
        return idx
    items = data.get("models") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return idx
    for m in items:
        if not isinstance(m, dict):
            continue
        p = str(m.get("model_path") or "")
        if p:
            idx[os.path.normcase(p)] = m
    return idx


def merge_override(models: list, override: dict) -> list:
    """把用户手写的值叠上去。用户的值优先，标 manual 角标。"""
    if not override:
        return models
    for m in models:
        o = override.get(os.path.normcase(m["path"]))
        if not o:
            continue
        m["manual"] = True
        if o.get("name"):
            m["name"] = str(o["name"])
        if o.get("mmproj_path") and os.path.exists(str(o["mmproj_path"])):
            m["mmproj"] = str(o["mmproj_path"])
            m["vision"] = True
        for key in ("n_gpu_layers", "ctx", "port"):
            if o.get(key) not in (None, ""):
                m[key] = int(o[key])
        ds = o.get("default_settings") or {}
        if ds:
            m["default_settings"] = ds
    return models


def find_server() -> str:
    """找 llama-server。PATH → LM Studio 自带 → 空。

    LM Studio 换了三代目录：老版放在 resources\\ 下，新版把引擎塞在
    ~/.lmstudio/extensions/backends/ 里（带 avx2 后缀的一大串），还有人装在
    Program Files。只查两个写死路径的结果就是用户机器上明明有、程序说没有。
    """
    hit = shutil.which("llama-server") or shutil.which("llama-server.exe")
    if hit:
        return hit
    la = os.environ.get("LOCALAPPDATA") or ""
    pf = os.environ.get("PROGRAMFILES") or ""
    home = os.path.expanduser("~")
    fixed = [
        os.path.join(la, "Programs", "LM Studio", "resources", "llama-server.exe"),
        os.path.join(pf, "LM Studio", "resources", "llama-server.exe"),
    ]
    for cand in fixed:
        if os.path.exists(cand):
            return cand
    # 剩下的交给「有限深度地找一遍」：目录名随版本变，写死一个就是给自己埋雷。
    roots = [
        (os.path.join(la, "LM-Studio"), 6),
        (os.path.join(home, ".lmstudio", "extensions", "backends"), 6),
        (os.path.join(home, ".cache", "lm-studio"), 6),
    ]
    for root, depth in roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if dirpath[len(root):].count(os.sep) > depth:
                dirnames[:] = []
                continue
            for f in filenames:
                if f.lower() == "llama-server.exe":
                    return os.path.join(dirpath, f)
    return ""


def _get_json(url: str, timeout: float = 1.2) -> dict:
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            if r.status != 200:
                return {}
            return json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception:  # noqa: BLE001
        return {}


def probe_running(cfg: dict | None = None) -> dict:
    """有没有人已经把服务跑起来了？

    「载入」这个按钮的语义是「让本地模型可用」，不是「必须由我启动一个进程」。
    用户按提示在 LM Studio 里点了 Start Server，面板还回一句「没找到 llama-server」，
    是把自己的实现细节当成用户的责任了。
    先看配置里的地址，再看三个常见端口；谁在答就用谁。
    """
    lm = (cfg or {}).get("local_model") or {}
    bases = []
    base = str(lm.get("base") or "").rstrip("/")
    if base:
        bases.append(base[:-3] if base.endswith("/v1") else base)
    for p in (1234, 8080, 11434):
        b = f"http://127.0.0.1:{p}"
        if b not in bases:
            bases.append(b)

    for b in bases:
        # OpenAI 兼容（LM Studio / llama.cpp / vLLM）
        d = _get_json(f"{b}/v1/models")
        items = d.get("data") if isinstance(d, dict) else None
        if isinstance(items, list):
            names = [str(m.get("id") or "") for m in items if isinstance(m, dict)]
            names = [n for n in names if n]
            if names:
                port = 0
                try:
                    port = int(b.rsplit(":", 1)[1].split("/")[0])
                except Exception:  # noqa: BLE001
                    pass
                return {"ok": True, "backend": "openai", "base": b + "/v1",
                        "port": port, "models": names, "model": names[0]}
        # Ollama
        d = _get_json(f"{b}/api/tags")
        items = d.get("models") if isinstance(d, dict) else None
        if isinstance(items, list):
            names = [str(m.get("name") or "") for m in items if isinstance(m, dict)]
            names = [n for n in names if n]
            if names:
                port = 0
                try:
                    port = int(b.rsplit(":", 1)[1].split("/")[0])
                except Exception:  # noqa: BLE001
                    pass
                return {"ok": True, "backend": "ollama", "base": b,
                        "port": port, "models": names, "model": names[0]}
    return {"ok": False, "base": "", "port": 0, "models": []}


def pick_port(lo: int = 1234, hi: int = 1300) -> int:
    for p in range(lo, hi + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return lo


def build_cmd(server: str, model: dict, ctx: int, ngl: int, port: int,
              host: str = "127.0.0.1", flash_attn: bool = True, jinja: bool = True) -> list:
    cmd = [server, "-m", model["path"], "-c", str(ctx), "-ngl", str(ngl),
           "--host", host, "--port", str(port)]
    if model.get("mmproj"):
        cmd += ["--mmproj", model["mmproj"]]
    ds = model.get("default_settings") or {}
    for flag, key in (("--temp", "temp"), ("--top-p", "top_p"),
                      ("--top-k", "top_k"), ("--repeat-penalty", "repeat_penalty")):
        if ds.get(key) is not None:
            cmd += [flag, str(ds[key])]
    if ds.get("threads"):
        cmd += ["-t", str(int(ds["threads"]))]
    if flash_attn:
        cmd.append("-fa")
    if jinja:
        cmd.append("--jinja")
    return cmd


class Server:
    """一个 llama-server 子进程。启动失败自动降档重试，日志落文件。

    也负责「接管」：服务已经在跑（用户在 LM Studio 里点了 Start Server），
    这里只记地址，不去杀别人的进程——`stop()` 对它是「松开手」，不是「关掉服务」。
    """

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.model_name = ""
        self.log_path = ""
        self.external = False        # True = 接管的是别人起的服务
        self.base = ""
        self.stop_reason = ""        # 看门狗熔断 / 显存被抢的原因，面板要显示
        self._lock = threading.Lock()
        self._wd: threading.Thread | None = None
        self._wd_stop = threading.Event()

    def alive(self) -> bool:
        if self.external:
            return bool(self.port) and _port_open(self.port)
        return bool(self.proc and self.proc.poll() is None)

    def status(self) -> dict:
        return {"running": self.alive(), "port": self.port, "model": self.model_name,
                "pid": self.proc.pid if (self.proc and self.proc.poll() is None) else 0,
                "log": self.log_path, "external": self.external, "base": self.base,
                "stop_reason": self.stop_reason,
                "watchdog": bool(self._wd and self._wd.is_alive())}

    def attach(self, info: dict) -> dict:
        """接管一个已经在跑的服务（LM Studio / Ollama / 自己起的 llama-server）。"""
        port = int(info.get("port") or 0)
        model = str(info.get("model") or "")
        models = [str(x) for x in (info.get("models") or []) if x]
        self.stop()
        self.external = True
        self.port = port
        self.base = str(info.get("base") or "")
        self.model_name = model
        self.stop_reason = ""
        return {"ok": True, "attached": True, "port": port, "model": model,
                "models": models, "base": self.base,
                "backend": info.get("backend") or "openai",
                "message": f"接管已在运行的服务（{self.base}）"}

    def start(self, model: dict, vram_free_gb: float = 8.0) -> dict:
        """按显存倒推参数起服务。起不来就降档重试，最多 oom_retry 次。"""
        lm = self.cfg.get("local_model") or {}
        server = find_server()
        p = plan(model, model.get("size_gb", 0), vram_free_gb,
                 int(lm.get("ctx_max", 32768) or 32768))
        ctx = int(model.get("ctx") or p["ctx"])
        ngl = int(model.get("n_gpu_layers") or p["ngl"])
        # 硬门槛：空闲显存低于用户设定的保留线就直接不启动。
        # 不用百分比，是因为「剩 10%」在 8G 卡上是 0.8G、在 24G 卡上是 2.4G，
        # 同一个数字在两张卡上完全不是一回事；用户心里想的是「留 3G 给我开游戏」。
        floor = float(lm.get("min_free_vram_gb", 2.5) or 0)
        if floor > 0 and vram_free_gb and vram_free_gb < floor:
            return {"ok": False, "error": f"空闲显存 {vram_free_gb:.1f}G，低于保留线 {floor:g}G",
                    "hint": "先关掉占显存的程序（游戏、浏览器硬件加速、别的模型），"
                            "或者把「最低空闲显存」调低一点。不开本地模型也能跑，只是判断粗一点。",
                    "floor": floor, "free": vram_free_gb}
        # 端口优先级：模型自带（models.json）> 配置里写死的 > 自动挑空的
        port = (int(model.get("port") or 0) or int(lm.get("port") or 0)
                or pick_port(*(lm.get("port_range") or [1234, 1300])[:2]))
        tries = max(1, int(lm.get("oom_retry", 3) or 0) + 1)
        retries = []
        last: dict = {}
        for i in range(tries):
            r = self._launch(server, model, ctx, ngl, port, lm)
            if r.get("ok") or not server:
                r["retries"] = retries
                if r.get("ok"):
                    self._watch(est_gb=float(p.get("est_vram") or 0),
                                free_gb=float(vram_free_gb or 0), lm=lm)
                return r
            last = r
            if i + 1 >= tries or ngl <= 1:
                break
            # 降档：先砍层数（显存大头），再砍上下文（KV cache）
            new_ngl = 1 if ngl <= 2 else max(1, int(ngl * 0.6))
            new_ctx = max(2048, ctx // 2)
            retries.append({"ngl": ngl, "ctx": ctx, "error": r.get("error", "")})
            ngl, ctx = new_ngl, new_ctx
        last["retries"] = retries
        if retries:
            last["hint"] = (last.get("hint") or "") + f"（已自动降档 {len(retries)} 次：层数/上下文减半）"
        return last

    def _watch(self, est_gb: float, free_gb: float, lm: dict) -> None:
        """看门狗：模型跑起来之后，显存被别的程序抢走就立刻杀掉自己。

        「加载到一半用户开了游戏」是真事：模型把 20G 显存吃满，游戏再要 8G，
        系统开始往内存里换页，整台机器卡死，用户只能强关电源。
        所以这里盯的不是「剩多少」，而是「比预期少多少」——模型自己占的那部分
        本来就是计划内的，不能算被抢。
        """
        if not bool(lm.get("watchdog", True)):
            return
        floor = float(lm.get("min_free_vram_gb", 2.5) or 0)
        interval = max(1.0, float(lm.get("watchdog_interval_s", 6) or 6))
        # 预期剩多少：起始空闲 - 模型自己吃掉的；但不会低于用户设的保留线。
        expect = max(floor, free_gb - max(0.0, est_gb))
        self._wd_stop.clear()

        def loop():
            while not self._wd_stop.is_set():
                if not self.alive():
                    return
                try:
                    import sc_env
                    g = sc_env.gpu()
                except Exception:  # noqa: BLE001
                    g = {}
                free = float((g or {}).get("free_gb") or 0)
                if g and free < expect - 0.8 and free < max(floor, expect - 0.8):
                    self.stop_reason = (f"显存被抢占：空闲 {free:g}G，低于预期 {expect:.1f}G，"
                                        f"已自动卸载（这批转云端）")
                    try:
                        log_path = self.log_path
                        if log_path:
                            with open(log_path, "a", encoding="utf-8") as f:
                                f.write(f"\n[watchdog] {self.stop_reason}\n")
                    except Exception:  # noqa: BLE001
                        pass
                    self.stop(kill_only=True)
                    self.stop_reason = self.stop_reason or "看门狗熔断"
                    return
                self._wd_stop.wait(interval)

        self._wd = threading.Thread(target=loop, name="vram-watchdog", daemon=True)
        self._wd.start()

    def stop(self, kill_only: bool = False) -> None:
        self._wd_stop.set()
        if self.external:
            # 接管来的服务不归我们管：LM Studio 里点 Stop Server，或者面板换模型时
            # 由新服务顶掉。这里杀进程等于把用户自己开的东西关了。
            self.external = False
            self.port, self.base, self.model_name = 0, "", ""
            return
        if kill_only:
            self.stop_reason = self.stop_reason or "看门狗熔断"
        with self._lock:
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=8)
                except Exception:  # noqa: BLE001
                    try:
                        self.proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
            self.proc = None

    def _launch(self, server: str, model: dict, ctx: int, ngl: int, port: int,
                lm: dict) -> dict:
        cmd = build_cmd(server or "llama-server", model, ctx, ngl, port,
                        host=str(lm.get("host", "127.0.0.1")),
                        flash_attn=bool(lm.get("flash_attn", True)),
                        jinja=bool(lm.get("jinja", True)))
        if not server:
            return {"ok": False, "error": "没找到 llama-server", "cmd": " ".join(cmd),
                    "hint": "装一个 llama.cpp 并把它加进 PATH，或在 LM Studio 里手动加载这个模型"
                            "（Developer → Start Server），面板会自动发现"}

        os.makedirs(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "logs"), exist_ok=True)
        self.log_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "logs", f"llama-server-{port}.log")
        with self._lock:
            self.stop()
            try:
                lf = open(self.log_path, "ab")
                self.proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"启动失败: {exc}", "cmd": " ".join(cmd)}
            self.port, self.model_name = port, model.get("name", "")

        deadline = time.time() + float(lm.get("startup_timeout_s", 120) or 120)
        while time.time() < deadline:
            if not self.alive():
                break
            if _http_ok(port):
                return {"ok": True, "port": port, "ctx": ctx, "ngl": ngl,
                        "est_vram": round(estimate_vram_gb(model, model.get("size_gb", 0), ctx,
                                                          min(1.0, ngl / max(1, int(model.get("n_layer") or ngl)))), 1),
                        "cmd": " ".join(cmd)}
            time.sleep(1.5)
        err = "进程退出" if not self.alive() else "健康检查超时"
        self.stop()
        return {"ok": False, "error": err, "cmd": " ".join(cmd),
                "hint": "多半是显存放不下。关掉别的模型，或换更小的量化。"}


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.4) -> bool:
    if not port:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, int(port))) == 0


def _http_ok(port: int, timeout: float = 1.5) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


_server = Server()


def estimate_table(models: list, cfg: dict | None = None) -> dict:
    """资源预估沙盘：每个模型大概吃多少显存，红黄蓝绿四档。

    绿 = 全量 offload 放得下，而且保留线还在
    黄 = 全量放得进显存，但会吃掉保留线（系统开始换页、游戏掉帧）
    蓝 = 只能放一部分层，其余在内存里跑（慢，但不占满显存）
    红 = 只能放个零头，基本等于 CPU 推理（几十秒一条，别指望）
    顺便检查阈值本身：设得比空闲还高 = 永远走云端；设得太低 = 一开就爆。
    """
    lm = (cfg or {}).get("local_model") or {}
    try:
        import sc_env
        g = sc_env.gpu()
    except Exception:  # noqa: BLE001
        g = {}
    free = float((g or {}).get("free_gb") or 0)
    total = round(float((g or {}).get("total_mb") or 0) / 1024, 1)
    floor = float(lm.get("min_free_vram_gb", 2.5) or 0)
    ctx_max = int(lm.get("ctx_max", 32768) or 32768)
    rows = []
    for m in models or []:
        meta = {"n_layer": m.get("n_layer"), "ctx_train": m.get("ctx_train")}
        try:
            p = plan(meta, float(m.get("size_gb") or 0), max(0.2, free - floor), ctx_max)
        except Exception:  # noqa: BLE001
            continue
        need = float(p.get("est_vram") or 0)
        budget = max(0.0, free - floor)
        n_layer = int(m.get("n_layer") or 0)
        ngl = int(p.get("ngl") or 0)
        ratio = 1.0 if p.get("full_offload") else (ngl / n_layer if n_layer else 0.0)
        if p.get("full_offload") and need <= budget:
            level = "ok"
        elif p.get("full_offload") and need <= free:
            level = "tight"
        elif ngl >= 8:
            # 能塞进 8 层以上，虽然慢，但还算是「能用」
            level = "slow"
        else:
            level = "over"
        rows.append({"path": m.get("path"), "name": m.get("name"),
                     "need_gb": round(need, 1), "ctx": p.get("ctx"),
                     "ngl": ngl, "ratio": round(ratio, 2), "level": level,
                     "full": bool(p.get("full_offload"))})
    warn = []
    # 已经在跑的服务会让「空闲显存」天然很低（模型自己占着）。
    # 这时候警告「点载入会被拒绝」是误导：点载入会直接接管，不会再起一个。
    run = probe_running(cfg)
    if run.get("ok"):
        running = {"base": run.get("base"), "model": run.get("model"),
                   "models": run.get("models") or [], "port": run.get("port")}
    else:
        running = {}
        if free and floor >= free:
            warn.append(f"「最低空闲显存」{floor:g}G 已经不低于当前空闲 {free:g}G —— "
                        f"现在点载入会被直接拒绝，等于永远走云端")
        elif total and floor > total * 0.7:
            warn.append(f"「最低空闲显存」{floor:g}G 占总显存 {total:g}G 太多，"
                        f"大模型基本都过不了这一关")
    return {"free_gb": free, "total_gb": total, "floor_gb": floor,
            "budget_gb": round(max(0.0, free - floor), 1), "rows": rows, "warn": warn,
            "running": running}


def manager(cfg: dict | None = None) -> Server:
    _server.cfg = cfg or {}
    return _server
