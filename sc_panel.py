#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_panel —— 本地可视化面板

只用标准库 http.server，不引入 Flask/FastAPI：
  · 少一个依赖，别人 clone 下来就少一个报错理由
  · 只监听 127.0.0.1，外网访问不到
  · 日志走 SSE 推流，参数走 JSON API，保存后立刻热更新

面板本身不做业务判断，所有事实都来自 shicurator 注册进来的 hooks。
"""
from __future__ import annotations

import copy
import json
import os
import re
import socket
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import sc_bench
import sc_bus
import sc_config
import sc_custom_policy as sc_cp
import sc_env
import sc_local
import sc_models
import sc_ocr
import sc_pricing
import sc_guard
import sc_strategy
import sc_vision
import sc_vlmapi
import sc_whitelist

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(ROOT, "web")
VERSION = "3.0"

HOOKS: dict = {
    "get_cfg": lambda: {},
    "apply_cfg": None,        # (new_cfg) -> {"changed": [...], "restart": [...]}
    "stats": None,            # () -> dict
    "action": None,           # (name, payload) -> dict
    "image": None,            # (raw_message_id, 索引) -> {"path": 绝对路径}
    "shutdown": None,         # (reason) -> None  页面关掉后优雅退出
    "staged_count": None,     # () -> int         还在中转群等确认的条数
    "log": None,              # (msg) -> None     写引擎日志（标签页上下线/告别留痕）
}


def _log(msg: str) -> None:
    """往引擎日志写一行（没挂钩子就静默，面板单跑时不能因为日志报错）。"""
    fn = HOOKS.get("log")
    if not fn:
        return
    try:
        fn(msg)
    except Exception:  # noqa: BLE001
        pass
_SERVER = None
_STARTED_AT = time.time()
SAVED_PATHS: list = []

# ---- 页面存活心跳 -------------------------------------------------------
# 目标：**关掉页面就收工**，但「页面还开着、人去看别的」绝不能被当成关闭。
#
# 只按「N 秒没心跳」判死有个致命问题：后台标签页的 setInterval 会被浏览器
# 节流到每分钟一次，人切去看个视频，回来发现引擎已经自己停了。
#
# 所以改成按标签页记账：
#   · 每个标签页有自己的 id，每 10 秒报一次到，带上「前台/后台」；
#   · 前台 3 分钟没动静、后台 6 小时没动静，只是把这个标签页记录清掉
#     （后台给足时间，是因为浏览器节流 + 电脑休眠都会让心跳变慢）；
#   · **唯一会退出引擎的信号是「标签页主动告别（bye）」**，而且只剩 0 个标签页、
#     过了 BYE_GRACE 秒才退。心跳超时永远不杀进程——浏览器的「睡眠标签页 / 内存
#     节省」会把标签页冻结卸载，JS 直接停掉（可能连 pagehide 都不发），以前按超时
#     判死 + 按 pagehide 发 bye，结果每天掉线一次（2026-12-23 14:10）。现在：
#       - 前端只在 beforeunload（真正关标签页/关浏览器）发 bye；pagehide 不发；
#       - 睡眠/冻结/崩溃/被强杀 → 没有 bye → 引擎继续跑，页面恢复后心跳自动续上；
#       - 正常关页仍有约 3 秒快速退出（宽限留给刷新：新页面一打开就立刻报到）。
# 用 monotonic 而不是 time.time()：Windows 上它不含休眠时间，
# 合盖一晚上再打开不会因为「15 小时没心跳」把进程误杀。
# closed：已经发过 bye 的标签页 id。浏览器卸载瞬间可能还有竞态的
# visibilitychange / 迟到的定时心跳带着同一个 id 到达；如果不记住，
# 它会被重新加回 tabs，最后一个页面关掉后 tabs 永远不空、进程不退出。
HB = {"seen": False, "tabs": {}, "empty_since": 0.0, "closed": set()}
EXIT_GRACE_VISIBLE = 180      # 秒。前台标签页多久没动静算它没了
EXIT_GRACE_HIDDEN = 6 * 3600  # 秒。后台标签页给足 6 小时（节流/休眠）
BYE_GRACE = 3                # 秒。最后一个标签页 bye 之后等这么久，留给刷新
HB_INTERVAL = 10             # 前端每隔这么久报一次

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

_THUMB_CACHE: dict = {}
_THUMB_MAX = 120


def _thumb(path: str, width: int, mtime: float):
    """缩略图：隔离区一屏可能挂几十张图，直接甩原图等于让面板卡成 PPT。

    Pillow 已经在依赖里（下载图片时就在用），这里只多花一次缩放开销；
    缩完缓存起来，滚动来回不重复算。失败就返回 None，调用方退回收原图。
    """
    key = (path, int(width), round(mtime, 3))
    hit = _THUMB_CACHE.get(key)
    if hit:
        return hit
    try:
        from io import BytesIO

        from PIL import Image

        im = Image.open(path)
        im.thumbnail((int(width), int(width)), Image.LANCZOS)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        buf = BytesIO()
        im.save(buf, "JPEG", quality=82)
        out = (buf.getvalue(), "image/jpeg")
    except Exception:  # noqa: BLE001
        return None
    if len(_THUMB_CACHE) > _THUMB_MAX:
        _THUMB_CACHE.clear()
    _THUMB_CACHE[key] = out
    return out


# 导出配置时隐去的隐私项：QQ 号、群号、WS 令牌、API key。
# 导出文件是用来备份/分享的——分享给陌生人时不能把群号和 key 一起送出去。
_EXPORT_BLANK_PATHS = {
    "snowluma_ws": "", "snowluma_token": "", "admin_qq": 0, "review_admin": 0,
    "source_groups": [], "ignore_senders": [], "targets": [], "staging_group": 0,
    "review_group": 0, "target_group": 0, "target_privates": [],
    "sensitive.self_qq": 0,
}
# 2026-12-23 第 10 条：这些是「本机环境相关」的路径/目录，导出时不带走、导入时以当前环境为准。
# 按字段名后缀自动识别（以后新增路径字段也会被带上），不再靠手工维护漏项。
_PATH_KEY_RE = re.compile(
    r"(?:^|_)(?:path|paths|dir|dirs|file|files|root|folder|exe|cmd|script|bat)$", re.I)


def _walk_path_keys(obj, prefix: str = "") -> dict:
    """递归找出所有路径类字段：{完整路径: 当前值}。只收 str/list 值。"""
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            if _PATH_KEY_RE.search(str(k)) and isinstance(v, (str, list, type(None))):
                out[p] = v
            elif isinstance(v, dict):
                out.update(_walk_path_keys(v, p))
    return out


_EXPORT_SCRUB_NOTE = ("已隐去 QQ 号、群号、WS 地址/令牌、API key，以及本机路径类字段"
                      "（数据库/图片/日志路径、模型库目录、外部模型文件、协议端安装目录等）；"
                      "导入时留空项保留本机当前值。")


def _scrub_vlm_items(items):
    """vlm_api.items 每行是「名称 | 地址 | 模型 | key」，把 key 段抹掉。"""
    out = []
    for raw in (items or []):
        line = str(raw or "").strip()
        if not line:
            continue
        parts = [x.strip() for x in re.split(r"[|｜]", line)]
        if len(parts) >= 4:
            parts[3] = ""
        elif len(parts) == 3 and re.match(r"^(?:sk|sk-or|sk-proj|gsk|xai|api|ak)[-_]", parts[2], re.I):
            parts[2] = ""
        out.append(" | ".join(parts))
    return out


def export_config_scrubbed(cfg: dict | None = None) -> dict:
    """导出用配置：去掉隐私项。留空项在导入时由 _import_config 保留本机原值。"""
    cfg = copy.deepcopy(cfg or sc_config.load())
    for path, blank in _EXPORT_BLANK_PATHS.items():
        try:
            sc_config.set_path(cfg, path, copy.deepcopy(blank))
        except Exception:  # noqa: BLE001
            pass
    # 所有 password 类型字段一律清空（覆盖以后新增的密钥字段）
    for _, f in sc_config.all_fields():
        if f.get("type") == "password":
            try:
                sc_config.set_path(cfg, f["path"], "")
            except Exception:  # noqa: BLE001
                pass
    # 第 10 条：路径/目录类字段一律清空（数据库、图片目录、日志、模型库目录、
    # 外部模型文件、协议端安装目录等）——每台机器环境不同，导出配置不该带过去。
    for _p, _v in _walk_path_keys(cfg).items():
        try:
            sc_config.set_path(cfg, _p, [] if isinstance(_v, list) else "")
        except Exception:  # noqa: BLE001
            pass
    try:
        sc_config.set_path(cfg, "vlm_api.items",
                           _scrub_vlm_items(sc_config.get_path(cfg, "vlm_api.items", []) or []))
    except Exception:  # noqa: BLE001
        pass
    try:
        sc_config.set_path(cfg, "search.apis",
                           _scrub_search_apis(sc_config.get_path(cfg, "search.apis", []) or []))
    except Exception:  # noqa: BLE001
        pass
    return cfg


def _scrub_search_apis(items):
    """搜索 API 列表每行是「地址 | key」或「名称 | 地址 | key」，导出时把 key 段抹掉。"""
    out = []
    for raw in (items or []):
        line = str(raw or "").strip()
        if not line:
            continue
        parts = [x.strip() for x in re.split(r"[|｜]", line)]
        if len(parts) >= 3 and re.match(r"^https?://", parts[1]):
            parts = parts[:2]
        elif len(parts) == 2 and re.match(r"^https?://", parts[0]):
            parts = parts[:1]
        out.append(" | ".join(parts))
    return out


def merge_import_config(old: dict, incoming: dict) -> dict:
    """导入配置：导入文件里被隐去的隐私项（空/0/空列表）保留本机当前值。"""
    new = copy.deepcopy(incoming or {})
    for path, blank in _EXPORT_BLANK_PATHS.items():
        try:
            got = sc_config.get_path(new, path, None)
        except Exception:  # noqa: BLE001
            continue
        if got is None or got == blank or got == [] or got == "" or got == 0:
            try:
                sc_config.set_path(new, path, copy.deepcopy(sc_config.get_path(old, path)))
            except Exception:  # noqa: BLE001
                pass
    # 第 10 条：导入文件里空着/被隐去的路径类字段 → 保留本机当前环境配置
    # （数据库/图片/日志/模型库/外部模型文件/协议端安装目录等，导入后以当前环境为准）。
    for _p, _v in _walk_path_keys(new).items():
        if _v in (None, "", []):
            try:
                _oldv = sc_config.get_path(old, _p, None)
                if _oldv not in (None, "", []):
                    sc_config.set_path(new, _p, copy.deepcopy(_oldv))
            except Exception:  # noqa: BLE001
                pass
    # 视觉 API 池：导入行的 key 若为空，按同名行把本机旧 key 拼回去
    try:
        old_items = sc_config.get_path(old, "vlm_api.items", []) or []
        new_items = sc_config.get_path(new, "vlm_api.items", []) or []
        old_by_name = {}
        for line in old_items:
            parts = [x.strip() for x in re.split(r"[|｜]", str(line or ""))]
            if parts:
                old_by_name[parts[0]] = str(line)
        fixed = []
        for line in new_items:
            parts = [x.strip() for x in re.split(r"[|｜]", str(line or ""))]
            name = parts[0] if parts else ""
            key_blank = (len(parts) < 4) or not parts[3]
            if key_blank and name in old_by_name:
                fixed.append(old_by_name[name])
            else:
                fixed.append(line)
        sc_config.set_path(new, "vlm_api.items", fixed)
    except Exception:  # noqa: BLE001
        pass
    return new


def _json(handler, obj, code=200) -> None:
    body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)


def _read_json(handler) -> dict:
    try:
        n = int(handler.headers.get("Content-Length") or 0)
        if n <= 0 or n > 2_000_000:
            return {}
        return json.loads(handler.rfile.read(n).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _cfg() -> dict:
    try:
        return HOOKS["get_cfg"]() or {}
    except Exception:  # noqa: BLE001
        return {}


# ---- 日志文件全量搜索（2026-12-26） --------------------------------------
# 实时日志页以前只有内存里最近几百行，搜索框搜不到更早的——「好像搜索是假的」。
# 这里直接读日志文件：关键词 + 时间窗 + 分级 + 分页，一次给齐。
# 时间窗只筛「能被搜到/显示」的结果，不改日志文件的保留策略。
def _log_bounds(now: datetime | None = None) -> tuple:
    """日志文件实际还能查到的起止时间 (start, end)。

    2026-12-27：时间窗改成日期+时间选择器后，可选范围必须是「日志里真有的」：
    以前写死 7 天上限、前端又拿「原始消息保留天数」当范围，可日志文件实际
    存了一个多月（11-26 起），选到保存时间外根本搜不到。这里直接读文件
    首行/末行；读不到才退回按 retention_days 估。
    """
    now = now or datetime.now()
    log_file = str((_cfg().get("log_file") or "logs/shicurator.log"))
    if not os.path.isabs(log_file):
        log_file = os.path.join(ROOT, log_file)
    start = end = None
    if os.path.exists(log_file):
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                first = f.readline().strip()
            if len(first) >= 14:
                start = _parse_log_dt(first[:14], now)
            with open(log_file, "rb") as f:
                try:
                    f.seek(-8192, os.SEEK_END)
                except OSError:
                    f.seek(0)
                tail = f.read().decode("utf-8", "replace").splitlines()
            for line in reversed(tail):
                if len(line) >= 14:
                    _e = _parse_log_dt(line[:14], now)
                    if _e:
                        end = _e
                        break
        except OSError:
            pass
    if not start:
        start = now - timedelta(days=max(1, int(_cfg().get("retention_days") or 90)))
    if not end or end < start:
        end = now
    return start, end


_LOG_SCAN_MAX = 200_000          # 文件太长时只扫最近 20 万行
_LOG_HITS_MAX = 5000             # 命中太多只保留最新的 5000 条（防止响应炸掉）


def _parse_log_dt(head: str, now: datetime):
    """解析日志行头的「MM-DD HH:MM:SS」（无年份，默认 1900）；
    日志月份比当前月份还靠后（如 1 月初翻到 12 月的日志）→ 回退上一年。"""
    try:
        ts = datetime.strptime(head, "%m-%d %H:%M:%S").replace(year=now.year)
    except ValueError:
        return None
    if ts > now:
        try:
            ts = ts.replace(year=now.year - 1)
        except ValueError:  # noqa: BLE001
            pass
    return ts


def _log_search(qs: dict) -> dict:
    from collections import deque
    from datetime import timedelta

    now = datetime.now()
    q = str((qs.get("q") or [""])[0] or "").strip().lower()
    level = str((qs.get("level") or ["all"])[0] or "all")
    if level not in ("all", "good", "warn", "error"):
        level = "all"
    try:
        page = max(1, int((qs.get("page") or ["1"])[0]))
    except Exception:  # noqa: BLE001
        page = 1
    try:
        size = max(1, min(500, int((qs.get("page_size") or ["200"])[0])))
    except Exception:  # noqa: BLE001
        size = 200

    clamped = False
    _avail0, _avail1 = _log_bounds(now)
    t1 = min(now, max(now, _avail1))
    mode = str((qs.get("window") or ["recent"])[0])
    if mode == "all":
        # 2026-12-28 第 16 条：去掉时间窗口，日志保存范围内全都能查
        t0, t1 = _avail0, now
    elif mode == "range":
        def _pd(s, default):
            s = str(s or "").strip().replace("T", " ")
            if not s:
                return default
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    return datetime.strptime(s, fmt)
                except ValueError:
                    pass
            return default
        t0 = _pd((qs.get("start") or [""])[0], now.replace(hour=0, minute=0, second=0, microsecond=0))
        t1 = _pd((qs.get("end") or [""])[0], now)
        if t1 < t0:
            t0, t1 = t1, t0
    else:
        try:
            mins = float((qs.get("minutes") or ["60"])[0])
        except Exception:  # noqa: BLE001
            mins = 60.0
        if mins > 24 * 60:
            mins = 24 * 60
            clamped = True
        t0 = now - timedelta(minutes=mins)
    # 超出日志实际保存范围的部分直接夹掉（保存时间外本来就搜不到，也选不到）
    if t1 > now:
        t1 = now
    if t0 < _avail0:
        t0 = _avail0
        clamped = True
    if t1 < t0:
        t1 = t0

    log_file = str((_cfg().get("log_file") or "logs/shicurator.log"))
    if not os.path.isabs(log_file):
        log_file = os.path.join(ROOT, log_file)
    hits: list = []
    scanned = 0
    truncated_scan = False
    if os.path.exists(log_file):
        buf = deque(maxlen=_LOG_SCAN_MAX)
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    buf.append(line.rstrip("\n"))
        except OSError:
            buf.clear()
        scanned = len(buf)
        truncated_scan = scanned >= _LOG_SCAN_MAX  # 扫满了 = 更早的行没进搜索
        for line in buf:
            if len(line) < 15:
                continue
            ts = _parse_log_dt(line[:14], now)  # 「MM-DD HH:MM:SS」共 14 字符
            if ts is None or ts < t0 or ts > t1:
                continue
            if q and q not in line.lower():
                continue
            lv = sc_bus.classify_log(line[15:])
            if level != "all" and lv != level:
                continue
            hits.append({"ts": line[6:14], "level": lv, "text": line[15:]})
    total_all = len(hits)
    truncated = total_all > _LOG_HITS_MAX
    if truncated:
        hits = hits[-_LOG_HITS_MAX:]
    total = len(hits)
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    # 第 1 页 = 最新的一页（日志习惯：越翻越早）
    end_i = total - (page - 1) * size
    start_i = max(0, end_i - size)
    return {"total": total, "total_all": total_all, "page": page, "pages": pages,
            "page_size": size, "q": q, "level": level,
            "window": {"mode": mode,
                       "start": t0.strftime("%Y-%m-%d %H:%M:%S"),
                       "end": t1.strftime("%Y-%m-%d %H:%M:%S")},
            "clamped": clamped, "truncated": truncated,
            "clamped_msg": (f"时间窗超出日志保存范围，已按 {_avail0.strftime('%m-%d %H:%M')} 起夹取"
                            if clamped else ""),
            "avail": {"start": _avail0.strftime("%Y-%m-%d %H:%M"),
                      "end": _avail1.strftime("%Y-%m-%d %H:%M")},
            "truncated_scan": truncated_scan, "scanned": scanned,
            "items": hits[start_i:end_i]}


def _log_more(qs: dict) -> dict:
    """实时日志向上拖到顶 → 从日志文件补更早的日志接在上面（2026-12-29）。

    与 /api/log_search 的区别：这里按「文件行号游标」向更早翻，不按页从最新倒数；
    首次用 anchor_ts + anchor_text 定位当前最上面那条，之后用 before=<行号> 续翻。
    支持 level（打分/拦截/错误）与 q 过滤，返回 {items:[{line,ts,level,text}], more, cursor}。
    """
    level = str((qs.get("level") or ["all"])[0] or "all")
    if level not in ("all", "good", "warn", "error"):
        level = "all"
    q = str((qs.get("q") or [""])[0] or "").strip().lower()
    try:
        limit = max(1, min(500, int((qs.get("limit") or ["200"])[0])))
    except Exception:  # noqa: BLE001
        limit = 200
    before = None
    try:
        b = str((qs.get("before") or [""])[0] or "").strip()
        if b != "":
            before = int(b)
    except Exception:  # noqa: BLE001
        before = None
    anchor_ts = str((qs.get("anchor_ts") or [""])[0] or "").strip()
    anchor_text = str((qs.get("anchor_text") or [""])[0] or "").lower()
    log_file = str((_cfg().get("log_file") or "logs/shicurator.log"))
    if not os.path.isabs(log_file):
        log_file = os.path.join(ROOT, log_file)
    rows: list = []
    if os.path.exists(log_file):
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f):
                    rows.append((idx, line.rstrip("\n")))
        except OSError:
            rows = []
    if not rows:
        return {"ok": True, "items": [], "more": False, "cursor": None}
    if len(rows) > _LOG_SCAN_MAX:
        rows = rows[-_LOG_SCAN_MAX:]

    def _match(idx: int, line: str):
        if len(line) < 15:
            return None
        if q and q not in line.lower():
            return None
        lv = sc_bus.classify_log(line[15:])
        if level != "all" and lv != level:
            return None
        return {"line": idx, "ts": line[6:14], "level": lv, "text": line[15:]}

    if before is None:
        if anchor_ts:
            anchor_idx = None
            for idx, line in reversed(rows):
                if len(line) >= 15 and line[6:14] == anchor_ts and line[15:].lower() == anchor_text:
                    anchor_idx = idx
                    break
            if anchor_idx is None:
                # 文本对不上（行被清洗/截断过）：退而按同一时间戳的最后一行锚定，宁可少看几行也不重复
                for idx, line in reversed(rows):
                    if len(line) >= 15 and line[6:14] == anchor_ts:
                        anchor_idx = idx
                        break
            before = anchor_idx if anchor_idx is not None else 0
        else:
            before = rows[-1][0] + 1
    cand = []
    for idx, line in rows:
        if idx >= before:
            break
        m = _match(idx, line)
        if m:
            cand.append(m)
    more = len(cand) > limit
    items = cand[-limit:]
    return {"ok": True, "items": items, "more": more,
            "cursor": (items[0]["line"] if items else before)}


def _log_context(qs: dict) -> dict:
    """（2026-12-27）点搜索结果看上下文：按「HH:MM:SS + 原文」定位日志文件里那一行，
    取前后若干行返回。用于历史搜索时每条结果可点 → 直接看前后文，不用按时间拖滚动条。"""
    ts = str((qs.get("ts") or [""])[0] or "").strip()
    text = str((qs.get("text") or [""])[0] or "")
    try:
        before = max(0, min(200, int((qs.get("before") or ["40"])[0])))
    except Exception:  # noqa: BLE001
        before = 40
    try:
        after = max(0, min(200, int((qs.get("after") or ["40"])[0])))
    except Exception:  # noqa: BLE001
        after = 40
    log_file = str((_cfg().get("log_file") or "logs/shicurator.log"))
    if not os.path.isabs(log_file):
        log_file = os.path.join(ROOT, log_file)
    buf: list = []
    if os.path.exists(log_file):
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    buf.append(line.rstrip("\n"))
        except OSError:
            buf = []
    if len(buf) > _LOG_SCAN_MAX:
        buf = buf[-_LOG_SCAN_MAX:]
    idx = -1
    if ts:
        if text:
            for i in range(len(buf) - 1, -1, -1):
                ln = buf[i]
                if len(ln) >= 15 and ln[6:14] == ts and ln[15:] == text:
                    idx = i
                    break
        if idx < 0:
            for i in range(len(buf) - 1, -1, -1):
                ln = buf[i]
                if len(ln) >= 15 and ln[6:14] == ts and (not text or text in ln[15:]):
                    idx = i
                    break
    if idx < 0:
        return {"ok": False, "error": "日志文件里已经找不到这一行（可能已轮转清理）",
                "items": [], "idx": -1, "before": 0, "after": 0}
    b = max(0, idx - before)
    e = min(len(buf), idx + after + 1)
    items = []
    for j in range(b, e):
        ln = buf[j]
        if len(ln) < 15:
            items.append({"ts": "", "level": "info", "text": ln, "hit": j == idx})
            continue
        items.append({"ts": ln[6:14], "level": sc_bus.classify_log(ln[15:]),
                      "text": ln[15:], "hit": j == idx})
    return {"ok": True, "items": items, "idx": idx - b,
            "before": idx - b, "after": e - idx - 1}


def model_roots(configured: str) -> tuple:
    """模型库该扫哪些目录。配了就用配的，配的不存在才去找常见位置。

    「零配置」不是一句空话：用户装了 LM Studio / Ollama 却没在面板里填路径时，
    扫描列表至少得知道去它们默认的模型库看一眼，否则只会显示「没找到模型」。
    """
    configured = str(configured or "")
    if configured and os.path.isdir(configured):
        return [configured], configured
    home = os.path.expanduser("~")
    cands = [
        os.path.join(home, ".lmstudio", "models"),          # LM Studio 新版
        os.path.join(home, ".cache", "lm-studio", "models"),  # LM Studio 旧版
        os.path.join(home, ".ollama", "models"),            # Ollama（blobs 里通常不是 gguf，扫到算赚）
        os.path.join(os.environ.get("LOCALAPPDATA") or home, "nomic.ai", "GPT4All", "models"),
    ]
    seen, out = set(), []
    for c in cands:
        if c and os.path.isdir(c) and c not in seen:
            seen.add(c)
            out.append(c)
    if configured:
        out.insert(0, configured)   # 配了但目录不在：也扫一下，扫不到再顺延
    return out, (out[0] if out else configured)


def _runtime_mode(cfg: dict, lm: dict, vt: dict) -> dict:
    """现在是「谁在干活」。启动时前端拿它决定要不要提醒 token 消耗。

    三种组合经常被混为一谈：
      · 本地视觉语言模型（Ollama/LM Studio 的 VLM）——初分、看图、写理由
      · 本地鉴图（风格 + 人形 + 器官检测）——判图，0 token
      · 云端（DeepSeek）——定稿、写吐槽，按 token 收费
    只有第三样可用时，每一条内容都要花钱，而且用户往往不知道自己在烧钱。
    """
    api = bool(str(cfg.get("deepseek_api_key") or "").strip())
    lm_ok = bool(lm.get("ok")) and bool((cfg.get("local_model") or {}).get("enabled", True))
    vt_on = bool(vt.get("enabled")) and bool(vt.get("style")
                                               or (vt.get("organ") or {}).get("enabled"))
    if not api:
        return {"key": "local_only", "cloud": False, "vlm": lm_ok, "vision": vt_on,
                "why": "没配云端 key，全部本地处理"}
    if not lm_ok and not vt_on:
        return {"key": "cloud_only", "cloud": True, "vlm": False, "vision": False,
                "why": "本地视觉语言模型没连上，本地鉴图也没配好，每条都要靠云端"}
    if not lm_ok:
        return {"key": "cloud_heavy", "cloud": True, "vlm": False, "vision": True,
                "why": "本地鉴图在跑，但本地 VLM 没连上：文字初分只能靠规则，"
                       "够线的仍要送云端"}
    return {"key": "local_first", "cloud": True, "vlm": True, "vision": vt_on,
            "why": "本地 VLM + 本地鉴图都在，云端只做定稿"}


def _status_payload() -> dict:
    cfg = _cfg()
    ocr = sc_ocr.engine_status()
    lm = sc_local.status_cached(cfg=cfg, auto=True)
    # 本地鉴图是另一套东西：风格 + 人形 + 器官检测，跑在子进程里。
    # 和上面那个「本地视觉语言模型」混在一起显示，用户永远分不清
    # 「本地鉴图明明在跑，为什么说本地模型离线」。
    vt = sc_vision.available(cfg)
    # 本地鉴图官的第三块：人形检测（sc_person）。单独补进状态里，面板/ /状态 才显示得全。
    try:
        import sc_person
        _pe = sc_person.available(cfg)
        vt = {**vt, "person": {
            "enabled": bool(((cfg.get("vision_triage") or {}).get("person_enabled", True))),
            "exists": bool(_pe.get("exists")), "model": _pe.get("model") or ""}}
    except Exception:  # noqa: BLE001
        pass
    heartbeat = {}
    try:
        heartbeat = HOOKS.get("heartbeat")() if HOOKS.get("heartbeat") else {}
    except Exception:  # noqa: BLE001
        heartbeat = {}
    return {
        "version": VERSION,
        "root": ROOT,
        "uptime": int(time.time() - _STARTED_AT),
        "now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "phase": sc_pricing.info(cfg),
        "ocr": ocr,
        "local_model": lm,
        "vision": vt,
        # 启动提醒用：「只有云端能干活」时前端要弹一次窗，把 token 账说清楚。
        # 云端模型实时状态：文本终审（DeepSeek）+ 看图兜底链（本地 VLM → API池）。
        # parse() 每次都读当前配置，池子增删改 5 秒内就会反映到这里。
        "cloud": _cloud_payload(cfg, lm),
        "engine": heartbeat,
        # 投放闸门提到顶层：面板顶栏要显示「现在能不能发 / 时段是不是写错了」。
        # 埋在 engine 里前端每次都要多剥一层，容易写成 undefined 而不报错。
        "gate": (heartbeat or {}).get("gate") or {},
        "saved_at": (SAVED_PATHS[-1].get("at") if SAVED_PATHS else ""),
        "saved_paths": (SAVED_PATHS[-1].get("paths") if SAVED_PATHS else []),
    }


def _cloud_payload(cfg: dict, lm: dict) -> dict:
    """云端在用哪些模型，面板链路卡要的三个答案：
    文本终审是谁、key 配没配、看图兜底现在轮到谁。"""
    api = sc_vlmapi.primary(cfg) or {}
    text_model = str(api.get("model") or "")
    if not text_model:
        # 行里没写模型名、也没探过活：问一次服务商模型列表（缓存 1 小时）拿到自动挑的名字，
        # 面板直接显示实际会用的模型，不再是一行空 / 永远「自动挑」。
        try:
            text_model = sc_vlmapi.display_model(cfg) or ""
        except Exception:
            text_model = ""
    text_key = bool(str(api.get("key") or "").strip())
    # API 池：parse 每次都按当前配置重新解析 → 改池子即实时生效
    items = []
    try:
        for it in sc_vlmapi.parse(cfg):
            items.append({"name": str(it.get("name") or ""),
                          "model": str(it.get("model") or "").strip()})
    except Exception:
        items = []
    pool = cfg.get("vlm_api") or {}
    # 探活结果只读缓存（probe_snapshot 不发请求），没探过的 ok=None
    okmap = {}
    try:
        for r in sc_vlmapi.probe_snapshot(cfg):
            nm = str(r.get("name") or "")
            if nm:
                okmap[nm] = bool(r.get("ok"))
    except Exception:
        okmap = {}
    for it in items:
        it["ok"] = okmap.get(it["name"])
    # 上一轮探活的明细（只读缓存，不发请求）：参数页要显示「哪行通、哪行不通」，
    # 不然用户点完探活只看到一条 toast，回头就不知道是哪一行挂了。
    try:
        snap = sc_vlmapi.probe_snapshot(cfg) or []
    except Exception:
        snap = []
    rows = [{"name": str(r.get("name") or ""), "model": str(r.get("model") or ""),
             "ok": bool(r.get("ok")), "ms": int(r.get("ms") or 0),
             "error": str(r.get("error") or "")[:80]} for r in snap]
    return {
        # 当前在用的那一家：文本终审和看图兜底是同一家，前端两行都读它。
        # 以前文本读 primary、看图读 items[ok][0]，两个来源，一不一致就被用户抓出来。
        "primary": {"name": str(api.get("name") or ""),
                    "model": text_model,
                    "key": text_key,
                    "ok": next((it.get("ok") for it in items
                                if it["name"] == api.get("name")), None)},
        "text_model": text_model, "text_key": text_key,
        "pool_enabled": bool(pool.get("enabled")),
        "auto_fallback": True,   # 2026-12-20 起写死：池子开着即兜底（旧配置里的 false 不再生效）
        "items": items,
        "rows": rows,
        "local_ok": bool((lm or {}).get("ok")),
    }


_ENV_CACHE = {"at": 0.0, "data": None}


def env_payload(cfg: dict | None = None, models: list | None = None,
                force: bool = False, ttl: float = 30.0) -> dict:
    """本机体检。nvidia-smi + 端口探测要 1~2 秒，所以缓存 30 秒。

    面板刷新模型页不该每次都付这个代价；用户点「重新体检」时传 force。
    """
    now = time.time()
    if not force and _ENV_CACHE["data"] and now - _ENV_CACHE["at"] < ttl:
        return _ENV_CACHE["data"]
    cfg = cfg or _cfg()
    ms = models if models is not None else []
    try:
        env = sc_env.scan_all(cfg, ms)
        env["advice"] = sc_env.advice(env, cfg)
        env["at"] = now
        _ENV_CACHE["at"], _ENV_CACHE["data"] = now, env
        return env
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}", "advice": [], "at": now}


def _stats() -> dict:
    try:
        if HOOKS.get("stats"):
            return HOOKS["stats"]() or {}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {}


def build_stamp() -> str:
    """后端几个 .py 的最后修改时间，当成「这次跑的是哪一版」的指纹。

    用户反复问「你到底改没改」的时候，让他看面板上这一行：重启后面板显示的
    应该是最新时间，对不上就是进程还没换。比让他自己猜、或者我凭印象保证可靠。
    """
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        files = ["sc_panel.py", "shicurator.py", "sc_config.py"]
        ts = max(os.path.getmtime(os.path.join(here, f)) for f in files
                 if os.path.exists(os.path.join(here, f)))
        return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return ""


def _cfg_hash() -> str:
    """配置内容指纹（第 4 条）：面板轮询 /api/stats 时靠它发现「配置被别处改过了」
    （QQ 控制台 / 导入 / 另一标签页），然后把 token 页和左栏参数同步刷新。"""
    try:
        import hashlib, json as _json
        blob = _json.dumps(sc_config.flatten_values(_cfg()), sort_keys=True,
                           ensure_ascii=False, default=str)
        return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]
    except Exception:  # noqa: BLE001
        return ""


def bootstrap() -> dict:
    cfg = _cfg()
    schema = sc_config.bootstrap_schema()
    # 分类卡要能改「含义」和「判定口径」，得先知道每类的内置口径原文当初值。
    # CATEGORY_RULES 在引擎模块里（sc_config 引用它会变成循环 import），在这里补一层。
    _tp_doc, _tp_errs = sc_config.parse_target_policy(cfg.get("target_policy") or "")
    try:
        import shicurator as _sc
        _rules = getattr(_sc, "CATEGORY_RULES", {}) or {}
        for _k, _v in (schema.get("category_meta") or {}).items():
            _v["rule"] = _rules.get(_k, "")
    except Exception:  # noqa: BLE001
        pass
    return {
        "schema": schema,
        "config": sc_config.flatten_values(cfg),
        # 2026-12-21 第 6 条：参数互斥关系（源字段取某值时哪些目标字段置灰 + 悬停原因 + 唤醒）
        "conflicts": sc_config.conflicts_schema(),
        "cfg_hash": _cfg_hash(),
        # 「Token 消耗配置项汇总」页：只发字段元数据，值复用上面 config 那份。
        "token_groups": sc_config.token_schema(),
        # 2026-12-26 #5：「审核相关配置项汇总」页，同 token 页的玩法（元数据+值复用 config）。
        "audit_groups": sc_config.audit_schema(),
        # 目标群策略（可视化卡片用）：解析好的 dict + 校验错误（高级源码模式保存前提示）
        "target_policies": _tp_doc,
        "target_policy_errors": _tp_errs,
        # 个性化快速配置策略（个性化快速配置策略）：只是预设参数包，不新增配置项
        "strategies": sc_strategy.catalog(),
        "categories": cfg.get("categories") or {},
        "legal": cfg.get("legal") or {},
        "status": _status_payload(),
        "metrics": sc_bus.metrics(),
        "disclaimer": disclaimer_text(),
        "disclaimer_version": DISCLAIMER_VERSION,
        "endpoints": ["/api/bootstrap", "/api/config", "/api/stats", "/api/stream",
                      "/api/action", "/api/img"],
    }


DISCLAIMER_VERSION = 5

# 免责声明正文直接读同目录的 免责声明.md，不再在代码里存一份副本：
# 之前两边各有一份，改了一边忘了另一边，面板里展示的还是旧条款。
# 找不到文件才退回内置最小版本（不至于让面板起不来）。
_DISCLAIMER_FALLBACK = """# 使用须知与免责声明

本工具（ShiCurator）是一个私人群聊内容整理与转发辅助脚本，不提供内容源，也不绕过平台限制。
请完整阅读同目录的 免责声明.md 后再使用。"""


def disclaimer_text() -> str:
    """面板要展示的免责声明正文。读文件优先，失败才用内置最小版本。"""
    path = os.path.join(ROOT, "免责声明.md")
    try:
        with open(path, "r", encoding="utf-8") as f:
            txt = f.read()
    except Exception:  # noqa: BLE001
        return _DISCLAIMER_FALLBACK
    if not txt.strip():
        return _DISCLAIMER_FALLBACK
    # 去掉「本文件与面板内展示的内容一致」那句说明：那是给分发者看的，
    # 面板里读起来像在跟自己解释。
    lines = [ln for ln in txt.splitlines()
             if not ln.strip().startswith(">")]
    out = "\n".join(lines).strip()
    # 标题统一成面板里的叫法
    out = re.sub(r"^#\s*免责声明\s*$", "# 使用须知与免责声明", out, count=1, flags=re.M)
    return out or _DISCLAIMER_FALLBACK


# ---------------------------------------------------------------- 新用户配置引导（第 5 条）
# 状态单独放 data/onboard.json：不进 config.yaml（免得「恢复默认」把它清回未引导，
# 也免得手改 YAML 时被旧 schema 写丢）。顺序：免责声明（已有）→ 引导向导 → 完成启用。
ONBOARD_FILE = os.path.join(ROOT, "data", "onboard.json")
ONBOARD_VERSION = 1


def _onboard_load() -> dict:
    try:
        with open(ONBOARD_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _onboard_save(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(ONBOARD_FILE), exist_ok=True)
        tmp = ONBOARD_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ONBOARD_FILE)
    except Exception as exc:  # noqa: BLE001
        sc_bus.emit_log(f"[onboard] 保存引导状态失败：{exc}")


def onboard_get() -> dict:
    """GET /api/onboard：引导做没做过、怎么结束的。"""
    d = _onboard_load()
    return {"ok": True, "version": ONBOARD_VERSION, "done": bool(d.get("done")),
            "skipped": bool(d.get("skipped")), "mode": str(d.get("mode") or ""),
            "at": str(d.get("at") or ""), "notes": d.get("notes") or [],
            "config_exists": os.path.isfile(sc_config.CONFIG_PATH)}


def _onboard_int_list(v) -> list:
    if isinstance(v, str):
        v = re.split(r"[,，;；、\s]+", v)
    out = []
    for x in (v or []):
        s = str(x).strip()
        if not s:
            continue
        if s.isdigit() and int(s) > 0 and int(s) not in out:
            out.append(int(s))
    return out


def _onboard_api_line(url: str, model: str, key: str) -> str:
    """把引导页三个输入框拼成 vlm_api.items 认的一行（地址 | 模型 | key）。"""
    url, model, key = str(url or "").strip(), str(model or "").strip(), str(key or "").strip()
    if not url:
        return ""
    if key and model:
        return f"{url} | {model} | {key}"
    if key:
        return f"{url} | {key}"
    if model:
        return f"{url} | {model}"
    return f"{url} |"


def onboard_merge(old: dict, body: dict) -> tuple:
    """把引导页提交的字段并进当前配置。空字段不覆盖原值。返回 (new_cfg, notes)。"""
    new = copy.deepcopy(old or {})
    notes = []
    if body.get("admin_qq") not in (None, ""):
        try:
            v = int(body.get("admin_qq") or 0)
        except (TypeError, ValueError):
            v = 0
        if v > 0:
            new["admin_qq"] = v
            notes.append(f"管理员 QQ：{v}")
    ws = str(body.get("snowluma_ws") or "").strip()
    if ws:
        new["snowluma_ws"] = ws
        notes.append(f"协议端：{ws}")
    sg = _onboard_int_list(body.get("source_groups"))
    if sg:
        new["source_groups"] = sg
        notes.append(f"源群 {len(sg)} 个")
    tg = _onboard_int_list(body.get("targets"))
    if tg:
        new["targets"] = [{"kind": "group", "id": x} for x in tg]
        notes.append(f"投放目标 {len(tg)} 个")
    for k, label in (("staging_group", "中转群"), ("review_group", "审核群")):
        raw = body.get(k)
        if raw not in (None, ""):
            try:
                v = int(raw or 0)
            except (TypeError, ValueError):
                v = -1
            if v >= 0:
                new[k] = v
                if v:
                    notes.append(f"{label}：{v}")
    line = _onboard_api_line(body.get("api_url"), body.get("api_model"), body.get("api_key"))
    if line:
        vm = new.get("vlm_api")
        if not isinstance(vm, dict):
            vm = {}
            new["vlm_api"] = vm
        items = list(vm.get("items") or [])
        if line not in items:
            items.insert(0, line)
        vm["items"] = items
        vm["enabled"] = True
        notes.append("云端 API：已写入 1 条并启用 API 池")
    return new, notes


class Handler(BaseHTTPRequestHandler):
    server_version = "ShiCuratorPanel/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音：面板自己的访问日志没价值
        return

    # ---------------------------------------------------------------- GET
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/bootstrap":
                return _json(self, bootstrap())
            if path == "/api/onboard":
                return _json(self, onboard_get())
            if path == "/api/config":
                cfg = _cfg()
                return _json(self, {"config": sc_config.flatten_values(cfg),
                                    "categories": cfg.get("categories") or {},
                                    "status": _status_payload()})
            # 2026-12-30 第 4 条：白名单管理弹窗（内置链接目录 + 自定义链接 + 启停/备注状态）
            if path == "/api/whitelist":
                return _json(self, sc_whitelist.catalog(_cfg()))
            if path == "/api/stats":
                return _json(self, {"stats": _stats(), "metrics": sc_bus.metrics(),
                                    "status": _status_payload(), "cfg_hash": _cfg_hash()})
            if path == "/api/cand_brief":
                # 2026-12-31：已加载候选卡的状态轻量刷新（publish 跳过/改状态后不再停在旧徽标）
                qs = parse_qs(parsed.query)
                raw_ids = str((qs.get("ids") or [""])[0] or "")
                ids = [x for x in raw_ids.split(",") if x.strip()]
                fn = HOOKS.get("cand_brief")
                if not fn:
                    return _json(self, {"items": []})
                return _json(self, fn(ids))
            if path == "/api/candidates":
                # 2026-12-21 第 16 条：候选队列分页 + 全量关键字搜索（滚动加载旧消息）
                qs = parse_qs(parsed.query)
                try:
                    off = max(0, int((qs.get("offset") or ["0"])[0]))
                except Exception:  # noqa: BLE001
                    off = 0
                try:
                    lim = max(1, min(100, int((qs.get("limit") or ["20"])[0])))
                except Exception:  # noqa: BLE001
                    lim = 20
                kw = str((qs.get("q") or [""])[0] or "")
                flt = None
                ftxt = str((qs.get("f") or [""])[0] or "")
                if ftxt:
                    try:
                        _p = json.loads(ftxt)
                        if isinstance(_p, dict):
                            flt = _p
                    except Exception:  # noqa: BLE001
                        flt = None
                fn = HOOKS.get("candidates")
                if not fn:
                    return _json(self, {"items": [], "total": 0, "offset": off,
                                        "limit": lim, "q": kw})
                return _json(self, fn(off, lim, kw, flt) if flt else fn(off, lim, kw))
            if path == "/api/stream":
                return self._stream()
            if path == "/api/logs":
                q = parse_qs(parsed.query)
                n = int((q.get("n") or ["200"])[0])
                # 上限跟着「面板保留日志行数」走：前端要多少给多少，
                # 但不能超过用户给内存定的那个数。
                cap = int(((_cfg().get("panel") or {}).get("max_log_lines", 800) or 800))
                n = max(1, min(n, cap))
                return _json(self, {"logs": sc_bus.recent_logs(n), "metrics": sc_bus.metrics()})
            if path == "/api/log_search":
                # 2026-12-26：日志文件全量搜索（关键词+时间窗+分级+分页），
                # 只筛显示结果，不动日志保留策略。
                return _json(self, _log_search(parse_qs(parsed.query)))
            if path == "/api/log_more":
                # 2026-12-29：实时日志向上拖到顶 → 继续加载更早的日志（支持 打分/拦截/错误 分级）
                return _json(self, _log_more(parse_qs(parsed.query)))
            if path == "/api/log_context":
                # 2026-12-27：点搜索结果看上下文（前后各 40 行）
                return _json(self, _log_context(parse_qs(parsed.query)))
            if path == "/api/log_range":
                # 2026-12-27：时间选择器的可选范围 = 日志文件里真实存在的起止时间。
                _s, _e = _log_bounds()
                return _json(self, {
                    "start": _s.strftime("%Y-%m-%d %H:%M"),
                    "end": _e.strftime("%Y-%m-%d %H:%M"),
                    "now": datetime.now().strftime("%Y-%m-%d %H:%M"),
                })
            if path == "/api/models":
                q = parse_qs(parsed.query)
                force = (q.get("env") or [""])[0] in ("1", "force", "true")
                cfg = _cfg()
                root = (cfg.get("local_model") or {}).get("models_root", "")
                # 优先用 sc_models：它会读 GGUF 头，给出真实的 ctx/层数/量化，
                # sc_local.scan_models 只是文件名级兜底（两者字段不同，前端兼容）。
                models: list = []
                src = "sc_models"
                roots, scan_root = model_roots(root)
                try:
                    for cand in roots:
                        models = sc_models.scan(cand)
                        if models:
                            scan_root = cand
                            break
                    ov_file = str((cfg.get("local_model") or {}).get("override_file") or "")
                    if ov_file and os.path.exists(ov_file):
                        models = sc_models.merge_override(models, sc_models.load_override(ov_file))
                except Exception:  # noqa: BLE001
                    models = []
                if not models:
                    models, src = sc_local.scan_models(scan_root or root), "sc_local"
                try:
                    srv = sc_models.manager(cfg).status()
                except Exception:  # noqa: BLE001
                    srv = {}
                st = sc_local.status_cached(probe=force, cfg=cfg, auto=True)
                # 角色随时按「当前配置 + 上次探测到的在跑模型」重算：
                # 改完配置立刻能看到落点变化，不用再等下一次探测。
                try:
                    st["roles"] = sc_local.resolve_roles(cfg, st.get("models") or [],
                                                         with_meta=True)
                except Exception as exc:  # noqa: BLE001
                    # 面板上「角色」一栏会直接空掉。空着不报错最难受——
                    # 用户会以为是自己没配模型，其实是这里炸了。
                    try:
                        sc_bus.emit_log(f"[panel] 角色解析失败（面板会显示空白）："
                                        f"{type(exc).__name__}: {str(exc)[:80]}")
                    except Exception:  # noqa: BLE001
                        pass
                # 资源预估沙盘：每个模型吃多少显存、阈值设得合不合理。
                # 放在这里算，是因为面板要的是「现在这台机器」的数字，
                # 而不是配置文件里写死的一句话。
                try:
                    est = sc_models.estimate_table(models, cfg)
                except Exception as exc:  # noqa: BLE001
                    est = {"rows": [], "warn": [f"预估失败：{exc}"]}
                _by_path = {r.get("path"): r for r in (est.get("rows") or [])}
                # 哪个模型真在显存里。以前面板只能列出「下载过的」，
                # 于是「我明明载入了 3B」和「面板说离线」谁都解释不清。
                _live = [str(x).lower() for x in (st.get("loaded") or []) if x]
                for _m in models:
                    _e = _by_path.get(_m.get("path")) or {}
                    _m["est_vram"] = _e.get("need_gb")
                    _m["est_level"] = _e.get("level")
                    _m["est_ctx"] = _e.get("ctx")
                    _nm = str(_m.get("name") or "").lower()
                    if _live:
                        _m["loaded"] = bool(_nm) and any(_nm in x or x in _nm for x in _live)
                return _json(self, {"models": models, "scan_by": src,
                                    "scan_root": scan_root,
                                    "server": srv,
                                    "estimate": est,
                                    "vision": sc_vision.status(cfg),
                                    # 视觉语言 API 池：只读缓存，切换页面不会重新打接口。
                                    # 面板上点「探活」才 force 重打。
                                    "vlmapi": sc_vlmapi.status(cfg),
                                    # 资源看门狗：采样 + 最近几次卸载记录
                                    "guard": sc_guard.status(cfg),
                                    "env": env_payload(cfg, models, force=force),
                                    # 只有用户点「重新体检」才真去连服务：
                                    # 平时读缓存，否则每次切页都要白等 5 秒超时
                                    "status": st})
            if path == "/api/lex":
                import sc_lex
                import sc_local as _scl
                import sc_safety
                import shicurator as _sc
                _q = parse_qs(parsed.query)
                # 敏感词默认不传：它决定「什么内容永远不能直发」，截图/分发时
                # 带出一整屏敏感词就是事故。用户主动点「在本机查看」才给。
                _reveal = str((_q.get("reveal") or ["0"])[0]).lower() in ("1", "true", "yes")
                raw_tpl = _sc.prompt_template_raw()
                # 两个「自动段落」：模板里只有 {beauty_block} / {screenshot_block} 两个花括号，
                # 正文由 _prompt_ctx 拼。这里把「当前生效的正文」和「内置默认」一起发下去，
                # 面板才能既显示得出来、又改得动（改的是 llm.prompt_beauty_block 等两项）。
                # 注意 _prompt_ctx 读的是 shicurator 模块级 _cfg：--panel-only 模式下引擎
                # 没启动，那边还是空的，得临时塞进去，否则两段都算成「当前不注入」。
                _saved_cfg = getattr(_sc, "_cfg", None)
                try:
                    _sc._cfg = _cfg()
                    _cats_now = _sc.prompt_categories(has_images=True)
                    _ctx = _sc._prompt_ctx(_cats_now, "", True)
                    # 编辑稿必须在这块里生成：它要靠 _sc._cfg 把 {categories}/{legend}/
                    # {json_format} 展开成真内容。以前这两行写在 finally 之后，_cfg 已经
                    # 还原成空 → 展开一律失败 → 编辑框只剩模板原文加两个标记（1952 字），
                    # 用户对比「正在真正发出的全文」当然会觉得「压根没显示全」。
                    _edit_txt = _sc.build_prompt_edit()
                    _edit_default = _sc.build_prompt_edit(use_default_blocks=True)
                    _fixed_txt = _sc.prompt_fixed_text()
                finally:
                    _sc._cfg = _saved_cfg
                _llm = (_cfg().get("llm") or {})
                return _json(self, {"status": sc_lex.status(_cfg()),
                                    # 敏感词不在可编辑列表里：它不展示、不开放编辑。
                                    # 广告词也不在这里：它在「必拦规则」卡里跟 7 条行为规则
                                    # 摆在一起（都是「命中就直接处理」），词库列表只留加分型。
                                    "kinds": [{"id": k, "label": sc_lex.label(k)}
                                              for k in sc_lex.KINDS
                                              if k not in ("sensitive", "ad")],
                                    "editable": [k for k in sc_lex.KINDS
                                                 if k not in ("sensitive", "ad")],
                                    # 必拦规则：7 条「看到这种行为就直接拦」的规则。
                                    # 和词库是两回事——词库管「看到这个词」，这里管「做了这件事」。
                                    "hard": {"title": "必拦规则",
                                             "rules": sc_safety.rules_view(_cfg())},
                                    # 2026-12-26：本地 VLM 当前是否就绪——词库规则的「本地 VLM复核」
                                    # 开关只有在它就绪时才真正生效；不在/被看门狗卸载时自动退回纯规则。
                                    # 2026-12-26：统一总开关（sensitive.rule_vlm_review）——
                                    # 本地 VLM 不在/未载入/被看门狗卸载时视同关闭，退回纯规则。
                                    "hard_vlm": (lambda _v: {"ready": bool(_v[0]),
                                                             "model": str(_v[0] or ""),
                                                             "why": str(_v[2] or ""),
                                                             "review": bool(sc_safety.rule_vlm_review(_cfg())),
                                                             "intercept": bool(sc_safety.hard_intercept_on(_cfg()))})(
                                        _scl._safety_model(_cfg())),
                                    "reveal": _reveal,
                                    "sensitive_words": (sc_lex.words("sensitive", _cfg())
                                                        if _reveal else []),
                                    # 敏感词三层分组：专名（单字拦）/ 黑话（单字拦）/
                                    # 品类词（配交易动作才拦）。只在本机查看时下发。
                                    "sensitive_groups": (sc_lex.sensitive_groups()
                                                         if _reveal else []),
                                    "sensitive_deal": (sc_lex.sensitive_deal_words()
                                                       if _reveal else []),
                                    "prompt": str(_llm.get("system_prompt") or ""),
                                    # 内置模板：前端拿它填「高级」编辑框；default 用来「恢复内置默认」
                                    "prompt_builtin": raw_tpl,
                                    "prompt_builtin_default": _sc.DEFAULT_PROMPT_TEMPLATE,
                                    # 编辑稿：一整份模板，三段自动段落的正文直接用 [[var]]…[[/var]]
                                    # 摊在原文里。前端只渲染这一个框，不再拆成三个。
                                    "prompt_edit": _edit_txt,
                                    "prompt_edit_default": _edit_default,
                                    "prompt_fixed": _fixed_txt,
                                    # 这一版后端的时间戳：面板上会显示「引擎 12-13 02:31」，
                                    # 对不上就是进程没换，不用再靠猜。
                                    "build": build_stamp(),
                                    "prompt_blocks": {
                                        "beauty": {
                                            "text": _ctx.get("beauty_block") or "",
                                            "default": _sc.DEFAULT_BEAUTY_BLOCK,
                                            "custom": bool(str(_llm.get("prompt_beauty_block") or "").strip()),
                                            "active": "二次元图" in _cats_now or "三次元图" in _cats_now,
                                        },
                                        "screenshot": {
                                            "text": _ctx.get("screenshot_block") or "",
                                            "default": _sc.DEFAULT_SCREENSHOT_BLOCK,
                                            "custom": bool(str(_llm.get("prompt_screenshot_block") or "").strip()),
                                            "active": True,
                                        },
                                    }})
            if path == "/api/docs":
                name = (parse_qs(parsed.query).get("name") or ["usage"])[0]
                files = {"usage": "使用说明.md", "disclaimer": "免责声明.md"}
                fn = files.get(name)
                if not fn:
                    return _json(self, {"error": "unknown doc"}, 404)
                p = os.path.join(ROOT, fn)
                if not os.path.exists(p):
                    return _json(self, {"error": f"缺少 {fn}"}, 404)
                with open(p, "r", encoding="utf-8") as f:
                    return _json(self, {"name": name, "text": f.read()})
            if path == "/api/health":
                return _json(self, {"ok": True, "ts": time.time()})
            if path == "/api/bench":
                # 模型准确性测试：样本 + 计数 + 跑测进度 + 最近历史
                return _json(self, sc_bench.payload())
            if path == "/api/bench_img":
                return self._bench_image(parsed.query)
            if path == "/api/img":
                return self._image(parsed.query)
            if path in ("/", "/index.html"):
                return self._file("index.html")
            if path.startswith("/static/"):
                return self._file(path[len("/static/"):])
            if path == "/favicon.ico":
                return _json(self, {}, 204)
            return _json(self, {"error": "not found", "path": path}, 404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            try:
                _json(self, {"error": f"{type(exc).__name__}: {exc}"}, 500)
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- POST
    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        try:
            # 心跳：页面还开着。body 是可选的 JSON（标签页 id / 是否后台 / 是否告别），
            # 解析失败就当老版本浏览器的空心跳处理，绝不能因此丢心跳。
            if path == "/api/heartbeat":
                info = _heartbeat_post(self)
                now = time.monotonic()
                tid = str(info.get("id") or "default")[:64]
                HB["seen"] = True
                if info.get("bye"):
                    # 唯一会触发引擎退出的信号：前端 beforeunload 发出的正式告别。
                    # 同一 id 的迟到心跳（卸载竞态）在下面会被忽略，不能把它重新注册回来。
                    HB["closed"].add(tid)
                    if len(HB["closed"]) > 512:
                        HB["closed"].clear()
                        HB["closed"].add(tid)
                    was = HB["tabs"].pop(tid, None)
                    if was is not None:
                        _log(f"[panel] 控制台标签页告别（{tid[:8]}…），"
                             f"还剩 {len(HB['tabs'])} 个")
                    if not HB["tabs"]:
                        HB["empty_since"] = now
                    else:
                        HB["empty_since"] = 0.0
                elif tid in HB["closed"]:
                    # 已告别的标签页的迟到/竞态心跳：忽略，不重新加入 tabs，
                    # 也不清 empty_since——否则全部关页后引擎不会退出。
                    pass
                else:
                    if tid not in HB["tabs"]:
                        _log(f"[panel] 控制台标签页上线（{tid[:8]}…，"
                             f"{'后台' if info.get('hidden') else '前台'}）")
                    HB["tabs"][tid] = {"last": now, "hidden": bool(info.get("hidden"))}
                    HB["empty_since"] = 0.0
                cfg = _cfg()
                return _json(self, {"ok": True,
                                    "tabs": len(HB["tabs"]),
                                    "exit_on_close": bool((cfg.get("panel") or {})
                                                          .get("exit_on_close", True)),
                                    "grace": EXIT_GRACE_VISIBLE,
                                    "grace_hidden": EXIT_GRACE_HIDDEN,
                                    "interval": HB_INTERVAL})
            if path == "/api/config":
                return self._save_config()
            # 2026-12-30 第 4 条：白名单管理弹窗保存（校验 → 写 config.yaml → 热更新 → 记日志）
            if path == "/api/whitelist":
                body = _read_json(self)
                raw_items = body.get("items")
                if not isinstance(raw_items, list):
                    return _json(self, {"ok": False, "error": "items 必须是列表"}, 400)
                items = sc_whitelist.coerce_items(raw_items)
                old = sc_config.load()
                new = sc_config.merge_patch(old, {"link_policy.whitelist": items})
                r = self._apply(new, reason="白名单管理")
                try:
                    r["whitelist"] = sc_whitelist.catalog(new)
                except Exception:  # noqa: BLE001
                    pass
                return _json(self, r)
            if path == "/api/config/export":
                cfg = _cfg()
                _ec = export_config_scrubbed(cfg)
                # 定制化内容处理策略不含密钥，随配置一起导出/导入
                try:
                    _ec["_custom_policies"] = sc_cp.load()
                except Exception:  # noqa: BLE001
                    _ec["_custom_policies"] = []
                return _json(self, {"ok": True, "config": _ec,
                                    "note": _EXPORT_SCRUB_NOTE,
                                    "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            if path == "/api/config/import":
                body = _read_json(self)
                inc = body.get("config")
                if not isinstance(inc, dict):
                    return _json(self, {"ok": False, "error": "导入内容不是配置对象"}, 400)
                old = sc_config.load()
                # 定制化内容处理策略：从导入文件里取出来单独存（不要混进 config.yaml）
                try:
                    _cps = inc.pop("_custom_policies", None)
                    if isinstance(_cps, list):
                        os.makedirs(os.path.join(ROOT, "data", "config_backup"), exist_ok=True)
                        _bp = os.path.join(ROOT, "data", "config_backup",
                                           "custom_policies.json.before-import-"
                                           + datetime.now().strftime("%Y%m%d%H%M%S"))
                        if os.path.isfile(sc_cp.store_path()):
                            import shutil as _sh2
                            _sh2.copyfile(sc_cp.store_path(), _bp)
                        sc_cp.save_all(_cps)
                except Exception:  # noqa: BLE001
                    pass
                merged = merge_import_config(old, inc)
                # 先备份当前配置再覆盖
                try:
                    os.makedirs(os.path.join(ROOT, "data", "config_backup"), exist_ok=True)
                    bp = os.path.join(ROOT, "data", "config_backup",
                                      "config.yaml.before-import-" + datetime.now().strftime("%Y%m%d%H%M%S"))
                    import shutil as _sh
                    if os.path.isfile(os.path.join(ROOT, "config.yaml")):
                        _sh.copyfile(os.path.join(ROOT, "config.yaml"), bp)
                except Exception:  # noqa: BLE001
                    pass
                bad = sc_config.validate_keywords(sc_config.get_path(merged, "mode.keywords", []) or [])
                if bad:
                    return _json(self, {"ok": False, "applied": False,
                                        "error": "导入配置里的关键词含违法/敏感词：" + "、".join(bad[:8]),
                                        "bad_keywords": bad}, 400)
                return self._apply(merged, reason="导入配置文件")
            if path == "/api/config/reset":
                cfg = _cfg()
                fresh = sc_config.normalize({})
                fresh["targets"] = cfg.get("targets") or []
                fresh["source_groups"] = cfg.get("source_groups") or []
                # 云端凭据现在只在「视觉语言 API 池」里，没有单独的 key 字段了。
                # 这里以前把 deepseek_api_key 抄回去，等于往配置里塞一个不存在的键。
                if isinstance(cfg.get("vlm_api"), dict):
                    fresh["vlm_api"] = cfg["vlm_api"]
                fresh["legal"] = cfg.get("legal") or fresh.get("legal")
                return self._apply(fresh, reason="重置为默认值")
            if path == "/api/onboard":
                body = _read_json(self)
                act = str(body.get("action") or "finish")
                now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if act in ("skip", "defaults"):
                    # 跳过 = 用默认配置并标记跳过；默认配置 = 同样不改值，只是不算「跳过」
                    _onboard_save({"version": ONBOARD_VERSION, "done": True,
                                   "skipped": act == "skip", "mode": act, "at": now_s})
                    return _json(self, {"ok": True, "onboard": onboard_get()})
                if act == "test_api":
                    # 引导第 3 步的「测试云端连接」：先写入这一条 API 再探活，不标记引导完成
                    new, notes = onboard_merge(_cfg(), {"api_url": body.get("api_url"),
                                                        "api_model": body.get("api_model"),
                                                        "api_key": body.get("api_key")})
                    res = self._apply(new, reason="引导页测试云端 API", send=False)
                    chk = {}
                    try:
                        if HOOKS.get("action"):
                            chk["api"] = HOOKS["action"]("vlm_probe", {}) or {}
                    except Exception as exc:  # noqa: BLE001
                        chk["error"] = f"{type(exc).__name__}: {exc}"
                    return _json(self, {"ok": True, "applied": bool(res.get("applied")),
                                        "notes": notes, "check": chk,
                                        "config": res.get("config")})
                new, notes = onboard_merge(_cfg(), body)
                res = self._apply(new, reason="新用户引导", send=False)
                check = {}
                try:
                    if HOOKS.get("action"):
                        check["ws"] = HOOKS["action"]("test_ws", {}) or {}
                        if body.get("api_url"):
                            check["api"] = HOOKS["action"]("vlm_probe", {}) or {}
                except Exception as exc:  # noqa: BLE001
                    check["error"] = f"{type(exc).__name__}: {exc}"
                _onboard_save({"version": ONBOARD_VERSION, "done": True, "skipped": False,
                               "mode": "finish", "at": now_s, "notes": notes})
                out = dict(res)
                out.update({"ok": True, "notes": notes, "check": check,
                            "onboard": onboard_get()})
                return _json(self, out)
            if path == "/api/disclaimer":
                body = _read_json(self)
                cfg = _cfg()
                cfg.setdefault("legal", {})
                cfg["legal"]["accepted"] = bool(body.get("accepted", True))
                cfg["legal"]["disclaimer_version"] = DISCLAIMER_VERSION
                cfg["legal"]["accepted_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                return self._apply(cfg, reason="记录免责声明确认")
            if path == "/api/action":
                body = _read_json(self)
                action = str(body.get("action") or "")
                payload = body.get("payload") or {}
                if action == "start_local":
                    import threading as _t
                    def _run():
                        r = sc_local.start_server(_cfg())
                        sc_bus.emit("local_server", r)
                        sc_bus.emit_log(f"[local] {r.get('message')}")
                    _t.Thread(target=_run, daemon=True).start()
                    return _json(self, {"ok": True, "message": "正在拉起本地模型服务…"})
                if not HOOKS.get("action"):
                    return _json(self, {"ok": False, "error": "引擎未就绪（面板孤立运行）"})
                r = HOOKS["action"](action, payload)
                return _json(self, r if isinstance(r, dict) else {"ok": True})
            if path == "/api/bench":
                body = _read_json(self)
                act = str(body.get("action") or "")
                if act == "samples_page":
                    return _json(self, sc_bench.samples_page(str(body.get("q") or ""),
                                                             str(body.get("src") or "all"),
                                                             body.get("page") or 0,
                                                             body.get("size") or 30))
                if act == "run":
                    if not HOOKS.get("action"):
                        return _json(self, {"ok": False, "error": "引擎未就绪（面板孤立运行），没法调模型跑测"})
                    cids = body.get("cids") or None
                    return _json(self, sc_bench.start_run(str(body.get("engine") or "cloud"),
                                                          cids=cids,
                                                          only_failed=bool(body.get("only_failed"))))
                if act == "stop":
                    return _json(self, sc_bench.stop_run())
                if act == "add":
                    cids = body.get("cids")
                    if not cids and body.get("cid"):
                        cids = [body.get("cid")]
                    return _json(self, sc_bench.add_samples(cids or [], bool(body.get("expect", True)),
                                                           str(body.get("note") or ""),
                                                           label=str(body.get("label") or "")))
                if act == "set_expect":
                    return _json(self, sc_bench.set_expect(body.get("cid"), bool(body.get("expect", True)),
                                                           str(body.get("label") or "")))
                if act == "delete":
                    cids = body.get("cids")
                    if not cids and body.get("cid"):
                        cids = [body.get("cid")]
                    return _json(self, sc_bench.delete_samples(cids or []))
                if act == "delete_model":
                    return _json(self, sc_bench.delete_model(str(body.get("key") or "")))
                if act == "set_category":
                    return _json(self, sc_bench.set_category(body.get("cid"), str(body.get("category") or "")))
                if act == "set_rel":
                    rel = body.get("rel")
                    if isinstance(rel, str) and rel.strip().lower() in ("", "none", "null", "清除"):
                        rel = None
                    return _json(self, sc_bench.set_rel(body.get("cid"), rel))
                if act == "import_images":
                    items = body.get("items") or []
                    if not isinstance(items, list) or not items:
                        return _json(self, {"ok": False, "error": "没有收到图片"})
                    if len(items) > sc_bench.IMPORT_MAX_FILES:
                        return _json(self, {"ok": False,
                                            "error": f"单批最多 {sc_bench.IMPORT_MAX_FILES} 张，分几次导入"})
                    import base64 as _b64
                    import uuid as _uuid
                    img_dir = sc_bench._img_dir()
                    os.makedirs(img_dir, exist_ok=True)
                    tmp_paths = []
                    try:
                        for it in items:
                            name = os.path.basename(str((it or {}).get("name") or "img.png"))[:80]
                            try:
                                raw = _b64.b64decode(str((it or {}).get("b64") or ""), validate=False)
                            except Exception:  # noqa: BLE001
                                continue
                            if not raw or len(raw) > 12 * 1024 * 1024:
                                continue
                            ext = os.path.splitext(name)[1].lower()
                            if ext not in sc_bench.IMG_EXTS:
                                ext = ".png"
                            p = os.path.join(img_dir, f"up_{_uuid.uuid4().hex[:8]}_{name}")
                            if not p.lower().endswith(ext):
                                p += ext
                            with open(p, "wb") as f:
                                f.write(raw)
                            tmp_paths.append(p)
                        r = sc_bench.import_images(tmp_paths, prejudge=bool(body.get("prejudge", True)),
                                                   note=str(body.get("note") or ""))
                    finally:
                        for p in tmp_paths:
                            try:
                                os.remove(p)
                            except OSError:
                                pass
                    return _json(self, r)
                if act == "import_messages":
                    return _json(self, sc_bench.import_messages(
                        str(body.get("ids") or ""),
                        split_multi=bool(body.get("split_multi", True)),
                        prejudge=bool(body.get("prejudge", True)),
                        note=str(body.get("note") or "")))
                if act == "rel_group_add":
                    return _json(self, sc_bench.rel_group_add(body.get("cids") or [],
                                                              name=str(body.get("name") or ""),
                                                              note=str(body.get("note") or "")))
                if act == "rel_group_set":
                    return _json(self, sc_bench.rel_group_set(body.get("gid"), body.get("cid"),
                                                              body.get("expect_rel")))
                if act == "rel_group_members":
                    return _json(self, sc_bench.rel_group_members(body.get("gid"),
                                                                  add_cids=body.get("add_cids"),
                                                                  remove_cid=body.get("remove_cid"),
                                                                  expect_rel=body.get("expect_rel", False)))
                if act == "rel_group_delete":
                    return _json(self, sc_bench.rel_group_delete(body.get("gid")))
                if act == "rel_group_run":
                    return _json(self, sc_bench.rel_group_run(body.get("gid")))
                return _json(self, {"ok": False, "error": f"未知操作：{act}"})
            if path == "/api/read_config":
                cfg = sc_config.load()
                return self._apply(cfg, reason="从 config.yaml 重新读取")
            return _json(self, {"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            try:
                _json(self, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 保存
    def _save_config(self):
        body = _read_json(self)
        patch = body.get("patch") or {}
        # 关键词清单先过违法/敏感词校验：关键词模式/兼容模式命中即直通，
        # 不能让人把领导人、敏感人物/事件、毒品、邪教这类词填进来自动放行。
        if "mode.keywords" in patch:
            _bad = sc_config.validate_keywords(patch.get("mode.keywords") or [])
            if _bad:
                return _json(self, {"ok": False, "applied": False,
                                    "error": "关键词清单含违法/敏感词，已被拒绝：" + "、".join(_bad[:8]),
                                    "bad_keywords": _bad}, 400)
        # 2026-12-21 第 11 条：target_policy 保存前校验，出错指出具体行/字段并拒绝保存。
        if "target_policy" in patch:
            _tpdoc, _tperrs = sc_config.parse_target_policy(patch.get("target_policy") or "")
            if _tperrs:
                return _json(self, {"ok": False, "applied": False,
                                    "error": "目标群策略格式有误：" + "；".join(_tperrs[:8]),
                                    "policy_errors": _tperrs}, 400)
        # 底座用**磁盘上的最新配置**，不用引擎内存里的那份。
        # 以前用内存：手改过 config.yaml（比如把投放目标里一个号删掉）之后，
        # 只要在面板上保存任何一项，内存里的旧 targets 就整份写回磁盘，
        # 手改白改——表现就是「我改了它，重启后又出现」。
        # 面板只该覆盖它真正改过的那几个键。
        old = sc_config.load()
        new = sc_config.merge_patch(old, patch)
        if isinstance(body.get("categories"), dict):
            legal = ("enabled", "weight", "min_score", "desc", "rule")
            if body.get("categories_mode") == "replace":
                # 增删分类走整体替换：没在 body 里的分类就是被删了。
                # 以前是 merged = dict(old) 逐项覆盖，只增不删，面板上删了等于白删。
                merged = {}
                for name, rule in body["categories"].items():
                    if not isinstance(rule, dict) or not str(name).strip():
                        continue
                    merged[str(name).strip()] = {k: rule[k] for k in legal if k in rule}
            else:
                merged = dict(old.get("categories") or {})
                for name, rule in body["categories"].items():
                    if not isinstance(rule, dict):
                        continue
                    item = dict(merged.get(name) or {"enabled": True, "weight": 1.0, "min_score": 5})
                    for k in legal:
                        if k in rule:
                            item[k] = rule[k]
                    merged[name] = item
            # 安全分类不许被删：删了它们，提示词里的低分口径会一起消失
            for name in sc_config.CATEGORY_SAFE:
                merged.setdefault(name, {"enabled": False, "weight": 0.8, "min_score": 6})
            new["categories"] = merged
        return self._apply(new, reason="面板保存")

    def _apply(self, new: dict, reason: str = "", send: bool = True):
        """保存配置 + 热更新。send=False 时只返回结果不写回 HTTP（/api/onboard 要再拼字段）。"""
        new = sc_config.normalize(new)
        old = _cfg()
        # 引擎内存里的 _cfg 是绝对路径（_abs_paths 展开过），磁盘配置是相对路径。
        # 不先统一口径，每次面板保存都会把 db_path/image_dir/log_file 算成「3 项变更」，
        # 加上真正改的那一项就是日志里莫名其妙的「4 项变更」（2026-12-22 顺手修正）。
        changed = sc_config.diff_paths(sc_config._relativize(old), new)
        sc_config.save(new)
        result = {"changed": changed, "restart": [], "applied": True, "reason": reason}
        if HOOKS.get("apply_cfg"):
            try:
                r = HOOKS["apply_cfg"](new) or {}
                result.update({k: v for k, v in r.items()
                               if k in ("restart", "applied", "warnings", "regated")})
            except Exception as exc:  # noqa: BLE001
                result["applied"] = False
                result["error"] = f"{type(exc).__name__}: {exc}"
        # 还有多少条躺中转群等人确认：切到「直发目标群」之后必须让用户知道这件事，
        # 否则那批内容会一直挂在 staged 里，谁也想不起来。
        try:
            fn = HOOKS.get("staged_count")
            result["staged_pending"] = int(fn() if fn else 0)
        except Exception:  # noqa: BLE001
            result["staged_pending"] = 0
        SAVED_PATHS.append({"at": datetime.now().strftime("%H:%M:%S"), "paths": changed})
        del SAVED_PATHS[:-20]
        if changed:
            sc_bus.emit_log(f"[config] {reason}：{len(changed)} 项变更"
                            + (f"，需重启 {len(result.get('restart') or [])} 项" if result.get("restart") else "，已热更新"))
            # config 事件由引擎的 apply_config 统一发（带完整扁平配置 + 分类表），这里不再重发，
            # 否则同一笔保存会被 SSE 推两次、面板重复刷新。
        result["config"] = sc_config.flatten_values(new)
        result["categories"] = new.get("categories") or {}
        _tpd, _tpe = sc_config.parse_target_policy(new.get("target_policy") or "")
        result["target_policies"] = _tpd
        result["target_policy_errors"] = _tpe
        if "target_policy" in (changed or []):
            try:
                _summ = "、".join(
                    f"目标 {k}：{len([x for x in (v or {}).get('semantic_rules') or []])} 条语义规则"
                    + (f"·最低分{v.get('min_score')}" if (v or {}).get("min_score") is not None else "")
                    + (f"·{sum(len(v.get(f) or []) for f in ('block_words','avoid_strict_words','prefer_words','soft_allow_words','avoid_words','allow_words'))} 个词"
                       if any((v or {}).get(f) for f in ('block_words','avoid_strict_words','prefer_words','soft_allow_words','avoid_words','allow_words')) else "")
                    for k, v in (_tpd or {}).items()) or "已清空（所有目标群按全局规则）"
                sc_bus.emit_log(f"[config] 目标群策略已热更新生效：{_summ}")
            except Exception:  # noqa: BLE001
                pass
        result["status"] = _status_payload()
        result["cfg_hash"] = _cfg_hash()
        if not send:
            return result
        return _json(self, result)

    # ---------------------------------------------------------------- 图片
    def _image(self, query: str):
        """按 (raw_message_id, 第几张) 出图，不接任意路径。

        ?w= 给缩略图；不给就是原图，点开大图走的就是这条。
        """
        q = parse_qs(query)
        try:
            rid = int((q.get("rid") or ["0"])[0] or 0)
            idx = int((q.get("i") or ["0"])[0] or 0)
            width = int((q.get("w") or ["0"])[0] or 0)
        except (TypeError, ValueError):
            return _json(self, {"error": "bad param"}, 400)
        fn = HOOKS.get("image")
        if not fn:
            return _json(self, {"error": "引擎未就绪（面板孤立运行）"}, 503)
        try:
            info = fn(rid, idx) or {}
        except Exception as exc:  # noqa: BLE001
            return _json(self, {"error": f"{type(exc).__name__}: {exc}"}, 500)
        path = info.get("path") or ""
        if not path or not os.path.isfile(path):
            return _json(self, {"error": "not found"}, 404)

        ext = os.path.splitext(path)[1].lower()
        data, ctype = None, MIME.get(ext, "application/octet-stream")
        if 32 <= width <= 2048:
            hit = _thumb(path, width, os.path.getmtime(path))
            if hit:
                data, ctype = hit
        if data is None:
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError as exc:
                return _json(self, {"error": str(exc)}, 500)

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=120")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _bench_image(self, query: str):
        """模型准确性测试的样本图：只认样本库登记过的文件名，不接任意路径。"""
        q = parse_qs(query)
        try:
            cid = int((q.get("cid") or ["0"])[0] or 0)
            idx = int((q.get("i") or ["0"])[0] or 0)
            width = int((q.get("w") or ["0"])[0] or 0)
        except (TypeError, ValueError):
            return _json(self, {"error": "bad param"}, 400)
        path = sc_bench.image_path(cid, idx)
        if not path or not os.path.isfile(path):
            return _json(self, {"error": "not found"}, 404)
        ext = os.path.splitext(path)[1].lower()
        data, ctype = None, MIME.get(ext, "application/octet-stream")
        if 32 <= width <= 2048:
            hit = _thumb(path, width, os.path.getmtime(path))
            if hit:
                data, ctype = hit
        if data is None:
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError as exc:
                return _json(self, {"error": str(exc)}, 500)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=120")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    # ---------------------------------------------------------------- 静态
    def _file(self, rel: str):
        rel = rel.replace("\\", "/").lstrip("/")
        if ".." in rel or rel.startswith("/"):
            return _json(self, {"error": "bad path"}, 400)
        path = os.path.join(WEB_DIR, rel)
        if not os.path.exists(path):
            return _json(self, {"error": "missing", "file": rel}, 404)
        ext = os.path.splitext(path)[1].lower()
        ctype = MIME.get(ext, "application/octet-stream")
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ---------------------------------------------------------------- SSE
    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = sc_bus.subscribe()
        try:
            hello = {"type": "hello", "data": {"metrics": sc_bus.metrics(), "status": _status_payload()}}
            self.wfile.write(f"data: {json.dumps(hello, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()
            last_ping = time.time()
            while True:
                try:
                    item = q.get(timeout=10)
                    chunk = f"data: {json.dumps(item, ensure_ascii=False, default=str)}\n\n"
                    self.wfile.write(chunk.encode())
                    self.wfile.flush()
                except Exception:  # queue.Empty 或客户端断开
                    if time.time() - last_ping > 15:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            sc_bus.unsubscribe(q)
            try:
                self.close_connection = True
            except Exception:  # noqa: BLE001
                pass


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) != 0


def find_port(preferred: int, tries: int = 12) -> int:
    for p in range(preferred, preferred + tries):
        if _port_free("127.0.0.1", p):
            return p
    return preferred


def start(port: int, on_ready=None):
    """启动面板线程，返回实际端口。端口被占用时自动 +1 往后找。"""
    global _SERVER
    if _SERVER is not None:
        return _SERVER.server_address[1]
    real = find_port(int(port or 8765))
    httpd = ThreadingHTTPServer(("127.0.0.1", real), Handler)
    httpd.daemon_threads = True
    _SERVER = httpd
    t = threading.Thread(target=httpd.serve_forever, name="panel", daemon=True)
    t.start()
    threading.Thread(target=_watch_close, name="panel-watch", daemon=True).start()
    if on_ready:
        try:
            on_ready(real)
        except Exception:  # noqa: BLE001
            pass
    return real


def _heartbeat_post(handler) -> dict:
    """读心跳 body。读不到/不是 JSON 都返回空 dict（当成老版本的空心跳）。

    sendBeacon 在页面卸载那一刻发，body 可能不完整；这里任何异常都不许往上抛，
    否则心跳丢了，服务端就会以为人走了。
    """
    try:
        n = int(handler.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return {}
    if n <= 0 or n > 4096:
        return {}
    try:
        raw = handler.rfile.read(n)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8", "ignore"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _watch_close() -> None:
    """页面没了就收工。见文件头 HB 那段注释。

    四道闸：① 配置开关关着就什么都不做；② 从没收到过心跳（例如 --panel-only
    跑测试、或者浏览器根本没打开）不触发——否则一启动就自杀；
    ③ 先把过期的标签页清掉（前台 3 分钟 / 后台 6 小时），但**只清记录、不退出**：
    浏览器睡眠标签页/冻结/崩溃不会发 bye，心跳停了不代表用户关了页面；
    ④ 只有收到过显式告别（empty_since 由 bye 置上）、且过了 BYE_GRACE 才退出；
    只触发一次，避免和面板「停止搬屎」按钮抢着收尾。
    """
    while True:
        time.sleep(1.0)
        try:
            cfg = _cfg()
            if not (cfg.get("panel") or {}).get("exit_on_close", True):
                continue
            if not HB["seen"]:
                continue
            now = time.monotonic()
            for tid, t in list(HB["tabs"].items()):
                grace = EXIT_GRACE_HIDDEN if t.get("hidden") else EXIT_GRACE_VISIBLE
                if now - float(t.get("last") or 0) > grace:
                    HB["tabs"].pop(tid, None)
                    _log(f"[panel] 标签页 {tid[:8]}… 心跳超时（{grace}s），"
                         f"只清记录、不停引擎")
            if HB["tabs"]:
                HB["empty_since"] = 0.0
                continue
            if not HB["empty_since"]:
                # 没有任何标签页、但也没收到告别：说明只是睡眠/冻结/崩溃，
                # 引擎必须继续跑；页面回来后会重新报到。
                continue
            idle = now - HB["empty_since"]
            if idle < BYE_GRACE:
                continue
            fn = HOOKS.get("shutdown")
            if fn:
                HB["seen"] = False
                HB["closed"].clear()
                fn(f"控制台页面已关闭 {int(idle)} 秒")
        except Exception:  # noqa: BLE001
            continue


def stop() -> None:
    global _SERVER
    if _SERVER is not None:
        try:
            _SERVER.shutdown()
        except Exception:  # noqa: BLE001
            pass
        _SERVER = None


def self_check() -> dict:
    """面板自检：给启动脚本用，确认端口、静态文件、schema 都在。"""
    missing = [f for f in ("index.html", "app.js", "style.css")
               if not os.path.exists(os.path.join(WEB_DIR, f))]
    return {
        "web_dir": WEB_DIR,
        "missing": missing,
        "fields": sum(1 for _ in sc_config.all_fields()),
        "ocr": sc_ocr.engine_status(),
        "port_free_8765": _port_free("127.0.0.1", 8765),
    }


if __name__ == "__main__":
    print(json.dumps(self_check(), ensure_ascii=False, indent=2))
