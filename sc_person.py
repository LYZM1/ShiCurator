#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sc_person —— 「这张图里有没有人」。

为什么需要它
------------
它代替的是「先跑 NSFW 再说」的旧做法：i3 是二次元模型，对真人几乎等于瞎的（实测
真人照 porn 最高 0.02、hentai 最高 0.20），跑它只是花 200ms。2026-12-12 起 i3 整条
已删除，这段历史只用来解释「为什么真人图当初要单独有人形检测」。

现在它只做两件事，都不判黄：

  · 没人（风景 / 文字截图 / 物品 / 纯图标）→ 这张图按「非真人裸照」处理；
  · 多张图全是真人且都有人 → 只转审核群，不自动发（review.real_batch）。

所以它只在 **real（真人照片）** 这一路上有意义，anime / rendered 不靠它。

"""
from __future__ import annotations

import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
THIRD = os.path.join(ROOT, "third_party")
LOCAL_MODEL = os.path.join(THIRD, ".models", "nanodet-plus-m_416.onnx")

_LOCK = threading.Lock()
_STATE = {"det": None, "model": "", "err": "", "loaded_ms": 0, "backend": ""}
_CACHE: dict = {}
_CACHE_MAX = 512


def opts(cfg: dict | None = None) -> dict:
    """唯一读取点：vision_triage.person_*。"""
    v = ((cfg or {}).get("vision_triage") or {})
    return {
        "enabled": bool(v.get("person_enabled", True)),
        # auto = 有本地模型就用，没有就关掉（不去碰 Google Drive，免得卡 10 秒）
        "backend": str(v.get("person_backend") or "auto"),
        "model": str(v.get("person_model") or ""),
        "conf": float(v.get("person_conf", 0.35) or 0.35),
        # 人框总面积占画面的比例。低于这个值当「没拍到人」——远处路人、头像小图、
        # 图里恰好有个人形图标，都不该算「这张图里有人」。
        "min_area": float(v.get("person_min_area", 0.01) or 0),
        "threads": max(1, int(v.get("person_threads", 2) or 2)),
    }


def model_path(cfg: dict | None = None) -> str:
    o = opts(cfg)
    if o["model"]:
        return os.path.normpath(o["model"])
    if os.path.isfile(LOCAL_MODEL):
        return LOCAL_MODEL
    return ""


def available(cfg: dict | None = None) -> dict:
    mp = model_path(cfg)
    return {"enabled": opts(cfg)["enabled"], "model": mp,
            "exists": bool(mp and os.path.isfile(mp)),
            "state": dict(_STATE)}


def _load(cfg: dict) -> object:
    """懒加载 + 单例。失败不抛，把原因记在 _STATE 里，面板能看到。"""
    with _LOCK:
        if _STATE["det"] is not None:
            return _STATE["det"]
        mp = model_path(cfg)
        if not mp or not os.path.isfile(mp):
            _STATE.update(err=f"没有人体检测模型：{mp or LOCAL_MODEL}（见 third_party/.models/README）")
            return None
        if THIRD not in sys.path:
            sys.path.insert(0, THIRD)
        try:
            from mas_ods import PersonDetector  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            _STATE.update(err=f"导入 mas-ods 失败：{type(exc).__name__}: {exc}")
            return None
        t0 = time.time()
        try:
            det = PersonDetector(model_path=mp, device="cpu",
                                 confidence_threshold=opts(cfg)["conf"],
                                 num_threads=opts(cfg)["threads"])
        except Exception as exc:  # noqa: BLE001
            _STATE.update(err=f"加载模型失败：{type(exc).__name__}: {str(exc)[:160]}")
            return None
        _STATE.update(det=det, model=os.path.basename(mp), err="",
                      loaded_ms=int((time.time() - t0) * 1000), backend="mas-ods/nanodet")
        return det


def _size(path: str) -> tuple:
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return (0, 0)


def detect(path: str, cfg: dict | None = None) -> dict:
    """返回 {ok, has, count, area, ms, model, error}。

    ok=False 表示「不知道」——调用方**不能**把它当成「没人」，
    否则模型挂掉那天「真人成批」这条会静默失效。
    """
    o = opts(cfg)
    out = {"ok": False, "has": False, "count": 0, "area": 0.0, "ms": 0,
           "model": "", "error": ""}
    if not o["enabled"] or o["backend"] == "off":
        out["error"] = "未启用"
        return out
    if not path or not os.path.isfile(path):
        out["error"] = "文件不存在"
        return out

    key = ""
    try:
        st = os.stat(path)
        key = f"{path}|{int(st.st_mtime)}|{st.st_size}"
        hit = _CACHE.get(key)
        if hit:
            return dict(hit)
    except Exception:  # noqa: BLE001
        pass

    det = _load(cfg)
    if det is None:
        out["error"] = _STATE.get("err") or "模型没加载"
        return out

    t0 = time.time()
    try:
        res = det.predict(path)
        boxes = list(res.boxes or [])
        w, h = _size(path)
        area = 0.0
        if w and h:
            area = sum(max(0.0, b.x2 - b.x1) * max(0.0, b.y2 - b.y1) for b in boxes) / float(w * h)
        out.update(ok=True, count=len(boxes), area=round(area, 4),
                   has=bool(boxes) and area >= o["min_area"],
                   model=os.path.basename(_STATE.get("model") or ""),
                   ms=int((time.time() - t0) * 1000))
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        out["ms"] = int((time.time() - t0) * 1000)
        return out

    if key:
        if len(_CACHE) > _CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = dict(out)
    return out


def release() -> None:
    with _LOCK:
        _STATE.update(det=None, model="", backend="")
        _CACHE.clear()
