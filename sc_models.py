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

import atexit
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time

# 项目根目录（sc_models.py 就在根目录下）。
# 2026-12-27：原来这里写的是 dirname(dirname(abspath(__file__)))——多退了一层，
# 结果 data/local_server.pid 和 logs/llama-server-<port>.log 全落到项目父目录去了，
# 项目内的 data/ 里根本没有 pid 文件；「按 pid 文件认领自家残留进程 / 停搬屎时清理」
# 因此形同虚设（实测：凌晨 03:20 由搬屎拉起的 llama-server 一直占着 1234 显存，
# 新进程认不出它，被当成外部服务，停止搬屎也不释放）。统一以项目根为基准。
_ROOT = os.path.dirname(os.path.abspath(__file__))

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
                    if step and key.endswith("head_count_kv") and int(cnt) <= 512:
                        # 逐层 KV 头数（Qwen3.5 等混合注意力架构会存成数组）：读出数值，后面取最大当保守估计
                        fmt, sz = step
                        val = [struct.unpack(fmt, f.read(sz))[0] for _ in range(int(cnt))]
                    elif step and key.endswith("sliding_window_pattern") and int(cnt) <= 512:
                        # 逐层 SWA 开关（True=滑动窗口层）。只读 bool 型短数组，别的照旧跳过。
                        fmt, sz = step
                        val = [bool(struct.unpack(fmt, f.read(sz))[0]) for _ in range(int(cnt))]
                    elif step:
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
            ("attention.key_length", "key_len"),
            ("attention.value_length", "val_len"),
            ("attention.sliding_window", "swa"),
            ("attention.key_length_swa", "key_len_swa"),
            ("attention.value_length_swa", "val_len_swa"),
            ("attention.shared_kv_layers", "shared_kv"),
            ("attention.sliding_window_pattern", "swa_pattern"),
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


def _kv_bytes(meta: dict, ctx: int) -> int:
    """估算 ctx 长度下的 KV cache 字节数（F16）。

    2026-12-27 实测修正：旧版一律按「全部层 × 全上下文 × 缺省 32 头 × 128 维」算，
    对 Gemma-4-E4B（n_head_kv=2、key_length 512/256、SWA=512、共享 18 层）高估十几倍
    （4096 ctx 算出 2.6G，实测全层 16384 ctx 总占用才 ~5.0G）→ plan() 误判「全层放不下」
    → 退到「部分层上 GPU」→ 必崩 GGML_ASSERT(n_inputs < GGML_SCHED_MAX_SPLIT_INPUTS)。
    这里按真实元数据算：SWA 层只算 min(ctx, swa) 个 token，共享 KV 的层不重复算。
    """
    n_layer = int(meta.get("n_layer") or 32)
    n_kv = int(meta.get("n_head_kv") or meta.get("n_head") or 32)
    n_head = int(meta.get("n_head") or 32)
    emb = int(meta.get("emb_dim") or 4096)
    key_len = int(meta.get("key_len") or 0) or max(1, emb // max(1, n_head))
    val_len = int(meta.get("val_len") or 0) or key_len
    swa = int(meta.get("swa") or 0)
    key_len_swa = int(meta.get("key_len_swa") or 0) or key_len
    val_len_swa = int(meta.get("val_len_swa") or 0) or key_len_swa
    pattern = meta.get("swa_pattern")
    if not (isinstance(pattern, list) and len(pattern) == n_layer):
        pattern = None
    shared = int(meta.get("shared_kv") or 0)
    counted = max(1, n_layer - shared) if shared else n_layer
    total = 0
    for i in range(counted):
        is_swa = bool(pattern[i]) if pattern is not None else bool(swa)
        if is_swa and swa > 0:
            total += (key_len_swa + val_len_swa) * n_kv * 2 * min(ctx, swa)
        else:
            total += (key_len + val_len) * n_kv * 2 * ctx
    return total


# 上下文档位（从高到低，逐档试探/逐档回退）。前后两档只差 1024~2048，不再对半砍。
CTX_LADDER = (32768, 28672, 24576, 20480, 16384, 14336, 12288, 11264, 10240, 9216,
              8192, 7168, 6144, 5120, 4608, 4096)


def estimate_vram_gb(meta: dict, file_gb: float, ctx: int, ngl_ratio: float = 1.0) -> float:
    kv = _kv_bytes(meta, ctx) / (1024 ** 3)
    weights = file_gb * max(0.0, min(1.0, ngl_ratio))
    # 2026-12-29 二次校准：8G 卡实测全层 ctx 4096 总占用 ~5.05G、16384 才 ~5.6G；
    # 旧公式 0.45+ctx/8192*0.15 在 16384 估到 5.99G，导致明明放得下也被判「放不下」而退到 4096。
    compute = 0.25 + ctx / 8192 * 0.08
    return round(weights + kv + compute, 2)


def plan(meta: dict, file_gb: float, vram_free_gb: float, ctx_max: int = 32768) -> dict:
    """按空闲显存倒推 ctx 和 offload 比例。

    2026-12-27：修两个实测出来的坑——
      1) 只试 8192/4096/2048，永远用不满 ctx_max（用户开 16384 也只给 8192）。
      2) 想全量上 GPU 时一路砍到 2048 才肯 offload，可联合复核提示词+图实测
         要 ~2482 tokens，ctx 2048 的 llama-server 直接 400：模型「载入了」却
         每条都失败。上下文低于 4096 对这pipeline 等于不能用，所以保底 4096
         （ctx_max 本来就设得比 4096 小则听用户的），优先保上下文。
    2026-12-27 二次校准：_kv_bytes 按真实元数据算后，全层上 GPU 的判定才准；
    余量从 0.5G 收到 0.3G（实测 Gemma-4-E4B 全层 ctx16384 总占用 ~5.0G）。
    """
    ctx_train = int(meta.get("ctx_train") or 8192)
    cap = max(2048, min(int(ctx_max or 32768), ctx_train))
    # 2026-12-29：ctx 档位改细（不再 16384→8192 一刀切半），每档差 1024~2048；
    # 真 OOM 也能一次只退一档，不会从 16k 直接掉到 4k。
    cands = [c for c in CTX_LADDER if c <= cap]
    if not cands:
        cands = [cap]
    for ctx in cands:
        need = estimate_vram_gb(meta, file_gb, ctx, 1.0)
        # 留 0.2G 余量（实测占用为准）；卡边 OOM 由 start() 按 CTX_LADDER 逐档退。
        if need + 0.2 <= vram_free_gb:
            return {"ctx": ctx, "ngl": 99, "est_vram": need, "full_offload": True}
    c = min(4096, cap)
    kv = _kv_bytes(meta, c) / (1024 ** 3)
    room = max(0.3, vram_free_gb - kv - 0.8)   # 0.45 运行时开销 + 0.3 余量
    ratio = max(0.05, min(0.95, room / max(0.1, file_gb)))
    n_layer = int(meta.get("n_layer") or 32)
    return {"ctx": c, "ngl": max(1, int(n_layer * ratio)),
            "est_vram": estimate_vram_gb(meta, file_gb, c, ratio), "full_offload": False}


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

        def _mi(v):
            if isinstance(v, bool):
                return int(v)
            if isinstance(v, (int, float)):
                return int(v)
            if isinstance(v, (list, tuple)) and v:
                try:
                    return max(int(x) for x in v)
                except Exception:  # noqa: BLE001
                    return 0
            return 0

        meta = {k: (_mi(v) if k in ("ctx_train", "n_layer", "n_head", "n_head_kv", "emb_dim",
                                    "key_len", "val_len", "swa", "key_len_swa", "val_len_swa",
                                    "shared_kv", "n_expert") else v)
                for k, v in meta.items()}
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
            # 2026-12-27：显存/KV 估算要用的真实注意力元数据（缺省值只会把 KV 高估十几倍）
            "n_head": int(meta.get("n_head") or 0),
            "n_head_kv": int(meta.get("n_head_kv") or 0),
            "emb_dim": int(meta.get("emb_dim") or 0),
            "key_len": int(meta.get("key_len") or 0),
            "val_len": int(meta.get("val_len") or 0),
            "swa": int(meta.get("swa") or 0),
            "key_len_swa": int(meta.get("key_len_swa") or 0),
            "val_len_swa": int(meta.get("val_len_swa") or 0),
            "shared_kv": int(meta.get("shared_kv") or 0),
            "swa_pattern": meta.get("swa_pattern") or None,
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


def find_server(explicit: str = "") -> str:
    """找 llama-server，优先 GPU（CUDA）版，避免误用 CPU 版。

    显式配置的本地模型参数 local_model.server_path 最优先（填 exe 完整路径或所在目录）；
    其余自动查找，优先级：PATH 里显式指定的 > 用户手动解压的 cuda 目录 > 项目自带 >
    LM Studio 里的 CUDA（版本越新越靠前）> Vulkan > avx2（CPU，最后兜底）。
    """
    import re as _re

    # ⓪ 配置里显式指定的路径（用户手动固定某个版本 / 自动找不到时的兜底）
    _ep = str(explicit or "").strip().strip('"').strip("'")
    if _ep:
        if os.path.isdir(_ep):
            for _n in ("llama-server.exe", "llama-server"):
                _t = os.path.join(_ep, _n)
                if os.path.exists(_t):
                    return _t
        elif os.path.exists(_ep):
            return _ep

    def _score(path: str) -> tuple:
        """返回 (能力分, 版本分)。能力分越大越优先；版本分用于同类内比新旧。"""
        low = path.lower()
        # 能力分：cuda=3 > vulkan=2 > 其他(avx2/cpu)=1
        if "cuda" in low:
            cap = 3
        elif "vulkan" in low:
            cap = 2
        else:
            cap = 1
        # 版本分：从路径里抠 x.y.z 形式的版本号，取最大的一段；没有则 0
        nums = [tuple(int(x) for x in m.split(".")) for m in _re.findall(r"\d+\.\d+(?:\.\d+)?", low)]
        ver = max(nums) if nums else (0,)
        return (cap, ver)

    def _pick(cands: list) -> str:
        if not cands:
            return ""
        cands.sort(key=_score, reverse=True)
        return cands[0]

    # ① PATH 里显式指定的（用户手动配的，最信）
    hit = shutil.which("llama-server") or shutil.which("llama-server.exe")
    if hit:
        return hit

    la = os.environ.get("LOCALAPPDATA") or ""
    pf = os.environ.get("PROGRAMFILES") or ""
    home = os.path.expanduser("~")
    proj_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    # ② 用户手动解压的 llama.cpp（如 D:\Ai\llama-b9297-bin-win-cuda-13.1-x64\）。
    #    这些目录名基本都带 llama + cuda 字样，llama-server.exe 在解压根目录下。
    #    扫盘符根目录下最多两级（D:\llama*、D:\Ai\llama*），只匹配 llama 目录名，
    #    不深挖，避免扫全盘拖慢面板。
    manual: list = []
    if os.name == "nt":
        try:
            import string as _string
            for _drive in _string.ascii_uppercase:
                _root = f"{_drive}:\\"
                if not os.path.isdir(_root):
                    continue
                _direct = os.path.join(_root, "llama-server.exe")
                if os.path.exists(_direct):
                    manual.append(_direct)
                try:
                    _entries = os.listdir(_root)
                except OSError:
                    continue
                for _name in _entries:
                    _d = os.path.join(_root, _name)
                    if not os.path.isdir(_d):
                        continue
                    # 第一层本身就叫 llama*
                    if _name.lower().startswith("llama"):
                        _hit = os.path.join(_d, "llama-server.exe")
                        if os.path.exists(_hit):
                            manual.append(_hit)
                        continue
                    # 第二层：常见收纳目录（Ai/AI/tools/llm/models 等）下的 llama*
                    try:
                        _subs = os.listdir(_d)
                    except OSError:
                        continue
                    for _sub in _subs:
                        if not _sub.lower().startswith("llama"):
                            continue
                        _dd = os.path.join(_d, _sub)
                        if not os.path.isdir(_dd):
                            continue
                        _hit = os.path.join(_dd, "llama-server.exe")
                        if os.path.exists(_hit):
                            manual.append(_hit)
        except Exception:  # noqa: BLE001
            pass
    # 手动目录明确是用户为 GPU 装的，优先于 LM Studio 里的（但 PATH 最高）
    _m = _pick(manual)
    if _m:
        return _m

    # ③ 项目自带（放在项目根 / tools / bin / llama 下）
    for sub in ("", "tools", "bin", "llama"):
        _c = os.path.join(proj_root, sub, "llama-server.exe")
        if os.path.exists(_c):
            return _c

    # ④ LM Studio 老目录（resources\）写死路径
    for cand in [
        os.path.join(la, "Programs", "LM Studio", "resources", "llama-server.exe"),
        os.path.join(pf, "LM Studio", "resources", "llama-server.exe"),
    ]:
        if os.path.exists(cand):
            return cand

    # ⑤ LM Studio 新目录（backends）：这里 cuda/vulkan/avx2 混放，必须按 GPU 能力挑，
    #    不能谁字典序靠前用谁（avx2 永远排在 cuda 前，会误选成 CPU 版）。
    lm_cands: list = []
    roots = [
        (os.path.join(home, ".lmstudio", "extensions", "backends"), 6),
        (os.path.join(la, "LM-Studio"), 6),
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
                    lm_cands.append(os.path.join(dirpath, f))
    return _pick(lm_cands)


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
        # 先看端口通不通：没开的端口直接跳过，不去发 HTTP（Windows 上连没 listening
        # 的本机端口会拖到超时才返回，6 个地址×2 种协议能白等 7 秒多）。
        try:
            from urllib.parse import urlparse as _urlparse
            _u = _urlparse(b)
            _host = _u.hostname or "127.0.0.1"
            _port = int(_u.port or (443 if _u.scheme == "https" else 80))
            if not _port_open(_port, host=_host, timeout=0.25):
                continue
        except Exception:  # noqa: BLE001
            pass
        # OpenAI 兼容（LM Studio / llama.cpp / vLLM）
        d = _get_json(f"{b}/v1/models", timeout=0.8)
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
                        "port": port, "models": names, "model": names[0],
                        "owned_pid": _owned_pid_for_port(port)}
        # Ollama
        d = _get_json(f"{b}/api/tags", timeout=0.8)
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
                        "port": port, "models": names, "model": names[0],
                        "owned_pid": _owned_pid_for_port(port)}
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


# 2027-01-01：不同 llama.cpp 版本会改名/删除可选开关（例如 -fit 是 12 月底才加的，
# --cache-ram / --jinja / -fa 的写法也变过）。用户随手解压一个新版（或旧的 LM Studio
# 自带版），拼进去一个它不认识的开关，llama-server 会直接解析失败退出 → 面板只看到
# 「进程退出（退出码 1）」。做法：启动前先跑一次 `--help` 把该版本认识的开关列出来，
# build_cmd 只拼它认识的；运行时若仍撞上未知开关，从日志里揪出这个开关丢掉重试一次。
# 缓存按 (路径, 修改时间, 大小) 存，每个 exe 一个进程生命周期只探测一次。
_HELP_CACHE: dict = {}


def _run_help(server: str) -> tuple[set, str] | tuple[None, str]:
    """跑 `server --help` 并解析出它认识的开关集合。探测失败返回 (None, "")。"""
    if not server or not os.path.exists(server):
        return None, ""
    try:
        st = os.stat(server)
        key = (int(st.st_mtime), int(st.st_size))
    except OSError:
        return None, ""
    hit = _HELP_CACHE.get(server)
    if hit and hit[0] == key:
        return hit[1], hit[2]
    txt = ""
    try:
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.run([server, "--help"], capture_output=True, timeout=25, **kw)
        txt = ((p.stdout or b"") + b"\n" + (p.stderr or b"")).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None, ""
    # 开关 token：前面不是单词字符/连字符，后面紧跟空白、逗号、[、=、| 或结尾
    toks = set(re.findall(r"(?<![\w-])(--?[A-Za-z][A-Za-z0-9-]*)(?=[\s,\[=|]|$)", txt))
    # 解析成功的底线：能看到 -m/--model 或 --port（解析失败就别当真，否则会把
    # mmproj 之类必需的开关也当成「不支持」丢掉）
    if "-m" not in toks and "--model" not in toks and "--port" not in toks:
        return None, ""
    _HELP_CACHE[server] = (key, toks, txt)
    return toks, txt


def probe_server_flags(server: str) -> set | None:
    """该版本 llama-server 认识的开关名集合；探测不到返回 None（按「都支持」处理）。"""
    toks, _ = _run_help(server)
    return toks


def _fa_supports_value(server: str) -> bool:
    """-fa / --flash-attn 是否要带值（新版本要 `-fa on`，老版本只认裸 `-fa`）。"""
    toks, txt = _run_help(server)
    if toks is None:
        return True
    if "-fa" not in toks and "--flash-attn" not in toks:
        return True
    return bool(re.search(r"--flash-attn\s*\[", txt))


def _compat_action(tail: str, supported: set | None, skip: set, fa_bare: bool):
    """从启动失败日志里判断该放弃哪个开关 / 该不该改用裸 -fa。

    返回 ("drop", flag) / ("fa_bare", "") / None（不是开关兼容问题，原样报错）。
    """
    if not tail:
        return None
    # 新版 -fa 收值、老版本只认裸 -fa：老版本会报 `unknown value for --flash-attn` /
    # 把 on 当非法参数，或裸 -fa 把紧接着的 --jinja 当成值吃掉 → 一律改用裸 -fa 重试
    if not fa_bare and re.search(
            r"unknown value for --flash-attn|error while handling argument \"-fa\"", tail, re.I):
        return ("fa_bare", "")
    if not fa_bare and re.search(
            r"(?:invalid|unknown|unexpected|unrecognized)[^\n]{0,40}(?:argument|option|value|arg)[^\n]{0,20}['\"`]?(?:on|off|auto)\b",
            tail, re.I):
        return ("fa_bare", "")
    m = None
    for pat in (
        r"error[^\n]{0,100}?(?:unknown|invalid|unrecognized|not recognized|unexpected)[^\n]{0,40}?"
        r"(?:argument|option|arg|flag|parameter)[^\n]{0,20}?['\"`]?(--?[A-Za-z][A-Za-z0-9-]*)",
        r"error[^\n]{0,100}?(?:argument|option|arg|flag|parameter)[^\n]{0,20}?['\"`]?(--?[A-Za-z][A-Za-z0-9-]*)"
        r"['\"`]?[^\n]{0,40}?(?:unknown|invalid|unrecognized|not recognized|unexpected)",
        r"(?:unknown|invalid|unrecognized) (?:argument|option|arg|flag)[: ]+['\"`]?(--?[A-Za-z][A-Za-z0-9-]*)",
    ):
        m = re.search(pat, tail, re.I)
        if m:
            break
    if not m:
        return None
    flag = m.group(1)
    # 报错的开关其实在 --help 里，且日志里正是 -fa/--flash-attn：说明是 -fa 把后面
    # 的开关名当成值吃了（老版本裸 -fa）→ 改用裸 -fa 重试
    if supported and flag in supported and not fa_bare \
            and flag not in ("-fa", "--flash-attn") \
            and ("-fa" in tail or "--flash-attn" in tail):
        return ("fa_bare", "")
    if flag in skip:
        return None
    return ("drop", flag)


def build_cmd(server: str, model: dict, ctx: int, ngl: int, port: int,
              host: str = "127.0.0.1", flash_attn: bool = True, jinja: bool = True,
              lm: dict | None = None, supported: set | None = None,
              skip: set | None = None, fa_bare: bool = False) -> list:
    """拼 llama-server 启动命令。

    supported=None（默认，探测不到/老调用方）→ 行为和以前完全一致，全量拼上；
    supported=该版本 --help 解析出的开关集合 → 只拼它认识的（不认识的可选开关丢掉）；
    skip=运行期从报错日志里揪出来的未知开关，不再拼。
    """
    skip = set(skip or ())

    def _pick(*names: str) -> str:
        """在候选名里挑第一个该版本支持的，并尊重 skip；没有返回空串。"""
        if any(n in skip for n in names):
            return ""
        if supported is None:
            return names[0]
        for n in names:
            if n in supported:
                return n
        return ""

    cmd = [server, "-m", model["path"]]
    _c = _pick("-c", "--ctx-size")
    if _c:
        cmd += [_c, str(ctx)]
    _ngl = _pick("-ngl", "--n-gpu-layers")
    if _ngl:
        cmd += [_ngl, str(ngl)]
    _host = _pick("--host")
    if _host:
        cmd += [_host, host]
    _port = _pick("--port")
    if _port:
        cmd += [_port, str(port)]
    if model.get("mmproj"):
        _mm = _pick("--mmproj")
        if _mm:
            cmd += [_mm, model["mmproj"]]
    # 关键：新版 llama.cpp 默认 `-fit on` 会按显存自动拆分张量，在 MoE 架构
    # （如 Gemma-4-E4B）上会触发 GGML_ASSERT(n_inputs < GGML_SCHED_MAX_SPLIT_INPUTS)
    # 崩溃；关掉自动 split、严格按 -ngl 执行后，显存才能全量上 GPU（推理时
    # GPU 利用率实测 94-95%）。默认 `-fit off`，模型自带 default_settings 或
    # local_model 配置可显式 `fit: true` 覆盖回 on。老版本没有 -fit → 自动跳过。
    fit_on = bool((model.get("default_settings") or {}).get("fit")) \
        or bool((lm or {}).get("fit"))
    if not fit_on:
        _fit = _pick("-fit", "--fit")
        if _fit:
            cmd += [_fit, "off"]
    # 参数优先级：模型自带 default_settings > local_model 配置 > 缺省
    ds = dict(model.get("default_settings") or {})
    lm = lm or {}
    for key in ("temp", "top_p", "top_k", "repeat_penalty", "threads"):
        if ds.get(key) is None and lm.get(key) is not None:
            ds[key] = lm[key]
    for names, key in ((("--temp", "--temperature"), "temp"), (("--top-p",), "top_p"),
                       (("--top-k",), "top_k"), (("--repeat-penalty",), "repeat_penalty")):
        if ds.get(key) is not None:
            f = _pick(*names)
            if f:
                cmd += [f, str(ds[key])]
    if ds.get("threads"):
        _t = _pick("-t", "--threads")
        if _t:
            cmd += [_t, str(int(ds["threads"]))]
    if lm.get("parallel") is not None:
        _np = _pick("--parallel", "-np")
        if _np:
            cmd += [_np, str(int(lm["parallel"]))]
    if lm.get("cache_ram") is not None:
        _cr = _pick("--cache-ram", "-cram")
        if _cr:
            cmd += [_cr, str(int(lm["cache_ram"]))]
    _fa = _pick("-fa", "--flash-attn")
    if _fa:
        if flash_attn:
            # 新版 llama.cpp 的 -fa 必须带值（on/off/auto）；老版本只认裸 -fa，
            # 带值会被当成下一个参数解析失败 → fa_bare=True 时只写 -fa。
            cmd += [_fa] if fa_bare else [_fa, "on"]
        elif not fa_bare:
            cmd += [_fa, "off"]
    if jinja:
        _j = _pick("--jinja")
        if _j:
            cmd.append(_j)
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
        self.owned_pid = 0           # 本进程外的「自家进程」pid：上次搬屎拉起、经 pid 文件认回来的
        self.base = ""
        self.stop_reason = ""        # 看门狗熔断 / 显存被抢的原因，面板要显示
        self._lock = threading.RLock()
        self._wd: threading.Thread | None = None
        self._wd_stop = threading.Event()
        self._revive = False       # 看门狗熔断后，等待系统空闲资源恢复再自动拉起
        self._start_lock = threading.RLock()   # 串行化 start（面板载入 vs 看门狗自动重拉）
        self._run_gen = 0           # 代际：每次手动载入/停止 +1，旧看门狗/重拉线程立即作废

    def alive(self) -> bool:
        if self.external:
            return bool(self.port) and _port_open(self.port)
        if self.proc and self.proc.poll() is None:
            return True
        if self.owned_pid and self.port:
            return _pid_alive(self.owned_pid) and _port_open(self.port)
        return False

    def status(self) -> dict:
        pid = self.proc.pid if (self.proc and self.proc.poll() is None) else int(self.owned_pid or 0)
        return {"running": self.alive(), "port": self.port, "model": self.model_name,
                "pid": pid,
                "owned": bool(not self.external and self.alive()),
                "log": self.log_path, "external": self.external, "base": self.base,
                "stop_reason": self.stop_reason,
                "watchdog": bool(self._wd and self._wd.is_alive())}

    def attach(self, info: dict) -> dict:
        """接管一个已经在跑的服务（LM Studio / Ollama / 自己起的 llama-server）。"""
        port = int(info.get("port") or 0)
        model = str(info.get("model") or "")
        models = [str(x) for x in (info.get("models") or []) if x]
        # 2026-12-27：先认「是不是搬屎自己拉起来的」。data/local_server.pid 记着
        # 拉起的 pid 与端口，还活着且端口对得上 → 是自家遗留进程，接管后依然归搬屎管
        # （停止搬屎 / 关最后一个面板页时要负责把它停掉、释放显存）；
        # 只有真正外来的（LM Studio / 手动起的 llama-server）才 external=True，停用时只松手不杀。
        # 2026-12-27：走 _owned_pid_for_port（含按端口日志 + build_cmd 命令行兜底认领）。
        _opid = _owned_pid_for_port(port)
        _mine = bool(_opid)
        if _mine:
            self.external = False
            self.owned_pid = _opid
            if self.proc is not None and self.proc.poll() is not None:
                self.proc = None
        else:
            self.stop()
            self.external = True
            self.owned_pid = 0
        self.port = port
        self.base = str(info.get("base") or "")
        self.model_name = model
        self.stop_reason = ""
        return {"ok": True, "attached": True, "port": port, "model": model,
                "models": models, "base": self.base, "owned": _mine,
                "backend": info.get("backend") or "openai",
                "message": f"接管已在运行的服务（{self.base}）"}

    def start(self, model: dict, vram_free_gb: float = 8.0) -> dict:
        """按显存倒推参数起服务。起不来就降档重试，最多 oom_retry 次。

        2026-12-31：外面包一层 `_start_lock`；并与看门狗/自动重拉线程用 `_run_gen` 代际隔离，
        避免旧的重拉线程在用户切到别的模型后把旧模型又拉回来（实测会打断载入、503）。
        """
        with self._start_lock:
            return self._start_locked(model, vram_free_gb)

    def _start_locked(self, model: dict, vram_free_gb: float = 8.0) -> dict:
        lm = self.cfg.get("local_model") or {}
        # 新的载入开始：作废之前排队的自动重拉与旧看门狗（代际 +1）
        self._run_gen += 1
        self._revive = False
        self._wd_stop.set()
        try:
            # 逐模型覆盖：个别模型在新版 llama 上有 bug（如 Qwen2.5-VL-3B + b13866 的 grammar
            # "Unexpected empty grammar stack"），可以指定用旧版 server 跑。
            _sp = str(model.get("server_path") or lm.get("server_path") or "").strip()
            server = find_server(_sp)
        except TypeError:          # 兼容测试里 monkeypatch 的无参 find_server
            server = find_server()
        # 换模型/重载时先把旧进程停掉，等显存真的还回来再量空闲显存。
        # 2026-12-27 实测：旧模型还占着 6G 时量到 free≈5G，plan 倒推出 ctx 2048 +
        # 部分层上 GPU；起来后联合复核请求（实测 2482 tokens）直接 400，
        # 面板看着「已载入」其实每条都失败。所以这里重新量一次，不信调用方
        # 在停旧进程之前拿到的那个旧数。
        _had_old = bool((self.proc and self.proc.poll() is None) or self.external)
        if _had_old:
            self.stop()
            try:
                import sc_env
                _prev = float(vram_free_gb)
                _stable = 0
                for _ in range(14):          # 最多等 7 秒，显存连续两次不再涨就算还回来了
                    time.sleep(0.5)
                    g = sc_env.gpu() or {}
                    _f = float(g.get("free_gb") or 0)
                    if _f > vram_free_gb:
                        vram_free_gb = _f
                    if abs(_f - _prev) < 0.05:
                        _stable += 1
                        if _stable >= 2:
                            break
                    else:
                        _stable = 0
                    _prev = _f
            except Exception:  # noqa: BLE001
                pass
        # 2026-12-29：没换模型时也只在「调用方没给空闲显存（<=0）」时现量一次；
        # 调用方明确传进来的值要尊重（测试/面板预留场景靠它）。真正根因是服务进程里
        # nvidia-smi 跑不起来 → sc_env.gpu() 返回 {}，已用 NVML 兜底修好。
        if not vram_free_gb or float(vram_free_gb) <= 0:
            try:
                import sc_env
                _gf = float((sc_env.gpu() or {}).get("free_gb") or 0)
                if _gf > 0:
                    vram_free_gb = _gf
            except Exception:  # noqa: BLE001
                pass
        p = plan(model, model.get("size_gb", 0), vram_free_gb,
                 int(lm.get("ctx_max", 32768) or 32768))
        ctx = int(model.get("ctx") or p["ctx"])
        # 优先级：模型自带（models.json/override）> 面板「GPU 层数（-ngl）」配置 > 按显存自动推算
        ngl = int(model.get("n_gpu_layers") or lm.get("ngl") or p["ngl"])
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
        n_layer = int(model.get("n_layer") or 0)
        full_ngl = max(99, n_layer or 0)
        retries = []
        last: dict = {}
        for i in range(tries):
            r = self._launch(server, model, ctx, ngl, port, lm)
            if r.get("ok") or not server:
                r["retries"] = retries
                if r.get("ok"):
                    self._watch(est_gb=float(p.get("est_vram") or 0),
                                free_gb=float(vram_free_gb or 0), lm=lm, model=model)
                return r
            last = r
            if i + 1 >= tries:
                break
            retries.append({"ngl": ngl, "ctx": ctx, "error": r.get("error", "")})
            is_full = ngl >= 99 or (n_layer and ngl >= n_layer)
            if r.get("sched_assert"):
                # 2026-12-27 实测（RTX 5060 8G + Gemma-4-E4B）：部分层上 GPU（ngl 20）
                # 必崩 GGML_ASSERT(n_inputs < GGML_SCHED_MAX_SPLIT_INPUTS)，全层上 GPU
                # （ngl 99）反而正常载入、首字 ~0.1–0.4s。断言时先试全层，别再连环 0.6
                # 往下砍层数；ctx 与断言无关，保持不变（联合复核要 >2482 tokens）。
                if not is_full:
                    ngl, ctx = full_ngl, ctx
                    continue
                ngl = 1 if ngl <= 2 else max(1, int(ngl * 0.6))
            else:
                # 真 OOM：全层且 ctx 还大 → 先砍 ctx 保全层；否则才连层数一起降。
                _lower = [c for c in CTX_LADDER if c < ctx]
                new_ctx = _lower[0] if _lower else 4096
                new_ngl = 1 if ngl <= 2 else max(1, int(ngl * 0.6))
                if is_full and ctx > 4096:
                    ctx = new_ctx
                else:
                    ngl, ctx = new_ngl, new_ctx
                if ngl <= 1 and not r.get("sched_assert"):
                    break
        last["retries"] = retries
        if retries:
            last["hint"] = (last.get("hint") or "") + f"（已自动调整 {len(retries)} 次）"
        return last

    def _start_revive(self, model: dict, lm: dict, est_gb: float, floor: float,
                      _interval: float | None = None, _deadline_s: float | None = None) -> None:
        """2026-12-31：看门狗因显存被抢占把本地 VLM 卸载后，等系统空闲资源够了再自动拉起同一个模型。

        · 只对搬史自己拉起的模型生效（外部接管的模型 stop() 只是松手，不走这里）；
        · 需要空闲显存 ≥ 模型预估占用 + 保留线（floor）；每 30 秒左右看一次，最多等 30 分钟；
        · 等待期间用户手动载入/切换/停止（`_run_gen` 变了 或 alive() 为真）→ 自动放弃，不抢回。
          （2026-12-31 修复：以前只看 `_wd_stop`/alive，下一次 `_watch` 会 clear `_wd_stop`，
           且载入新模型的间隙 alive() 为假 → 旧重拉线程会把旧模型拉回来顶掉新模型。）
        """
        if self._revive:
            return
        if not bool((lm or {}).get("watchdog", True)):
            return
        gen = self._run_gen
        self._revive = True
        interval = _interval if _interval is not None else max(15.0, float((lm or {}).get("watchdog_interval_s", 6) or 6) * 5)
        need = max(float(est_gb or 0) + float(floor or 0), float(floor or 0) + 0.5)
        deadline = time.time() + (30 * 60 if _deadline_s is None else float(_deadline_s))

        def _wlog(msg: str) -> None:
            try:
                print(f"[watchdog] {msg}", flush=True)
            except Exception:  # noqa: BLE001
                pass
            try:
                if self.log_path:
                    with open(self.log_path, "a", encoding="utf-8") as f:
                        f.write(f"\n[watchdog] {msg}\n")
            except Exception:  # noqa: BLE001
                pass

        def loop():
            try:
                while time.time() < deadline:
                    time.sleep(interval)
                    if self._run_gen != gen or not self._revive:
                        return               # 用户已手动载入/切换/停止，作废
                    if self.alive():
                        return               # 别的模型已经在跑，不抢回
                    try:
                        import sc_env
                        g = sc_env.gpu() or {}
                    except Exception:  # noqa: BLE001
                        g = {}
                    free = float(g.get("free_gb") or 0)
                    if free >= need:
                        with self._start_lock:
                            # 拿到锁后再确认一次：等锁期间可能已被手动载入顶掉
                            if self._run_gen != gen or not self._revive or self.alive():
                                return
                            _wlog(f"空闲显存 {free:g}G ≥ 需要 {need:.1f}G → 自动重新拉起 {model.get('name') or model.get('file') or ''}")
                            try:
                                r = self._start_locked(model, vram_free_gb=free)
                            except Exception as exc:  # noqa: BLE001
                                r = {"ok": False, "error": str(exc)[:120]}
                        if r.get("ok"):
                            self.stop_reason = ""
                            _wlog(f"已自动重新拉起 {model.get('name') or model.get('file') or ''}（端口 {self.port}）")
                            return
                        _wlog(f"自动重新拉起失败：{str(r.get('error') or '')[:100]}；继续等待下次机会")
                        if self._run_gen != gen or self.alive():
                            return
                _wlog("等待空闲资源超时（30 分钟），放弃自动拉起")
            finally:
                if self._run_gen == gen:
                    self._revive = False

        threading.Thread(target=loop, name="vram-revive", daemon=True).start()

    def _watch(self, est_gb: float, free_gb: float, lm: dict, model: dict | None = None) -> None:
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
        # 2027-01-01：模型刚起来时实测一次空闲显存，把预期压到实测值（不低于保留线）。
        # 新 llama.cpp 构建（b13866 + CUDA 13.5）或偏大的 ctx 下，实际占用常大于 est_gb
        # （实测 Qwen2.5-VL-3B：预估 3.0G、实际吃掉 4.3G），不修正的话看门狗会把
        # 「模型自己占的」当成被别的程序抢走 → 刚载入就卸载 → 自动重拉 → 满屏 503 死循环。
        try:
            import sc_env
            _free_after = float((sc_env.gpu() or {}).get("free_gb") or 0)
        except Exception:  # noqa: BLE001
            _free_after = 0.0
        if _free_after > 0:
            expect = min(expect, max(floor, _free_after - 0.2))
        gen = self._run_gen
        self._wd_stop.clear()

        def loop():
            while not self._wd_stop.is_set() and self._run_gen == gen:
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
                    # 2026-12-31：释放后别忘了等系统空闲资源够了自动再拉起来
                    if model is not None:
                        try:
                            self._start_revive(model, lm, est_gb, floor)
                        except Exception:  # noqa: BLE001
                            pass
                    return
                self._wd_stop.wait(interval)

        self._wd = threading.Thread(target=loop, name="vram-watchdog", daemon=True)
        self._wd.start()

    def stop(self, kill_only: bool = False) -> None:
        self._wd_stop.set()
        if not kill_only:
            self._revive = False
            self._run_gen += 1      # 手动停止/释放：作废尚未执行的自动重拉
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
            if self.owned_pid:
                # 自家遗留进程（经 pid 文件认回来的）：一样要杀，不然显存一直被占着
                _kill_pid(int(self.owned_pid))
                self.owned_pid = 0
            self.proc = None
            # 2026-12-27：只有「确实杀过/登记进程已死」才清 pid 文件。
            # 以前无条件 _clear_pid()：若 manager 手里没握住进程（pid 文件丢了/没认领），
            # stop() 会把唯一的认领线索删掉，cleanup_stale() 跟着找不到进程 →
            # 遗留 llama-server 永远杀不掉，重启还会被当成外部服务。
            _pd = _read_pid()
            _ppid = int(_pd.get("pid") or 0)
            if not _ppid or not _pid_alive(_ppid):
                _clear_pid()

    def _launch(self, server: str, model: dict, ctx: int, ngl: int, port: int,
                lm: dict) -> dict:
        """起 llama-server；开关不兼容（新版本改名/删了某个 flag）时自动丢掉重试。

        2027-01-01 加：先按 `--help` 过滤掉这个 exe 不认识的开关；万一 `--help`
        没拦住（例如老版本 -fa 不收值），再从退出日志里揪出报错的开关丢掉重试，
        最多 5 轮。这样用户随手换哪个版本的 llama.cpp 都能起来，而不是直接报
        「进程退出」。
        """
        if not server:
            cmd = build_cmd("llama-server", model, ctx, ngl, port,
                            host=str(lm.get("host", "127.0.0.1")),
                            flash_attn=bool(lm.get("flash_attn", True)),
                            jinja=bool(lm.get("jinja", True)), lm=lm)
            return {"ok": False, "error": "没找到 llama-server", "cmd": " ".join(cmd),
                    "hint": "装一个 llama.cpp 并把它加进 PATH，或在 LM Studio 里手动加载这个模型"
                            "（Developer → Start Server），面板会自动发现"}

        supported = probe_server_flags(server)
        skip: set = set()
        fa_bare = not _fa_supports_value(server)
        compat_dropped: list = []
        last: dict = {}
        for _attempt in range(5):
            r = self._launch_once(server, model, ctx, ngl, port, lm,
                                  supported=supported, skip=skip, fa_bare=fa_bare)
            if r.get("ok"):
                if compat_dropped:
                    r["compat_dropped"] = compat_dropped
                if fa_bare and supported is not None:
                    r["fa_bare"] = True
                return r
            last = r
            if not r.get("_early_exit"):
                break
            act = _compat_action(r.get("_tail") or "", supported, skip, fa_bare)
            if act is None:
                break
            kind, val = act
            if kind == "drop":
                skip.add(val)
                compat_dropped.append(val)
            else:
                fa_bare = True
        last.pop("_early_exit", None)
        last.pop("_tail", None)
        if compat_dropped:
            last["compat_dropped"] = compat_dropped
            last["error"] = str(last.get("error") or "") + f"（已尝试忽略不支持的开关：{' '.join(compat_dropped)}）"
        if fa_bare and supported is not None:
            last["fa_bare"] = True
        return last

    def _launch_once(self, server: str, model: dict, ctx: int, ngl: int, port: int,
                     lm: dict, supported: set | None = None, skip: set | None = None,
                     fa_bare: bool = False) -> dict:
        cmd = build_cmd(server, model, ctx, ngl, port,
                        host=str(lm.get("host", "127.0.0.1")),
                        flash_attn=bool(lm.get("flash_attn", True)),
                        jinja=bool(lm.get("jinja", True)), lm=lm,
                        supported=supported, skip=skip, fa_bare=fa_bare)

        os.makedirs(os.path.join(_ROOT, "logs"), exist_ok=True)
        self.log_path = os.path.join(_ROOT, "logs", f"llama-server-{port}.log")
        # 先把旧进程停掉再进锁（stop() 自己也要拿这把锁）。
        # 以前在这里 with self._lock 里再调 self.stop()：Lock 不可重入 → 永久死锁，
        # 面板点「载入」会一直卡住不返回（后台线程挂死，进程也不起来）。
        self.stop()
        with self._lock:
            try:
                # 日志轮转：llama-server 空转时每 0.1s 刷一行 idle，一天能写到 300MB
                # （2026-12-27 实测）。超过 20MB 就滚成 .1，别把硬盘吃满。
                try:
                    if os.path.exists(self.log_path) and os.path.getsize(self.log_path) > 20 * 1024 * 1024:
                        _old = self.log_path + ".1"
                        try:
                            os.remove(_old)
                        except OSError:
                            pass
                        os.replace(self.log_path, _old)
                except OSError:
                    pass
                lf = open(self.log_path, "ab")
                self.proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.owned_pid = 0
                _write_pid(self.proc.pid, port, str(lm.get("host", "127.0.0.1")))
                _atexit_register()
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"启动失败: {exc}", "cmd": " ".join(cmd),
                        "_early_exit": False, "_tail": ""}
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
        # 进程如果是自己退出的，把退出码带上（0xC0000135 缺 DLL / 0xC0000005 访问冲突 /
        # 负数内存不足 等一眼能分辨；不再只有一句「进程退出」全靠猜）。
        _rc = None
        try:
            if self.proc is not None:
                _rc = self.proc.poll()
        except Exception:  # noqa: BLE001
            _rc = None
        err = "进程退出" if not self.alive() else "健康检查超时"
        if err == "进程退出" and _rc is not None:
            err = f"进程退出（退出码 {_rc} / {hex(_rc & 0xFFFFFFFF)}）"
        hint = "多半是显存放不下。关掉别的模型，或换更小的量化。"
        _tail = ""
        try:
            with open(self.log_path, "rb") as _lf:
                _lf.seek(0, os.SEEK_END)
                _lf.seek(max(0, _lf.tell() - 4000))
                _tail = _lf.read().decode("utf-8", "replace")
        except OSError:
            pass
        _sched = ("GGML_SCHED_MAX_SPLIT_INPUTS" in _tail) or ("GGML_ASSERT" in _tail)
        if _sched:
            # 2026-12-27 实测（RTX 5060 8G + Gemma-4-E4B 多模态 mmproj）：
            # 崩的是「部分层上 GPU、部分留 CPU」的混合切分（如 -ngl 20），全部层上 GPU
            # （-ngl 99）反而正常载入；同一张卡上 -fit off + -fa on 最稳。
            # 是 llama.cpp 调度器 split input 上限（32），不是模型坏。Server.start 会自动
            # 改用全层重试，不再往下砍层数。
            err = "llama.cpp 调度器断言失败（GGML_ASSERT: n_inputs < GGML_SCHED_MAX_SPLIT_INPUTS）"
            hint = ("llama.cpp 的 GPU 调度拆分输入数超过上限：多见于 Gemma4 这类新架构在"
                    "「部分层上 GPU」的混合切分下（-ngl 既不满层也不为 0）。不是模型损坏。"
                    "已自动改用全层上 GPU 重试；若仍失败，多为显存不足：关掉占显存的程序、"
                    "换更小量化，或更新 llama.cpp 到最新 release。")
        self.stop()
        return {"ok": False, "error": err, "cmd": " ".join(cmd), "hint": hint,
                "sched_assert": _sched, "rc": _rc,
                "_early_exit": err == "进程退出", "_tail": _tail}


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

# 2026-12-27：上一进程拉起的 llama-server 不会随搬屎退出自动卸载（父进程没了，
# 子进程还在占显存/内存，新进程一启动还显示「链路通、载入开关亮着」）。
# 做法：启动时写 pid 文件；退出时 atexit 正常停子进程；万一是被强杀/崩掉，
# 下次启动时 cleanup_stale() 按 pid 文件收尸（只认 llama-server 进程，别的进程不动）。
_PIDFILE = os.path.join(_ROOT, "data", "local_server.pid")
_ATEXIT_SET = {"on": False}


def _write_pid(pid: int, port: int, host: str = "127.0.0.1") -> None:
    try:
        os.makedirs(os.path.dirname(_PIDFILE), exist_ok=True)
        with open(_PIDFILE, "w", encoding="utf-8") as f:
            json.dump({"pid": int(pid), "port": int(port), "host": str(host),
                       "at": time.time()}, f)
    except Exception:  # noqa: BLE001
        pass


def _read_pid() -> dict:
    try:
        with open(_PIDFILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _clear_pid() -> None:
    try:
        if os.path.exists(_PIDFILE):
            os.remove(_PIDFILE)
    except OSError:
        pass


def _kill_pid(pid: int) -> bool:
    """只用来杀「pid 文件里记着的自家 llama-server」；调用前先用 _pid_alive 确认过身份。"""
    pid = int(pid or 0)
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=8,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.kill(pid, 15)
        return True
    except Exception:  # noqa: BLE001
        return False


def _pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        if os.name == "nt":
            r = subprocess.run(["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
                               capture_output=True, timeout=5,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = (r.stdout or b"").decode("utf-8", "replace") + (r.stdout or b"").decode("gbk", "replace")
            return "llama" in out.lower() or "llama-server" in out.lower()
        os.kill(int(pid), 0)
        return True
    except Exception:  # noqa: BLE001
        return False


def _owned_pid_for_port(port: int) -> int:
    """pid 文件里记着的进程还活着、端口也对得上 → 返回 pid（说明是搬屎自己拉起的）。

    2026-12-27 兜底：pid 文件丢了（旧版本没写 / 写到项目外被清掉）时，「项目 logs 或
    旧版父目录 logs 里存在 llama-server-<port>.log」+「本机 llama-server 命令行是搬屎
    build_cmd 那套（--host 127.0.0.1 / --port <port> / -fa ... / --jinja）」→ 认作自家
    遗留进程并补写 pid 文件。否则重启后会把搬屎自己拉起的模型误当外部服务。
    """
    if not port:
        return 0
    d = _read_pid()
    pid = int(d.get("pid") or 0)
    if pid and int(d.get("port") or 0) == int(port) and _pid_alive(pid):
        return pid
    if any(os.path.exists(p) for p in _llama_log_paths(port)):
        pid2 = _llama_pid_on_port(port)
        if pid2 and _pid_alive(pid2):
            _write_pid(pid2, port)
            return pid2
    return 0


def _llama_log_paths(port: int) -> list:
    """搬屎给 llama-server 写的端口日志（新路径在项目 logs/，兼容旧版父目录 logs/）。"""
    return [os.path.join(_ROOT, "logs", f"llama-server-{int(port)}.log"),
            os.path.join(os.path.dirname(_ROOT), "logs", f"llama-server-{int(port)}.log")]


_LLAMA_PID_CACHE: dict = {}


def _llama_pid_on_port(port: int) -> int:
    """按命令行认领「搬屎 build_cmd 拉起的」llama-server 进程（只 Windows；找不到返回 0）。

    只认同时带 `--host 127.0.0.1` + `--port <port>` + (`--jinja` 或 `-fa on/off`) 的
    llama-server.exe，并且调用方必须先确认日志文件存在——避免误杀用户在 LM Studio
    或手动起的同名进程。结果缓存 5 秒（probe_running 每次探测都会调，起 PowerShell 很慢）。
    """
    port = int(port or 0)
    if not port or os.name != "nt":
        return 0
    _now = time.time()
    _hit = _LLAMA_PID_CACHE.get(port)
    if _hit and _now - _hit[0] < 5.0:
        return int(_hit[1])
    _found = 0
    try:
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='llama-server.exe'\" "
              "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=8,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = (r.stdout or b"").decode("utf-8", "replace").strip()
        if out:
            data = json.loads(out)
            if isinstance(data, dict):
                data = [data]
            pat = re.compile(r"--port[\s=]+%d(?:\s|\"|$)" % port)
            for it in data or []:
                cl = str(it.get("CommandLine") or "")
                if not pat.search(cl):
                    continue
                if "--host 127.0.0.1" not in cl and "--host=127.0.0.1" not in cl:
                    continue
                if "--jinja" not in cl and " -fa " not in cl:
                    continue
                pid = int(it.get("ProcessId") or 0)
                if pid and pid != os.getpid():
                    _found = pid
                    break
    except Exception:  # noqa: BLE001
        _found = 0
    _LLAMA_PID_CACHE[port] = (_now, _found)
    return _found


def cleanup_stale() -> int:
    """杀掉上一次搬屎遗留的 llama-server（pid 文件 + 按端口日志兜底）。返回杀的 pid。"""
    d = _read_pid()
    pid = int(d.get("pid") or 0)
    if pid and _pid_alive(pid):
        if _kill_pid(pid):
            _clear_pid()
            return pid
    # 2026-12-27：pid 文件对不上/丢失（旧版本写到了父目录、从未写下）时，
    # 按 logs/llama-server-<port>.log 找搬屎拉起且还在跑的 llama-server 收尸。
    # 2026-12-27 实测：03:20 拉起的 llama-server #19816 一直占着显存，20:18 重启的新进程
    # 没有 pid 文件 → 当成「外部服务」，取消接管/停止搬屎都不杀它。
    try:
        ports = set()
        for logdir in (os.path.join(_ROOT, "logs"), os.path.join(os.path.dirname(_ROOT), "logs")):
            if not os.path.isdir(logdir):
                continue
            for fn in os.listdir(logdir):
                m = re.match(r"^llama-server-(\d+)\.log$", fn)
                if m:
                    ports.add(int(m.group(1)))
        for p in sorted(ports):
            pid2 = _llama_pid_on_port(p)
            if pid2 and _pid_alive(pid2) and _kill_pid(pid2):
                _LLAMA_PID_CACHE.pop(p, None)
                _clear_pid()
                return pid2
    except Exception:  # noqa: BLE001
        pass
    if pid:
        _clear_pid()
    return 0


def _atexit_register() -> None:
    if _ATEXIT_SET["on"]:
        return
    _ATEXIT_SET["on"] = True
    try:
        atexit.register(_atexit_stop)
    except Exception:  # noqa: BLE001
        pass


def _atexit_stop() -> None:
    """进程正常退出（含关窗口/点停止）时把自家 llama-server 一起停掉，释放显存。"""
    try:
        s = _server
        if s.alive() and not s.external:
            s.stop()
        elif _read_pid():
            cleanup_stale()
    except Exception:  # noqa: BLE001
        pass


def is_active(cfg: dict | None = None) -> bool:
    """当前是否有「搬屎自己在用」的本地服务（面板载入的、或手动接管的）。"""
    try:
        return bool(_server.alive())
    except Exception:  # noqa: BLE001
        return False


# 2026-12-27：用户点「忽略」的检测到的本地服务（内存记住；不写配置）
_IGNORED = {"key": ""}


def _run_key(info: dict) -> str:
    return f"{info.get('base') or ''}|{info.get('model') or ''}"


def _is_ignored(info: dict) -> bool:
    try:
        return bool(_IGNORED.get("key")) and _IGNORED["key"] == _run_key(info)
    except Exception:  # noqa: BLE001
        return False


def ignore_running(cfg: dict | None = None, info: dict | None = None) -> str:
    info = info or probe_running(cfg)
    _IGNORED["key"] = _run_key(info) if info else ""
    return _IGNORED["key"]


def clear_ignore() -> None:
    _IGNORED["key"] = ""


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
        # 2026-12-27：把真实注意力元数据（n_head_kv / SWA / 共享 KV）一起带上，
        # 否则 plan 只能按缺省 32 头算，KV 高估十几倍、分级全偏低。
        meta = dict(m)
        meta["n_layer"] = m.get("n_layer")
        meta["ctx_train"] = m.get("ctx_train")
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
    if run.get("ok") and _is_ignored(run):
        # 用户点了「忽略」：不再拿这个服务当提示（自己的模型照常载入）
        run = {"ok": False}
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
