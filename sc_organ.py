#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sc_organ —— 双轨「靶向器官检测」：先分流材质，再用对应的部位检测器。

为什么不再用「整图 porn 概率」
--------------------------------
i3 输出的是「这张图像不像色情图」，一个 0~1 的整体印象。它对画面里
「一小块露出来的皮肤」几乎不敏感：远景、半身、被手挡住一半，概率都上不去。
真正能定位问题的是**部位框**——框住了、置信度够，才叫证据。

所以这一层不判「色情」，只回答一件事：画面里有没有明确暴露的性器官/胸部，
在哪、多大、多确信。剩下「算不算主体 / 要不要拦」仍由 sc_safety 的二维判定决定。

双轨
----
材质分流不是这里做的：sc_vision 的风格模型（EfficientNetV2-S）已经给出
real / anime / rendered。这里只按结论选轨道：

  real（真人实拍）     nudenet320（默认，12MB）/ nudenet640（99MB，更准）/
                       hotscreen 真人版（YOLO11，16 类）
  anime（插画 / 3D）   anime_censor_n（12MB）/ anime_censor_s（43MB）/
                       hotscreen 二次元版（YOLO11n，16 类）

为什么二次元要单开一条轨
------------------------
NudeNet 是拿真人照片训的，对插画的置信度很不稳定；反过来 anime_censor
只认二次元的乳头/生殖器，对真人照片基本不输出。拿一条轨吃两种材质，
结果就是「真人漏报」和「插画误报」同时出现。

失败语义
--------
ok=False 只表示**这一层不知道**，调用方必须退回 i3 / NudeNet 的老链路，
绝不能把它当成「干净」——模型没下载、onnxruntime 缺失、图读不出来，
这三种情况在日志里都必须能看见原因。
"""
from __future__ import annotations

import json
import os
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(ROOT, "third_party", ".models")

# ---------------------------------------------------------------- 标签表
# NudeNet 18 类。顺序必须跟输出通道一一对应，错一位就会把「脚」当「生殖器」。
NUDENET = (
    "FEMALE_GENITALIA_COVERED", "FACE_FEMALE", "BUTTOCKS_EXPOSED",
    "FEMALE_BREAST_EXPOSED", "FEMALE_GENITALIA_EXPOSED", "MALE_BREAST_EXPOSED",
    "ANUS_EXPOSED", "FEET_EXPOSED", "BELLY_COVERED", "FEET_COVERED",
    "ARMPITS_COVERED", "ARMPITS_EXPOSED", "FACE_MALE", "BELLY_EXPOSED",
    "MALE_GENITALIA_EXPOSED", "ANUS_COVERED", "FEMALE_BREAST_COVERED",
    "BUTTOCKS_COVERED",
)

# anime_censor_detection：只有三类，全部是「露」。
ANIME_CENSOR = ("nipple_f", "penis", "pussy")

# hotscreen / Maskveil 16 类（官方 labels.txt 原序）。
HOTSCREEN = (
    "FEMALE_FACE", "MALE_FACE", "FEMALE_GENITALIA_COVERED",
    "FEMALE_GENITALIA_EXPOSED", "BUTTOCKS_COVERED", "BUTTOCKS_EXPOSED",
    "FEMALE_BREAST_COVERED", "FEMALE_BREAST_EXPOSED", "MALE_BREAST_EXPOSED",
    "ARMPITS_EXPOSED", "BELLY_EXPOSED", "MALE_GENITALIA_EXPOSED",
    "ANUS_EXPOSED", "FEET_COVERED", "FEET_EXPOSED", "EYE",
)

# 只认这几类是「硬露」。腋下/腹部/脚/男性胸部不进定罪集合：
# 夏天、海边、健身照全都是，拿它们判死等于把整个群的照片都拦了。
HARD = frozenset({
    "FEMALE_GENITALIA_EXPOSED", "MALE_GENITALIA_EXPOSED", "ANUS_EXPOSED",
    "FEMALE_BREAST_EXPOSED", "BUTTOCKS_EXPOSED",
    "nipple_f", "penis", "pussy",
})
# 露臀单独拎出来：它能看出「擦边」，但泳装照、丁字裤、健身照都长这样。
# 实测 22 张真人负样本：hotscreen_real 的 8 次误报、nudenet640 的 3 次误报
# 全部来自这一个标签，没有一次来自别的部位。
# 所以它默认不参与定罪（organ_block_buttocks=false），只进 parts 留痕。
BUTTOCKS = frozenset({"BUTTOCKS_EXPOSED"})
SOFT = frozenset({"ARMPITS_EXPOSED", "BELLY_EXPOSED", "MALE_BREAST_EXPOSED",
                  "FEET_EXPOSED"})

# ---------------------------------------------------------------- 模型注册表
# bgr：NudeNet 训练时用的是 BGR；ultralytics 系（YOLOv8/v11）是 RGB。
# 通道顺序错了不会报错，只会让分数整体塌掉——这是最容易埋进去的一个坑。
MODELS = {
    "nudenet320": {
        "file": "nudenet-320n.onnx", "size": 320, "bgr": True,
        "labels": NUDENET, "kind": "real", "note": "NudeNet 320n · 12MB · 毫秒级",
    },
    "nudenet640": {
        "file": "nudenet-640m.onnx", "size": 640, "bgr": True,
        "labels": NUDENET, "kind": "real", "note": "NudeNet 640m · 99MB · 小部位更稳",
    },
    "anime_censor_n": {
        "file": "censor_detect_v1.0_n.onnx", "size": 640, "bgr": False,
        "labels": ANIME_CENSOR, "kind": "anime", "note": "anime_censor Nano · 12MB · F1 0.80",
    },
    "anime_censor_s": {
        "file": "censor_detect_v1.0_s.onnx", "size": 640, "bgr": False,
        "labels": ANIME_CENSOR, "kind": "anime", "note": "anime_censor Small · 43MB · F1 0.83",
    },
    "hotscreen_anime": {
        "file": "hs-real-anime-y11n-640-fp32.onnx", "size": 640, "bgr": False,
        "labels": HOTSCREEN, "kind": "anime", "note": "Maskveil/hotscreen 二次元 · YOLO11n 16 类",
    },
    "hotscreen_real": {
        "file": "hs-real-y11n-640-fp32.onnx", "size": 640, "bgr": False,
        "labels": HOTSCREEN, "kind": "real", "note": "Maskveil/hotscreen 真人 · YOLO11n 16 类",
    },
}

_LOCK = threading.Lock()
_STATE: dict = {}          # name -> {"sess","err","loaded_ms","input"}
_CACHE: dict = {}
_CACHE_MAX = 512


def opts(cfg: dict | None = None) -> dict:
    """唯一读取点：vision_triage.organ_*。"""
    v = ((cfg or {}).get("vision_triage") or {})
    real = str(v.get("organ_real_model") or "nudenet320")
    anime = str(v.get("organ_anime_model") or "anime_censor_n")

    def _second(name, want):
        """第二意见模型：必须存在、轨道要对、且不能和主模型重名。"""
        name = str(name or "").strip()
        if name in ("", "off", "none", "0", "False", "false"):
            return ""
        meta = MODELS.get(name)
        return name if (meta and meta["kind"] == want) else ""

    return {
        "enabled": bool(v.get("organ_enabled", False)),
        "real": real if real in MODELS else "nudenet320",
        "anime": anime if anime in MODELS else "anime_censor_n",
        # 第二意见：主模型判完再跑一个，两者取高分。实测真人 17/19 → 18/19
        # （320 漏的那张，hotscreen_real 给 0.49），二次元 10/12 → 11/12；
        # 两个副模型在各自负样本上的最高分只有 0.28，并轨不增误报。
        # 二次元那 2 张漏网分别只有 s 和 hotscreen_anime 能捞，一个 second 只补一张。
        "real_second": _second(v.get("organ_real_second", "hotscreen_real"), "real"),
        "anime_second": _second(v.get("organ_anime_second", "hotscreen_anime"), "anime"),
        "real_block": float(v.get("organ_real_block", 0.45) or 0.45),
        "anime_block": float(v.get("organ_anime_block", 0.45) or 0.45),
        "suspect": float(v.get("organ_suspect", 0.30) or 0.30),
        # 露臀算不算定罪证据。默认不算：泳装/丁字裤/健身照满地都是，
        # 实测误报 100% 出在这一个标签上。开着的时候行为和以前一样。
        "block_buttocks": bool(v.get("organ_block_buttocks", False)),
        # 送检前先裁掉纯色边。截图/长截图/视频截屏带黑边时，主体被 letterbox
        # 挤到一半像素，分数会塌（实测 17/19 → 11/19）。裁边后回到原图水平。
        "trim_border": bool(v.get("organ_trim_border", True)),
        "min_area": float(v.get("organ_min_area", 0.002) or 0),
        # 软露（腋下/腹部/脚）要不要收进 parts。只影响留痕，不影响定罪。
        "soft_count": bool(v.get("organ_soft_count", False)),
        # 单张最多看几个框：一张群像里有十个人时，逐个算面积没有意义，
        # 取置信度最高的几个就够定罪。
        "top_k": max(1, int(v.get("organ_top_k", 8) or 8)),
        "threads": max(1, int(v.get("organ_threads", 2) or 2)),
    }


def model_path(name: str) -> str:
    return os.path.join(MODEL_DIR, MODELS[name]["file"])


def _level(score: float, block: float, suspect: float) -> str:
    if score >= block:
        return "explicit"
    if score >= suspect:
        return "suggestive"
    return "clean"


def available(cfg: dict | None = None) -> dict:
    """面板用：每个模型在不在、加载过没有、报什么错。"""
    o = opts(cfg)
    out = {"enabled": o["enabled"], "models": {}}
    for name, meta in MODELS.items():
        p = model_path(name)
        st = _STATE.get(name) or {}
        out["models"][name] = {
            "kind": meta["kind"], "note": meta["note"], "path": p,
            "exists": os.path.isfile(p),
            "size_mb": round(os.path.getsize(p) / 1048576, 1) if os.path.isfile(p) else 0,
            "loaded": bool(st.get("sess")), "err": st.get("err") or "",
            "loaded_ms": st.get("loaded_ms") or 0,
            "in_use": (name == o["real"] or name == o["anime"]),
        }
    return out


def _load(name: str, cfg: dict | None = None):
    meta = MODELS[name]
    with _LOCK:
        cur = _STATE.get(name) or {}
        if cur.get("sess") is not None:
            return cur["sess"]
        p = model_path(name)
        if not os.path.isfile(p):
            _STATE[name] = {"sess": None, "err": f"模型没下载：{p}",
                            "loaded_ms": 0, "input": ""}
            return None
        try:
            import onnxruntime as ort  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            _STATE[name] = {"sess": None, "err": f"缺 onnxruntime：{type(exc).__name__}",
                            "loaded_ms": 0, "input": ""}
            return None
        t0 = time.time()
        try:
            so = ort.SessionOptions()
            so.intra_op_num_threads = opts(cfg)["threads"]
            so.log_severity_level = 3
            sess = ort.InferenceSession(p, sess_options=so,
                                        providers=["CPUExecutionProvider"])
            # 首帧图优化（约 200ms）挪到加载阶段，否则第一张真图会被记成「很慢」。
            import numpy as np  # noqa: PLC0415
            inp = sess.get_inputs()[0]
            _STATE[name] = {"sess": sess, "err": "", "input": inp.name,
                            "loaded_ms": int((time.time() - t0) * 1000)}
            sess.run(None, {inp.name: np.zeros((1, 3, meta["size"], meta["size"]),
                                               dtype=np.float32)})
        except Exception as exc:  # noqa: BLE001
            _STATE[name] = {"sess": None, "input": "",
                            "err": f"加载失败：{type(exc).__name__}: {str(exc)[:160]}",
                            "loaded_ms": int((time.time() - t0) * 1000)}
            return None
        return _STATE[name]["sess"]


def _read(path: str):
    """RGB uint8。PIL 处理 EXIF 方向和 GIF 首帧，比 cv2 省事。"""
    try:
        import numpy as np
        from PIL import Image, ImageOps
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode != "RGB":
                im = im.convert("RGB")
            return np.asarray(im, dtype=np.uint8)
    except Exception:  # noqa: BLE001
        return None


def _trim_border(img, max_frac: float = 0.55, min_frac: float = 0.05):
    """裁掉四边连续、完全均匀的极暗/极亮条，返回 (新图, 裁掉的像素数)。

    群里的图大半是截图：上下有状态栏或视频黑边，左右有留白。letterbox 把整张
    等比缩进固定画布，主体就只分到一半像素。实测（19 张真人正样本）：
    上下补 40% 黑边后召回 17/19 → 11/19、均分 0.640 → 0.453；二次元更狠，
    10/12 → 1/12。补成 114 灰边也一样（12/19），所以不是「边色跟训练不一致」，
    是「主体被挤小了」。先裁边再送检，两轨都回到原图水平，neg 误报 0 → 0。

    min_frac 是防「好心办坏事」的：一张 1280×2538 的插画只带 32px 白边，
    裁掉后主体直接顶到图边、失去上下文，副模型从 0.52 掉到 0.30。
    所以只在某个方向真的裁掉 ≥5% 时才动手，零星 1% 的边一律不碰。

    保守到只可能裁掉纯色条：整行/整列 max-min ≤ 3 且均值 ≤24 或 ≥235 才算边，
    单边最多裁 55%，裁完任一边不足 32px 就整张不裁。黑底写真、白底商品图的
    主体不会被吃掉（41 张负样本 + 16 张擦边实测无一被裁坏）。
    """
    import numpy as np
    h, w = img.shape[:2]
    if h < 96 or w < 96:
        return img, 0
    row_ptp = img.max(axis=(1, 2)).astype(np.int16) - img.min(axis=(1, 2))
    row_mean = img.mean(axis=(1, 2), dtype=np.float32)
    col_ptp = img.max(axis=(0, 2)).astype(np.int16) - img.min(axis=(0, 2))
    col_mean = img.mean(axis=(0, 2), dtype=np.float32)
    row_ok = (row_ptp <= 3) & ((row_mean <= 24) | (row_mean >= 235))
    col_ok = (col_ptp <= 3) & ((col_mean <= 24) | (col_mean >= 235))

    lim_h, lim_w = int(h * max_frac), int(w * max_frac)
    top = 0
    while top < lim_h and row_ok[top]:
        top += 1
    bot = 0
    while bot < lim_h and row_ok[h - 1 - bot]:
        bot += 1
    left = 0
    while left < lim_w and col_ok[left]:
        left += 1
    right = 0
    while right < lim_w and col_ok[w - 1 - right]:
        right += 1
    cut = top + bot + left + right
    if not cut or h - top - bot < 32 or w - left - right < 32:
        return img, 0
    # 只在某一方向确实裁掉一整条时才动手：裁 1% 会让主体贴边、反而掉分。
    if (top + bot) < h * min_frac and (left + right) < w * min_frac:
        return img, 0
    return img[top:h - bot, left:w - right], cut


def _letterbox(img, size: int):
    """等比缩放 + 灰色补边。直接 resize 会把细长图压扁，小部位跟着变形。"""
    import cv2
    import numpy as np
    h, w = img.shape[:2]
    if not h or not w:
        return None, 0.0, 0, 0
    r = min(size / float(h), size / float(w))
    nw, nh = int(round(w * r)), int(round(h * r))
    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA) if (nw, nh) != (w, h) else img
    canvas = np.full((size, size, 3), 114, dtype=np.uint8)
    top, left = (size - nh) // 2, (size - nw) // 2
    canvas[top:top + nh, left:left + nw] = resized
    return canvas, r, left, top


def detect(path: str, cfg: dict | None = None, kind: str = "real") -> dict:
    """动图（GIF/WebP/APNG）逐帧跑器官检测，取最严重的一帧；
    静止图直接走 _detect_single。修 2026-12-17 第 10 条：以前只读首帧。"""
    try:
        import sc_gif
        _anim = sc_gif.is_animated(path)
    except Exception:  # noqa: BLE001
        _anim = False
    if not _anim:
        return _detect_single(path, cfg, kind)
    paths, tmp = sc_gif.frame_paths(path, max_frames=5)
    rank = {"": -1, "clean": 0, "hint": 1, "suggestive": 2, "explicit": 3}
    best, total_ms, checked = None, 0, 0
    try:
        for i, fp in enumerate(paths):
            out = _detect_single(fp, cfg, kind)
            total_ms += int(out.get("ms") or 0)
            if out.get("ok"):
                checked += 1
            if best is None or (rank.get(out.get("level") or "", -1),
                                float(out.get("score") or 0)) > (
                    rank.get(best.get("level") or "", -1), float(best.get("score") or 0)):
                best = dict(out)
                best["frame"] = i + 1
    finally:
        for fp in tmp:
            try:
                os.remove(fp)
            except OSError:
                pass
    if best is None:
        return {"ok": False, "level": "", "score": 0.0, "butt": 0.0, "parts": [],
                "model": "", "kind": kind, "ms": 0, "error": "动图拆帧失败"}
    best["ms"] = total_ms
    best["frames"] = checked
    best["animated"] = True
    return best


def _detect_single(path: str, cfg: dict | None = None, kind: str = "real") -> dict:
    """跑对应轨道，返回 {ok, level, score, butt, parts, covered?, model, ms, error}。

    level / score 只看**硬露**部位；软露（腋下/腹部/脚）和露臀（默认）
    只进 parts 与 butt，不定罪。

    配了第二意见（organ_real_second / organ_anime_second）时，主模型跑完再跑
    一个，两者取高分的那份结果，`second` 字段写明并轨了谁。为什么要并：
    19 张真人正样本上，320 漏的那张（0.32）hotscreen_real 给 0.49；
    二次元 10/12 的缺口里，一张 hotscreen_anime 给 0.52、一张 anime_censor_s
    给 0.46——两个副模型在各自负样本上的最高分只有 0.28，所以并轨零误报。

    2026-12-13 加一道**并轨后的降级**：疑似带（suspect ≤ 分 < block）里，
    如果只有第二意见在报、主模型自己没到 suspect，降成 `hint`（只留痕、
    不定罪）。当天的三条器官命中全是这种——黑枣 37%、原神红果 33%、推特男 37%
    都是副模型独报、主模型判 0，而真擦边那张也是副模型独报，光靠分数分不开，
    所以这一档不该在本地定罪，交云端连图带文字判（judge_one 里落）。
    明确带（≥ block）不降级：副模型的 0.49 正是并轨要捞的那张真阳性。
    """
    o = opts(cfg)
    name = o["real"] if kind == "real" else o["anime"]
    block = o["real_block"] if kind == "real" else o["anime_block"]
    out = _one(path, cfg, kind, name, block)
    if not out.get("ok"):
        return out
    prim_score = float(out.get("score") or 0)
    second = o["real_second"] if kind == "real" else o["anime_second"]
    if second and second != name:
        alt = _one(path, cfg, kind, second, block)
        spent = int(out.get("ms") or 0) + (int(alt.get("ms") or 0) if alt.get("ok") else 0)
        if alt.get("ok") and (alt.get("score") or 0) > prim_score + 1e-6:
            out = dict(alt)
        out.update(ms=spent,
                   # 主模型分必须跟出去：降级判据看的是「主模型自己到没到线」，
                   # 以前并轨赢了就把主模型那份丢掉，等于不知道谁在报。
                   primary=name, primary_score=round(prim_score, 3),
                   second=second if alt.get("ok") else "",
                   second_score=(round(float(alt.get("score") or 0), 3)
                                 if alt.get("ok") else 0.0))
    else:
        out = dict(out, primary=name, primary_score=round(prim_score, 3))
    if out.get("level") == "suggestive" and prim_score < o["suspect"]:
        out = dict(out, level="hint", hint_score=out.get("score"),
                   hint_why=(f"{out.get('model')} 单独报 {float(out.get('score') or 0):.0%}，"
                             f"主模型 {name} 只有 {prim_score:.0%}，本地不定罪"))
    return out


def _one(path: str, cfg: dict | None, kind: str, name: str, block: float) -> dict:
    """单模型跑一次。detect() 用它组成「主模型 + 第二意见」。"""
    o = opts(cfg)
    meta = MODELS[name]
    out = {"ok": False, "level": "", "score": 0.0, "butt": 0.0, "parts": [],
           "covered": 0.0, "model": name, "kind": kind, "ms": 0, "error": ""}
    if not o["enabled"]:
        out["error"] = "未启用"
        return out
    if not path or not os.path.isfile(path):
        out["error"] = "文件不存在"
        return out

    key = ""
    try:
        st = os.stat(path)
        key = f"{path}|{int(st.st_mtime)}|{st.st_size}|{name}|{block}|{o['suspect']}|{o['block_buttocks']}|{o['trim_border']}"
        hit = _CACHE.get(key)
        if hit:
            return dict(hit)
    except Exception:  # noqa: BLE001
        pass

    sess = _load(name, cfg)
    if sess is None:
        out["error"] = (_STATE.get(name) or {}).get("err") or "模型没加载"
        return out
    img = _read(path)
    if img is None:
        out["error"] = "读图失败"
        return out
    cut = 0
    if o["trim_border"]:
        img, cut = _trim_border(img)
    lb = _letterbox(img, meta["size"])
    if lb[0] is None:
        out["error"] = "图尺寸为 0"
        return out
    canvas, ratio, pad_x, pad_y = lb

    t0 = time.time()
    try:
        import cv2
        import numpy as np
        arr = canvas[:, :, ::-1] if meta["bgr"] else canvas
        x = arr.astype(np.float32) / 255.0
        x = np.ascontiguousarray(x.transpose(2, 0, 1)[None])
        raw = sess.run(None, {_STATE[name]["input"]: x})[0]
        det = np.asarray(raw)
        # YOLOv8/v11 的两种常见输出布局：
        #   (1, 4+nc, N) → 转置成 (N, 4+nc)
        #   (1, N, 4+nc) → 原样
        if det.ndim == 3:
            det = det[0]
        if det.shape[0] < det.shape[1] and det.shape[0] <= 4 + len(meta["labels"]):
            det = det.T
        if det.shape[1] < 4 + len(meta["labels"]):
            raise RuntimeError(f"输出形状不认识：{det.shape}，标签 {len(meta['labels'])} 类")

        boxes = det[:, :4]
        scores = det[:, 4:4 + len(meta["labels"])]
        cls_ids = scores.argmax(1)
        best = scores.max(1)
        keep = best >= max(0.08, o["suspect"] * 0.5)
        if not keep.any():
            out.update(ok=True, level="clean", model=name, trim=cut,
                       ms=int((time.time() - t0) * 1000))
            if key:
                _CACHE[key] = dict(out)
            return out

        boxes, best, cls_ids = boxes[keep], best[keep], cls_ids[keep]
        rects, cand = [], []
        for (cx, cy, bw, bh), sc, ci in zip(boxes, best, cls_ids):
            bw, bh = float(bw), float(bh)
            rects.append([float(cx - bw / 2), float(cy - bh / 2), bw, bh])
            label = meta["labels"][int(ci)] if int(ci) < len(meta["labels"]) else "?"
            area = (bw * bh) / float(meta["size"] ** 2)
            is_butt = label in BUTTOCKS
            # 臀部只在显式开启时才拿掉 hard：拿掉之后它既不算分、也不会被
            # soft_count 那道开关顺手过滤掉——仍然进 parts，日志里看得到。
            cand.append({"cls": label, "score": float(sc), "area": area,
                         "butt": is_butt,
                         "hard": (label in HARD) and (o["block_buttocks"] or not is_butt),
                         "soft": label in SOFT})
        idx = cv2.dnn.NMSBoxes(rects, [c["score"] for c in cand], 0.08, 0.45)
        picked = [cand[int(i)] for i in np.array(idx).flatten()] if len(idx) else []

        parts, covered = [], 0.0
        for c in picked:
            if c["cls"].endswith("_COVERED"):
                covered = max(covered, c["score"])
            if (c["hard"] or c["butt"] or c["soft"]) and c["area"] >= o["min_area"]:
                if not c["hard"] and not c["butt"] and not o["soft_count"]:
                    continue
                parts.append({"cls": c["cls"], "score": round(c["score"], 3),
                              "area": round(c["area"], 4), "hard": c["hard"],
                              "butt": c["butt"]})
        parts.sort(key=lambda z: (-z["hard"], -z["score"]))
        parts = parts[:o["top_k"]]
        top = max((p["score"] for p in parts if p["hard"]), default=0.0)
        butt = max((p["score"] for p in parts if p["butt"] and not p["hard"]), default=0.0)
        out.update(ok=True, level=_level(top, block, o["suspect"]),
                   score=round(top, 3), butt=round(butt, 3),
                   area=round(max((p["area"] for p in parts), default=0.0), 4),
                   cover=round(covered, 3), parts=parts, model=name,
                   trim=cut, ms=int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        out["ms"] = int((time.time() - t0) * 1000)
        return out

    if key:
        if len(_CACHE) > _CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = dict(out)
    return out


def release(name: str | None = None) -> dict:
    """卸模型。name 为空 = 全卸。给资源看门狗和面板共用。"""
    with _LOCK:
        names = [name] if name else list(_STATE)
        freed = []
        for n in names:
            if (_STATE.get(n) or {}).get("sess") is not None:
                _STATE[n] = {"sess": None, "input": "", "err": "", "loaded_ms": 0}
                freed.append(n)
        _CACHE.clear()
    try:
        import gc
        gc.collect()
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "freed": freed}


def self_test() -> list:
    """不需要模型也能跑的结构检查。"""
    rows = []
    for name, meta in MODELS.items():
        p = model_path(name)
        rows.append({"model": name, "exists": os.path.isfile(p),
                     "size": meta["size"], "labels": len(meta["labels"]),
                     "bgr": meta["bgr"]})
    # 标签表长度必须能对上常见输出维度，避免「错一位把脚当生殖器」。
    for name, meta in MODELS.items():
        n = len(meta["labels"])
        rows.append({"check": f"{name} 输出维度 4+{n}", "ok": n in (3, 16, 18)})
    return rows


if __name__ == "__main__":  # 手工看模型在不在
    print(json.dumps(available(), ensure_ascii=False, indent=2))
