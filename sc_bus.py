#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_bus —— 进程内事件总线

日志和结构化事件都往这里丢，面板（同一个进程里的 HTTP 线程）从队列里取，
这样黑窗口和网页看到的是同一份事实，不会出现「面板显示成功、实际失败了」。
"""
from __future__ import annotations

import queue
import threading
import time
from collections import deque
from datetime import datetime

_LOCK = threading.Lock()
_LOG_RING: deque = deque(maxlen=1200)
_EVENT_RING: deque = deque(maxlen=300)
_SUBS: "set[queue.Queue]" = set()
_SEQ = 0


def set_log_capacity(n: int) -> int:
    """面板「保留日志行数」的落点。

    以前这个数只写在配置里、没人读，环形队列永远 1200 行；用户把面板
    调成 300 行省内存，一行也不会少。deque 的 maxlen 建好就不可改，
    只能整只换掉（内容顺着搬过去，超出的从头部丢）。
    """
    global _LOG_RING
    try:
        n = int(n)
    except (TypeError, ValueError):
        return _LOG_RING.maxlen or 0
    n = max(100, min(20000, n))
    with _LOCK:
        if _LOG_RING.maxlen != n:
            _LOG_RING = deque(_LOG_RING, maxlen=n)
    return n

# 面板上的「实时指标」用这几颗计数器，避免每次都去查库
METRICS = {
    "started_at": time.time(),
    "seen": 0,
    "skipped": 0,
    "scored_local": 0,
    "scored_api": 0,
    "deferred": 0,
    "rejected": 0,
    "quarantined": 0,
    "published": 0,
    "vision_calls": 0,
    "vision_skipped": 0,
    "ocr_ok": 0,
    "ocr_fail": 0,
    "tokens_saved": 0,
    "last_event": "",
}


def bump(key: str, n: int = 1) -> None:
    with _LOCK:
        METRICS[key] = int(METRICS.get(key) or 0) + n


# 按「群 / 原因」记丢弃数。用户问得最多的一句是「这条为什么没进候选」，
# 只说「日志里没有」等于没回答——这里让每种丢弃都有个名字和数量。
_DROPS: dict = {}


def drop(scope: str, reason: str, n: int = 1) -> None:
    with _LOCK:
        bucket = _DROPS.setdefault(str(scope or "?"), {})
        bucket[reason] = int(bucket.get(reason) or 0) + n


def drops() -> dict:
    with _LOCK:
        return {k: dict(v) for k, v in _DROPS.items()}


def _next_seq() -> int:
    global _SEQ
    _SEQ += 1
    return _SEQ


def classify_log(line: str) -> str:
    """日志轻量分级（实时推送和文件搜索共用同一口径，前端据此着色）。"""
    low = line.lower()
    if "[skip]" in line or "[人工介入]" in line:
        return "warn"
    if "失败" in line or "报错" in line or "error" in low or "异常" in line:
        return "error"
    if "[score]" in line or "[pub]" in line or "[digest]" in line:
        return "good"
    return "info"


def emit_log(line: str) -> None:
    """一行文本日志，带轻量分级，前端据此着色。"""
    level = classify_log(line)
    item = {"seq": _next_seq(), "ts": datetime.now().strftime("%H:%M:%S"), "level": level, "text": line}
    with _LOCK:
        _LOG_RING.append(item)
        subs = list(_SUBS)
    for q in subs:
        _safe_put(q, {"type": "log", "data": item})


def emit(kind: str, payload: dict) -> None:
    """结构化事件：score / publish / phase / error，面板可渲染成卡片。"""
    item = {"seq": _next_seq(), "ts": datetime.now().strftime("%H:%M:%S"), "kind": kind, "data": payload}
    with _LOCK:
        _EVENT_RING.append(item)
        METRICS["last_event"] = kind
        subs = list(_SUBS)
    for q in subs:
        _safe_put(q, {"type": "event", "data": item})


def _safe_put(q: "queue.Queue", item: dict) -> None:
    try:
        q.put_nowait(item)
    except Exception:  # noqa: BLE001
        pass


def subscribe() -> "queue.Queue":
    q: "queue.Queue" = queue.Queue(maxsize=1000)
    # 新订阅者先补一段历史，页面刷新不至于空白
    with _LOCK:
        _SUBS.add(q)
        hist = list(_LOG_RING)[-160:]
        evs = list(_EVENT_RING)[-40:]
    for item in hist:
        _safe_put(q, {"type": "log", "data": item})
    for item in evs:
        _safe_put(q, {"type": "event", "data": item})
    return q


def unsubscribe(q: "queue.Queue") -> None:
    with _LOCK:
        _SUBS.discard(q)


def recent_logs(n: int = 200) -> list:
    with _LOCK:
        return list(_LOG_RING)[-n:]


def recent_events(n: int = 50) -> list:
    with _LOCK:
        return list(_EVENT_RING)[-n:]


def metrics() -> dict:
    with _LOCK:
        m = dict(METRICS)
        m["drops"] = {k: dict(v) for k, v in _DROPS.items()}
    m["uptime"] = int(time.time() - float(m.get("started_at") or time.time()))
    m["subscribers"] = len(_SUBS)
    return m
