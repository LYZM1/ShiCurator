#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ShiCurator v2 —— 搬屎副官（旁路脚本，不碰 Aurabot / qq-bridge）

链路：
  SnowLuma(OneBot v11 WS) -> 采集源群 -> 0-token 预过滤 -> DeepSeek 打分 -> SQLite
  -> 按信用分排序定时投放 -> reply 关联 /好活 /烂活 -> 源群信用 -> 每日屎报

v2 相对 v1 的改动（功能只增不减）：
  · 单实例锁：重复启动会直接退出，避免两条进程双投
  · 反馈按 message_id 关联：/好活 若是「引用回复」那条投放，精确命中；否则回退到 6 小时窗口
  · 源群信用分参与排序：score + credit/3，老出烂活的群自然沉底
  · 0-token 预过滤：广告/引流词、纯表情、重复行、@ 清洗（省 API 钱）
  · 图片：体积/边长上限、7 天自动清理、dHash 近重复
  · 每源群每日限量，防一个群刷屏
  · 实际消费不在这里算：面板只报 token 和调用次数，金额去控制台用量页看
  · --dry-run 只看不发；--once 立刻投一条；--stats 看统计

用法：
  python shicurator.py               正常跑
  python shicurator.py --once        立刻投放一次后退出
  python shicurator.py --dry-run     只打印要投什么，不发
  python shicurator.py --stats       统计
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import html
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from functools import lru_cache
from io import BytesIO

import requests
import websocket
from PIL import Image

# ---- v3 新增：本地优先链路 ----------------------------------------------
import sc_aggregate
import sc_bus
import sc_config
import sc_env
import sc_guard
import sc_lex
import sc_linkguard
import sc_local
import sc_models
import sc_ocr
import sc_organ
import sc_person
import sc_panel
import sc_pricing
import sc_safety
import sc_screen
import sc_shop
import sc_text
import sc_vision
import sc_vlmapi

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(ROOT, "config.yaml")
# 急停状态落盘（2026-12-17）：/急停 写，/恢复 或 /重启 清。
# 进程被重启（包括为了生效新配置）时读回并保持暂停——不然「急停」一重启就白点了。
_PAUSE_FLAG = os.path.join(ROOT, "data", "emergency_stop.flag")

_cfg: dict = {}
_cfg_lock = threading.RLock()
OB = None  # type: ignore[assignment]   # --panel-only 模式下保持 None
_last_echo_cleanup = 0.0
_group_name_cache: dict = {}   # 【新增】缓存群名称，方便日志显示
_SESSION = {"started": time.time(), "api_ok": False, "api_error": "", "panel_port": 0}

# 优雅停止：面板点「停止搬屎」时置位，调度器下一轮就收尾退出。
# 用 Event 而不是直接 kill 进程，是为了让"正在发的那条"发完、状态落库、WS 正常断开。
_STOP = threading.Event()
_STOP_REASON = ""
# 页面关闭触发的停止（2026-12-23）：跳过「已停止」遮罩的 2.5 秒动画等待——
# 页面都已经没了，没人看动画；其余收尾步骤（落库、结清缓冲、释放本地资源、关面板）照常做。
_PAGE_CLOSE = threading.Event()
# 紧急停止（控制台 /急停）：跳过退出前的缓冲结清与面板动画，直接收尾。
_EMERGENCY = threading.Event()
# 急停（QQ 控制台 /急停）：只暂停业务（不采集入队/不判分/不聚合/不投放），
# **不断开 OneBot WS、不退出进程**——协议端会话保持在线，重启或恢复后能马上补采。
_PAUSED = threading.Event()
# 控制台 /重启：走正常收尾（落库、关面板）后再拉起一个新进程；协议端不动。
_RESTART = threading.Event()
_LOCK_FH = None
_SHOULD_EXIT = threading.Event()   # 置位后整个进程准备结束

# 连发聚合器：按 (群, 发送者) 的时间窗缓冲。cfg 用 getter 传进去，
# 这样面板改 gap_done / join_gap 之类的参数，下一轮 feed 就生效，不用重建对象。
AGG = sc_aggregate.Aggregator(lambda: _cfg)

# ---------------------------------------------------------------- 日志
_LOG_FILE = None


def _open_log(path: str) -> None:
    global _LOG_FILE
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _LOG_FILE = open(path, "a", encoding="utf-8")
    except Exception:
        _LOG_FILE = None


def log(msg: str) -> None:
    line = f"{datetime.now():%m-%d %H:%M:%S} {msg}"
    try:
        # pythonw 静默启动时 sys.stdout 为 None，print 会直接抛异常
        if sys.stdout is not None:
            print(line, flush=True)
    except Exception:  # noqa: BLE001
        pass
    if _LOG_FILE:
        try:
            _LOG_FILE.write(line + "\n")
            _LOG_FILE.flush()
        except Exception:
            pass
    try:
        sc_bus.emit_log(msg)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 配置
DEFAULTS = {
    "snowluma_ws": "ws://127.0.0.1:3001",
    "snowluma_token": "",
    "source_groups": [],
    "target_group": 0,
    "min_interval_minutes": 120,
    "score_threshold": 7,
    "daily_report_time": "23:00",
    "privacy": {"anonymize_sender": True, "strip_qq_number": True,
                "keep_raw_source_text": False},
    "max_publish_per_day": 8,
    "max_per_source_per_day": 2,
    "image_max_bytes": 8 * 1024 * 1024,
    "image_max_side": 1600,
    "retention_days": 90,
    "candidate_retention_days": 30,
    "db_path": "data/shicurator.db",
    "image_dir": "data/images",
    "log_file": "logs/shicurator.log",
    "dry_run": False,
    "categories": {
        "搞笑": {"enabled": True, "weight": 1.0, "min_score": 5},
        "离谱": {"enabled": True, "weight": 1.0, "min_score": 5},
        "见闻": {"enabled": True, "weight": 1.0, "min_score": 5},
        "知识": {"enabled": True, "weight": 1.0, "min_score": 5},
        "争议": {"enabled": True, "weight": 0.0, "min_score": 6},
        "日常": {"enabled": True, "weight": 0.0, "min_score": 6},
        # 【三次元图】不要转发太多
        "三次元图": {"enabled": True,  "weight": 0.4, "min_score": 7},  # 权重降低（少发），门槛拉高（必须7分以上极其好看才发）
        # 【二次元图】适当发
        "二次元图": {"enabled": True,  "weight": 1.0, "min_score": 7} , # 权重正常，门槛适中（精致就能发）,
        "广告": {"enabled": False},
        "色情": {"enabled": False},
        "暴力": {"enabled": False},
        "血腥": {"enabled": False},
        "政治": {"enabled": False},
        "敏感": {"enabled": False},
        "_default": {"enabled": False, "weight": 0.0, "min_score": 6},
        "表情包": {"enabled": False},  # 【新增】封杀纯表情包
        
    },
}


def parse_groups(value) -> list[int]:
    """容忍多种写法：单个数字 / YAML 列表 / "1,2,3" / 中文逗号 / 顿号 / 空格。"""
    if value is None:
        return []
    if isinstance(value, (int, float)):
        return [int(value)]
    if isinstance(value, str):
        parts = re.split(r"[,，;；、\s]+", value.strip())
        return [int(p) for p in parts if p.strip().isdigit()]
    out = []
    for item in value:
        s = str(item).strip()
        if s.isdigit():
            out.append(int(s))
    return out


def parse_targets(value, legacy=None) -> list[dict]:
    """支持：123456789 / "group:123456789" / "private:100001" / 列表混合。"""
    out, seen = [], set()

    def add(kind, tid):
        key = (kind, int(tid))
        if int(tid) and key not in seen:
            seen.add(key)
            out.append({"kind": kind, "id": int(tid)})

    if isinstance(value, (str, int)):
        # 单个字符串里可能写了 "群:1,私聊:2"，先按分隔符拆开
        value = (re.split(r"[,，;；、\s]+", value) if isinstance(value, str) else [value])
    for item in (value or []):
        s = str(item).strip()
        if not s:
            continue
        m = re.match(r"^(group|private|群|私聊)[:：]?(\d+)$", s)
        if m:
            add("group" if m.group(1) in ("group", "群") else "private", m.group(2))
        elif s.isdigit():
            add("group", s)
    if legacy:
        add("group", legacy)
    return out


def load_config() -> dict:
    """从 config.yaml 读 → 补默认值 → 转绝对路径 → 建目录。"""
    cfg = sc_config.load(CFG_PATH)
    for key in ("db_path", "image_dir", "log_file"):
        cfg[key] = os.path.join(ROOT, cfg[key]) if not os.path.isabs(cfg[key]) else cfg[key]
    os.makedirs(os.path.dirname(cfg["db_path"]), exist_ok=True)
    os.makedirs(cfg["image_dir"], exist_ok=True)
    for _n in cfg.pop("_legacy_notes", []) or []:
        try:
            log(f"[config] 旧配置提示：{_n}")
        except Exception:  # noqa: BLE001
            print(f"[config] 旧配置提示：{_n}")
    if not cfg["snowluma_token"]:
        # 显式把 cfg 传进去：这时候 _cfg 还没赋值，靠全局会读到空配置
        cfg["snowluma_token"] = discover_ws_token(cfg.get("snowluma_ws") or "", cfg)
    return _derive(cfg)


def _derive(cfg: dict) -> dict:
    """派生出代码里到处在用的快捷键。"""
    cfg["target_groups"] = [t["id"] for t in (cfg.get("targets") or []) if t["kind"] == "group"]
    cfg["target_privates"] = [t["id"] for t in (cfg.get("targets") or []) if t["kind"] == "private"]
    if cfg["target_groups"]:
        cfg["target_group"] = cfg["target_groups"][0]
    return cfg


def _abs_paths(cfg: dict) -> dict:
    for key in ("db_path", "image_dir", "log_file"):
        val = cfg.get(key) or ""
        if val and not os.path.isabs(val):
            cfg[key] = os.path.join(ROOT, val)
    return cfg


RESTART_PATHS = {"snowluma_ws", "snowluma_token", "db_path", "image_dir", "log_file",
                 "panel.port", "score_workers"}


def _resweep_and_log() -> dict:
    """按当前门槛重算池子，并把结果写清楚。返回计数给调用方。"""
    try:
        r = regate_pool()
    except Exception as exc:  # noqa: BLE001
        log(f"[cfg] 门槛重判跳过：{exc}")
        return {}
    if r.get("revived"):
        log(f"[cfg] 门槛变化 → 重判，{r['revived']} 条从低分捞回待投"
            + (f"（{r['closed']} 条因分类关闭仍保留）" if r.get("closed") else "")
            + (f"；{r['skipped']} 条被每日补发上限挡住" if r.get("skipped") else ""))
    if r.get("demoted"):
        log(f"[cfg] 门槛提高 → {r['demoted']} 条待投不再够线，退回低分档（没有删）")
    if not r.get("revived") and r.get("stuck"):
        # 一条没捞回来，但门槛确实变了：说清楚是谁压着，别让人以为重判没跑
        who = "、".join(f"{c}（{n} 条）" for c, n in
                        sorted(r["stuck"].items(), key=lambda kv: -kv[1])[:4])
        log(f"[cfg] 门槛变化但没捞回：{who} 卡在分类自己的门槛上，"
            f"比及格线 {r['base']:g} 更严，不放宽分类门槛就不会动")
    return r


def apply_config(new_cfg: dict) -> dict:
    """
    热更新：原地 clear+update，别的地方持有的 _cfg 引用立刻看到新值。
    真正需要重启的只有连接/路径/线程数这几个，其余下一轮调度就生效。
    """
    new_cfg = _derive(_abs_paths(new_cfg))
    restart = []
    for path in RESTART_PATHS:
        if sc_config.get_path(_cfg, path) != sc_config.get_path(new_cfg, path):
            restart.append(path)
    gate_before = _gate_signature(_cfg)
    try:
        _changed = sc_config.diff_paths(_cfg, new_cfg)   # 给面板同步用（控制台改了哪些项）
    except Exception:  # noqa: BLE001
        _changed = []
    _old_rm = dict(((_cfg.get("review") or {}).get("modes") or {}))
    _old_rdef = str((_cfg.get("review") or {}).get("default_mode") or "card")
    _old_rsk = [str(x) for x in ((_cfg.get("review") or {}).get("sensitive_kinds") or [])]
    with _cfg_lock:
        _cfg.clear()
        _cfg.update(new_cfg)
        _flat = sc_config.flatten_values(new_cfg)
        _cats = new_cfg.get("categories") or {}
    # 任何入口（QQ 控制台 / 面板 / 热重载）改完配置都推一条，web 面板收到后重读这份新配置，
    # 不让页面上留着旧数据（第 10 条）。放在原地 clear+update 之后，保证别人拿到的是新值。
    try:
        _tp_doc, _tp_err = sc_config.parse_target_policy(new_cfg.get("target_policy") or "")
        sc_bus.emit("config", {"changed": _changed or [], "restart": sorted(restart),
                               "config": _flat, "categories": _cats,
                               "target_policies": _tp_doc,
                               "target_policy_errors": _tp_err})
    except Exception:  # noqa: BLE001
        pass
    try:
        os.makedirs(os.path.dirname(_cfg["db_path"]), exist_ok=True)
        os.makedirs(_cfg["image_dir"], exist_ok=True)
    except Exception:  # noqa: BLE001
        pass
    # 第 15 条：审核通知模式改动留痕（谁/何时/哪个类型/从什么改成什么）
    try:
        _new_rm = dict(((new_cfg.get("review") or {}).get("modes") or {}))
        _new_rdef = str((new_cfg.get("review") or {}).get("default_mode") or "card")
        _m_label = {"direct": "📋审核消息+原消息直发", "card": "📑审核消息+合并卡片",
                    "full": "📑审核消息+合并卡片",
                    "content": "📄只发原内容+原消息直发", "ping": "🔔仅消息提醒",
                    "silent": "🚫静默拦截",
                    "inherit": "跟随全局默认", "": "跟随全局默认"}
        _who = "面板/控制台配置保存"
        if _old_rdef != _new_rdef:
            log(f"[review] {_who} {now_str()} 修改 审核通知默认模式："
                f"{_m_label.get(_old_rdef, _old_rdef)} → {_m_label.get(_new_rdef, _new_rdef)}")
        for _k in sorted(set(_old_rm) | set(_new_rm)):
            _ov, _nv = str(_old_rm.get(_k) or "inherit"), str(_new_rm.get(_k) or "inherit")
            if _ov != _nv:
                log(f"[review] {_who} {now_str()} 修改 审核通知模式·{_k}："
                    f"{_m_label.get(_ov, _ov)} → {_m_label.get(_nv, _nv)}")
        _new_rsk = [str(x) for x in ((new_cfg.get("review") or {}).get("sensitive_kinds") or [])]
        if set(_old_rsk) != set(_new_rsk):
            _added = [x for x in _new_rsk if x not in _old_rsk]
            _removed = [x for x in _old_rsk if x not in _new_rsk]
            log(f"[review] {_who} {now_str()} 修改 可进审核群敏感细分："
                + ("新增 " + "、".join(_added) + " " if _added else "")
                + ("移除 " + "、".join(_removed) + " " if _removed else "")
                + f"（现为：{'、'.join(_new_rsk) or '无'}）")
    except Exception:  # noqa: BLE001
        pass
    # 面板日志环容量：改了要立刻生效，不然「省内存」这个参数等于没写
    try:
        sc_bus.set_log_capacity(int((_cfg.get("panel") or {}).get("max_log_lines", 800) or 800))
    except Exception:  # noqa: BLE001
        pass
    # 门槛一变，池子里每条「够不够线」的结论就都过期了。这里立刻重判一次，
    # 把够线的旧条目从 rejected_low 捞回来——不然用户把门槛从 6 调到 5，
    # 面板上一条都不动，会以为配置根本没用。
    regated = None
    rw = new_cfg.get("resweep") or {}
    if gate_before != _gate_signature(new_cfg) and bool(rw.get("enabled", True)):
        delay = max(0, int(rw.get("auto_delay_seconds", 3) or 0))
        if delay <= 0:
            regated = _resweep_and_log()
        else:
            # 保存配置是同步请求，重算可能扫几千行，不该卡住面板。
            # 延迟几秒再跑，顺便让 config.yaml 写完（以前偶发读到写了一半的文件）。
            def _later():
                time.sleep(delay)
                try:
                    _resweep_and_log()
                except Exception:  # noqa: BLE001
                    pass
            threading.Thread(target=_later, name="resweep", daemon=True).start()
    return {"applied": True, "restart": sorted(restart),
            "regated": {k: regated[k] for k in
                        ("checked", "revived", "closed", "stuck", "base", "demoted",
                         "budget", "skipped")
                        if k in regated}
            if regated else None}


def reload_from_disk() -> dict:
    cfg = load_config()
    result = apply_config(cfg)
    return {**result, "restart": []}   # 从磁盘重读时，连接参数由用户自己负责


def hot_reload_loop() -> None:
    """外部手改 config.yaml 也能被感知：每 5 秒看一眼 mtime。"""
    last = os.path.getmtime(CFG_PATH) if os.path.exists(CFG_PATH) else 0
    while True:
        time.sleep(5)
        try:
            if not os.path.exists(CFG_PATH):
                continue
            mtime = os.path.getmtime(CFG_PATH)
            if mtime - last > 0.5:
                last = mtime
                cfg = load_config()
                if cfg != _cfg:
                    apply_config(cfg)
                    log("[cfg] 检测到 config.yaml 变更，已热更新")
        except Exception as exc:  # noqa: BLE001
            log(f"[cfg] 自动重载失败：{exc}")



def _snowluma_dirs(cfg: dict | None = None) -> list:
    """可能装着协议端的目录，按可信度排序。

    以前这里写死一个固定安装路径 —— 换个安装位置就静默失效，
    面板上还照样写着"会自动去找"，等于骗人。现在：
      1. 配置里点名的（snowluma_dirs）
      2. 环境变量 SNOWLUMA_HOME / SNOWLUMA_DIR
      3. 各盘根目录 + 用户目录下的常见叫法
    只保留真实存在的目录，并在面板上把"搜过哪儿"列出来。
    """
    cfg = _cfg if cfg is None else cfg
    cands: list = []
    named = [str(d).strip() for d in (cfg.get("snowluma_dirs") or []) if str(d).strip()]
    for d in named:
        cands.append(d)
    # 用户点名了目录就只搜他给的，不到处乱猜（他比程序清楚装在哪）
    if named:
        out, seen = [], set()
        for d in cands:
            key = os.path.normcase(os.path.abspath(d))
            if key in seen or not os.path.isdir(d):
                continue
            seen.add(key)
            out.append(os.path.abspath(d))
        return out
    for env in ("SNOWLUMA_HOME", "SNOWLUMA_DIR"):
        v = os.environ.get(env)
        if v:
            cands.append(v)
    home = os.path.expanduser("~")
    bases = [home, os.path.join(home, "Desktop"), os.path.join(home, "Downloads"),
             os.environ.get("LOCALAPPDATA") or "", os.environ.get("APPDATA") or "",
             os.environ.get("ProgramFiles") or ""]
    names = ("SnowLuma", "snowluma", "SnowLuma-win", "SnowLumaWin")
    for base in bases:
        if not base:
            continue
        for n in names:
            cands.append(os.path.join(base, n))
    # 这里是代价最大的一步：只看盘根下一层，不做全盘 find
    for drive in "CDEFGH":
        root = f"{drive}:\\"
        if not os.path.isdir(root):
            continue
        for n in names:
            cands.append(os.path.join(root, n))
        for sub in ("Ai", "ai", "Tools", "tools", "Program", "soft"):
            subdir = os.path.join(root, sub)
            if os.path.isdir(subdir):
                try:
                    for child in os.listdir(subdir):
                        if "snowluma" in child.lower():
                            cands.append(os.path.join(subdir, child))
                except OSError:
                    pass
    out, seen = [], set()
    for d in cands:
        key = os.path.normcase(os.path.abspath(d))
        if key in seen or not os.path.isdir(d):
            continue
        seen.add(key)
        out.append(os.path.abspath(d))
    return out


def _onebot_profiles(dirs: list) -> list:
    """在候选目录（含 config 子目录）里找 onebot*.json。"""
    found, seen = [], set()
    for d in dirs:
        for sub in (d, os.path.join(d, "config"), os.path.join(d, "data")):
            if not os.path.isdir(sub):
                continue
            try:
                names = os.listdir(sub)
            except OSError:
                continue
            for name in names:
                low = name.lower()
                if not (low.startswith("onebot") and low.endswith(".json")):
                    continue
                p = os.path.join(sub, name)
                if os.path.normcase(p) in seen:
                    continue
                seen.add(os.path.normcase(p))
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:  # noqa: BLE001
                    continue
                found.append({"path": p, "data": data})
    return found


def _ws_port_of(url: str) -> int:
    m = re.search(r":(\d{2,5})(?:/|$)", str(url or ""))
    return int(m.group(1)) if m else 0


def probe_ws_token(ws_url: str = "", cfg: dict | None = None) -> dict:
    """完整探测：搜了哪些目录、找到哪些 onebot 配置、按端口匹配到哪一份、token 是什么。

    面板上点一下就能看到全过程，不用再猜"它到底找没找"。
    """
    cfg = _cfg if cfg is None else cfg
    ws_url = ws_url or str(cfg.get("snowluma_ws") or "")
    want = _ws_port_of(ws_url)
    dirs = _snowluma_dirs(cfg)
    profiles = _onebot_profiles(dirs)
    out = {"ws_url": ws_url, "want_port": want, "searched": dirs,
           "profiles": [], "token": "", "matched": "", "port_ok": False, "reason": ""}
    best = None
    for p in profiles:
        nets = p["data"].get("networks") or {}
        servers = []
        for key in ("wsServers", "httpServers"):
            for s in (nets.get(key) or []):
                if not isinstance(s, dict):
                    continue
                servers.append({"port": int(s.get("port") or 0),
                                "token": str(s.get("accessToken") or "")})
        out["profiles"].append({
            "path": p["path"],
            "nickname": str(p["data"].get("nickname") or ""),
            "servers": [{"port": s["port"], "has_token": bool(s["token"]),
                         "token_len": len(s["token"])} for s in servers],
        })
        for s in servers:
            if not s["token"]:
                continue
            score = 2 if (want and s["port"] == want) else 1
            if best is None or score > best[0]:
                best = (score, s["token"], p["path"], s["port"] == want)
    if best:
        out["token"], out["matched"], out["port_ok"] = best[1], best[2], best[3]
    if not dirs:
        out["reason"] = "没找到任何 SnowLuma 目录（配置里加 snowluma_dirs，或设环境变量 SNOWLUMA_HOME）"
    elif not profiles:
        out["reason"] = f"找到 {len(dirs)} 个目录，但里面没有 onebot*.json"
    elif not out["token"]:
        out["reason"] = f"读到 {len(profiles)} 份 onebot 配置，但都没有 accessToken（协议端可能没开校验）"
    elif not out["port_ok"]:
        out["reason"] = (f"token 来自 {out['matched']}，但端口和 {ws_url} 对不上，"
                         f"可能不是同一份 profile")
    return out


def discover_ws_token(ws_url: str = "", cfg: dict | None = None) -> str:
    """兼容老调用：只要能拿到 token 就返回字符串，细节走 probe_ws_token。"""
    try:
        r = probe_ws_token(ws_url, cfg)
    except Exception as exc:  # noqa: BLE001
        log(f"[cfg] 自动读取 token 失败: {exc}")
        return ""
    if r.get("token"):
        log(f"[cfg] 自动读取 WS token（{os.path.basename(r['matched'])}，"
            f"端口 {'匹配' if r['port_ok'] else '未匹配'}）")
    elif r.get("reason"):
        log(f"[cfg] 没读到 WS token：{r['reason']}")
    return str(r.get("token") or "")



# ---------------------------------------------------------------- 数据库
@contextlib.contextmanager
def db():
    """开一个连接，出块自动提交并**关闭**。

    以前这里直接 return 一个 Connection，靠 `with conn` 的**事务**语义提交，
    但连接本身要等 GC 才关。56 处调用全靠引用计数兜着，平时看不出问题，
    在 Windows 上表现为 db 文件被占住——删不掉、备份拷不走、
    临时目录清理报 WinError 32。改成显式关闭，语义不变（照旧提交）。
    """
    conn = sqlite3.connect(_cfg["db_path"], timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        # journal_mode 已是 WAL 就不要再设一遍：切换模式需要短暂独占，
        # 别的连接正写着时会直接报 locked（2026-12-20 database is locked 修复之一）。
        if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=20000")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:  # noqa: BLE001
        pass
    try:
        yield conn
        # 提交带退避重试：并发写偶发 locked 时自己缓一下，别直接把业务炸了
        for _i in range(4):
            try:
                conn.commit()
                break
            except sqlite3.OperationalError as _exc:
                if "locked" not in str(_exc).lower() or _i == 3:
                    raise
                time.sleep(0.4 * (_i + 1))
    except BaseException:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_group INTEGER, message_type TEXT, content_text TEXT,
  image_path TEXT, image_paths TEXT, video_urls TEXT, forward_summary TEXT, msg_hash TEXT UNIQUE,
  source_msg_id INTEGER, sender_uin INTEGER, sender_name TEXT,
  status TEXT DEFAULT 'new', created_at TEXT, card_json TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS candidate_pool (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  raw_message_id INTEGER, category TEXT, score INTEGER, reason TEXT, roast TEXT,
  source_group INTEGER, status TEXT DEFAULT 'pending',
  sent_message_id INTEGER, sent_ids TEXT, batch_hold_at TEXT, published_at TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  candidate_id INTEGER, feedback_type TEXT, user_id INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS source_credit (
  group_id INTEGER PRIMARY KEY, credit_score INTEGER DEFAULT 0,
  total_published INTEGER DEFAULT 0, total_positive INTEGER DEFAULT 0,
  total_negative INTEGER DEFAULT 0, updated_at TEXT);
CREATE TABLE IF NOT EXISTS api_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_type TEXT,
  prompt_tokens INTEGER, completion_tokens INTEGER,
  cache_hit_tokens INTEGER, cache_miss_tokens INTEGER,
  phase TEXT, created_at TEXT, provider TEXT DEFAULT '', billing TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS seen_messages (
  msg_hash TEXT PRIMARY KEY, created_at TEXT);
CREATE TABLE IF NOT EXISTS self_sent_text (
  hash TEXT PRIMARY KEY, created_at TEXT, kind TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS image_hashes (
  dhash TEXT PRIMARY KEY, created_at TEXT, dh16 TEXT DEFAULT '', dh16s TEXT DEFAULT '',
  md5 TEXT DEFAULT '', ocr_text TEXT);
CREATE TABLE IF NOT EXISTS target_index (
  hash TEXT, target TEXT DEFAULT '', kind TEXT, preview TEXT, msg_id INTEGER,
  dhash TEXT, created_at TEXT, dh16 TEXT DEFAULT '', dh16s TEXT DEFAULT '',
  md5 TEXT DEFAULT '', ocr_text TEXT, category TEXT DEFAULT '', body_text TEXT,
  PRIMARY KEY (hash, target));
CREATE TABLE IF NOT EXISTS review_msg_map (
  msg_id INTEGER PRIMARY KEY, cid INTEGER, created_at TEXT, role TEXT DEFAULT 'review');
CREATE TABLE IF NOT EXISTS maintenance_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, reason TEXT,
  detail TEXT, threshold TEXT, removed INTEGER DEFAULT 0,
  rows_after INTEGER DEFAULT 0, range_from TEXT DEFAULT '', range_to TEXT DEFAULT '',
  ms INTEGER DEFAULT 0);
"""


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
        rcols = {r["name"] for r in conn.execute("PRAGMA table_info(raw_messages)")}
        if "image_paths" not in rcols:
            conn.execute("ALTER TABLE raw_messages ADD COLUMN image_paths TEXT")
        if "video_urls" not in rcols:
            conn.execute("ALTER TABLE raw_messages ADD COLUMN video_urls TEXT")
        if "source_msg_id" not in rcols:
            conn.execute("ALTER TABLE raw_messages ADD COLUMN source_msg_id INTEGER")
        if "forward_nodes" not in rcols:
            conn.execute("ALTER TABLE raw_messages ADD COLUMN forward_nodes TEXT")
        # 面板要能「定位消息源」：群号 + 昵称 + 消息 ID，三者缺一就只能靠猜。
        # 这两个字段只落在本机库里给面板看，永远不进转发正文（正文走 anonymize）。
        if "sender_uin" not in rcols:
            conn.execute("ALTER TABLE raw_messages ADD COLUMN sender_uin INTEGER")
        if "sender_name" not in rcols:
            conn.execute("ALTER TABLE raw_messages ADD COLUMN sender_name TEXT")
        # 2026-12-15：单条消息内图文混排的原始顺序（[text/img] 序列 JSON）。
        # 旧数据没有这一列 → 转发时退回「文字在前、图片在后」的老顺序。
        if "seg_order" not in rcols:
            conn.execute("ALTER TABLE raw_messages ADD COLUMN seg_order TEXT")
        if "card_json" not in rcols:
            # 2026-12-21 第 8 条：链接/小程序分享卡片（B站/小黑盒/贴吧…）原始 json 段。
            # 存下来才能在投放时原样以「分享卡片」形式发出，而不是只剩一行标题链接。
            conn.execute("ALTER TABLE raw_messages ADD COLUMN card_json TEXT DEFAULT ''")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(candidate_pool)")}
        # 同一条消息拆出来的多个候选（九图拆组）用同一个 story_key，
        # 投放端靠它判断「这条史是不是还缺几张没判完」——不许先发一半。
        if "story_key" not in cols:
            conn.execute("ALTER TABLE candidate_pool ADD COLUMN story_key TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cand_story ON candidate_pool(story_key)")
        if "sent_message_id" not in cols:
            conn.execute("ALTER TABLE candidate_pool ADD COLUMN sent_message_id INTEGER")
        if "sent_ids" not in cols:
            conn.execute("ALTER TABLE candidate_pool ADD COLUMN sent_ids TEXT")
        if "batch_hold_at" not in cols:
            conn.execute("ALTER TABLE candidate_pool ADD COLUMN batch_hold_at TEXT")
        # ---- v3：打分 / 侦察兵 / 峰谷路由 ----
        for name, decl in (
            ("share", "REAL"), ("freshness", "REAL"), ("info_gain", "REAL"), ("delight", "REAL"),
            ("keywords", "TEXT"), ("ocr_text", "TEXT"), ("route", "TEXT"), ("engine", "TEXT"),
            ("token_saved", "INTEGER DEFAULT 0"), ("defer_reason", "TEXT"), ("defer_until", "TEXT"),
        ):
            if name not in cols:
                conn.execute(f"ALTER TABLE candidate_pool ADD COLUMN {name} {decl}")
        # ---- 二维判定：哪一类 · 什么地位 · 是不是虚构 · 因哪条被拦 ----
        for name, decl in (
            ("sensitive_kind", "TEXT"), ("safety_role", "TEXT"),
            ("fictional", "INTEGER DEFAULT 0"), ("block_reason", "TEXT"),
            # 判分旁证（连发条数 / 影视截图 / 纯文字档位），JSON 一列装下
            ("extra", "TEXT"),
            # 副标签：这条内容同时具备的其他分类（逗号分隔）。
            # 只在挑投放名义时用，不参与打分——分数只有一个。
            ("tags", "TEXT"),
            # 中转群那几条消息的 message_id（JSON 数组）与批次号。
            # 记这个的唯一理由：从「只发中转」切回「直发目标群」时，能把这些
            # 已经躺在上面的消息**原样合并成一张卡**转出去，而不是重发一遍——
            # 重发会在中转群留下一模一样的第二份，而且每条各成一张卡，看不出是一批。
            ("staging_msg_ids", "TEXT"),
            ("staging_batch", "TEXT"),
            # 中转待审的过期时间（staged 超时自动处理）
            ("staged_until", "TEXT"),
        ):
            if name not in cols:
                conn.execute(f"ALTER TABLE candidate_pool ADD COLUMN {name} {decl}")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS image_texts (
              hash TEXT PRIMARY KEY, preview TEXT, created_at TEXT);
            -- 聚合缓冲落库：进程被强杀时，还没攒够的那一梭子消息不至于凭空消失。
            -- 重启后 restore() 会把它们提前到「已静默够久」，第一轮 tick 就交出去处理。
            CREATE TABLE IF NOT EXISTS agg_buffer (
              key TEXT PRIMARY KEY, grp INTEGER, sender INTEGER, mode TEXT,
              first_ts REAL, last_ts REAL, evts TEXT, context TEXT, updated_at TEXT);
            -- 同图复用：同一张图判过一次分类，下次不再把图传给云端（省视觉 token）。
            CREATE TABLE IF NOT EXISTS image_judge (
              dhash TEXT PRIMARY KEY, category TEXT, created_at TEXT);
            -- 补发配额：按天记「已经捞回多少条」，防止一次放开门槛把积压全倒出去。
            CREATE TABLE IF NOT EXISTS resweep_day (
              day TEXT PRIMARY KEY, promoted INTEGER DEFAULT 0);
            -- 启动补采的水位线：每个源群「上次已经翻到哪一秒」。
            -- 没有它，每次重启都会把同一段历史重翻一遍——翻回来还要重新下图片，
            -- 群里稍微活跃一点，重启一次就是几十次无谓下载。
            CREATE TABLE IF NOT EXISTS backfill_state (
              group_id INTEGER PRIMARY KEY, last_ts REAL, updated_at TEXT);
            CREATE INDEX IF NOT EXISTS idx_cand_status ON candidate_pool(status);
            CREATE INDEX IF NOT EXISTS idx_cand_created ON candidate_pool(created_at);
            -- 审核群推送消息 id → 候选条目号：群里直接引用那条推送回 /发 /撤 /丢，
            -- 不用再手打编号（2026-12-19）。
            CREATE TABLE IF NOT EXISTS review_msg_map (
              msg_id INTEGER PRIMARY KEY, cid INTEGER, created_at TEXT,
              role TEXT DEFAULT 'review');
            CREATE INDEX IF NOT EXISTS idx_rmm_cid ON review_msg_map(cid);
            -- 类间轮转要按分类查待发和上次发出；没有这个索引，分类一多就是全表扫。
            CREATE INDEX IF NOT EXISTS idx_cand_cat ON candidate_pool(status, category);
            -- 去重哈希仓（2026-12-16 第 8 条）：目标群发过的「非表情包图片（含图内文字）」
            -- 和「超过 dedupe_store_text_min 字的文字」的哈希，保留 dedupe_store_days 天。
            -- hash = 'i:'+dHash / 't:'+归一化文字hash；图片近似查重走 4 段 16bit 分桶
            -- （汉明距离 ≤5 时必有一段完全相同），查一张图只碰 4 个索引，不扫全表。
            CREATE TABLE IF NOT EXISTS dedupe_store (
              hash TEXT NOT NULL, kind TEXT, dh TEXT,
              b0 TEXT, b1 TEXT, b2 TEXT, b3 TEXT,
              target TEXT DEFAULT '' NOT NULL, preview TEXT, created_at TEXT,
              category TEXT DEFAULT '', body_text TEXT,
              PRIMARY KEY (hash, target));
            CREATE INDEX IF NOT EXISTS idx_ds_created ON dedupe_store(created_at);
            CREATE INDEX IF NOT EXISTS idx_ds_kind ON dedupe_store(kind, created_at);
            CREATE INDEX IF NOT EXISTS idx_ds_b0 ON dedupe_store(b0);
            CREATE INDEX IF NOT EXISTS idx_ds_b1 ON dedupe_store(b1);
            CREATE INDEX IF NOT EXISTS idx_ds_b2 ON dedupe_store(b2);
            CREATE INDEX IF NOT EXISTS idx_ds_b3 ON dedupe_store(b3);
            -- 永久去重仓的图片分桶索引表（2026-12-20）：16x16 dHash 每 4 个 hex（16bit）
            -- 一段、共 16 段；汉明距离 ≤14 时至少有两段完全相同，所以查 16 个桶就能
            -- 拿全候选，不用把整表 img 行（旧实现 LIMIT 5000）全捞进内存。
            CREATE TABLE IF NOT EXISTS dedupe_b16 (
              band TEXT NOT NULL, key TEXT NOT NULL, target TEXT DEFAULT '' NOT NULL,
              PRIMARY KEY (band, key, target));
            -- 待投指纹表（2026-12-27 去重补丁）：候选一落库（pending/deferred）就写指纹，
            -- 让「还在待投/待中转里的两条」也能互相比对（以前 dedupe_store 只在发布时写，
            -- 两条几乎一样的文字同时待投谁也不认识谁）。状态过滤靠 JOIN candidate_pool：
            -- 发布/隔离/撤回后这些行自动失效，每日清理顺带删掉。
            CREATE TABLE IF NOT EXISTS pending_fp (
              cid INTEGER NOT NULL,
              kind TEXT NOT NULL,              -- 'txt'（正文/图内文字）| 'img'（图片指纹）
              h TEXT NOT NULL DEFAULT '',      -- txt: norm_hash(text)；img: md5/dh16/dh8
              text TEXT DEFAULT '',            -- 文字原文（比对时再归一化）
              md5 TEXT DEFAULT '', dh16 TEXT DEFAULT '',
              dh16s TEXT DEFAULT '', dh8 TEXT DEFAULT '',
              ocr_norm TEXT,                   -- img 行：图内文字归一化（NULL = 不知道）
              created_at TEXT, category TEXT DEFAULT '',
              PRIMARY KEY (cid, kind, h));
        """)
        # 2026-12-19 第 13 条：去重仓要按目标群区分（交叉群去重），主键从 hash 改成 (hash,target)。
        # 老库只有 hash 主键，这里原地重建一次；老数据 target 都是空串，保留为 ''
        _dscols = [dict(r) for r in conn.execute("PRAGMA table_info(dedupe_store)").fetchall()]
        if [c["name"] for c in _dscols if c["pk"]] == ["hash"]:
            conn.executescript("""
                ALTER TABLE dedupe_store RENAME TO dedupe_store_old;
                CREATE TABLE dedupe_store (
                  hash TEXT NOT NULL, kind TEXT, dh TEXT,
                  b0 TEXT, b1 TEXT, b2 TEXT, b3 TEXT,
                  target TEXT DEFAULT '' NOT NULL, preview TEXT, created_at TEXT,
                  category TEXT DEFAULT '', body_text TEXT,
                  PRIMARY KEY (hash, target));
                INSERT OR IGNORE INTO dedupe_store
                  (hash,kind,dh,b0,b1,b2,b3,target,preview,created_at)
                  SELECT hash,kind,dh,b0,b1,b2,b3,COALESCE(target,''),preview,created_at
                  FROM dedupe_store_old;
                DROP TABLE dedupe_store_old;
                CREATE INDEX IF NOT EXISTS idx_ds_created ON dedupe_store(created_at);
                CREATE INDEX IF NOT EXISTS idx_ds_kind ON dedupe_store(kind, created_at);
                CREATE INDEX IF NOT EXISTS idx_ds_b0 ON dedupe_store(b0);
                CREATE INDEX IF NOT EXISTS idx_ds_b1 ON dedupe_store(b1);
                CREATE INDEX IF NOT EXISTS idx_ds_b2 ON dedupe_store(b2);
                CREATE INDEX IF NOT EXISTS idx_ds_b3 ON dedupe_store(b3);
            """)
        # 2026-12-20：去重仓加 16x16 dHash / 透明双底 / md5 / 图内文字（OCR）列；
        # 老行这些列是空/NULL，命中时自动退回旧的 8x8 口径。
        _ds_have = {r["name"] for r in conn.execute("PRAGMA table_info(dedupe_store)")}
        for _c, _def in (("md5", "TEXT DEFAULT ''"), ("dh16", "TEXT DEFAULT ''"),
                         ("dh16s", "TEXT DEFAULT ''"), ("ocr_text", "TEXT"),
                         # 2026-12-20 分类去重：记分类（默认二次元图严格、其余任一相似即去重）
                         # + 完整正文（预览只留 60 字，宽松文字相似比对需要全文）。
                         ("category", "TEXT DEFAULT ''"), ("body_text", "TEXT")):
            if _c not in _ds_have:
                conn.execute(f"ALTER TABLE dedupe_store ADD COLUMN {_c} {_def}")
        for _tbl in ("target_index", "image_hashes"):
            _have = {r["name"] for r in conn.execute(f"PRAGMA table_info({_tbl})")}
            for _c, _def in (("category", "TEXT DEFAULT ''"), ("body_text", "TEXT")):
                if _c not in _have:
                    conn.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_c} {_def}")
        # 永久去重仓的查询索引（放在列补齐之后建：极老库刚补完 md5，索引才建得出来）。
        #   · b16 桶表按 (target, band) 查候选；
        #   · md5 精确同文件快路径；
        #   · 文字模糊比对按 (target, kind, created_at) 只取最近 N 条，不再全表扫。
        for _sql in (
            "CREATE INDEX IF NOT EXISTS idx_b16_band ON dedupe_b16(target, band)",
            "CREATE INDEX IF NOT EXISTS idx_b16_key ON dedupe_b16(key, target)",
            "CREATE INDEX IF NOT EXISTS idx_ds_md5 ON dedupe_store(md5)",
            "CREATE INDEX IF NOT EXISTS idx_ds_target_kind_created ON dedupe_store(target, kind, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_ds_target_created ON dedupe_store(target, created_at)",
        ):
            conn.execute(_sql)
        # 老库把已有 img 行补进 b16 桶表（只补缺口；已补过时这条查询走 idx_b16_key，很快）。
        try:
            _dedupe_b16_backfill(conn)
        except Exception as _exc:  # noqa: BLE001
            log(f"[dedupe] b16 分桶回填失败（下次启动再试）：{_exc}")
        # ---- v4：分数保留一位小数 ----
        # 以前本地链是 int(round())：4.5 被银行家舍入成 4，正好卡在门槛上（floor=4.5）
        # 却判不过；4.4 变成 4，面板写「差 1.0 分」而实际只差 0.6。
        # share 列一直是精确值，本地判过的行直接回填即可；送过云端的行是云端给的
        # 整数分，比分更权威，不动。
        if conn.execute("PRAGMA user_version").fetchone()[0] < 4:
            try:
                conn.execute(
                    "UPDATE candidate_pool SET score = ROUND(share, 1) "
                    "WHERE share > 0 AND route IN ('local','defer','reject_low','reject_dead') "
                    "AND ABS(COALESCE(score,0) - ROUND(share,1)) > 0.001")
            except Exception as exc:  # noqa: BLE001
                # 注意：下面不管成没成都会把 user_version 推到 4，也就是**不重试**。
                # 所以这里必须留痕，否则「分数为什么一直停在旧精度」无从查起。
                log(f"[migrate] v4 分数回填失败（user_version 仍会推到 4，不再重试）：{exc}")
            conn.execute("PRAGMA user_version = 4")
        # ---- v5：分类改名（二次元美图 → 二次元图 / 三次元美图 → 三次元图）----
        # 库里还挂着老名字的行要一起改，否则面板上同一个分类会分成两行、
        # 攒批凑不齐、统计少一半。改名是幂等的，跑几次都一样。
        if conn.execute("PRAGMA user_version").fetchone()[0] < 5:
            for old, new in sc_config.CATEGORY_ALIAS.items():
                conn.execute("UPDATE candidate_pool SET category=? WHERE category=?", (new, old))
                conn.execute("UPDATE image_judge SET category=? WHERE category=?", (new, old))
                # tags 是逗号分隔的多值：按整词替换，别用 SQL 的 REPLACE 把
                # 「二次元美图合集」这种名字改坏。
                for row in conn.execute(
                        "SELECT id, tags FROM candidate_pool WHERE tags LIKE ?",
                        (f"%{old}%",)).fetchall():
                    parts = [t.strip() for t in (row["tags"] or "").split(",")]
                    fixed = [new if t == old else t for t in parts]
                    conn.execute("UPDATE candidate_pool SET tags=? WHERE id=?",
                                 (",".join(fixed), row["id"]))
            conn.execute("PRAGMA user_version = 5")
        tcols = {r["name"] for r in conn.execute("PRAGMA table_info(target_index)")}
        if tcols and "target" not in tcols:
            conn.executescript("""
                ALTER TABLE target_index RENAME TO target_index_old;
                CREATE TABLE target_index (hash TEXT, target TEXT DEFAULT '', kind TEXT,
                  preview TEXT, msg_id INTEGER, dhash TEXT, created_at TEXT,
                  PRIMARY KEY (hash, target));
                INSERT INTO target_index (hash,target,kind,preview,msg_id,dhash,created_at)
                  SELECT hash,'',kind,preview,msg_id,dhash,created_at FROM target_index_old;
                DROP TABLE target_index_old;
            """)
            log("[db] target_index 已升级为按目标分表")
        # 2026-12-20：图片去重升级为 16x16 dHash + 透明双底 + md5 + 图内文字（OCR）
        for _tbl, _cols in (
                ("target_index", (("dh16", "TEXT DEFAULT ''"), ("dh16s", "TEXT DEFAULT ''"),
                                  ("md5", "TEXT DEFAULT ''"), ("ocr_text", "TEXT"))),
                ("image_hashes", (("dh16", "TEXT DEFAULT ''"), ("dh16s", "TEXT DEFAULT ''"),
                                  ("md5", "TEXT DEFAULT ''"), ("ocr_text", "TEXT")))):
            _have = {r["name"] for r in conn.execute(f"PRAGMA table_info({_tbl})")}
            for _c, _def in _cols:
                if _c not in _have:
                    conn.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_c} {_def}")
        # 2026-12-26：审核群推送记 role，区分「审核消息」(review) 和「原内容」(content)：
        # 引用原内容 → 回该条的审核消息；引用审核消息 → 执行 /发 /丢 等指令。
        _rmm_cols = {r["name"] for r in conn.execute("PRAGMA table_info(review_msg_map)")}
        if _rmm_cols and "role" not in _rmm_cols:
            conn.execute("ALTER TABLE review_msg_map ADD COLUMN role TEXT DEFAULT 'review'")
        # 2026-12-17 第 6 条：每日拦截计数落盘（史报「今日拦截」四项），
        # 重启后还在；内存 metrics 一重启就归零，算不了整天的数。
        conn.execute("CREATE TABLE IF NOT EXISTS day_counters ("
                     "day TEXT, k TEXT, n INTEGER DEFAULT 0, PRIMARY KEY(day,k))")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(api_logs)")}
        if "phase" not in cols:
            conn.execute("ALTER TABLE api_logs ADD COLUMN phase TEXT")
        if "completion_chars" not in cols:
            conn.execute("ALTER TABLE api_logs ADD COLUMN completion_chars INTEGER DEFAULT 0")
        # 2026-12-21：记下这次调用的接口与计费档。谷时只对「真的按分时计价」的接口成立
        # （offpeak.providers_text 命中）；旧记录没有这两列，不能事后冒充谷时。
        if "provider" not in cols:
            conn.execute("ALTER TABLE api_logs ADD COLUMN provider TEXT DEFAULT ''")
        if "billing" not in cols:
            conn.execute("ALTER TABLE api_logs ADD COLUMN billing TEXT DEFAULT ''")
        # 单价估算废了：cost_cny 这一列不再写入也不再读取。留着会让后来的人以为
        # 面板上那个「花了多少钱」是从这儿来的，所以直接删掉（SQLite 3.35+）。
        if "cost_cny" in cols:
            try:
                conn.execute("ALTER TABLE api_logs DROP COLUMN cost_cny")
                log("[db] api_logs.cost_cny 已删除（不再按单价估算花费）")
            except Exception as exc:  # noqa: BLE001
                log(f"[db] 删 cost_cny 失败（不影响使用）：{exc}")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 聚合落库
# 聚合器不 import 本模块（避免循环依赖），能力从这里注入进去。
def _agg_save(key, buf: dict) -> None:
    try:
        with db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO agg_buffer (key,grp,sender,mode,first_ts,last_ts,evts,context,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (str(key), int(buf.get("group") or 0), int(buf.get("sender") or 0),
                 str(buf.get("mode") or ""), float(buf.get("first_ts") or 0),
                 float(buf.get("last_ts") or 0),
                 json.dumps(buf.get("evts") or [], ensure_ascii=False),
                 json.dumps(buf.get("context") or [], ensure_ascii=False), now_str()))
    except Exception:  # noqa: BLE001
        pass      # 落库失败不能影响采集，缓冲还在内存里


def _agg_load() -> list:
    try:
        with db() as conn:
            rows = conn.execute("SELECT * FROM agg_buffer").fetchall()
        out = []
        for r in rows:
            out.append({"key": r["key"], "group": r["grp"], "sender": r["sender"],
                        "mode": r["mode"], "first_ts": r["first_ts"], "last_ts": r["last_ts"],
                        "evts": json.loads(r["evts"] or "[]"),
                        "context": json.loads(r["context"] or "[]")})
        return out
    except Exception:  # noqa: BLE001
        return []


def _agg_clear(key) -> None:
    try:
        with db() as conn:
            conn.execute("DELETE FROM agg_buffer WHERE key=?", (str(key),))
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 单实例锁
def acquire_single_instance():
    import msvcrt
    path = os.path.join(ROOT, "data", "shicurator.lock")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, "a+")
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    except OSError:
        fh.close()
        return None


# ---------------------------------------------------------------- 自己发出去的内容（防回流）
# 2026-12-27 用户反馈：群友把 Bot 在目标群/来源群的查真假引用回复、审核文案、转发卡再转发回源群，
# 会被当成新内容采集入队。这里记录 Bot 自己发出去过的一切文本指纹，入口遇到就跳过。
_SELF_SENT_ACTIONS = ("send_group_msg", "send_private_msg", "send_forward_msg", "send_msg")


def _self_text_key(text) -> str:
    """文本指纹：空白归一后取 sha1；太短的（如“收到”“哈哈”）不记，免得误伤正常短消息。"""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(t) < 16:
        return ""
    return hashlib.sha1(t.encode("utf-8")).hexdigest()


def _self_text_payload(action: str, params: dict) -> list:
    """从 OneBot 发送参数里取出所有文本段（普通消息、回复引用、合并转发节点都覆盖）。"""
    texts: list = []

    def walk(obj):
        if isinstance(obj, str):
            texts.append(obj)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)
        elif isinstance(obj, dict):
            tp = str(obj.get("type") or "")
            if tp == "text":
                d = obj.get("data") or {}
                if isinstance(d, dict) and d.get("text"):
                    texts.append(str(d["text"]))
            elif tp == "node":
                d = obj.get("data") or {}
                if isinstance(d, dict):
                    walk(d.get("content") or d.get("message") or "")
            elif tp in ("reply", "image", "face", "at"):
                return
            else:
                for k in ("message", "messages", "content"):
                    if k in obj:
                        walk(obj.get(k))

    p = params if isinstance(params, dict) else {}
    if action == "send_forward_msg":
        walk(p.get("messages") or p.get("message"))
    else:
        walk(p.get("message"))
    return [t for t in texts if str(t or "").strip()]


def _record_self_sent_texts(action: str, params: dict) -> None:
    """OneBot.call 发成功之后调用：把 Bot 自己发出的文本指纹记进 self_sent_text。"""
    if action not in _SELF_SENT_ACTIONS:
        return
    keys = set()
    for t in _self_text_payload(action, params):
        k = _self_text_key(t)
        if k:
            keys.add(k)
    if not keys:
        return
    try:
        with db() as conn:
            for k in keys:
                conn.execute("INSERT OR IGNORE INTO self_sent_text (hash,created_at,kind) VALUES (?,?,?)",
                             (k, now_str(), action))
    except Exception as exc:  # noqa: BLE001
        try:
            log(f"[self] 记录自己发出的文本指纹失败（不影响发送）：{exc}")
        except Exception:  # noqa: BLE001
            pass


def _is_self_output_text(text) -> bool:
    """这段文字是不是搬史 Bot 自己发出去过的内容（查真假引用回复、审核文案、转折卡片等）。

    两条判据：
      1. 我方的查真假落款（老消息没记过指纹也认得）：【AI 判断】/【AI 辟谣】/【查真假未完成】+（AI 判断，仅供参考）；
      2. 命中 OneBot.call 记下的 self_sent_text 文本指纹（空白归一后完全一致）；
         以及把整段拆成单行、去掉「群友N：」前缀后再比一次（转发卡会把发言人名挂前面）。
    """
    raw = str(text or "").strip()
    if not raw:
        return False
    if "（AI 判断，仅供参考）" in raw and any(
            x in raw for x in ("【AI 判断】", "【AI 辟谣】", "【查真假未完成】")):
        return True
    cands = [raw, re.sub(r"^群友\d+[：:]\s*", "", raw)]
    if "\n" in raw:
        for ln in raw.splitlines():
            ln = ln.strip()
            if ln:
                cands.append(ln)
                cands.append(re.sub(r"^群友\d+[：:]\s*", "", ln))
    keys = [k for k in (_self_text_key(x) for x in cands) if k]
    if not keys:
        return False
    try:
        with db() as conn:
            qs = ",".join("?" for _ in keys)
            row = conn.execute(f"SELECT 1 FROM self_sent_text WHERE hash IN ({qs}) LIMIT 1",
                               tuple(keys)).fetchone()
            return bool(row)
    except Exception:  # noqa: BLE001
        return False


def _fwd_nodes_all_self(fwd_nodes) -> bool:
    """合并记录节点是不是全部都是 Bot 自己发出去的内容。

    节点里带图片/视频/文件就不算（那是别人的内容，不能因为文字像就整条丢）；
    所有纯文字节点都命中 _is_self_output_text 才返回 True。
    """
    if not fwd_nodes:
        return False
    for nd in fwd_nodes:
        ct = ((nd or {}).get("data") or {}).get("content") or []
        segs = ct if isinstance(ct, list) else []
        if any(isinstance(sg, dict) and str(sg.get("type") or "") in ("image", "video", "file")
               for sg in segs):
            return False
        nt = seg_text(segs) if isinstance(ct, list) else str(ct or "")
        if not str(nt).strip() or not _is_self_output_text(nt):
            return False
    return True


# ---------------------------------------------------------------- OneBot
class OneBot:
    def __init__(self, url: str, token: str, on_event) -> None:
        self.url = url
        self.token = token
        self.on_event = on_event
        self.ws = None
        self.pending: dict[str, dict] = {}
        self.send_lock = threading.Lock()
        self.alive = False
        # 收到的消息先排队，由独立线程跑 on_event：绝不能阻塞 WS 接收线程。
        # WS 线程一阻塞，OB.call 等的回应就没人读（它正是由接收线程塞进 pending 的），
        # 只能干等到超时——2026-12-15 控制台在群里回一句就 20 秒超时、日志刷红就是它。
        self._evq: queue.Queue = queue.Queue()
        self._closed = False

    def stop(self) -> None:
        """主动断开且不再重连（优雅停止 / 紧急停止用）。

        以前没有这个方法：`_graceful_shutdown` 调 `OB.stop()` 一直抛 AttributeError 被
        吞掉，WS 只是靠进程退出被动断开，_run 还会继续重连刷日志。
        """
        self._closed = True
        self.alive = False
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:  # noqa: BLE001
            pass
        for slot in list(self.pending.values()):
            slot["event"].set()
        self.pending.clear()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="onebot").start()
        threading.Thread(target=self._dispatch, daemon=True, name="onebot-evt").start()

    def _dispatch(self) -> None:
        """事件消费线程：on_event 里可以放心同步调 OB.call（等 WS 线程读回执）。"""
        while True:
            evt = self._evq.get()
            try:
                self.on_event(evt)
            except Exception as exc:  # noqa: BLE001
                log(f"[ws] 事件处理异常: {exc}")

    def _url(self) -> str:
        if not self.token:
            return self.url
        sep = "&" if "?" in self.url else "?"
        return f"{self.url}{sep}access_token={self.token}"

    def _run(self) -> None:
        backoff = 3
        while not self._closed:
            try:
                log("[ws] 连接 SnowLuma ...")
                self.ws = websocket.create_connection(self._url(), timeout=15)
                self.ws.settimeout(45)
                self.alive = True
                backoff = 3
                log("[ws] 已连接")
                while True:
                    try:
                        raw = self.ws.recv()
                    except websocket.WebSocketTimeoutException:
                        self._gc_pending()
                        continue
                    if not raw:
                        raise ConnectionError("空帧")
                    evt = json.loads(raw)
                    echo = evt.get("echo")
                    if echo and echo in self.pending:
                        slot = self.pending.pop(echo)
                        slot["resp"] = evt
                        slot["event"].set()
                        continue
                    if evt.get("post_type"):
                        # 交给独立线程处理，接收线程继续读回执（见 __init__ 注释）
                        self._evq.put(evt)
            except Exception as exc:  # noqa: BLE001
                self.alive = False
                for slot in list(self.pending.values()):
                    slot["event"].set()
                self.pending.clear()
                if self._closed:
                    log(f"[ws] 已断开（主动关闭）: {exc}")
                    break
                log(f"[ws] 断开: {exc}；{backoff} 秒后重连")
                time.sleep(backoff)
                backoff = min(60, backoff * 2)

    def _gc_pending(self) -> None:
        global _last_echo_cleanup
        if time.time() - _last_echo_cleanup < 60:
            return
        _last_echo_cleanup = time.time()
        deadline = time.time() - 120
        for echo, slot in list(self.pending.items()):
            if slot.get("at", 0) < deadline:
                self.pending.pop(echo, None)

    def call(self, action: str, params: dict, timeout: float = 20.0):
        if not self.alive or self.ws is None:
            raise RuntimeError("WS 未连接")
        echo = uuid.uuid4().hex
        slot = {"event": threading.Event(), "resp": None, "at": time.time()}
        self.pending[echo] = slot
        payload = json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False)
        with self.send_lock:
            self.ws.send(payload)
        if not slot["event"].wait(timeout):
            self.pending.pop(echo, None)
            raise TimeoutError(f"{action} 超时")
        resp = slot["resp"] or {}
        if resp.get("status") == "failed":
            raise RuntimeError(f"{action} 失败: {resp.get('wording') or resp.get('retcode')}")
        _data = resp.get("data")
        if action in _SELF_SENT_ACTIONS:
            try:
                _record_self_sent_texts(action, params)
            except Exception:  # noqa: BLE001
                pass
        return _data
    # 【新增】获取群名称的方法
    def get_group_name(self, group_id: int) -> str:
        if group_id in _group_name_cache:
            return _group_name_cache[group_id]
        try:
            info = self.call("get_group_info", {"group_id": group_id}, timeout=5)
            name = (info or {}).get("group_name", "")
            if name:
                _group_name_cache[group_id] = name
                return name
        except Exception:
            pass
        return str(group_id) # 获取失败就退回显示数字


# ---------------------------------------------------------------- 文本处理
CQ_RE = re.compile(r"\[CQ:[^\]]+\]")


def _json_card_text(seg) -> str:
    """小程序 / 链接分享卡片的可读文字（标题 + 来源）。

    以前 json 段完全没人读：一张 bilibili 分享卡、一个商品链接、一条新闻推送，
    `seg_text` 返回空串、`download_images` 也没有图，于是整条被当成「空消息」
    **静默丢掉**——日志一行、候选一条都不会有。用户看到的现象就是
    「我发的消息老漏，日志里也没相关信息」（2026-11-29）。

    卡片里的 data 是嵌套的 JSON 字符串，结构各平台不一样：
    meta.detail_1/news/video/... 或者顶层 prompt/title/desc。这里按顺序摸，
    摸到第一个能读的就用。
    """
    d = seg.get("data") or {}
    raw = d.get("data") if isinstance(d.get("data"), str) else ""
    candidates = [raw] if raw else []
    try:
        candidates.append(json.dumps(d, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass
    for text in candidates:
        if not text:
            continue
        try:
            obj = json.loads(text)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(obj, dict):
            continue
        meta = obj.get("meta")
        if isinstance(meta, dict):
            for key in ("detail_1", "news", "video", "music", "detail", "app"):
                node = meta.get(key)
                if not isinstance(node, dict):
                    continue
                title = node.get("title") or node.get("desc")
                if title:
                    desc = node.get("desc") if node.get("desc") != title else ""
                    text = str(title)[:120] + (f"（{str(desc)[:60]}）" if desc else "")
                    # 2026-12-17：小程序卡片（B站视频分享等）的跳转链接在 qqdocurl/url 里。
                    # 以前只留标题，转发出去就只剩一行「哔哩哔哩（标题）」——卡片重建不了，
                    # 链接也跟着丢了。把真实链接拼在标题后面，转发时至少能点开原视频。
                    link = _card_link(node)
                    if link and link not in text:
                        text += " " + link
                    return text
        for key in ("prompt", "title", "desc"):
            if obj.get(key):
                text = str(obj[key])[:120]
                link = _card_link(obj)
                if link and link not in text:
                    text += " " + link
                return text
    return ""


def _card_link(node) -> str:
    """卡片节点里的跳转链接（http/https）；没有就空串。只认链接，不认封面图。"""
    if not isinstance(node, dict):
        return ""
    for key in ("qqdocurl", "jumpUrl", "jump_url", "docurl", "url", "mqqapi", "musicUrl"):
        v = node.get(key)
        if isinstance(v, str) and re.match(r"^https?://", v.strip()):
            return v.strip()[:300]
    return ""


_CARD_SEG_TYPES = ("json", "xml", "light_app", "miniapp")


def _card_links_of(segments) -> list:
    """消息里 QQ 分享卡片（json/xml/小程序）自带的跳转链接。

    这些是平台卡片的一部分——QQ 端会把它渲染成卡片/小程序，不是群友手打的普通外链；
    2026-12-25：外链审查和资源包判定要把它们排除，只按「分享卡片」处理。
    """
    out: list = []

    def _walk(o, depth: int = 0):
        if depth > 6:
            return
        if isinstance(o, dict):
            u = _card_link(o)
            if u and u not in out:
                out.append(u)
            for v in o.values():
                _walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                _walk(v, depth + 1)

    for seg in (segments or []):
        if not isinstance(seg, dict) or str(seg.get("type") or "") not in _CARD_SEG_TYPES:
            continue
        d = seg.get("data") or {}
        raw = d.get("data") if isinstance(d, dict) else ""
        if isinstance(raw, str) and raw.strip():
            try:
                _walk(json.loads(raw))
            except Exception:  # noqa: BLE001
                for m in re.finditer(r"https?:(?:\\/|/){2}[^\s\"'<>]+", raw):
                    u = m.group(0).replace("\\/", "/").rstrip(",}]")
                    if u not in out:
                        out.append(u[:300])
        _walk(d)
    return out


def _strip_card_text(text: str, segments) -> str:
    """把分享卡片自动解析出来的标题+链接从文字里摘掉，只留群友自己打的字和 OCR。

    外链审查 / 资源包判定只看这部分：平台分享卡片既不是普通外链，也不是资源包。
    """
    t = str(text or "")
    for seg in (segments or []):
        if isinstance(seg, dict) and str(seg.get("type") or "") in _CARD_SEG_TYPES:
            ct = _json_card_text(seg)
            if ct and ct in t:
                t = t.replace(ct, " ")
    for u in _card_links_of(segments):
        if u and u in t:
            t = t.replace(u, " ")
    return t


def seg_text(segments) -> str:
    parts = []
    for seg in segments or []:
        t = seg.get("type")
        data = seg.get("data") or {}
        if t == "text":
            parts.append(data.get("text", ""))
        elif t == "at":
            parts.append("@某人")
        elif t in ("face", "mface"):
            parts.append("[表情]")
        elif t in ("json", "xml"):
            # 卡片不算空消息：至少把标题读出来，让它能进打分，而不是无声消失。
            card = _json_card_text(seg)
            if card:
                parts.append(card)
    return "".join(parts).strip()


def text_norm(text: str) -> str:
    text = CQ_RE.sub("", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def dedupe_lines(text: str) -> str:
    """去掉空行和完全相同的行，**保留换行**。

    以前按「。！？」切句再用「。」拼回去，把合并转发里「一条消息一行」的结构
    压成了一整段——于是「群友1：…群友1：…」挤在同一个气泡里，顺序也看不出
    是几条（2026-11-29 用户反馈「顺序和格式还是有问题」）。
    """
    out, seen = [], set()
    for ln in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        ln = ln.strip()
        if not ln or ln in seen:
            continue
        seen.add(ln)
        out.append(ln)
    return "\n".join(out)


def first_image(segments):
    for seg in segments or []:
        if seg.get("type") == "image":
            return seg
    return None


def _xml_forward_info(seg) -> dict | None:
    """识别 QQ NT 把「合并记录里再套的聊天记录」塞成 XML 预览卡的情况。

    实测 2026-12-20（SnowLuma）：外层合并记录的某个节点里，内嵌聊天记录不是
    type=forward + id，而是 type=xml、serviceID="35"、action="viewMultiMsg"、
    brief="[聊天记录]" 的卡片：XML 里只有标题/tSum/几行预览，m_resid 为空，
    m_fileName 是 UUID；拿 m_fileName / m_resid 去 get_forward_msg 都报
    "download forward message payload is empty"，协议端根本取不回内层内容。
    返回 None 表示不是这种卡片；否则返回解析出的标题/条数/预览/资源字段。"""
    if not isinstance(seg, dict) or seg.get("type") != "xml":
        return None
    data = seg.get("data") or {}
    xml = str(data.get("data") or "")
    if not xml:
        return None
    head = xml[:1200]
    if not ("viewMultiMsg" in head or 'serviceID="35"' in head
            or 'brief="[聊天记录]"' in head or ('tSum="' in head and "聊天记录" in head)):
        return None

    def _attr(name):
        m = re.search(r'\b%s="([^"]*)"' % re.escape(name), head)
        return html.unescape(m.group(1)) if m else ""

    titles = []
    for t in re.findall(r"<title\b[^>]*>(.*?)</title>", xml, flags=re.S):
        t = html.unescape(re.sub(r"<[^>]+>", "", t)).strip()
        if t:
            titles.append(t)
    title = titles[0] if titles else (_attr("brief") or "聊天记录")
    return {"title": title, "preview": titles[1:8], "count": _attr("tSum"),
            "m_resid": _attr("m_resid"), "m_fileName": _attr("m_fileName"),
            "brief": _attr("brief")}


def first_forward(segments):
    for seg in segments or []:
        data = seg.get("data") or {}
        if (seg.get("type") in ("forward", "node") or data.get("forward_id")
                or _xml_forward_info(seg)):
            return seg
    return None


def all_forward_segs(segments) -> list:
    """一条消息里可能挂着好几张合并聊天记录，以前只认第一张，剩下的当没看见。
    内嵌聊天记录被协议端发成 XML 预览卡时也算一张（虽然只能取到标题/预览）。"""
    out = []
    for seg in segments or []:
        data = seg.get("data") or {}
        if (seg.get("type") in ("forward", "node") or data.get("forward_id")
                or _xml_forward_info(seg)):
            out.append(seg)
    return out


def dhash(path: str) -> str:
    try:
        with Image.open(path) as im:
            im = im.convert("L").resize((9, 8), Image.LANCZOS)
            px = list(im.tobytes())  # L 模式下一页一像素，避免 Pillow 14 的 getdata 弃用警告
        bits = 0
        for row in range(8):
            for col in range(8):
                bits = (bits << 1) | (1 if px[row * 9 + col] > px[row * 9 + col + 1] else 0)
        return f"{bits:016x}"
    except Exception:  # noqa: BLE001
        return ""


def _dh16_of_image(im) -> str:
    """16x16 dHash（256 bit，64 位 hex）：区分度比 8x8 高得多，白底表情不容易互撞。"""
    from PIL import Image as _PILImage
    g = im.convert("L").resize((17, 16), _PILImage.LANCZOS)
    px = list(g.tobytes())
    bits = 0
    for row in range(16):
        base = row * 17
        for col in range(16):
            bits = (bits << 1) | (1 if px[base + col] > px[base + col + 1] else 0)
    return f"{bits:064x}"


def dhash16(path: str) -> str:
    """16x16 dHash 主指纹；透明图取白底版（兼容旧接口，详细看 image_fingerprints）。"""
    try:
        with Image.open(path) as im:
            if _has_alpha(im):
                im = _on_bg(im, (255, 255, 255, 255))
            return _dh16_of_image(im)
    except Exception:  # noqa: BLE001
        return ""


def _has_alpha(im) -> bool:
    return im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)


def _on_bg(im, color):
    """透明图铺到纯色底上：QQ 转存时可能压成白底、也可能压成黑底，
    只存一种会认不出另一版（透明图白/黑底 dHash 可能差上百位）。"""
    from PIL import Image as _PILImage
    rgba = im.convert("RGBA")
    bg = _PILImage.new("RGBA", rgba.size, color)
    bg.alpha_composite(rgba)
    return bg


@lru_cache(maxsize=1024)
def _image_fp_cached(path: str, mtime_ns: int, size: int) -> tuple:
    """单张图的指纹（按 path+mtime+size 缓存）：返回 (md5, dh8, dh16, dh16s 元组)。
    同一张图在入库、落库写待投指纹、发布、去重仓查重时会被反复算指纹
    （2026-12-27 去重补丁在 save_candidate 里也写一份），缓存后只读一次盘。"""
    md5, dh8, dh16 = "", "", ""
    hs: list = []
    try:
        with open(path, "rb") as f:
            md5 = hashlib.md5(f.read()).hexdigest()
    except Exception:  # noqa: BLE001
        pass
    try:
        with Image.open(path) as im:
            try:
                g8 = im.convert("L").resize((9, 8), Image.LANCZOS)
                px = list(g8.tobytes())
                bits = 0
                for row in range(8):
                    for col in range(8):
                        bits = (bits << 1) | (1 if px[row * 9 + col] > px[row * 9 + col + 1] else 0)
                dh8 = f"{bits:016x}"
            except Exception:  # noqa: BLE001
                pass
            if _has_alpha(im):
                for color in ((255, 255, 255, 255), (0, 0, 0, 255)):
                    h = _dh16_of_image(_on_bg(im, color))
                    if h and h not in hs:
                        hs.append(h)
            else:
                h = _dh16_of_image(im)
                if h:
                    hs.append(h)
            dh16 = hs[0] if hs else ""
    except Exception:  # noqa: BLE001
        pass
    return (md5, dh8, dh16, tuple(hs))


def image_fingerprints(path: str) -> dict:
    """一张图的全部去重指纹：md5（精确同文件快路径）+ dh8（兼容旧数据）+ dh16s。

    dh16s 通常是 1 个哈希；带透明通道的图会有白底/黑底两版（去重时任一版相近都算同图）。
    """
    out = {"md5": "", "dh8": "", "dh16": "", "dh16s": []}
    if not path or not os.path.exists(path):
        return out
    try:
        st = os.stat(path)
        md5, dh8, dh16, dh16s = _image_fp_cached(path, st.st_mtime_ns, st.st_size)
    except Exception:  # noqa: BLE001
        return out
    out["md5"], out["dh8"], out["dh16"] = md5, dh8, dh16
    out["dh16s"] = list(dh16s)
    return out


def hamming_hex(a: str, b: str) -> int:
    try:
        if not a or not b or len(a) != len(b):
            return 999
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except Exception:  # noqa: BLE001
        return 999


def hamming(a: str, b: str) -> int:
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except Exception:  # noqa: BLE001
        return 99


# 16x16 dHash 同图阈值（256 bit 中差 ≤14 位）：同图重压缩一般 0~3 位，不同图实测最近 >16 位。
# 沿用 8x8 时代的 5 位阈值相当于 5/64，16x16 下是 14/256，两侧都留余量。
DH16_MAX = 14


def _ocr_norm_text(ocr: str) -> str:
    """图内文字归一化：小写、去空白、去常见标点。"""
    t = str(ocr or "").lower()
    t = re.sub(r"[\s\u3000]+", "", t)
    t = re.sub(r"[，。！？、,.!?~～\-—_…·:：;；\"'“”‘’()（）\[\]【】|/\\]", "", t)
    return t


def _ocr_has_text(ocr: str, min_chars: int = 4) -> bool:
    return len(_ocr_norm_text(ocr)) >= min_chars


def _ocr_similar(a: str, b: str) -> bool:
    """两段图内文字算不算「文字相似度高」：规范化后相等，或 3-gram Jaccard ≥0.8 / 序列相似 ≥0.85。
    OCR 对同一张图可能有个别字识别抖动（压缩后），所以不能只比 hash。"""
    na, nb = _ocr_norm_text(a), _ocr_norm_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if _jaccard(_shingles(na), _shingles(nb)) >= 0.8:
        return True
    try:
        import difflib
        return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.85
    except Exception:  # noqa: BLE001
        return False


def _img_text_gate(cand_ocr: str, cand_known: bool, stored_ocr, stored_known: bool) -> bool:
    """图片相似之后，文字这一关放不放行（2026-12-20 用户口径）：

      · 图里没字（两边都没读出字）→ 图片相似就去重；
      · 图里有字时 → 必须图片相似 **且** 文字相似才去重：
          图片相似 + 文字不同 → 不去重（同模板改字的梗图）；
          图片不同 + 文字相同 → 不去重（不同图配同一句话）。
    stored_known=False 表示旧数据/OCR 没跑，不知道有没有字：有字候选碰到它保守不去重。"""
    ct = _ocr_norm_text(cand_ocr) if cand_known else ""
    st = _ocr_norm_text(stored_ocr) if stored_known else ""
    chas = _ocr_has_text(ct)
    shas = _ocr_has_text(st)
    if chas or shas:
        return bool(chas and shas and _ocr_similar(ct, st))
    return True


def _parse_dh16s(dh16s_raw, dh16: str = "") -> list:
    if dh16s_raw:
        try:
            v = json.loads(dh16s_raw) if isinstance(dh16s_raw, str) else dh16s_raw
            if isinstance(v, list):
                out = [str(x) for x in v if x]
                if out:
                    return out
            if isinstance(v, str) and v:
                return [v]
        except Exception:  # noqa: BLE001
            pass
    return [str(dh16)] if dh16 else []


def _img_fp_similar(cand_fp: dict, stored_md5: str, stored_dh16: str,
                    stored_dh16s_raw, stored_dh8: str, *, thr16: int = DH16_MAX) -> bool:
    """两张图像不像：同文件 md5 直接算同图；否则任一对 16x16 dHash 汉明 ≤14。
    老数据只有 8x8 dHash 时退回 ≤5（兼容迁移前的行）。"""
    cm = str(cand_fp.get("md5") or "")
    if cm and stored_md5 and cm == stored_md5:
        return True
    chs = list(cand_fp.get("dh16s") or [])
    shs = _parse_dh16s(stored_dh16s_raw, stored_dh16 or "")
    if chs and shs:
        for a in chs:
            for b in shs:
                if hamming_hex(a, b) <= thr16:
                    return True
        return False
    cd8 = str(cand_fp.get("dh8") or "")
    if cd8 and stored_dh8 and not shs:
        return hamming(cd8, stored_dh8) <= 5
    return False


def _img_dup_against(cand_fp: dict, cand_ocr: str, cand_known: bool,
                     stored_md5: str, stored_dh16: str, stored_dh16s_raw,
                     stored_dh8: str, stored_ocr, stored_known: bool) -> bool:
    """完整判定：图片相似 + 文字闸门。"""
    if not _img_fp_similar(cand_fp, stored_md5 or "", stored_dh16 or "",
                           stored_dh16s_raw, stored_dh8 or ""):
        return False
    # 同文件 md5 精确命中：字节完全一样，图内文字必然一样，直接算同图（快路径）
    if cand_fp.get("md5") and stored_md5 and cand_fp.get("md5") == stored_md5:
        return True
    return _img_text_gate(cand_ocr, cand_known, stored_ocr, stored_known)


# ---------------------------------------------------------------- 图片指纹查询索引（性能）
# 库里几千条图片指纹时，逐行 json.loads(dh16s) + 汉明距离是 O(N) 且每次都要解码。
# 这里把已存行预处理成：md5 精确表 + 16 段 16bit 分桶（256bit 汉明 ≤14 时，16 段里
# 至少有 2 段完全相同，所以查任一段相同的桶 = 一定包含所有可能命中的行）。
# 判定仍走 _img_dup_against（md5 快路径 + dHash 汉明 + OCR 双闸门），语义完全一致。
def _dh16_bands(h: str) -> tuple:
    h = str(h or "")
    if len(h) != 64:
        return ()
    return tuple(h[i:i + 4] for i in range(0, 64, 4))


def _row_val(row, key):
    try:
        return row[key]
    except Exception:  # noqa: BLE001
        return None


class _ImgIndex:
    """已存图片指纹的查询索引。行需含 md5 / dh16 / dh16s / dhash / ocr_text。"""
    __slots__ = ("rows", "_by_md5", "_by_band", "_legacy")

    def __init__(self, rows):
        self.rows = []
        self._by_md5 = {}
        self._by_band = {}
        self._legacy = []
        for r in rows:
            self.add(r)

    def add(self, r) -> None:
        i = len(self.rows)
        self.rows.append(r)
        md5 = str(_row_val(r, "md5") or "")
        if md5:
            self._by_md5.setdefault(md5, []).append(i)
        hs = _parse_dh16s(_row_val(r, "dh16s"), str(_row_val(r, "dh16") or ""))
        if not hs:
            if str(_row_val(r, "dhash") or _row_val(r, "dh") or ""):
                self._legacy.append(i)      # 只有旧 8x8 dHash 的行：保留旧距离 ≤5 兜底
            return
        for h in hs:
            for b in _dh16_bands(h):
                self._by_band.setdefault(b, []).append(i)

    def possible(self, fp: dict) -> set:
        """可能命中的行下标（超集）：同 md5 + 任一段 16bit 分桶相同 + 旧 8x8 行。"""
        idx = set(self._legacy)
        cm = str(fp.get("md5") or "")
        if cm:
            got = self._by_md5.get(cm)
            if got:
                idx.update(got)
        for h in fp.get("dh16s") or []:
            for b in _dh16_bands(str(h)):
                got = self._by_band.get(b)
                if got:
                    idx.update(got)
        return idx

    def hit(self, fp: dict, ocr: str, known: bool) -> bool:
        """有没有任意一行与候选图算同图（完整判定含 OCR 双重闸门）。"""
        for i in self.possible(fp):
            r = self.rows[i]
            if _img_dup_against(fp, ocr, known,
                                str(_row_val(r, "md5") or ""),
                                str(_row_val(r, "dh16") or ""),
                                _row_val(r, "dh16s"),
                                str(_row_val(r, "dhash") or _row_val(r, "dh") or ""),
                                _row_val(r, "ocr_text"),
                                _row_val(r, "ocr_text") is not None):
                return True
        return False


def _ocr_enabled() -> bool:
    try:
        return bool((_cfg.get("ocr") or {}).get("enabled", True))
    except Exception:  # noqa: BLE001
        return True


def _ocr_for_image(path: str) -> tuple:
    """对一张图跑一次 OCR，返回 (known, 归一化文字)。
    known=False = OCR 没开/引擎不可用，没法判断图里有没有字（存 NULL，不冒充「无字」）。"""
    if not path or not _ocr_enabled():
        return False, ""
    try:
        r = sc_ocr.recon(path, _cfg) or {}
        txt = _ocr_norm_text(r.get("text") or "")
        if r.get("ok") or str(r.get("error") or "") in ("无文字", "识别质量不足"):
            return True, txt
        return False, txt
    except Exception:  # noqa: BLE001
        return False, ""


def _image_payload(path: str) -> tuple[str, str]:
    """把图压成「看图定分类」够用的最小体积，返回 (mime, base64)。

    视觉 token 是按像素切块算的：一张 1080p 截图原样塞进去，一张就顶好几百 token，
    而我们只需要模型回答「这是画出来的角色还是实拍饭菜」。长边压到 768、JPEG q80，
    体积通常掉到十分之一，判断结果几乎不变。GIF 取中段三帧拼联系表（第 8 条）。
    PIL 打不开（坏文件/特殊格式）就退回原图，宁可多花 token 也别把这条弄丢。
    """
    v = _cfg.get("vision") or {}
    max_side = int(v.get("max_side", 768) or 0)
    quality = max(40, min(95, int(v.get("jpeg_quality", 80) or 80)))
    try:
        # 2026-12-17 第 10 条：GIF 动图不能只看首帧——拆成多帧拼成联系表再送云端/压缩
        try:
            import sc_gif
            _anim = sc_gif.is_animated(path)
        except Exception:  # noqa: BLE001
            _anim = False
        if _anim:
            _sheet = sc_gif.contact_sheet(path, max_frames=6, max_side=max_side or 768)
            if _sheet is not None:
                buf = BytesIO()
                _sheet.save(buf, format="JPEG", quality=quality, optimize=True)
                return "image/jpeg", base64.b64encode(buf.getvalue()).decode()
        with Image.open(path) as im:
            im = im.convert("RGB")
            if max_side and max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.LANCZOS)
            buf = BytesIO()
            im.save(buf, format="JPEG", quality=quality, optimize=True)
            return "image/jpeg", base64.b64encode(buf.getvalue()).decode()
    except Exception as exc:  # noqa: BLE001
        log(f"[llm] 压缩失败，退回原图（{type(exc).__name__}）")
        with open(path, "rb") as f:
            raw = f.read()
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "gif": "gif", "webp": "webp"}.get(ext, "jpeg")
        return f"image/{mime}", base64.b64encode(raw).decode()


def _image_memory(path: str) -> str:
    """同一张图以前云端判过什么分类。命中就省掉这一次视觉调用。

    群里转发的图重复率极高（同一张梗图、同一张立绘），每次都为它重传一遍图
    是纯浪费。这里只复用「分类」这一件事，分数仍按当下这条内容的配文重新判。
    """
    days = int((_cfg.get("vision") or {}).get("reuse_days", 7) or 0)
    if days <= 0 or not path:
        return ""
    dh = dhash(path)
    if not dh:
        return ""
    try:
        with db() as conn:
            row = conn.execute("SELECT category, created_at FROM image_judge WHERE dhash=?",
                               (dh,)).fetchone()
    except Exception:  # noqa: BLE001
        return ""
    if not row or not row["category"]:
        return ""
    if _seconds_since(row["created_at"]) > days * 86400:
        return ""
    # 记忆里可能存着改名前的名字（二次元美图）；不换的话，同图复用会把老名字
    # 重新塞回提示词，模型跟着答一个配置里已经不存在的分类。
    return sc_config.canonical_cat(row["category"])


def _remember_image(path: str, category: str) -> None:
    """把这次云端看图得出的分类记下来，下次同图直接用。"""
    if not path or not category:
        return
    dh = dhash(path)
    if not dh:
        return
    try:
        with db() as conn:
            conn.execute("INSERT INTO image_judge (dhash,category,created_at) VALUES (?,?,?) "
                         "ON CONFLICT(dhash) DO UPDATE SET category=excluded.category, "
                         "created_at=excluded.created_at",
                         (dh, str(category)[:20], now_str()))
    except Exception:  # noqa: BLE001
        pass


def _image_too_small(w: int, h: int) -> bool:
    """图片小到没有信息量（图标/表情/一条看不清的细线）才丢弃。

    合并聊天记录里常有 455×84 这种横向文字条（把一句话放大复读），是内容不是图标；
    旧规则「宽或高 <100 就丢」会把它误杀，导致整条多节点史只剩第一张图。
    """
    w, h = int(w or 0), int(h or 0)
    return max(w, h) < 128 or min(w, h) < 24 or w * h < 8000


def download_image(seg: dict) -> str | None:
    data = seg.get("data") or {}
    url = data.get("url")
    if not url and data.get("file"):
        try:
            info = OB.call("get_image", {"file": data["file"]}) or {}
            url = info.get("url")
        except Exception as exc:  # noqa: BLE001
            log(f"[img] get_image 失败: {exc}")
    if not url:
        return None
    try:
        resp = requests.get(url, timeout=20, stream=True)
        resp.raise_for_status()
        buf = BytesIO()
        total = 0
        for chunk in resp.iter_content(65536):
            total += len(chunk)
            if total > _cfg["image_max_bytes"]:
                log("[img] 超过体积上限，丢弃")
                return None
            buf.write(chunk)
        buf.seek(0)
        img = Image.open(buf)
        _iw, _ih = img.size
        # 2026-12-20：以前按「宽或高 <100 就丢」，把合并记录里 455×84 的横向文字条
        # （比如放大复读「群里有35岁妹妹」那张）当成小图标丢掉，整条史只剩第一张图。
        # 改为只丢真正的图标/表情/细到看不清的条：两边都小，或短边 <24、面积 <8000。
        if _image_too_small(_iw, _ih):
            log(f"[img] 太小丢弃 {_iw}x{_ih}")
            return None
        # 中转群转发模式：原样保存原始字节，保住 GIF/WebP 动图和 PNG 透明
        if _cfg.get("preserve_original_images", True) and _cfg.get("staging_group"):
            fmt = (img.format or "JPEG").lower()
            ext = {"jpeg": "jpg", "gif": "gif", "png": "png", "webp": "webp", "bmp": "bmp"}.get(fmt, "jpg")
            name = f"{datetime.now():%Y%m%d%H%M%S}_{uuid.uuid4().hex[:8]}.{ext}"
            path = os.path.join(_cfg["image_dir"], name)
            with open(path, "wb") as f:
                f.write(buf.getvalue())
            return path
        side = int(_cfg["image_max_side"])
        if max(img.width, img.height) > side:
            img.thumbnail((side, side), Image.LANCZOS)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        name = f"{datetime.now():%Y%m%d%H%M%S}_{uuid.uuid4().hex[:8]}.jpg"
        path = os.path.join(_cfg["image_dir"], name)
        img.save(path, "JPEG", quality=88)
        return path
    except Exception as exc:  # noqa: BLE001
        log(f"[img] 下载失败: {exc}")
        return None


def new_staging_batch() -> str:
    """一次中转发送的批次号。同一批的消息共用它，将来才能合并成一张卡。"""
    return "sb" + datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]


def _staged_until() -> str:
    """中转待审的过期时间。0 小时 = 不过期，返回空串。"""
    try:
        h = float((_cfg.get("staged") or {}).get("ttl_hours", 72) or 0)
    except (TypeError, ValueError):
        h = 72
    if h <= 0:
        return ""
    return (datetime.now() + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S")


def _card_node(text_segs, imgs, name: str = "群友"):
    """拼一页卡片：文字在前、图片在后。返回 None 表示这页没内容可放。"""
    content = [dict(s) for s in (text_segs or []) if isinstance(s, dict) and s]
    for pth in imgs or []:
        try:
            with open(pth, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
        except Exception as exc:  # noqa: BLE001
            log(f"[card] 读图失败 {os.path.basename(str(pth))}: {str(exc)[:50]}")
            continue
        content.append({"type": "image", "data": {"file": f"base64://{b64}"}})
    if not content:
        return None
    return {"type": "node", "data": {"name": name or "群友", "content": content}}


def _search_mode() -> str:
    """联网搜索方式：free 仅免费 / api 仅 API / hybrid 混合（免费→免费失败再走 API）。

    2026-12-27 二轮：删除 cloud（仅云端）——云端普通 chat/completions 不能联网，它不是搜索方式；
    「谁去判定/复核」改由 search.caller（local 本地VLM / cloud 云端调用）单独配。
    旧配置值 cloud 兜底按 hybrid 处理。
    """
    sm = str((_cfg.get("search") or {}).get("mode") or "hybrid").strip().lower()
    return sm if sm in ("free", "api", "hybrid") else "hybrid"


def _search_caller() -> str:
    """查真假 / 梗图考据的复核（判定）由谁调用：local=本地VLM，cloud=云端模型（花 Token，不联网）。"""
    c = str((_cfg.get("search") or {}).get("caller") or "local").strip().lower()
    return c if c in ("local", "cloud") else "local"


def _search_apis() -> list:
    """搜索 API 列表（已解析）。"""
    try:
        import sc_linkfetch as _lf
        return _lf.parse_search_apis((_cfg.get("search") or {}).get("apis") or [])
    except Exception:  # noqa: BLE001
        return []


def _search_timeout() -> float:
    try:
        return float((_cfg.get("search") or {}).get("timeout_seconds", 5) or 5)
    except (TypeError, ValueError):
        return 5.0


def _fact_mode() -> str:
    """查真假当前模式：off / local / cloud —— 这里返回的是「复核判定由谁调用」。
      搜索方式看 _search_mode()（free/api/hybrid 都会搜）；
      判定由 search.caller 决定：local=本地VLM（0 元），cloud=云端模型（花 Token，不联网，只看检索证据）。
    """
    fc = _cfg.get("fact_check") or {}
    if not fc.get("enabled"):
        return "off"
    return _search_caller()


def _fact_row_info(row) -> dict:
    """从候选行 extra 里取「查真假」结论；没有或格式坏返回 {}。

    2026-12-24 第 3 条：保留 claim / supported_parts / unsupported_parts /
    分组链接 / silent，供面板、审核群、引用回复统一展示；不适用/无法判断/未核验
    标 silent，调用方只记日志、不引用回复。
    """
    if row is None:
        return {}
    try:
        ex = row["extra"]
    except Exception:  # noqa: BLE001
        ex = ""
    if not ex:
        return {}
    try:
        d = json.loads(ex) if isinstance(ex, str) else ex
    except Exception:  # noqa: BLE001
        return {}
    f = (d or {}).get("fact") if isinstance(d, dict) else None
    if not isinstance(f, dict):
        return {}
    verdict = str(f.get("verdict") or "").strip()
    if not verdict:
        return {}
    source = str(f.get("source") or "").strip()
    basis = str(f.get("basis") or "").strip()
    links = f.get("links") if isinstance(f.get("links"), list) else []
    links = [str(u) for u in links if str(u).startswith(("http://", "https://"))]
    if not links:
        links = _fact_links(source) or _fact_links(basis)
    return {"verdict": verdict,
            "basis": basis,
            "reason": str(f.get("reason") or "").strip(),
            "source": source,
            "mode": str(f.get("mode") or "").strip(),
            "via": str(f.get("via") or "").strip(),
            "claim": str(f.get("claim") or "").strip(),
            "supported_parts": list(f.get("supported_parts") or []) if isinstance(f.get("supported_parts"), list) else [],
            "unsupported_parts": list(f.get("unsupported_parts") or []) if isinstance(f.get("unsupported_parts"), list) else [],
            "supported_links": [str(u) for u in (f.get("supported_links") or []) if str(u).startswith(("http://", "https://"))],
            "unsupported_links": [str(u) for u in (f.get("unsupported_links") or []) if str(u).startswith(("http://", "https://"))],
            "link_matches": list(f.get("link_matches") or []) if isinstance(f.get("link_matches"), list) else [],
            "unused_links": [str(u) for u in (f.get("unused_links") or []) if str(u).startswith(("http://", "https://"))],
            "links": links,
            # 不适用只记日志、不引用回复；未核验/无法判断要标出来（用户 2026-12-25 固定口径）。
            "silent": bool(f.get("silent")) or verdict == "不适用"}


def _fact_should_quote(fact: dict) -> bool:
    """只有明确结论（真/半真半假/存疑/假）才在引用回复/审核群里展示；
    不适用、无法判断、未核验只记日志，不刷屏（2026-12-24 第 3 条）。"""
    if not isinstance(fact, dict):
        return False
    if fact.get("silent"):
        return False
    if str(fact.get("mode") or "").strip() == "不适用":
        return False
    v = str(fact.get("verdict") or "").strip()
    return v in _FACT_QUOTE_VERDICTS or v == "未核验"


def _fact_entry_from_gate(fgv: dict) -> dict:
    """把 _fact_gate_run 的结果转成extra.fact 落库结构（供所有展示端统一读）。"""
    fgv = fgv if isinstance(fgv, dict) else {}
    v = str(fgv.get("verdict") or "").strip()
    links = [str(u) for u in (fgv.get("links") or []) if str(u).startswith(("http://", "https://"))][:6]
    sl = [str(u) for u in (fgv.get("supported_links") or []) if str(u).startswith(("http://", "https://"))][:4]
    ul = [str(u) for u in (fgv.get("unsupported_links") or []) if str(u).startswith(("http://", "https://"))][:4]
    if v in _FACT_QUOTE_VERDICTS:
        basis = str(fgv.get("basis") or fgv.get("why") or "").strip()[:300]
        if not basis:
            basis = {"真": "联网检索交叉比对支持该说法", "假": "联网检索发现与该说法矛盾",
                     "半真半假": "部分事实成立、部分与证据不符", "存疑": "证据不足或互相矛盾"}.get(v, "")
        ent = {"verdict": v, "basis": basis, "reason": str(fgv.get("reason") or "").strip()[:200],
               "source": "\n".join(links)[:400],
               "mode": str(fgv.get("mode") or ""), "via": str(fgv.get("via_name") or ""),
               "claim": str(fgv.get("claim") or "")[:120],
               "claim_type": str(fgv.get("claim_type") or ""),
               "key_entities": list(fgv.get("key_entities") or [])[:6],
               "query_goals": list(fgv.get("query_goals") or [])[:4],
               "queries": list(fgv.get("queries") or [])[:6],
               "supported_parts": list(fgv.get("supported_parts") or [])[:4],
               "unsupported_parts": list(fgv.get("unsupported_parts") or [])[:4],
               "supported_links": sl, "unsupported_links": ul, "links": links,
               "results": int(fgv.get("results") or 0), "silent": False,
               "checked_at": time.time()}
        return ent
    if v == "not_applicable":
        return {"verdict": "不适用", "basis": "不适用查真假：无明确可验证事实主张（玩梗/吐槽/游戏机制数值/聊天拼接/圈内黑话/抽象/纯情绪），未检索、未编造链接",
                "source": "", "mode": "不适用", "via": "", "claim": "", "links": [],
                "silent": True}
    if v == "unavailable":
        _why = str(fgv.get("why") or "搜索/模型不可用")
        return {"verdict": "未核验",
                "basis": f"未核验原因：{_why}",
                "source": "\n".join(links)[:400], "mode": str(fgv.get("mode") or ""),
                "via": str(fgv.get("via_name") or ""), "claim": str(fgv.get("claim") or "")[:120],
                "links": links, "silent": False}
    return {}


def _fact_apply_gate(row, fgv: dict, tag: str = "") -> dict:
    """把查真假结果写进 candidate_pool.extra.fact 并返回刷新后的 row dict。"""
    ent = _fact_entry_from_gate(fgv)
    if not ent:
        return row
    try:
        ex = json.loads(row["extra"] or "{}") if row["extra"] else {}
        if not isinstance(ex, dict):
            ex = {}
        ex["fact"] = ent
        with db() as conn:
            conn.execute("UPDATE candidate_pool SET extra=? WHERE id=?",
                         (json.dumps(ex, ensure_ascii=False), row["id"]))
        d = {k: row[k] for k in row.keys()}
        d["extra"] = json.dumps(ex, ensure_ascii=False)
        v = ent.get("verdict")
        _fl = len(ent.get("links") or [])
        if ent.get("silent"):
            log(f"[fact] #{row['id']} {tag}查真假：{v}（{fgv.get('why') or ''}）"
                f"→ 只记日志，不引用回复")
        else:
            log(f"[fact] #{row['id']} {tag}查真假判「{v}」"
                f"（主张：{ent.get('claim') or '—'}；来源类型：{ent.get('mode') or '未知'}）"
                f"→ 引用回复附辅证链接 {_fl} 条" + ("" if _fl else "（未找到可验证链接）"))
        return d
    except Exception as exc:  # noqa: BLE001
        log(f"[fact] #{row['id']} 写入查真假旁证失败（忽略，不影响投放）：{exc}")
        return row


def _fact_prepare_row(row, tag: str = "", force: bool = False):
    """发送前查真假统一入口（2026-12-24 第 3 条）：能转发的内容在发出去之前查。

    row 可以是 sqlite Row / dict；缺 content_text/category/tags 时按 id 回库补。
    5 分钟内刚查过的自动流程不重复搜（人工放行/确认发送传 force=True 强制补查）。
    返回带最新 extra 的 dict；查不了/不适用只记日志，不影响发送。
    """
    try:
        if _fact_mode() == "off":
            return row
        d = {k: row[k] for k in row.keys()} if hasattr(row, "keys") else dict(row)
        if "content_text" not in d or d.get("content_text") is None:
            with db() as conn:
                r2 = conn.execute(
                    "SELECT p.id, p.category AS category, p.tags AS tags, p.extra AS extra, "
                    "p.ocr_text AS ocr_text, p.reason AS reason, "
                    "r.content_text AS content_text FROM candidate_pool p "
                    "LEFT JOIN raw_messages r ON r.id=p.raw_message_id WHERE p.id=?",
                    (int(d.get("id") or 0),)).fetchone()
            if r2:
                d["category"] = r2["category"] or d.get("category") or ""
                d["tags"] = r2["tags"] or d.get("tags") or ""
                d["extra"] = r2["extra"] if r2["extra"] is not None else d.get("extra") or ""
                d["content_text"] = r2["content_text"] or ""
                d["ocr_text"] = r2["ocr_text"] or d.get("ocr_text") or ""
                d["reason"] = r2["reason"] or d.get("reason") or ""
        # 2026-12-26：图片新闻（新闻截图/图内文字）正文常是空的，文字在 ocr_text 或
        # reason（合并转发的新闻图甚至没有 raw_messages 记录）。这里把可用文字拼起来
        # 交给查真假，否则「见闻」类的图片内容永远查不了真假。
        _txt_parts = []
        for _k in ("content_text", "ocr_text", "reason"):
            _v = str(d.get(_k) or "").strip()
            if _v:
                _txt_parts.append(_v)
        d["_fact_text"] = " ".join(_txt_parts)
        if not force:
            try:
                ex0 = json.loads(d.get("extra") or "{}")
                f0 = ex0.get("fact") if isinstance(ex0, dict) else None
                if isinstance(f0, dict) and f0.get("verdict") and (
                        time.time() - float(f0.get("checked_at") or 0) < 300):
                    return d
            except Exception:  # noqa: BLE001
                pass
        if not str(d.get("_fact_text") or "").strip():
            return d
        fgv = _fact_gate_run(d)
        if fgv.get("verdict") in ("disabled", "skip"):
            return d
        d2 = _fact_apply_gate(d, fgv, tag=tag)
        return d2
    except Exception as exc:  # noqa: BLE001
        log(f"[fact] 发送前查真假失败（忽略，不影响发送）：{exc}")
        return row


_FACT_URL_RX = re.compile(r"https?://[^\s，。；;、）)】\]\>\"']+")


def _fact_mode_label(mode, via_name: str = "") -> str:
    """把查真假来源类型统一成人话：免费搜索 / API 搜索 / 云端知识复核（未联网）。

    2026-12-27：云端模型并没有联网搜网页，不再写「云端搜索」误导人。
    """
    m = str(mode or "").strip()
    if m in ("免费搜索", "API 搜索", "云端知识复核（未联网）", "云端搜索"):
        return "云端知识复核（未联网）" if m == "云端搜索" else m
    low = m.lower()
    if low in ("free", "local", "免费"):
        return "免费搜索"
    if low in ("api", "search_api"):
        return "API 搜索"
    if low in ("cloud", "云端", "cloud_fallback", "model", "cloud_knowledge"):
        return "云端知识复核（未联网）"
    if via_name:
        return ("API 搜索" if "API" in via_name or "搜索 API" in via_name else "免费搜索")
    return ""


def _fact_links(source) -> list:
    """从 source 字段里挑出真正的 http(s) 链接（一行一个/顿号分隔都认），保序去重。

    2026-12-23 第 5 条：来源必须是能点开的「辅证链接」，找不到就明说未找到可验证链接。
    模型偶尔会写「当地警方通报」这种没有网址的来源，这种不算链接、不假装是。
    """
    txt = str(source or "")
    if isinstance(source, (list, tuple)):
        txt = "\n".join(str(x or "") for x in source)
    out = []
    for m in _FACT_URL_RX.findall(txt):
        u = m.rstrip(".,;，。；")
        if u and u not in out:
            out.append(u)
    return out


def _fact_short_part(txt: str, limit: int = 44) -> str:
    """把一条成立/不实部分压成短句：去多余空白，超长在标点处收尾（不硬切半句）。"""
    t = re.sub(r"\s+", " ", str(txt or "").strip())
    if len(t) <= limit:
        return t
    cut = t[:limit]
    pos = max(cut.rfind(x) for x in "，。；;,、")
    if pos >= limit // 2:
        cut = cut[:pos]
    return cut.rstrip("，。；;,、") + "…"


def _fact_basis_extra(basis: str, sup, uns) -> str:
    """旧数据没有单独 reason 字段：从 basis（成立：…｜不实：…｜说明：…）里剥掉重复的成立/不实段，
    只留真正补充说明的部分。全是复述就返回空串。"""
    b = str(basis or "").strip()
    if not b:
        return ""
    parts = [p for p in (sup or []) + (uns or []) if str(p).strip()]
    out = []
    for seg in re.split(r"[｜|]\s*", b):
        s = seg.strip()
        if not s:
            continue
        if re.match(r"^(?:成立部分?|不实部分|不实/无依据|不实/存疑部分?)\s*[：:]", s):
            continue
        if parts and any(str(p).strip() and str(p).strip() in s for p in parts):
            continue
        s = re.sub(r"^说明\s*[：:]\s*", "", s)
        if s:
            out.append(s)
    txt = "；".join(out).strip()
    return "" if (parts and any(str(p).strip() and str(p).strip() == txt for p in parts)) else txt


def _fact_quote_text(fact: dict) -> str:
    """引用「史消息」时附的那段：AI 判断/辟谣 + 简短要点 + 辅证链接。

    2026-12-27 优化（用户反馈太长、复述、还被截断）：
      · 成立/不实部分只列短语（每条 ≤44 字、最多 3 条），不再每行塞一串辅证链接；
      · basis 里与成立/不实部分重复的段落不再二次展示，只留「说明」补充；
      · 链接统一在下面编号列一次（带支持/反驳+匹配度），不再重复；
      · 不再对最终文本硬切 [:1300]，超长时按优先级整行省略并标「略」，结尾永远完整。
    """
    verdict = str((fact or {}).get("verdict") or "无法判断").strip()
    links = (fact or {}).get("links")
    if not links:
        links = (_fact_links((fact or {}).get("source"))
                 or _fact_links((fact or {}).get("basis")))
    links = [str(u) for u in (links or []) if str(u).startswith(("http://", "https://"))]
    sup_links = [str(u) for u in ((fact or {}).get("supported_links") or [])
                 if str(u).startswith(("http://", "https://"))]
    uns_links = [str(u) for u in ((fact or {}).get("unsupported_links") or [])
                 if str(u).startswith(("http://", "https://"))]
    basis = str((fact or {}).get("basis") or "").strip()
    mode = _fact_mode_label((fact or {}).get("mode"))
    sup = [str(x).strip() for x in ((fact or {}).get("supported_parts") or []) if str(x).strip()]
    uns = [str(x).strip() for x in ((fact or {}).get("unsupported_parts") or []) if str(x).strip()]
    if verdict.startswith("未核验"):
        lines = ["【查真假未完成】该条未核验，请自行判断"]
    elif verdict in ("真", "属实", "真实"):
        lines = ["【AI 判断】属实"]
    elif verdict in ("假", "不实", "虚假"):
        lines = ["【AI 辟谣】不实"]
    elif verdict in ("半真半假",):
        lines = ["【AI 判断】半真半假（部分属实、部分不实/无依据）"]
    elif verdict == "存疑":
        lines = ["【AI 判断】存疑（半真半假 / 证据不足）"]
    elif verdict in ("无法判断", "不适用"):
        lines = ["【AI 判断】无法判断"]
    else:
        lines = [f"【AI 判断】{verdict or '无法判断'}"]
    if sup:
        lines.append("成立部分：" + "；".join(_fact_short_part(x) for x in sup[:3]))
    if uns:
        lines.append(("不实/存疑部分：" if verdict != "假" else "不实部分：")
                     + "；".join(_fact_short_part(x) for x in uns[:3]))
    if sup or uns:
        # 有成立/不实要点时，只展示不重复的补充说明；旧数据从 basis 里剥，新数据读 reason。
        _raw_extra = str((fact or {}).get("reason") or "").strip() or _fact_basis_extra(basis, sup, uns)
        # 引用编号（[1]/[3]）对应的是检索证据序号，引用回复里链接已重新编号，带编号的说明只会让人看晕 → 不展示。
        _extra = "" if re.search(r"\[\d+\]", _raw_extra) else _raw_extra
        _joined = "；".join(sup + uns)
        if _extra and _extra not in _joined:
            lines.append("说明：" + _fact_short_part(_extra, 90))
    elif basis:
        _lbl = ("未核验原因" if verdict.startswith("未核验")
                else ("证伪依据" if verdict in ("假", "不实", "虚假") else "依据"))
        # basis 里可能已经带了「未核验原因：」前缀（_fact_entry_from_gate 存的就是这样），
        # 直接再拼一次会变成「未核验原因：未核验原因：…」。
        _bt = basis
        for _pre in (_lbl + "：", _lbl + ":"):
            if _bt.startswith(_pre):
                _bt = _bt[len(_pre):].lstrip()
                break
        lines.append(f"{_lbl}：{_fact_short_part(_bt, 140)}")
    if mode:
        lines.append(f"来源类型：{mode}")

    # 辅证链接：按整行预算拼，宁可不放也不切半截；链接本身完整保留。
    footer = "（AI 判断，仅供参考）"
    fixed = "\n".join(lines)
    budget = 1000
    link_lines = []
    if links:
        _lm = {}
        for x in ((fact or {}).get("link_matches") or []):
            if isinstance(x, dict) and str(x.get("url") or "").strip():
                _lm[str(x["url"])] = x
        cand_lines = []
        for i, u in enumerate(links[:6], 1):
            x = _lm.get(u) or {}
            _tag = ""
            if x:
                _mk = str(x.get("match") or "").strip()
                _lv = str(x.get("level") or "").strip()
                if _mk or _lv:
                    _tag = f"（{'·'.join(t for t in (_mk, _lv) if t)}）"
            cand_lines.append(f"{i}. {u}{_tag}")
        used = len(fixed) + len(footer) + len("\n辅证链接：\n")
        for i, ln in enumerate(cand_lines):
            if i >= 2 and used + len(ln) + 1 > budget:
                break
            link_lines.append(ln)
            used += len(ln) + 1
        if len(link_lines) < len(cand_lines):
            link_lines.append(f"（另有 {len(cand_lines) - len(link_lines)} 条辅证链接略）")
        _unused = [u for u in ((fact or {}).get("unused_links") or []) if u not in links]
        if _unused and used < budget - 30:
            link_lines.append(f"（另有 {len(_unused)} 条首页/列表/无关链接未采用）")
        lines.append("辅证链接：")
        lines.extend(link_lines)
    else:
        lines.append("辅证链接：未找到可验证链接")
    lines.append(footer)
    return "\n".join(lines)


def _quote_fact_to_target(row, target_label: str, message_id) -> bool:
    """在目标群**引用刚发出去的那条史**，追一条查真假判定和证据。

    只在候选旁证里有 fact、且目标是群（group:ID）、拿到了 message_id 时才发；
    私聊目标、没拿到 id（协议端没回执）、没有 fact 都静默跳过。
    失败只记日志，绝不影响已经成功的投放。
    """
    if OB is None or message_id in (None, "", 0) or not str(target_label or "").startswith("group:"):
        return False
    fact = _fact_row_info(row)
    if not fact or not _fact_should_quote(fact):
        log(f"[fact] 目标群查真假：{fact.get('verdict') if fact else '无'} → 只记日志，不引用回复")
        return False
    try:
        gid = int(str(target_label).split(":", 1)[1])
    except (TypeError, ValueError):
        return False
    msg = [{"type": "reply", "data": {"id": str(message_id)}},
           {"type": "text", "data": {"text": _fact_quote_text(fact)}}]
    try:
        OB.call("send_group_msg", {"group_id": gid, "message": msg}, timeout=90)
        log(f"[fact] 已在目标群 {gid} 引用消息 {message_id} 附查真假：{fact['verdict']}")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"[fact] 目标群 {gid} 引用附查真假失败（不影响已发内容）：{str(exc)[:80]}")
        return False


def _send_card_nodes(nodes, targets, tag: str = "card", out_ids: dict | None = None) -> tuple:
    """把若干页塞进**一张**合并转发卡发给目标。返回 (成功的目标标签, 错误列表)。

    多页 = 一条内容多页，或勾选的多条内容各占一页。一次 send_forward_msg
    就是一张卡，群里显示成「聊天记录」可以点开，不会被折叠成一长串消息。

    out_ids 传了就把「目标标签 → 卡片 message_id」填进去：发到目标群的卡片
    以前不记 id，群里引用回复却换不来来源（2026-12-13 17:58 用户实测）。
    """
    nodes = [n for n in (nodes or []) if n]
    if not nodes or not targets or OB is None:
        return [], []
    # 刷屏判断用的卡片占用估算（2026-12-23 第 12 条）
    _txts, _nimg = [], 0
    for _nd in nodes:
        for _c in (((_nd or {}).get("data") or {}).get("content") or []):
            if isinstance(_c, dict):
                if _c.get("type") == "text":
                    _txts.append(str((_c.get("data") or {}).get("text") or ""))
                elif _c.get("type") == "image":
                    _nimg += 1
    _cmsg = {"text": "\n".join(_txts), "images": _nimg, "card": True}
    ok, errs = [], []
    for t in targets:
        label = f"{t.get('kind')}:{t['id']}"
        base = {"group_id": t["id"]} if t.get("kind") == "group" else {"user_id": t["id"]}
        if str(t.get("kind") or "group") == "group":
            # 热聊避让：目标群消息速率超阈值就先不发这一家（人工 /直发 同样受约束，
            # 超过 max_delay_seconds 会按屏幕占用做刷屏判断再放行，不会永远发不出去）。
            _okh, _hwhy = _hot_gate(t["id"], label, msg=_cmsg)
            if not _okh:
                errs.append(f"{label}：{_hwhy}")
                log(f"[{tag}] [hot-chat] {label} 暂缓发送（{_hwhy}）")
                continue
        try:
            d = OB.call("send_forward_msg", {**base, "messages": nodes}, timeout=180) or {}
            ok.append(label)
            if isinstance(d, dict) and d.get("message_id"):
                _hot_note_self(d.get("message_id"))
                if out_ids is not None:
                    out_ids.setdefault(label, []).append(d["message_id"])
            time.sleep(0.6)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{label}：{str(exc)[:60]}")
            log(f"[{tag}] 合并转发到 {label} 失败: {str(exc)[:80]}")
    return ok, errs


def _release_wants_card(imgs, parts: int = 1) -> bool:
    """点「发到目标群」时，这条该不该拼成合并卡。

    auto（默认）：多图、或本来就是多条合并来的，才建卡；单图单条仍按
    「文字 + 图」发——那种内容建卡反而多一层点击才能看图。
    """
    mode = str((_cfg.get("forward") or {}).get("release_card") or "auto")
    if mode == "never":
        return False
    if mode == "always":
        return True
    if not imgs:
        return False
    return len(imgs) >= 2 or int(parts or 1) >= 2


def _card_from_local(cid: int, targets: list) -> dict:
    """用本地库里的文字和图片直接拼一张合并卡发给目标群。

    给「中转群里有内容、但没记下 message_id」的老数据用。不经过中转群，
    所以不会在那边多出一份。协议端不认 base64 图片节点会抛异常，调用方再降级。
    """
    if OB is None or not targets:
        return {"ok": False, "error": "协议端未就绪"}
    with db() as conn:
        row = conn.execute(
            "SELECT p.id, p.roast, p.source_group, p.ocr_text AS ocr_text, p.extra AS extra, "
            "r.content_text AS content_text, r.image_path AS image_path, "
            "r.image_paths AS image_paths, r.seg_order AS seg_order FROM candidate_pool p "
            "LEFT JOIN raw_messages r ON r.id = p.raw_message_id WHERE p.id=?",
            (int(cid),)).fetchone()
    if not row:
        return {"ok": False, "error": "找不到这条候选"}
    # 2026-12-19 第 2 条：本地拼卡兜底也必须按目标查重（不能把目标群已有的内容再发一遍）
    with db() as conn:
        targets, _dups = _dedupe_targets_for_row(conn, row, targets)
    if not targets:
        return {"ok": False,
                "error": "目标群已有同款，没发（" + "；".join(_dups)[:80] + "）"}
    try:
        paths = [x for x in json.loads(row["image_paths"] or "[]") if x and os.path.exists(x)]
    except Exception:  # noqa: BLE001
        paths = []
    # 一页一样东西，顺序和原消息里的图文顺序一致（layout）；没有则退回「文字在前图在后」
    nodes = _card_nodes(row["roast"], row["content_text"], paths,
                        cap=int(_cfg.get("max_images_publish", 9)),
                        layout=_layout_of(row))
    if not nodes:
        return {"ok": False, "error": "这条没有可发的内容"}
    ok_any = False
    sent_mids: dict = {}
    for t in targets:
        label = f"{t.get('kind')}:{t.get('id')}"
        base = {"group_id": t["id"]} if t.get("kind") == "group" else {"user_id": t["id"]}
        try:
            d = OB.call("send_forward_msg", {**base, "messages": nodes}, timeout=180) or {}
            ok_any = True
            if isinstance(d, dict) and d.get("message_id") is not None:
                sent_mids[label] = d.get("message_id")
        except Exception as exc:  # noqa: BLE001
            log(f"[staging] 本地拼卡失败 #{cid}: {str(exc)[:60]}")
            return {"ok": False, "error": str(exc)[:80]}
    if not ok_any:
        return {"ok": False, "error": "发送失败"}
    with db() as conn:
        conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                     "defer_reason='' WHERE id=?", (now_str(), int(cid)))
        for label in (f"{t.get('kind')}:{t['id']}" for t in targets):
            index_one(conn, row["content_text"] or "", paths[0] if paths else "",
                      None, "sent", label, ocr_text=_row_ocr_text(row), category=row["category"] or "")
            dedupe_store_remember_cid(conn, cid, target=label)
    log(f"[staging] #{cid} 没有中转记录，用本地内容拼了一张卡发出去")
    for label, mid in sent_mids.items():
        _quote_fact_to_target(row, label, mid)
    return {"ok": True}


def _plain_history_row(r) -> bool:
    """这条候选的原文是不是「原本不是合并聊天记录」的普通消息。

    forward_nodes 为空 = 原文就是普通消息（文字/图），不是「查看N条转发消息」卡。
    拿不准（字段坏了）按普通消息算。
    """
    try:
        return not json.loads(r["forward_nodes"] or "[]")
    except Exception:  # noqa: BLE001
        return True


def _plain_send_rows(rows, targets) -> list:
    """把「原本不是聊天记录卡」的待发条目经中转群发出去。返回发成功的行。

    2026-12-15 口径（用户第 10 / 17 条 + 12-16 补充）：
      · 所有达标内容都必须经过中转群（中转群引用任意一条都能查来源）。
      · 原消息是「单条普通消息」的（单条多图 / 图文混排）：还原成同一条消息
        （文字与图片按 seg_order 原顺序放进同一个 message 数组）发到目标群，
        不拆成气泡，也不拼成合并转发卡；吐槽（有的话）单独一条放在前面。
      · 连发聚合的多条消息仍按中转气泡合并成一张卡。
    """
    if OB is None or not targets:
        return []
    sg = int(_cfg.get("staging_group") or 0)
    delay = max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0
    ok_rows = []
    for r in rows:
        if _PAUSED.is_set():
            log("[staging] 急停：停在当前这一条之后，剩余的保留待放行，恢复后接着发")
            break
        cid = int(r["id"])
        # 2026-12-25：分享卡片按原卡片发出（QQ 端显示为卡片，不是普通链接文本）；
        # 中转群没有记录时先补发一张卡片到中转群留来源。
        _cards = _row_card_payloads(r)
        if _cards:
            try:
                mine0 = [int(x) for x in json.loads(r["staging_msg_ids"] or "[]") if x]
            except Exception:  # noqa: BLE001
                mine0 = []
            if not mine0 and sg:
                for data in _cards[:2]:
                    try:
                        d = OB.call("send_group_msg",
                                    {"group_id": sg, "message": [{"type": "json", "data": data}]},
                                    timeout=90) or {}
                    except Exception as exc:  # noqa: BLE001
                        log(f"[staging] #{cid} 卡片补发中转群失败: {str(exc)[:60]}")
                        continue
                    if isinstance(d, dict) and d.get("message_id") is not None:
                        mine0.append(d["message_id"])
                    time.sleep(delay)
                if mine0:
                    try:
                        with db() as conn:
                            conn.execute("UPDATE candidate_pool SET staging_msg_ids=? WHERE id=?",
                                         (json.dumps(mine0), cid))
                    except Exception:  # noqa: BLE001
                        pass
            okc, errsc, midsc = _send_share_card_to(r, targets, tag="staging")
            if okc:
                for _lbl in okc:
                    _mids = (midsc or {}).get(_lbl) or []
                    if _mids:
                        _quote_fact_to_target(r, _lbl, _mids[0])
                log(f"[staging] #{cid} 原分享卡片直发 → {', '.join(okc)}")
                ok_rows.append(r)
            else:
                log(f"[staging] #{cid} 卡片直发没成功（{'；'.join(errsc)[:80]}），回退文字/图片")
            continue
        try:
            paths = [x for x in json.loads(r["image_paths"] or "[]") if x and os.path.exists(x)]
        except Exception:  # noqa: BLE001
            paths = []
        if not paths and r["image_path"] and os.path.exists(r["image_path"]):
            paths = [r["image_path"]]
        pieces = _pieces(r["roast"], r["content_text"], paths, layout=_layout_of(r))
        if not pieces:
            log(f"[staging] #{cid} 跳过：没有可发的内容")
            continue
        # 已经躺中转群里了（staging_msg_ids）就直接拿 id 转发，不重发；
        # 内存里的行可能是进中转之前取的（攒批路径），回库读一次最新值。
        mine = []
        try:
            mine = [int(x) for x in json.loads(r["staging_msg_ids"] or "[]") if x]
        except Exception:  # noqa: BLE001
            mine = []
        if not mine:
            try:
                with db() as conn:
                    _row = conn.execute(
                        "SELECT staging_msg_ids FROM candidate_pool WHERE id=?", (cid,)).fetchone()
                if _row:
                    mine = [int(x) for x in json.loads(_row["staging_msg_ids"] or "[]") if x]
            except Exception:  # noqa: BLE001
                mine = []
        if _single_plain_row(r):
            msgs = _single_msg_bubbles(pieces)
            if not msgs:
                log(f"[staging] #{cid} 没有可发的单条消息")
                continue
            if not mine and sg:
                # 没有中转记录：先按原消息格式发进中转群拿气泡 id（可查来源）
                for msg in msgs:
                    try:
                        d = OB.call("send_group_msg", {"group_id": sg, "message": msg},
                                    timeout=120) or {}
                    except Exception as exc:  # noqa: BLE001
                        log(f"[staging] #{cid} 补发中转群失败: {str(exc)[:60]}")
                        continue
                    if d.get("message_id") is not None:
                        mine.append(d["message_id"])
                    time.sleep(delay)
                if mine:
                    with db() as conn:
                        conn.execute("UPDATE candidate_pool SET staging_msg_ids=? WHERE id=?",
                                     (json.dumps(mine), cid))
            if not mine:
                log(f"[staging] #{cid} 过不了中转群，保留待放行")
                continue
            sent_any = False
            for t in targets:
                label = f"{t.get('kind')}:{t.get('id')}"
                group = t.get("kind") == "group"
                act = "send_group_msg" if group else "send_private_msg"
                base = {"group_id": t["id"]} if group else {"user_id": t["id"]}
                first_mid = None
                for msg in msgs:
                    try:
                        d = OB.call(act, {**base, "message": msg}, timeout=120) or {}
                        sent_any = True
                        if first_mid is None and isinstance(d, dict) and d.get("message_id") is not None:
                            first_mid = d.get("message_id")
                        time.sleep(delay)
                    except Exception as exc:  # noqa: BLE001
                        log(f"[staging] #{cid} 发到 {label} 失败: {str(exc)[:60]}")
                if first_mid is not None:
                    # 带查真假旁证的候选：引用刚发的这条史，在目标群附上判定+证据
                    _quote_fact_to_target(r, label, first_mid)
            if sent_any:
                ok_rows.append(r)
            else:
                log(f"[staging] #{cid} 所有目标都发送失败，保留待放行")
            continue
        if not mine and sg:
            # 没有中转记录：先原样发进中转群拿气泡 id（可查来源），再合并转发
            for pc in pieces:
                if pc["kind"] == "text":
                    msg = [{"type": "text", "data": {"text": _bubble_text(pc)[:800]}}]
                    tmo = 90
                else:
                    try:
                        with open(pc["path"], "rb") as f:
                            b64 = base64.b64encode(f.read()).decode()
                    except Exception as exc:  # noqa: BLE001
                        log(f"[staging] #{cid} 读图失败: {exc}")
                        continue
                    msg = [{"type": "image", "data": {"file": f"base64://{b64}"}}]
                    tmo = 120
                try:
                    d = OB.call("send_group_msg", {"group_id": sg, "message": msg},
                                timeout=tmo) or {}
                except Exception as exc:  # noqa: BLE001
                    log(f"[staging] #{cid} 补发中转群失败: {str(exc)[:60]}")
                    continue
                if d.get("message_id") is not None:
                    mine.append(d["message_id"])
                time.sleep(delay)
            if mine:
                with db() as conn:
                    conn.execute("UPDATE candidate_pool SET staging_msg_ids=? WHERE id=?",
                                 (json.dumps(mine), cid))
        if not mine:
            log(f"[staging] #{cid} 过不了中转群，保留待放行")
            continue
        if len(pieces) == 1 and len(mine) == 1:
            # 整条只有一个气泡：按原样复制到各目标群（不是拆散，本来就一条）
            pc = pieces[0]
            if pc["kind"] == "text":
                msg = [{"type": "text", "data": {"text": _bubble_text(pc)[:800]}}]
                tmo = 90
            else:
                with open(pc["path"], "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
                msg = [{"type": "image", "data": {"file": f"base64://{b64}"}}]
                tmo = 120
            sent_any = False
            for t in targets:
                label = f"{t.get('kind')}:{t.get('id')}"
                group = t.get("kind") == "group"
                act = "send_group_msg" if group else "send_private_msg"
                base = {"group_id": t["id"]} if group else {"user_id": t["id"]}
                mid = None
                try:
                    d = OB.call(act, {**base, "message": msg}, timeout=tmo) or {}
                    if isinstance(d, dict) and d.get("message_id") is not None:
                        mid = d.get("message_id")
                    sent_any = True
                    time.sleep(delay)
                except Exception as exc:  # noqa: BLE001
                    log(f"[staging] #{cid} 发到 {label} 失败: {str(exc)[:60]}")
                if mid is not None:
                    _quote_fact_to_target(r, label, mid)
            if sent_any:
                ok_rows.append(r)
            else:
                log(f"[staging] #{cid} 所有目标都发送失败，保留待放行")
            continue
        # 连发聚合的多条 / 多气泡：用中转群那几条 id 合成一张卡转发，
        # 保持整条原子性，同时不重发、不拆散。
        _fc_ids: dict = {}
        cards = _forward_card(mine, targets, out_ids=_fc_ids)
        if cards:
            ok_rows.append(r)
            for _lbl, _mids in _fc_ids.items():
                if _mids:
                    _quote_fact_to_target(r, _lbl, _mids[0])
        else:
            log(f"[staging] #{cid} 经中转群合并转发失败，保留待放行")
    return ok_rows


def forward_staged(cids: list, dry: bool = False, only=None) -> dict:
    """把已经躺中中转群里的条目，**原样合并成卡片**发到目标群。

    为什么不用 release_candidate：那个函数会重新把文字和图片发一遍到中转群，
    再打包转发。中转群里已经有这些消息了，重发等于同一段内容出现两份，
    而且每条各成一张卡——「这几条本来是同一批」的信息就丢了。

    这里按 `staging_batch` 分组：同一批的 message_id 拼成一个节点列表，
    一次 send_forward_msg 就是一张卡。没有记录（老数据、手删过）才退回重发。
    only：只发指定目标（"group:ID" 集合，审核群 /直发 12 1,3 用），None = 全部。
    """
    if OB is None:
        return {"ok": False, "error": "协议端没连上"}
    ids = [int(x) for x in (cids or [])][:200]
    if not ids:
        return {"ok": False, "error": "没选中条目"}
    targets = _cfg.get("targets") or []
    if not targets and not dry:
        return {"ok": False, "error": "没配投放目标（targets 为空）"}
    if only is not None:
        _only_set = {str(x) for x in (only or [])}
        targets = [t for t in targets
                   if f"{t.get('kind') or 'group'}:{t.get('id')}" in _only_set]
        if not targets:
            return {"ok": False, "error": "指定的目标群序号不存在（在审核群发 /发 看目标群列表）"}
    qmarks = ",".join("?" * len(ids))
    with db() as conn:
        rows = conn.execute(
            f"SELECT p.id, p.status, p.staging_msg_ids, p.staging_batch, p.source_group, "
            f"p.roast AS roast, p.category AS category, p.extra AS extra, p.ocr_text AS ocr_text, "
            f"r.content_text AS content_text, r.image_paths AS image_paths, "
            f"r.image_path AS image_path, r.forward_nodes AS forward_nodes, "
            f"r.card_json AS card_json, "
            f"r.seg_order AS seg_order, r.forward_summary AS forward_summary "
            f"FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            f"WHERE p.id IN ({qmarks}) AND p.status='staged'", tuple(ids)).fetchall()
    if not rows:
        return {"ok": False, "error": "选中的条目都不在「待发中转」状态", "refresh": True}

    groups: dict = {}
    fallback: list = []
    # 2026-12-24 第 3 条：人工确认转发前强制补查一次真假（不因人工放行跳过）
    rows = [_fact_prepare_row(r, tag="转发前", force=True) for r in rows]
    for r in rows:
        try:
            mids = [int(x) for x in json.loads(r["staging_msg_ids"] or "[]") if x]
        except Exception:  # noqa: BLE001
            mids = []
        if not mids:
            fallback.append(int(r["id"]))
            continue
        key = str(r["staging_batch"] or f"solo-{r['id']}")
        groups.setdefault(key, {"rows": [], "ids": []})["rows"].append(r)
        for m in mids:
            if m not in groups[key]["ids"]:
                groups[key]["ids"].append(m)

    if dry:
        return {"ok": True, "title": "演习", "refresh": False,
                "message": f"会用 {len(groups)} 张卡转发 {sum(len(g['ids']) for g in groups.values())} 条已在中转群的消息"
                           + (f"；{len(fallback)} 条没有记录，会重发" if fallback else "")}

    batch = max(1, int(_cfg.get("forward_batch_nodes", 30)))
    sent_rows: list = []
    errs: list = []
    cards = 0
    direct_rows = 0           # 按原消息格式直发（未压卡）的条数
    card_ids: dict = {}       # 目标标签 → 卡片 message_id 列表（引用回复要反查）
    row_labels: dict = {}     # 候选 id → 实际发到的目标标签（记账只记真正发出去的）
    single_as_card = bool((_cfg.get("forward") or {}).get("single_as_card", False))
    digest_cats = set(_cfg.get("batch_categories") or [])
    for key, g in groups.items():
        if _PAUSED.is_set():
            # 急停：这一批及后面的都不发了。它们仍留在 staged，不进 fallback（否则会被
            # 当成「没有中转记录」用本地内容重拼一张卡再发一遍），恢复后原样接着转。
            log(f"[staging] 急停：批次 {key} 起暂停转发，剩余条目保持待发中转")
            break
        # 2026-12-19 第 2 条：手动放行/审核群直发同样按目标查重（以前这条出口不查，
        # 于是自动投放会去重、手动点一下就又搬回原群了）。
        with db() as _dc:
            _todo_t = list(targets)
            _dup_bits = []
            for _r in g["rows"]:
                _todo_t, _w = _dedupe_targets_for_row(_dc, _r, _todo_t)
                _dup_bits.extend(_w)
        if not _todo_t:
            with db() as _dc:
                for _r in g["rows"]:
                    _dc.execute("UPDATE candidate_pool SET status='dup_target', defer_reason=? WHERE id=?",
                                (("目标群已有同款：" + "；".join(_dup_bits))[:120], int(_r["id"])))
            log(f"[staging] 批次 {key}：目标都已有同款（{'；'.join(_dup_bits)[:80]}）→ 跳过，不重复转发")
            sc_bus.bump("skipped")
            continue
        if _dup_bits:
            log(f"[staging] 批次 {key}：按目标去重跳过（{'；'.join(_dup_bits)[:80]}）")
        # 「单条史也打包成卡」关着时：整批都是原本不是聊天记录卡的史（且不是美图
        # 攒批分类）→ 逐条原样直发，不再合成「查看N条转发消息」。混合批次只要有
        # 一条是聊天记录卡或攒批分类，就整批照旧打包，避免一半卡一半散看着乱。
        _all_single = all(_single_plain_row(r) for r in g["rows"])
        if (_all_single or (not single_as_card
                and not any(r["category"] in digest_cats for r in g["rows"])
                and all(_plain_history_row(r) for r in g["rows"]))):
            ok_rows = _plain_send_rows(g["rows"], _todo_t)
            if ok_rows:
                sent_rows.extend(ok_rows)
                direct_rows += len(ok_rows)
                _lbls = [f"{t.get('kind')}:{t['id']}" for t in _todo_t]
                for _r in ok_rows:
                    row_labels[int(_r["id"])] = list(_lbls)
                log(f"[staging] 批次 {key}：{len(g['rows'])} 条原本不是聊天记录卡，"
                    f"按原消息格式直发（单条多图/图文混排不压卡）→ {len(_lbls)} 个目标")
                continue
            fallback.extend(int(r["id"]) for r in g["rows"])
            errs.append(f"批次 {key}：逐条直发没发出去")
            continue
        nodes = [{"type": "node", "data": {"id": str(i)}} for i in g["ids"]]
        chunks = [nodes[k:k + batch] for k in range(0, len(nodes), batch)]
        ok_any = False
        _g_cards: dict = {}          # 这一批各目标实际发出的卡 id（查真假引用要用）
        for t in _todo_t:
            base = {"group_id": t["id"]} if t.get("kind") == "group" else {"user_id": t["id"]}
            label = f"{t.get('kind')}:{t['id']}"
            for nb in chunks:
                try:
                    d = OB.call("send_forward_msg", {**base, "messages": nb}, timeout=180) or {}
                    if isinstance(d, dict) and d.get("message_id"):
                        card_ids.setdefault(label, []).append(d["message_id"])
                        _g_cards.setdefault(label, []).append(d["message_id"])
                    cards += 1
                    ok_any = True
                    time.sleep(0.8)
                except Exception as exc:  # noqa: BLE001
                    errs.append(f"{label}：{str(exc)[:60]}")
        if ok_any:
            sent_rows.extend(g["rows"])
            _lbls = [f"{t.get('kind')}:{t['id']}" for t in _todo_t]
            for _r in g["rows"]:
                row_labels[int(_r["id"])] = list(_lbls)
                # 带查真假旁证的候选：在目标群引用刚发的那张卡，附判定+证据
                for _lbl in _lbls:
                    _mids = _g_cards.get(_lbl) or []
                    if _mids:
                        _quote_fact_to_target(_r, _lbl, _mids[-1])
            log(f"[staging] 批次 {key}：{len(g['ids'])} 条中转消息合并成 {len(chunks)} 张卡 → "
                f"{len(_lbls)} 个目标")
        else:
            fallback.extend(int(r["id"]) for r in g["rows"])

    # 没有中转记录的老数据（或没发出去过的「待发中转」）：用本地内容拼卡。
    # **勾选了几条就合成一张卡**，每条占若干页——一条一张卡的话，勾十条就是刷十张。
    # 每条内部再按「吐槽 / 群友N：原文 / 每张图」分页，点开卡片能一页一页往下读。
    fb_rows = [r for r in rows if int(r["id"]) in set(fallback)]
    _fb_todo = list(targets)
    _fb_dups = []
    if fb_rows:
        with db() as _dc:
            for _r in fb_rows:
                _fb_todo, _w = _dedupe_targets_for_row(_dc, _r, _fb_todo)
                _fb_dups.extend(_w)
        if not _fb_todo:
            with db() as _dc:
                for _r in fb_rows:
                    _dc.execute("UPDATE candidate_pool SET status='dup_target', defer_reason=? WHERE id=?",
                                (("目标群已有同款：" + "；".join(_fb_dups))[:120], int(_r["id"])))
            log(f"[staging] 本地拼卡兜底：目标都已有同款（{'；'.join(_fb_dups)[:80]}）→ 跳过")
            fb_rows = []
    if fb_rows and _fb_todo and OB is not None:
        nodes = []
        for r in fb_rows:
            try:
                paths = [x for x in json.loads(r["image_paths"] or "[]") if x and os.path.exists(x)]
            except Exception:  # noqa: BLE001
                paths = []
            if not paths and r["image_path"] and os.path.exists(r["image_path"]):
                paths = [r["image_path"]]
            nodes.extend(_card_nodes(r["roast"], r["content_text"], paths,
                                     cap=int(_cfg.get("max_images_publish", 9)),
                                     layout=_layout_of(r)))
        if nodes:
            _fb_ids: dict = {}
            ok_labels, errs2 = _send_card_nodes(nodes, _fb_todo, tag="staging",
                                                out_ids=_fb_ids)
            errs.extend(errs2)
            if ok_labels:
                for _k, _v in _fb_ids.items():
                    card_ids.setdefault(_k, []).extend(_v)
                cards += 1
                sent_rows.extend(fb_rows)
                for _r in fb_rows:
                    row_labels[int(_r["id"])] = list(ok_labels)
                    for _lbl in ok_labels:
                        _mids = _fb_ids.get(_lbl) or []
                        if _mids:
                            _quote_fact_to_target(_r, _lbl, _mids[0])
                fallback = []
                log(f"[staging] {len(fb_rows)} 条没有中转记录，用本地内容合成 1 张卡"
                    f"（{len(nodes)} 页）→ {', '.join(ok_labels)}")

    if sent_rows:
        now = now_str()
        _flat_cards = [m for v in card_ids.values() for m in (v or [])]
        with db() as conn:
            for r in sent_rows:
                conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                             "defer_reason='', sent_message_id=?, sent_ids=? WHERE id=?",
                             (now, (_flat_cards[0] if _flat_cards else None),
                              json.dumps(_flat_cards, ensure_ascii=False), r["id"]))
                try:
                    paths = json.loads(r["image_paths"] or "[]")
                except Exception:  # noqa: BLE001
                    paths = []
                for label in (row_labels.get(int(r["id"]))
                              or [f"{t.get('kind')}:{t['id']}" for t in targets]):
                    index_one(conn, r["content_text"] or "", paths[0] if paths else "",
                              None, "sent", label, ocr_text=_row_ocr_text(r), category=r["category"] or "")
                    dedupe_store_remember_cid(conn, r["id"], target=label)
            conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,?,?) "
                         "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+?, "
                         "updated_at=excluded.updated_at",
                         (sent_rows[0]["source_group"], len(sent_rows), now, len(sent_rows)))
        if _cfg.get("delete_images_after_send", True):
            for r in sent_rows:
                try:
                    for pth in json.loads(r["image_paths"] or "[]"):
                        _rm_file(pth)
                except Exception:  # noqa: BLE001
                    pass
        if cards and direct_rows:
            log(f"[staging] 已把 {len(sent_rows)} 条中转内容发出（{cards} 张卡 + {direct_rows} 条原消息格式直发）")
        elif direct_rows:
            log(f"[staging] 已把 {direct_rows} 条中转内容按原消息格式直发")
        else:
            log(f"[staging] 已把 {len(sent_rows)} 条中转内容合并转发（{cards} 张卡）")

    sent_back = 0
    for cid in fallback:
        # 没有中转记录的老数据：先用本地内容就地拼一张卡（不经过中转群），
        # 协议端不认 base64 节点时再退回「重发到中转再转发」。
        rr = _card_from_local(cid, targets)
        if not rr.get("ok"):
            rr = release_candidate(cid, dry=dry, only=only)
        if rr.get("ok"):
            sent_back += 1
        else:
            errs.append(f"#{cid}：{rr.get('error')}")

    total = len(sent_rows) + sent_back
    if not total:
        return {"ok": False, "error": "；".join(errs) or "没有可转发的条目", "refresh": True}
    if cards and direct_rows:
        msg = f"{len(sent_rows)} 条已发到目标群（{cards} 张卡 + {direct_rows} 条原消息格式）"
    elif direct_rows:
        msg = f"{direct_rows} 条按原消息格式发到目标群"
    else:
        msg = f"{len(sent_rows)} 条合并成 {cards} 张卡"
    if fallback:
        msg += f"；{len(fallback)} 条重发后发出"
    return {"ok": True, "title": "已发到目标群", "message": msg,
            "refresh": True, "errors": errs[:5]}


def publish_via_staging(text_segs, imgs, targets, dry=False, nodes=None, staged_only=None,
                        pieces=None, single_msg=False) -> dict:
    """先发到中转群，再把这些消息合并转发到各目标（一整条聊天记录，图片保持原分辨率）。

    staged_only 显式传入时以它为准：publish_one 里的「先发中转」是
    stage_first 或 staging_only 共同决定的，不能只读配置里的 staging_only。

    pieces 是「按顺序一条一条发」的气泡序列（见 _pieces）。给了它就按它发，
    text_segs / imgs 只作为老调用方的兜底。

    single_msg=True 表示原消息是一条普通单条消息（单条多图 / 图文混排）：
    发中转和发目标群都还原成同一条消息数组（保持原图文顺序），不拼合并卡片。

    返回 {"result": failed|staged|published, "ids": [...]}。
    ids 是中转群那几条消息的 message_id —— 必须带出去存库：
    只发中转之后用户随时可能改成「直发目标群」，那时候要拿这几条 id
    直接合并成一张卡，而不是把同样的内容再发一遍。
    """
    sg = int(_cfg.get("staging_group", 0))
    if not sg:
        return {"result": "failed", "ids": []}
    delay = max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0
    ids = []
    node_imgs = 0
    
    # 1. 如果有节点（合并转发），只把节点（文字+图）发到中转群，不再单独发 text_segs
    if nodes:
        # 第 13 条：卡片里的发言人标识。
        # 匿名开关一开，上游把所有昵称都换成了「群友」，再按名字编号就全成了「群友1」
        # ——所以名字是占位符时按页码编号（群友1、群友2…），才看得出这是第几条。
        fw = _cfg.get("forward") or {}
        style = str(fw.get("anon_style", "nickname") or "nickname")
        numeric = {}
        seq = 0
        # 节点里自带的图有几张。节点已经把图带上了就别再单独补发一遍，
        # 否则中转群和卡片里都会多出一份同样的图。
        node_imgs = 0
        nd_delay = max(0, int(fw.get("per_msg_delay_ms", 500) or 0)) / 1000.0
        for node in nodes:
            nd = node.get("data") or {}
            raw = str(nd.get("name") or "").strip()
            if raw in _ANON_NAMES:
                seq += 1
                label = f"群友{seq}"
            elif style == "numeric":
                if raw not in numeric:
                    seq += 1
                    numeric[raw] = (f"群友{seq}" if seq <= 99
                                    else f"群友{chr(64 + ((seq - 1) % 26 + 1))}")
                label = numeric[raw]
            else:
                label = raw
            msg = []
            for seg in nd.get("content") or []:
                if seg.get("type") == "text" and seg.get("data", {}).get("text"):
                    msg.append({"type": "text", "data": {"text": f"{label}：{seg['data']['text']}"}})
                elif seg.get("type") in ("image", "mface"):
                    # 图片前面不再塞「群友：[图片]」——图自己会显示，那行字只会碍眼
                    msg.append(seg)
                    node_imgs += 1
            if not msg:
                continue
            try:
                d = OB.call("send_group_msg", {"group_id": sg, "message": msg}, timeout=120) or {}
            except Exception as exc:  # noqa: BLE001
                log(f"[fwd] 中转群发送节点失败: {exc}")
                continue
            if d.get("message_id") is not None:
                ids.append(d["message_id"])
            time.sleep(nd_delay or delay)
        
        if not ids:
            log("[fwd] 节点一条都没发出去，退回图片模式")
        else:
            log(f"[fwd] 已按顺序发 {len(ids)} 条到中转群")

    # 2. 没有节点：按气泡序列一条一条发（吐槽 / 群友N：原文 / 每张图）
    #    以前把 text_segs 合成一条消息发，吐槽和原文挤在同一个气泡里，看不出谁说的。
    if not nodes and not ids:
        if pieces is not None:
            if single_msg:
                # 单条原消息：多图/图文混排合并成同一条消息数组，保持原顺序
                msgs = _single_msg_bubbles(pieces)
            else:
                msgs = []
                for pc in pieces:
                    if pc["kind"] == "text":
                        msgs.append([{"type": "text", "data": {"text": _bubble_text(pc)[:800]}}])
                    else:
                        try:
                            with open(pc["path"], "rb") as f:
                                b64 = base64.b64encode(f.read()).decode()
                        except Exception as exc:  # noqa: BLE001
                            log(f"[fwd] 读图失败: {exc}")
                            continue
                        msgs.append([{"type": "image", "data": {"file": f"base64://{b64}"}}])
            for msg in msgs:
                tmo = 120 if any(x.get("type") == "image" for x in msg) else 90
                d = OB.call("send_group_msg", {"group_id": sg, "message": msg}, timeout=tmo) or {}
                if d.get("message_id") is not None:
                    ids.append(d["message_id"])
                time.sleep(delay)
        elif text_segs:
            d = OB.call("send_group_msg", {"group_id": sg, "message": text_segs}, timeout=90) or {}
            if d.get("message_id") is not None:
                ids.append(d["message_id"])
            time.sleep(delay)

    # 3. 单独补发图片：只在「给了 pieces 但图不在里面」或「节点是纯文字」时需要。
    #    给了 pieces、或节点已经把图带上时，再发一遍就是重复。
    _skip_imgs = (pieces is not None) or (bool(nodes) and node_imgs > 0)
    for img in ([] if _skip_imgs else imgs):
        try:
            with open(img, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
        except Exception as exc:  # noqa: BLE001
            log(f"[fwd] 读图失败: {exc}")
            continue
        d = OB.call("send_group_msg",
                    {"group_id": sg, "message": [{"type": "image", "data": {"file": f"base64://{b64}"}}]},
                    timeout=120) or {}
        if d.get("message_id") is not None:
            ids.append(d["message_id"])
        time.sleep(delay)
        
    if not ids:
        log("[fwd] 中转群没发出任何消息")
        return {"result": "failed", "ids": []}

    # 3.5 只发中转（BUG-2 修复）：staging_only 打开时到此为止
    # 以前这里没有判断，中转后照样转发目标群，"只发中转"形同虚设。
    _staged_only = (bool(_cfg.get("staging_only", False)) if staged_only is None
                    else bool(staged_only))
    if _staged_only:
        log(f"[staging] 只发中转：{len(ids)} 条已留在中转群，不转发目标群（面板可手动转发）")
        return {"result": "staged", "ids": ids}

    # 4. 到目标群：单条原消息按原格式再发一遍；其余打包合并转发
    if single_msg and pieces is not None:
        msgs = _single_msg_bubbles(pieces)
        if dry:
            log(f"[dry] 会用 {len(msgs)} 条消息（单条原格式）发到 {len(targets)} 个目标")
            return {"result": "published", "ids": ids}
        ok_targets = []
        card_ids: dict = {}
        for t in targets:
            label = f"{t['kind']}:{t['id']}"
            group = t.get("kind") == "group"
            act = "send_group_msg" if group else "send_private_msg"
            base = {"group_id": t["id"]} if group else {"user_id": t["id"]}
            got = 0
            for mi, msg in enumerate(msgs, 1):
                try:
                    d = OB.call(act, {**base, "message": msg}, timeout=120) or {}
                    if isinstance(d, dict) and d.get("message_id"):
                        card_ids.setdefault(label, []).append(d["message_id"])
                    got += 1
                    time.sleep(delay)
                except Exception as exc:  # noqa: BLE001
                    log(f"[fwd] {label} 第 {mi}/{len(msgs)} 条单条消息发送失败: {exc}")
            if got:
                ok_targets.append(label)
                log(f"[fwd] {label} 已按原消息格式发 {got}/{len(msgs)} 条")
        if _cfg.get("staging_recall", True):
            for i in ids:
                try:
                    OB.call("delete_msg", {"message_id": i}, timeout=20)
                except Exception:  # noqa: BLE001
                    pass
        return ({"result": "published", "ids": ids, "cards": card_ids} if ok_targets
                else {"result": "failed", "ids": ids})

    fwd_nodes = [{"type": "node", "data": {"id": str(i)}} for i in ids]
    batch = max(1, int(_cfg.get("forward_batch_nodes", 30)))
    node_batches = [fwd_nodes[k:k + batch] for k in range(0, len(fwd_nodes), batch)]
    
    if dry:
        log(f"[dry] 会用 {len(fwd_nodes)} 条中转消息合并转发 → {len(targets)} 个目标，分 {len(node_batches)} 张卡片")
        return {"result": "published", "ids": ids}
        
    ok_targets = []
    card_ids: dict = {}
    for t in targets:
        label = f"{t['kind']}:{t['id']}"
        base = {"group_id": t["id"]} if t["kind"] == "group" else {"user_id": t["id"]}
        got = 0
        for bi, nb in enumerate(node_batches, 1):
            try:
                d = OB.call("send_forward_msg", {**base, "messages": nb}, timeout=180) or {}
                if isinstance(d, dict) and d.get("message_id"):
                    card_ids.setdefault(label, []).append(d["message_id"])
                got += 1
                time.sleep(0.8)
            except Exception as exc:  # noqa: BLE001
                log(f"[fwd] {label} 第 {bi}/{len(node_batches)} 批失败: {exc}")
        if got:
            ok_targets.append(label)
            log(f"[fwd] {label} 已发 {got}/{len(node_batches)} 张卡片")
            
    # 5. 撤回中转群消息
    if _cfg.get("staging_recall", True):
        for i in ids:
            try:
                OB.call("delete_msg", {"message_id": i}, timeout=20)
            except Exception:  # noqa: BLE001
                pass
    return ({"result": "published", "ids": ids, "cards": card_ids} if ok_targets
            else {"result": "failed", "ids": ids})

def stitch_images(paths, max_w=None, gap=8, max_total_h=22000):
    """把多张图纵向拼成一张，返回临时文件路径；失败返回 ""。"""
    if len(paths) < 2:
        return paths[0] if paths else ""
    max_w = int(max_w or _cfg.get("stitch_width", 1000))
    try:
        tiles = []
        for p in paths:
            im = Image.open(p).convert("RGB")
            if im.width > max_w:
                im = im.resize((max_w, int(im.height * max_w / im.width)), Image.LANCZOS)
            tiles.append(im)
        total = sum(t.height for t in tiles) + gap * (len(tiles) - 1)
        while total > max_total_h and len(tiles) > 1:
            tiles.pop()
            total = sum(t.height for t in tiles) + gap * (len(tiles) - 1)
        canvas = Image.new("RGB", (max_w, total), (255, 255, 255))
        y = 0
        for t in tiles:
            canvas.paste(t, ((max_w - t.width) // 2, y))
            y += t.height + gap
        out = os.path.join(_cfg["image_dir"], f"stitch_{datetime.now():%Y%m%d%H%M%S}_{uuid.uuid4().hex[:6]}.jpg")
        canvas.save(out, "JPEG", quality=88)
        return out
    except Exception as exc:  # noqa: BLE001
        log(f"[stitch] 拼接失败: {exc}")
        return ""


# 视频不一定老老实实是 type=video。QQ 里 bilibili/抖音那种分享是**小程序卡片**
# （json/xml 段），协议层根本没有 video 字段——以前这种消息既没文字也没图，
# 会被当成空消息静默丢掉，用户看到的现象就是「群里明明发了视频，搬屎一声不吭」。
_CARD_VIDEO_HINTS = (
    "bilibili", "b23.tv", "douyin", "iesdouyin", "ixigua", "kuaishou",
    "weishi", "qq.com/video", "video.qq.com", "shortvideo", "视频",
)


def _card_payload(seg) -> str:
    d = seg.get("data") or {}
    try:
        return json.dumps(d, ensure_ascii=False).lower()
    except Exception:  # noqa: BLE001
        return str(d).lower()


def _card_is_video(seg) -> bool:
    """json/xml/小程序卡片里是不是「视频分享」。"""
    if (seg.get("type") or "") not in ("json", "xml", "light_app", "miniapp"):
        return False
    raw = _card_payload(seg)
    return any(h in raw for h in _CARD_VIDEO_HINTS)


def _card_title(seg) -> str:
    """卡片标题：通知里得能让用户认出来是哪条视频。"""
    d = seg.get("data") or {}
    raw = d.get("data") if isinstance(d.get("data"), str) else ""
    for text in (raw, json.dumps(d, ensure_ascii=False) if d else ""):
        if not text:
            continue
        try:
            obj = json.loads(text)
        except Exception:  # noqa: BLE001
            continue
        meta = obj.get("meta") or {}
        for key in ("detail_1", "news", "video"):
            node = meta.get(key) if isinstance(meta, dict) else None
            if isinstance(node, dict):
                t = node.get("title") or node.get("desc")
                if t:
                    return str(t)[:40]
        for key in ("prompt", "title", "desc"):
            if obj.get(key):
                return str(obj[key])[:40]
    return "视频卡片"


def all_video_segs(segments):
    """只要真正的视频文件/短视频段（video / shortvideo）。

    2026-12-25：B站/抖音等「视频分享卡片」（json/xml 段）不在此列——它在 QQ 端是
    一张分享卡片，不是直发的视频文件，应按卡片原样转发并正常判分，不能当视频拦掉。
    """
    return [s for s in (segments or []) if (s.get("type") or "") in ("video", "shortvideo")]


def video_urls_of(segments):
    out = []
    for seg in all_video_segs(segments):
        d = seg.get("data") or {}
        url = d.get("url") or d.get("file") or d.get("path")
        if url:
            out.append(str(url))
    return out


def _video_cover_thumb(segments, videos=None) -> str:
    """尝试从协议端视频段自带的封面/缩略图字段取一张图（绝不下载原视频）。

    各协议端（NapCat / SnowLuma / Lagrange）有的会在 video 段的 data 里带
    cover / thumb / pic / preview 等字段（URL 或 base64://）。拿到就下载/解码
    到临时文件供审核群提醒当配图；没有、下载失败、不是图片 → 返回 ""。
    """
    cands = []

    def _walk(obj, depth=0):
        if depth > 6:
            return
        if isinstance(obj, dict):
            if (obj.get("type") or "") in ("video", "shortvideo") or _card_is_video(obj):
                d = obj.get("data") or {}
                for k in ("cover", "thumb", "thumb_url", "cover_url", "pic", "preview",
                          "image", "image_url"):
                    v = d.get(k)
                    if isinstance(v, str) and v.strip():
                        cands.append(v.strip())
                    elif isinstance(v, dict):
                        vv = v.get("url") or v.get("file")
                        if vv:
                            cands.append(str(vv))
            for k in ("data", "content", "message", "messages"):
                v = obj.get(k)
                if isinstance(v, (list, dict)):
                    _walk(v, depth + 1)
        elif isinstance(obj, list):
            for it in obj:
                _walk(it, depth + 1)

    _walk(segments or [])
    if not cands:
        return ""
    import tempfile
    for raw in cands[:6]:
        tmp = ""
        try:
            if raw.startswith("base64://"):
                data = base64.b64decode(raw[9:])[:3 * 1024 * 1024]
            elif raw.startswith("http://") or raw.startswith("https://"):
                r = requests.get(raw, timeout=5, stream=True)
                if r.status_code != 200:
                    continue
                chunks, total = [], 0
                for ch in r.iter_content(65536):
                    chunks.append(ch)
                    total += len(ch)
                    if total > 3 * 1024 * 1024:
                        break
                data = b"".join(chunks)
            else:
                continue
            if not data:
                continue
            with Image.open(BytesIO(data)) as im:
                im.verify()
            fd, tmp = tempfile.mkstemp(prefix="scvthumb_", suffix=".jpg")
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            return tmp
        except Exception:  # noqa: BLE001
            if tmp:
                try:
                    _rm_file(tmp)
                except OSError:
                    pass
            continue
    return ""


def all_image_segs(segments):
    return [s for s in (segments or []) if s.get("type") == "image"]


def _seg_sticker_meta(seg) -> str:
    """协议端在图片段里带的「这是表情包」标记（0 token、不看尺寸）。

    OneBot v11 各实现（NapCat / Lagrange / SnowLuma 等）的图片段通常带
    data.sub_type（0 普通图 / 1 表情包）和 data.summary（如「[动画表情]」）；
    mface（商城表情）本身就是表情。有这些标记就不用再靠「小方图」猜。
    """
    if not isinstance(seg, dict):
        return ""
    if seg.get("type") == "mface":
        return "商城表情(mface)"
    d = seg.get("data") or {}
    st = d.get("sub_type")
    if st is not None and str(st) in ("1", "sticker", "表情"):
        return f"协议标记·表情包(sub_type={st})"
    sm = str(d.get("summary") or "")
    if "动画表情" in sm or sm.strip() == "[表情]":
        return f"协议标记·表情包(summary={sm[:10]})"
    return ""


def _seg_could_be_anim(seg) -> bool:
    """协议标记为表情包的图片段，有没有可能是动图（GIF/WebP 动画）。

    明确是 .jpg/.png 且 summary 没写「动画表情」→ 静态，不下载；
    其它（.gif / 没写扩展名 / summary 写动画表情）才值得花一次下载核实帧数。
    """
    d = (seg or {}).get("data") or {}
    sm = str(d.get("summary") or "")
    if "动画表情" in sm or "动图" in sm:
        return True
    # 只拼非空字段：直接 " ".join 会让 "a.jpg" 变成 "a.jpg  "，尾随空格使下面的 $ 锚点
    # 匹配不到 .jpg → 静态表情包被误判成「可能是动图」去下载核实（2026-12-19 修复）。
    blob = " ".join(str(d.get(k)) for k in ("file", "url", "file_name")
                    if str(d.get(k) or "").strip()).lower()
    if re.search(r"\.(jpe?g|png)(?:\?|&|$)", blob):
        return False
    return True


def _seg_looks_anim(seg) -> bool:
    """不下载、只凭字段判断「像动图」：summary 写了动画表情/动图，或文件名/地址以 .gif 结尾。
    协议端给动图套了图片段、又没带表情包标记（sub_type/summary）时，用它先认出来。"""
    d = (seg or {}).get("data") or {}
    sm = str(d.get("summary") or "")
    if "动画表情" in sm or "动图" in sm:
        return True
    for _k in ("file", "url", "file_name"):
        _v = str(d.get(_k) or "").strip().lower()
        if _v and re.search(r"\.gif(?:\?|&|#|$)", _v):
            return True
    return False


def _seg_is_animated(seg) -> bool:
    """下载原始字节看是不是多帧图（不落盘、不转 JPG；任何失败按静态处理）。

    QQ 的动图不管怎么发，协议端都可能挂成「表情包」的样子（sub_type=1 /
    summary=[动画表情]），所以不能只看标记就丢——真动图要进动图分流。
    """
    try:
        data = (seg or {}).get("data") or {}
        url = data.get("url")
        if not url and data.get("file") and OB is not None:
            info = OB.call("get_image", {"file": data["file"]}) or {}
            url = info.get("url")
        if not url:
            return False
        resp = requests.get(url, timeout=15, stream=True)
        resp.raise_for_status()
        buf = BytesIO()
        limit = int(_cfg.get("image_max_bytes") or 20 * 1024 * 1024)
        total = 0
        for chunk in resp.iter_content(65536):
            total += len(chunk)
            if total > limit:
                return False
            buf.write(chunk)
        buf.seek(0)
        with Image.open(buf) as im:
            return bool(getattr(im, "is_animated", False)
                        and int(getattr(im, "n_frames", 1) or 1) > 1)
    except Exception:  # noqa: BLE001
        return False


def _split_anim_stickers(sticker_segs) -> tuple:
    """把协议标记的表情包拆成 (静态表情包, 确认是动图的表情包)。

    静态的照旧 0 token 丢弃；确认是多帧动图的保留下来，交给后面的动图分流
    （三次元 → 审核群；二次元/3D → 中段三帧继续判定）。
    """
    static, anim = [], []
    for s in (sticker_segs or []):
        if _seg_could_be_anim(s) and _seg_is_animated(s):
            anim.append(s)
        else:
            static.append(s)
    return static, anim


def _seg_has_image_meta(seg) -> bool:
    """协议端有没有给这个图片段附带类型元数据（sub_type / summary）。"""
    if not isinstance(seg, dict):
        return False
    if seg.get("type") == "mface":
        return True
    d = seg.get("data") or {}
    return ("sub_type" in d) or bool(str(d.get("summary") or "").strip())


def _agg_sticker_only(evt: dict) -> bool:
    """2026-12-19 第 1 条：这条消息是不是「只有表情包/动画表情」——不进连发聚合窗。

    单条纯表情包的口径是「不进判定流程」（静态和动图都 0 token 丢）；
    可它在 AGG.feed 之前还没被摘掉，会开窗、把后面同一个人发的正常图文并进同一包，
    结果整个表情包连发被当成判定对象整包判、甚至触发「三次元动图」整包转审。
    只认「全部媒体段都是表情包图片/mface（协议表情标记，或文件名/摘要看得出是动图），
    且没有文字/合并记录/视频/文件」；混在图文里的表情包、图文混排/多图/合并记录里的动图
    不算，照常随包走判定。
    """
    segs = evt.get("message")
    if not isinstance(segs, list) or not segs:
        return False
    has_sticker = False
    for s in segs:
        if not isinstance(s, dict):
            return False
        t = s.get("type")
        if t == "text":
            if str((s.get("data") or {}).get("text") or "").strip():
                return False
        elif t in ("image", "mface"):
            if not (_seg_sticker_meta(s) or _seg_looks_anim(s)):
                return False
            has_sticker = True
        elif t in ("face", "bface", "sface"):
            continue                     # 小黄脸等纯表情，跟表情包一起放行
        elif t == "reply":
            continue                     # 引用某条消息再甩一个表情包：仍算单发表情包
        else:
            return False                 # forward / video / file / at 等：算正常内容
    return has_sticker


def _agg_image_only(evt: dict) -> bool:
    """整条消息只有图片/表情（image/mface，可带小黄脸/引用），没有任何文字、
    合并记录、视频、文件、@ 等。用来兜「单发动态图但协议端没带表情标记」的情况：
    实测全部是多帧动图时按单发动态图表情包丢，不进动图判定流程。"""
    segs = evt.get("message")
    if not isinstance(segs, list) or not segs:
        return False
    has_img = False
    for s in segs:
        if not isinstance(s, dict):
            return False
        t = s.get("type")
        if t == "text":
            if str((s.get("data") or {}).get("text") or "").strip():
                return False
        elif t in ("image", "mface"):
            has_img = True
        elif t in ("face", "bface", "sface", "reply"):
            continue
        else:
            return False
    return has_img


def meme_check(images, body_text: str) -> str:
    """表情包判定。返回空串 = 不是表情包；否则返回一句给人看的说明。

    为什么只看尺寸：表情包（熊猫头、阴间滤镜、北极熊张嘴）几乎都是
    200–400px 的方图；真正的截图、画作、长图文要么更长边，要么长宽比明显不是 1:1。
    这个判据不花 token、不依赖 OCR，也不会因为「图里没字」把冷知识图误杀。

    两个前提才丢：
      · **所有**图都是小方图（有一条不像就不动，宁可放过）
      · 正文不足 40 字（正文够长说明这是「配图」，不是光秃秃一张表情包）
    """
    if not images:
        return ""
    if len((body_text or "").strip()) >= 40:
        return ""
    cfg = _cfg.get("images") or {}
    if not bool(cfg.get("meme_size_guard", True)):
        return ""
    max_side = int(cfg.get("meme_max_side", 400) or 400)
    ratio_pct = int(cfg.get("meme_ratio_pct", 12) or 12)
    sizes = []
    for path in images:
        try:
            with Image.open(path) as im:
                # 动图不按表情包丢：要走后面的动图分流（三次元→审核群，二次元/3D→中段三帧）
                if getattr(im, "is_animated", False) or int(getattr(im, "n_frames", 1) or 1) > 1:
                    return ""
                w, h = im.size
        except Exception:  # noqa: BLE001
            return ""                       # 读不出尺寸就不判，别赌
        if max(w, h) > max_side:
            return ""
        if abs(w - h) > max(6, int(max(w, h) * ratio_pct / 100.0)):
            return ""                       # 长宽差得多：截图/画作，不是方表情包
        sizes.append(f"{w}x{h}")
    return "、".join(sizes[:3])


def download_images(segments, budget):
    """下载消息里所有图片（最多 budget 张），返回本地路径列表。"""
    out = []
    total_to_download = min(len(all_image_segs(segments)), budget)
    for idx, seg in enumerate(all_image_segs(segments)):
        if len(out) >= budget:
            break
        # 【新增】进度显示
        log(f"  [img] 正在下载图片 {len(out)+1}/{total_to_download}...")
        path = download_image(seg)
        if path:
            out.append(path)
    return out


def compress_forward(seg: dict, depth: int = 0, alias: dict | None = None,
                     budget: list | None = None, stats: dict | None = None,
                     ctx: dict | None = None) -> tuple[str, list, list, list]:
    """把合并转发压成「昵称：内容」的文本，并返回里面所有图片段。

    alias 是「发送者 → 用户1/用户2」的映射表，随递归传下去：
    同一个人在内层和外层必须叫同一个名字，否则读者会以为是两个人。

    depth / budget 管「套娃」：合并记录里还套合并记录时逐层解开，
    层数受 forward.max_depth 限制，总请求次数受 forward.max_calls 限制——
    嵌套是乘法关系，没有上限时一条消息能把协议端刷爆。
    """
    data = seg.get("data") or {}
    alias = {} if alias is None else alias
    anon = _priv_on("anonymize_sender")
    fo = _cfg.get("forward") or {}
    max_depth = max(1, int(fo.get("max_depth", 2) or 2))
    if budget is None:
        budget = [max(1, int(fo.get("max_calls", 8) or 8))]
    # 嵌套聊天记录被协议端塞成 XML 预览卡：没有可展开的 id，只能保留标题/预览，
    # 并记进 stats 让上层决定转审核群（默认）还是带着预览照常发。
    _xf = _xml_forward_info(seg)
    _probed_nodes = None
    if _xf:
        # 2026-12-26 实验：先探一下协议端有没有扩展能力（getMultiMsg / get_forward_msg 变体）
        # 能把这张 XML 预览卡的内层节点取回来；取不到/协议端不支持 → 自动降级回下面老逻辑。
        if bool(fo.get("nested_probe", True)):
            try:
                import sc_fwdprobe as _fp
                _probed_nodes = _fp.expand_xml_forward(
                    seg, _xf, ctx=(ctx or {}), ob=OB,
                    cfg={"timeout": float(fo.get("nested_probe_timeout_seconds", 4.0) or 4.0)},
                    log_fn=log)
            except Exception as exc:  # noqa: BLE001
                log(f"[fwd-probe] 探测异常（降级为原逻辑）：{type(exc).__name__}: {str(exc)[:80]}")
                _probed_nodes = None
        if _probed_nodes:
            if stats is not None:
                stats["probed_expanded"] = int(stats.get("probed_expanded") or 0) + 1
            log(f"[fwd-probe] 取回嵌套聊天记录内层 {len(_probed_nodes)} 个节点（{_xf['title']}）"
                f" → 当普通合并记录继续展开，不再按「取不回」转审")
        else:
            if stats is not None:
                stats["xml_forwards"] = int(stats.get("xml_forwards") or 0) + 1
                stats["incomplete"] = True
                stats.setdefault("xml_titles", []).append(
                    _xf["title"] + (f"（{_xf['count']} 条）" if _xf.get("count") else ""))
                stats.setdefault("xml_items", []).append(
                    {"title": _xf["title"], "count": int(_xf.get("count") or 0)})
            _head = (f"〔聊天记录·未展开〕{_xf['title']}"
                     + (f"（共 {_xf['count']} 条）" if _xf.get("count") else "")
                     + "〔协议端只给了 XML 预览卡，取不回内层消息〕")
            _lines = [_head] + [f"  {x}" for x in (_xf.get("preview") or [])]
            log(f"[fwd] 嵌套聊天记录是 XML 预览卡（{_xf['title']}，共 {_xf.get('count') or '?'} 条），"
                f"协议端没给可展开的 id → 保留标题/预览并标记 incomplete")
            return "\n".join(_lines), [], [], []
    raw_nodes = None
    if _probed_nodes is not None:
        raw_nodes = _probed_nodes
    else:
        fid = data.get("id") or data.get("forward_id")
        if not fid:
            raw = data.get("content")
            return (dedupe_lines(str(raw)) if raw else ""), [], [], []
        if budget[0] <= 0:
            log(f"[fwd] 本次解包已达到 {fo.get('max_calls', 8)} 次请求上限，更深的转发不再取")
            if stats is not None:
                stats["incomplete"] = True
            return "", [], [], []
        budget[0] -= 1
        payload = None
        for attempt in (1, 2):
            try:
                payload = OB.call("get_forward_msg", {"id": fid}, timeout=120) or {}
                break
            except Exception as exc:  # noqa: BLE001
                log(f"[fwd] 第 {attempt} 次取转发失败: {exc}（id={str(fid)[:30]}）")
                time.sleep(2)
        if payload is None:
            return "", [], [], []
        raw_nodes = payload.get("messages") or payload.get("message") or []
    if stats is not None:
        stats["forwards"] = int(stats.get("forwards") or 0) + 1
        stats["depth"] = max(int(stats.get("depth") or 0), depth + 1)
        stats["messages"] = int(stats.get("messages") or 0) + len(raw_nodes)
        for _n in raw_nodes:
            _ms = _n.get("message") if isinstance(_n, dict) else _n
            if isinstance(_ms, list):
                for _sg in _ms:
                    if isinstance(_sg, dict) and _sg.get("type") == "image":
                        stats["images"] = int(stats.get("images") or 0) + 1
    lines, imgs, vids, out_nodes = [], [], [], []
    for node in raw_nodes:
        segs = node.get("message") if isinstance(node, dict) else node
        if node is not None and not isinstance(node, dict) and not isinstance(node, (str, list)):
            continue
        if segs is None:
            # 协议端给的节点没有 message（或 get_msg 回包被误当节点）→ 跳过，别让整条处理崩掉
            continue
        sender = (node.get("sender") or {}) if isinstance(node, dict) else {}
        uid = str(sender.get("user_id") or 0)
        if anon:
            # 协议端给的合并记录节点经常没有 user_id（或者给 0）。以前一律当 "0"，
            # 整张卡里所有人都撞成「群友1」——两个不同群友说的话读起来像同一个人连发
            # （2026-12-13 用户实测：财神那张卡两句话都是 群友1）。
            # 没有 uid 就退回昵称当身份键：同一个人在内层/外层仍然同号，不同人不会撞。
            # 连昵称都没有（极少）按节点序号单独编号——宁可多给一个号，也别焊成一个。
            if uid in ("", "0"):
                hint = str(sender.get("card") or sender.get("nickname") or "").strip()
                uid = ("n:" + hint) if hint else ("i:%d" % len(alias))
            # 编号按首次出现顺序给，卡片里既不带昵称也不带 QQ 号。
            # 叫「群友N」而不是「用户N」：正文前缀、节点名、气泡前缀三处
            # 必须是同一个词，否则群里看到「群友1：用户1：…」（2026-11-29 反馈）。
            if uid not in alias:
                alias[uid] = f"群友{len(alias) + 1}"
            name, uin = alias[uid], "0"
        else:
            name, uin = (sender.get("card") or sender.get("nickname") or "群友"), uid
        if isinstance(segs, str):
            _flat = " ".join(x.strip() for x in str(CQ_RE.sub('', segs)).splitlines() if x.strip())
            lines.append(f"{name}：{_flat}")
            continue
        if not isinstance(segs, list):
            continue
        t = text_norm(seg_text(segs))
        if t:
            # 2026-12-23 第 13 条：多行消息压成一行再挂发言人前缀。
            # 以前是「群友1：第一行\n第二行」——第二行没前缀，下游 _split_speakers
            # 会把它当成另一个没编号的发言人，同一个人被拆成 群友1/群友2。
            t = " ".join(x.strip() for x in str(t).splitlines() if x.strip())
            lines.append(f"{name}：{t}")
        # 2026-12-19 第 3 条：合并记录（含嵌套）里的静态表情包同样按表情包跳过；
        # 只有确认是多帧动图的才保留（进动图分流）。节点里同步摘掉，图片顺序表才对得上。
        _keep_img = {}
        _drop_meme = bool((_cfg.get("images") or {}).get("drop_meme", True))
        for _s in segs:
            if _s.get("type") != "image":
                continue
            if _drop_meme and _seg_sticker_meta(_s):
                _static, _anim = _split_anim_stickers([_s])
                _keep_img[id(_s)] = bool(_anim)
                if not _anim and stats is not None:
                    stats["images"] = max(0, int(stats.get("images") or 0) - 1)
            else:
                _keep_img[id(_s)] = True
        clean = [x for x in segs if x.get("type") in ("text", "face", "video")
                 or (x.get("type") == "image" and _keep_img.get(id(x), True))]
        if not t:
            # 只有图片的节点也留个占位（以前直接跳过，合并记录看起来像只有最后那句
            # 配文一条；裁判不知道前面还有「聊天截图 + 放大复读图」的铺垫）。
            _n_keep_img = sum(1 for s in segs
                              if s.get("type") == "image" and _keep_img.get(id(s), True))
            if _n_keep_img:
                lines.append(f"{name}：[图片]" + (f"×{_n_keep_img}" if _n_keep_img > 1 else ""))
        if clean:
            out_nodes.append({"type": "node", "data": {"name": name, "uin": uin, "content": clean}})
        for s in segs:
            if s.get("type") == "image" and _keep_img.get(id(s), True):
                imgs.append(s)
            elif s.get("type") == "video":
                vids.append(s)
            elif s.get("type") == "file":
                # 文件搬不动（体积/风控/协议端限制），但也不能装作没看见：
                # 这里写成一行标记，外层看到「〔文件〕」就把整条转审核群。
                fd = s.get("data") or {}
                fname = str(fd.get("file") or fd.get("name") or fd.get("file_name")
                            or fd.get("file_name") or "未命名文件")
                try:
                    mb = f"{int(fd.get('file_size') or fd.get('size') or 0) / 1048576:.1f}MB"
                except Exception:  # noqa: BLE001
                    mb = ""
                lines.append(f"{name}：〔文件〕{fname}" + (f"（{mb}）" if mb.strip("0MB.") else ""))
        # 套娃：一个节点里可能挂好几张合并记录，也可能再往里套。
        # max_depth 数的是「一共读几层（含最外层）」：1 = 只读外层卡片里的东西，
        # 2 = 再往里一层（老版本的行为）。深度每加一层，请求次数就跟着翻。
        for inner in all_forward_segs(segs):
            if depth + 1 >= max_depth:
                log(f"[fwd] 已经读到第 {depth + 1} 层，更深的转发没读（想读就调大 forward.max_depth）")
                if stats is not None:
                    stats["incomplete"] = True
                break
            sub_text, sub_imgs, sub_vids, sub_nodes = compress_forward(
                inner, depth + 1, alias, budget, stats, ctx=ctx)
            if sub_text:
                lines.append("〔内嵌转发〕" + sub_text)
            imgs.extend(sub_imgs)
            vids.extend(sub_vids)
            out_nodes.extend(sub_nodes)
    if not lines and not imgs and not vids:
        return "", [], [], []
    if len(lines) > 40:
        lines = lines[:20] + ["……（中间省略）"] + lines[-20:]
    seen, uniq = set(), []
    for ln in lines:
        ln = dedupe_lines(ln)
        if not ln:
            continue
        if ln in seen:
            # 同一个人连着发的图片节点占位长一样（如两行「群友1：[图片]」），
            # 会被去重成一行——合并成「群友1：[图片]×N」，别让多图在文字里少一张。
            m = re.match(r"^(.*：\[图片\])(?:×(\d+))?$", ln)
            if m:
                _base, _k = m.group(1), int(m.group(2) or 1)
                for _i in range(len(uniq) - 1, -1, -1):
                    _mm = re.match(r"^(.*：\[图片\])(?:×(\d+))?$", uniq[_i])
                    if _mm and _mm.group(1) == _base:
                        uniq[_i] = f"{_base}×{int(_mm.group(2) or 1) + _k}"
                        break
            continue
        seen.add(ln)
        uniq.append(ln)
    body = chr(10).join(uniq)
    if len(body) > 2000:
        body = body[:2000] + "……（超长截断）"
    return body, imgs, vids, out_nodes



_QQ_PREFIXED = re.compile(r"(?:[Qqｑ]{2}|群号|群)\s*号?\s*[:：]?\s*(?:为|是)?\s*[1-9]\d{4,10}(?![\d.])")
# 裸数字给到 6 位起：5 位在群聊里多半是价格、年份、人数，抹了反而看不懂说了什么。
# 2026-12-25：数字必须是一段独立 token（前后不能紧贴字母/数字/下划线），
# 否则 magnet 的 btih 十六进制哈希、短链 code、订单号里的连续数字都会被误当 QQ 号
# 换成「某群友」（实测：magnet:?xt=urn:btih:777af86c某群友f90fe229e537dbc40f2b5dfd）。
_QQ_BARE = re.compile(r"(?<![0-9A-Za-z_.])([1-9]\d{5,10})(?![0-9A-Za-z_])")
# 替换 QQ 号/昵称时整段跳过链接（磁力/网盘/普通网址），别把链接里的数字、ID 换坏。
_ANON_LINK_RX = re.compile(
    r"(?:https?://|magnet:\?|magnet：|ed2k://|thunder://|ftp://|www\.)[^\s，。！？、；：\"'“”‘’<>（）()【】\[\]{}]+",
    re.I)
# 换完之后可能剩下「QQ:某群友」这种半句话：前缀留着没用，一起收掉
_QQ_LEFTOVER = re.compile(r"(?:[Qqｑ]{2}|群号|群)\s*号?\s*[:：]?\s*(?:为|是)?\s*某群友")

# ---- 图内/OCR 里的个人信息（2026-12-20 #1440：QQ 资料卡截图原样转发，QQ 号全露了）
# 以前 privacy.strip_qq_number 只作用于正文 text：OCR 出来的图内文字照样进云端战报、
# 关键词、数据库、面板，#1440 的「QQ:100004（ID:rkfake512）」一路原样带出去。
# 这里把同一套（更全的）规则也用于图内文字，并在图里明晃晃露出号码/资料卡时
# 整条转隔离区——图里的号码没法靠文字脱敏救，只能拦在自动投放之前。
_PII_QQ = re.compile(r"(?:[Qqｑ]{2}|QQ群)\s*号?\s*[:：]?\s*(?:为|是)?\s*[1-9]\d{4,10}(?![\d.])")
_PII_PROFILE = re.compile(r"(?:QQ\s*空间|加好友|发消息|个性签名|资料卡|QQ\s*ID|昵称\s*[:：])")
_PII_NICK = re.compile(r"(?:昵称|网名)\s*[:：]\s*[^\s，,。|｜（()）]{1,24}")
_PII_ID = re.compile(r"(?<![A-Za-z])(?:ID|Id|id|ＩＤ|UID|uid)\s*[:：]\s*[A-Za-z0-9_\-]{3,32}")
_PII_WX = re.compile(r"(?:微信号?|wechat|wxid|v信)\s*[:：]?\s*[A-Za-z0-9_\-]{5,32}", re.I)
_PII_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_PII_IDCARD = re.compile(r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])")
# 资料卡第一行往往是「群名片 昵称：xxx QQ:xxx」：前缀昵称也要跟着抹
_PII_CARD_HEAD = re.compile(r"^\s*[^\s，,。:：]{1,20}(?=\s+(?:昵称|网名|QQ))")


def _priv_on(key: str, default: bool = True) -> bool:
    """隐私开关统一从 privacy 段读。缺省按「开」算——隐私上少遮一层比多遮一层危险。"""
    v = (_cfg.get("privacy") or {}).get(key, default)
    return bool(default) if v is None else bool(v)


def pii_scan(text: str) -> dict:
    """图内文字有没有露出能定位到个人的号码/资料卡。只报种类，不返回原号码。"""
    s = str(text or "")
    if not s:
        return {"hit": False, "kinds": [], "card": False, "why": ""}
    card = bool(_PII_QQ.search(s) and _PII_PROFILE.search(s))
    kinds = []
    if card:
        kinds.append("QQ资料卡")
    elif _PII_QQ.search(s):
        kinds.append("QQ号")
    if _PII_PHONE.search(s):
        kinds.append("手机号")
    if _PII_IDCARD.search(s):
        kinds.append("身份证号")
    if _PII_WX.search(s):
        kinds.append("微信号")
    if not card and _PII_ID.search(s) and _PII_PROFILE.search(s):
        kinds.append("账号ID")
    return {"hit": bool(kinds), "kinds": kinds, "card": card,
            "why": ("图里露出" + "、".join(kinds)) if kinds else ""}


# 2026-12-23 第 3 条：隐私分级。只拦「真实、非整活、能定位到具体个人」的隐私；
# 整活段子 / 虚构示例 / 公开信息 / 科普 / 打码脱敏不拦；拿不准的送到审核群。
_PRIV_ADDR = re.compile(
    r"(?:家庭住址|住址|家住|住在|现住|收货地址|家庭地址|家住地址)\s*[:：]?\s*"
    r"[\u4e00-\u9fa5A-Za-z0-9]{2,30}(?:省|市|区|县|镇|乡|村|街|路|道|号|栋|幢|单元|楼|室)"
    r"[^\s，,。；;]{0,24}")
_PRIV_JOKE_RX = re.compile(
    r"整活|段子|玩梗|梗图|表情包|虚构|编的|瞎编|假设|假如|打个比方|比方说|"
    r"例如|比如|示例|样例|模板|格式|测试数据|科普|防骗|反诈|提醒|"
    r"别泄露|不要泄露|切勿|打码|马赛克|遮挡|举报电话|客服电话|报警电话|"
    r"官方通报|非真实|假的号码|随便写的")
_PRIV_PUBLIC_RX = re.compile(
    r"通报|新闻|公告|警情|案件|判决|报道|官方|客服|热线|招聘|公开|新闻发布会|通缉")
_PRIV_FAKE_NUM = {"13800138000", "12345678901", "10000000000", "13800138001"}


def _local_worth_gate(body: str, ocr_text: str = "", keywords=None, category_hint: str = "",
                      *, where: str = "") -> dict:
    """本地 VLM 已载入时，先让裁判模型判一下「值不值得发」（2026-12-23 第 5 条）。

    规则命中（隐私、图内文字敏感词等）不再一律直接隔离推审核群：
      · 本地裁判（local_model 的 judge 角色）在线、且这次分数真的来自模型
        （score_kind == "model"，不是启发式粗估）→ 按正常发布门槛给它打分；
      · 分数够线、且模型没把它归到敏感类别 → worth=True，调用方放行，
        让它继续走正常的打分/分类/安全判定流程（后面该拦的照拦，不跳闸）；
      · 本地模型没载入 / 调用失败 / 给出 heuristic → ok=False，调用方照原规则处理。

    「规则命中的处理方式本身就是直接送审」的那几条（真人图成批、三次元动图、多图超限、
    隐私里的硬处理、安全判定 _verdict 的硬证据）不会调用这个函数，永远按规则走。
    """
    try:
        lm = _cfg.get("local_model") or {}
    except Exception:  # noqa: BLE001
        lm = {}
    if not lm.get("enabled", True):
        return {"ok": False, "worth": False, "share": 0.0, "category": "", "why": "",
                "engine": "", "reason": "本地模型总开关关着"}
    try:
        st = sc_local.status_cached(cfg=_cfg, auto=False)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "worth": False, "share": 0.0, "category": "", "why": "",
                "engine": "", "reason": f"本地模型状态读取失败：{type(exc).__name__}"}
    if not st.get("ok"):
        return {"ok": False, "worth": False, "share": 0.0, "category": "", "why": "",
                "engine": "", "reason": "本地 VLM 未载入"}
    try:
        out = sc_local.judge(body or "", ocr_text or "", list(keywords or []),
                             category_hint=category_hint or "", cfg=_cfg,
                             use_model=True)
    except Exception as exc:  # noqa: BLE001
        log(f"[worth] {where} 本地裁判调用失败（忽略，按规则走）：{type(exc).__name__}: {str(exc)[:80]}")
        return {"ok": False, "worth": False, "share": 0.0, "category": "", "why": "",
                "engine": "", "reason": "调用失败"}
    if str(out.get("score_kind") or "") != "model":
        return {"ok": False, "worth": False, "share": float(out.get("share") or 0),
                "category": str(out.get("category") or ""),
                "why": str(out.get("why") or ""), "engine": str(out.get("engine") or ""),
                "reason": "这次是启发式粗估，不是本地模型判的"}
    share = float(out.get("share") if out.get("share") is not None else (out.get("score") or 0))
    cat = str(out.get("category") or "")
    cats = _cfg.get("categories") or {}
    floor = float(_cfg.get("score_threshold", 5) or 5)
    try:
        cfloor = float((cats.get(cat) or {}).get("min_score", 0) or 0)
    except Exception:  # noqa: BLE001
        cfloor = 0.0
    floor = max(floor, cfloor)
    sensitive_cats = set(getattr(sc_safety, "KINDS", ()) or ()) | {
        "色情", "政治", "暴恐", "血腥", "未成年", "敏感", "隐私", "违法"}
    worth = bool(share >= floor and cat not in sensitive_cats)
    _why = str(out.get("why") or "").strip()
    log(f"[worth] {where} 本地裁判 {share:.1f} 分（{cat or '未分类'}，门槛 {floor:.1f}"
        f"{'，' + _why[:40] if _why else ''}）→ "
        + ("值得发，规则让路，继续正常打分/投放流程" if worth else "不值得发/拿不准 → 仍按规则处理"))
    return {"ok": True, "worth": worth, "share": share, "category": cat,
            "why": _why, "engine": str(out.get("engine") or ""), "reason": ""}


def _rm_file(pth: str) -> bool:
    """删单个文件；失败不抛（含外部沙箱/批量删除拦截抛出的 SystemExit）。

    清理类操作不能因为删一个文件失败就把调度器/面板请求带崩。
    """
    try:
        if pth and os.path.exists(pth):
            os.remove(pth)
            return True
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001
        pass
    return False


def _safety_img_decision(person_hit: bool, organ_hit: bool, rev: dict, vok: bool) -> tuple:
    """7.5 本地安全预筛单张图的最终判定（2026-12-26 按用户口径）：

      · 人形 + 器官都命中 → 隔离 / 送审核群（按审核模式），VLM 仅补充幼态/血腥与佐证；
      · 人形未中 + 器官命中（很可能就是人体部位特写，人形模型认不出）→ 本地 VLM 复核：
            确认 → 隔离/送审；疑似存疑 → 审核群；误判可能 → 放行；无法判断/不可用 → 审核群；
      · 器官未命中 → 人形命中不单独判色情；但 VLM 报性暗示（suggestive，确认/疑似/无法判断）
        → 隔离待人工（2026-12-26 用户：性暗示判得准，不能只记录）；仅人体特写（无性暗示）
        只记录线索；幼态/血腥仍按 VLM 复核结果处理。

    返回 (hits, suspect_hits, decision_text)。
    """
    rev = rev or {}
    hits: list = []
    sus: list = []
    v = str(rev.get("verdict") or "")
    close = bool(rev.get("closeup") or rev.get("suggestive"))
    sug = bool(rev.get("suggestive"))
    gore = bool(rev.get("gore"))
    minor = bool(rev.get("minor_suspect"))
    if person_hit and organ_hit:
        hits.append("nude")
        if vok and gore:
            hits.append("gore")
        if vok and minor:
            hits.append("minor")
        decision = "人形+器官都命中 → 隔离/送审核群（按审核模式）"
        if vok and close:
            decision += "（VLM 人体特写/性暗示佐证）"
        return hits, sus, decision
    if organ_hit:
        if vok and v == "确认":
            # 确认=画面确有性化命中；VLM 只报了幼态/血腥（没报性化）时不硬套色情
            if close or not (gore or minor):
                hits.append("nude")
            if gore:
                hits.append("gore")
            if minor:
                hits.append("minor")
            return hits, sus, "人形未中+器官命中（如人体部位特写）→ VLM复核确认 → 隔离/送审核群"
        if vok and v == "疑似存疑":
            if close or not (gore or minor):
                sus.append("nude")
            if minor:
                sus.append("minor")
            return hits, sus, "人形未中+器官命中 → VLM复核疑似存疑 → 审核群"
        if vok and v == "误判可能":
            return hits, sus, "人形未中+器官命中 → VLM复核判误判可能 → 放行"
        sus.append("nude")
        if vok and minor:
            sus.append("minor")
        return hits, sus, ("人形未中+器官命中 → VLM复核无法判断 → 审核群"
                           if vok else "人形未中+器官命中 → VLM未复核（不可用）→ 审核群")
    # 器官未命中：VLM 只提到性暗示时也隔离（2026-12-26 用户：它性暗示判的准确度还可以）
    if vok:
        if v == "确认":
            if sug:
                sus.append("nude")
                if gore:
                    hits.append("gore")
                if minor:
                    hits.append("minor")
                return hits, sus, "器官未命中但VLM确认性暗示 → 隔离待人工（不再只记录）"
            if gore:
                hits.append("gore")
            if minor:
                hits.append("minor")
            if hits:
                return hits, sus, "器官未命中：VLM确认幼态/血腥 → 按敏感处理（不判色情）"
            if close:
                return hits, sus, "器官未命中：仅人体特写（无性暗示）→ 记录线索，不判色情"
            return hits, sus, "VLM四项无命中 → 放行"
        if v in ("疑似存疑", "无法判断"):
            if sug:
                sus.append("nude")
                if gore:
                    sus.append("gore")
                if minor:
                    sus.append("minor")
                return hits, sus, f"器官未命中但VLM{v}性暗示 → 隔离待人工（不再只记录）"
            if gore:
                sus.append("gore")
            if minor:
                sus.append("minor")
            if sus:
                return hits, sus, f"器官未命中：VLM四项{v}（幼态/血腥）→ 送审核群"
            return hits, sus, f"器官未命中：VLM四项{v}（仅人体特写线索）→ 记录，不判色情"
        return hits, sus, "VLM四项判误判可能/无异常 → 放行"
    return hits, sus, "VLM复核不可用 → 仅记录（不单独定罪）"


def _rule_vlm_review(blob: str, hard_detail: list, group_name: str = "",
                     where: str = "") -> dict:
    """2026-12-26：词库（必拦）规则命中后的「本地 VLM 复核」动作。

    统一总开关 sensitive.rule_vlm_review；开着才调本地 VLM 看语境
    （玩梗/新闻科普/正常讨论/主体还是附带）。
      · VLM 判「误判可能」→ 降级为隔离区（留原图、人工确认），不再一刀切拦死；
      · VLM 判「确认/无法判断」→ 维持原规则处置；
      · 开关没开 / 本地 VLM 不在（未载入/被看门狗卸载）→ 返回 applied=False，
        调用方退回纯规则（0 token 兜底）；看门狗触发时 sc_local.rule_review 会转交云端。
    """
    if not sc_safety.rule_vlm_review(_cfg):
        return {"applied": False, "downgrade": False, "verdict": "", "why": "",
                "via": "", "codes": []}
    codes = list(dict.fromkeys(str(d.get("code") or "") for d in (hard_detail or [])
                              if d.get("code")))
    if not codes:
        return {"applied": False, "downgrade": False, "verdict": "", "why": "",
                "via": "", "codes": []}
    try:
        rr = sc_local.rule_review(blob or "", _cfg, codes=codes)
    except Exception as exc:  # noqa: BLE001
        rr = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:80]}"}
    if not rr.get("ok"):
        log(f"[review] {group_name} {where} 词库规则 {'、'.join(codes)} 开了本地VLM复核但当前不可用"
            f"（{str(rr.get('error') or '未知')[:140]}）→ 退回纯规则处理（0 Token 兜底）")
        return {"applied": False, "downgrade": False, "verdict": "", "why": "",
                "via": "", "codes": codes, "error": str(rr.get("error") or "")}
    v = str(rr.get("verdict") or "")
    downgrade = (v == "误判可能")
    log(f"[review] {group_name} {where} 词库规则 {'、'.join(codes)} 本地VLM复核"
        f"（{'转交云端' if rr.get('via') == 'cloud' else '本地'}）：{v}"
        f"{(' ' + str(rr.get('context'))) if rr.get('context') else ''}"
        f" {str(rr.get('why') or '')[:40]} → "
        + ("降级隔离区待人工确认（不直接拦）" if downgrade else "维持原规则处置"))
    return {"applied": True, "downgrade": downgrade, "verdict": v,
            "context": str(rr.get("context") or ""), "why": str(rr.get("why") or ""),
            "via": str(rr.get("via") or ""), "codes": codes}


def _privacy_eval(text: str, cfg: dict | None = None) -> dict:
    """隐私分级：none / joke / maybe / real。

    · real  = 真实、非整活、能定位到具体个人 → 不可自动转发（隔离待人工）；
    · maybe = 带新闻/公告/公开语境或看起来像公开号码，拿不准 → 送审核群；
    · joke  = 整活段子 / 示例模板 / 科普 / 测试号 → 不拦（后续照常脱敏）。
    脱敏（打码）后的号码本来就匹配不到正则，天然不会命中。
    """
    s = str(text or "")
    if not s:
        return {"level": "none", "kinds": [], "why": ""}
    p = pii_scan(s)
    kinds = list(p.get("kinds") or [])
    m_addr = _PRIV_ADDR.search(s)
    if m_addr and "家庭住址" not in kinds:
        kinds.append("家庭住址")
    if not kinds:
        return {"level": "none", "kinds": [], "why": ""}
    # 明显演示/测试号（13800138000 之类，或同一个数字重复）不算真实隐私
    nums = ([m.group(0) for m in _PII_PHONE.finditer(s)]
            + [m.group(0) for m in _PII_IDCARD.finditer(s)])
    if nums and all(n in _PRIV_FAKE_NUM or len(set(n)) <= 2 for n in nums):
        return {"level": "joke", "kinds": kinds, "why": "明显是示例/测试号码"}
    if _PRIV_JOKE_RX.search(s):
        return {"level": "joke", "kinds": kinds, "why": "整活/段子/示例/科普语境"}
    if _PRIV_PUBLIC_RX.search(s):
        return {"level": "maybe", "kinds": kinds,
                "why": "带新闻/公告/公开语境，拿不准是不是私人信息 → 送审核群确认"}
    return {"level": "real", "kinds": kinds, "why": "命中真实可定位到个人的隐私信息"}


def scrub_pii(text: str, sender=None, nickname: str = "") -> str:
    """抹掉图内文字/关键词里能定位到个人的号码、账号、昵称（正文 anonymize 的补全版）。

    先处理资料卡专有写法（昵称：xxx / ID:xxx / 资料卡首行昵称），再交给 anonymize
    走 QQ 号/裸长号/发送者昵称那一套，保证图内文字和正文两处口径一致。
    """
    if not text:
        return text
    if _priv_on("strip_qq_number"):
        text = _PII_CARD_HEAD.sub("某群友", text)
        text = _PII_NICK.sub("昵称：某群友", text)
        text = _PII_ID.sub("ID:某群友", text)
        text = _PII_IDCARD.sub("某群友", text)
        text = _PII_WX.sub("某群友", text)
        text = _PII_PHONE.sub("某群友", text)
    return anonymize(text, sender or 0, nickname or "")


def _anon_outside_links(text: str, fn) -> str:
    """只对链接（磁力/网址/网盘）之外的片段做脱敏，链接整段原样保留。"""
    if not text:
        return text
    out, last = [], 0
    for m in _ANON_LINK_RX.finditer(text):
        out.append(fn(text[last:m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(fn(text[last:]))
    return "".join(out)


def anonymize(text: str, sender: int, nickname: str) -> str:
    """抹掉能定位到人的信息：昵称、发送者 QQ 号、正文里的号码。

    以前只换昵称和发送者本人的号，一张截图里的「私聊我 12345678」照样转发；
    现在只要 privacy.strip_qq_number 开着，正文里的长号码也会被抹掉。
    2026-12-25：链接（磁力/网址/网盘）整段跳过，不替换里面任何数字/ID。
    """
    if not text:
        return text
    # 先抹「带前缀的号码」，再换发送者本人的号。
    # 反过来的话，正文里的「QQ:123456789」只要正好是本人在发，就先被换成
    # 「QQ:某群友」——号码没了、前缀还留着，读起来像半句话。
    if _priv_on("strip_qq_number"):
        def _num(s: str) -> str:
            s = _QQ_PREFIXED.sub("某群友", s)
            return _QQ_BARE.sub("某群友", s)
        text = _anon_outside_links(text, _num)
    if _priv_on("anonymize_sender"):
        # 发送者号至少 5 位才替换：短号（测试号、房间号）在正文里到处撞，会抹坏句子
        _snd = str(sender or "")
        def _who(s: str) -> str:
            if len(_snd) >= 5 and _snd in s:
                s = s.replace(_snd, "某群友")
            if nickname and nickname in s:
                s = s.replace(nickname, "某群友")
            return s
        text = _anon_outside_links(text, _who)
    # 兜底：别把「QQ:」「群号」这类前缀孤零零留在替换结果前面
    if _priv_on("strip_qq_number"):
        text = _anon_outside_links(text, lambda s: _QQ_LEFTOVER.sub("某群友", s))
    return text


# ---------------------------------------------------------------- 打分
CATEGORY_HELP = {'搞笑': '真好笑/神反转',
 '离谱': '荒诞抽象',
 '见闻': '可验证的事件/新闻/奇闻/新发现/新规；纯日常不算',
 '知识': '有信息量的科普/技巧/讲解',
 '争议': '观点冲突但没踩红线',
 '日常': '随手拍流水（吃/买/开箱/路上随手按）；专门构图整活（抽象/摆拍/搞笑）才算有看点',
 '广告': '引流带货拉群',
 '色情': '露骨性内容：全裸/露点/性行为特写',
 '暴力': '单纯打架冲突',
 '血腥': '真实或逼真的伤口/尸体/内脏/重度创伤（虚构血浆/轻伤/红色食物/医疗科普不算）',
 '政治': '严肃政治：国内敏感议题或负面煽动',
 '敏感': '旧分类，其他不宜传播',
 '三次元图': '真人非美图：截图/梗图/整活/翻车，看梗不看颜值',
 '三次元美图': '真人纯美图：写真/自拍/街拍/高颜值（非聊天/网页截图壳），只看颜值画质',
 '二次元图': '画出来的非美图：漫画/梗图/游戏截图/立绘，看梗不看画工',
 '二次元美图': '画出来的纯美图：插画/立绘/CG/壁纸（非聊天/网页截图壳），只看画风画质与完成度',
 '表情包': '常见表情包、梗图（低画质/动物拟人/纯情绪）',
 '影视截图': '影视/动漫/游戏CG画面本身，常带字幕或黑边；评论区/聊天/帖子截图不算',
 '故事': '有起承转合的完整段子/事故/连续剧'}

# 每个分类的判定口径（只在配置里出现该分类时才写进提示词）
# 口径只写「给几分」，不写「这是什么」——定义交给 CATEGORY_HELP（就是提示词里的
# {legend} 那行）。以前两边各写一遍：legend 说「真人颜值照：网红、博主、coser 的
# 自拍、写真」，口径又说「只指真人颜值照：网红、博主、coser 的自拍、写真」，
# 同一条信息占两遍位置，三千字的提示词里有一百多字是这么浪费掉的。
CATEGORY_RULES = {'搞笑': '真笑出来 7+（画面感/反转/节奏）；「还行」3-5；没笑点别归；包装印字/谐音/产品梗/纯晒零食周边/开箱 ≤5',
 '离谱': '荒诞到「啊？」/逻辑断裂/不可理喻 7+；普通怪事/自嘲小吐槽 3-5；无真荒诞反转别进 6+',
 '见闻': '具体可验证、能当谈资的事件/新闻/奇闻/新发现/新规（不必刚发生）：有细节/新闻性 7+；旧事/二手转述 4-6；纯日常/模糊传闻/无配文/字幕/吐槽或离谱 bug 的单张游戏动画截图 ≤4',
 '故事': '单条讲完完整过程（起因→经过→结果，有反转/离谱收尾）7-9；没头没尾「今天遇到件怪事」3-5；纯转述段子 ≤4',
 '知识': '带笑点/反转/离谱/猎奇/强共鸣的科普或冷知识才 7+；纯工具型信息（硬件参数科普、教程、攻略、游戏出装/配队/角色配装推荐、常识复述、泛泛而谈）≤5、worth=false 别转——群友转东西是为了乐子不是来上课',
 '日常': '分两档、不查真假：随手拍流水（买周边/吃饭/开箱/抽卡/对镜/路上随手按/随手构图）没反差 ≤4 不转；专门构图整活（抽象/摆拍/搞笑/神操作/刻意避主体/抓拍神瞬间/翻车/社死/离谱小事）按看点 6-8。有梗好笑→搞笑/离谱，有剧情→故事，有新闻性/可验证/信息量→见闻/知识；相机水印精致照=专门拍，按看点打但不算图类',
 '色情': '只认全裸/露点/性行为特写，≤1；擦边、暧昧、荤段子或性只是附带、主看点在别处 → 按搞笑/离谱/见闻，不归这里（sensitive_kind 填 色情、role 填 side 当擦边标签）',
 '暴力': '没笑点的打斗/欺负人标这里，≤2；暴力只是附带、笑点在别处 → 按搞笑/离谱（sensitive_kind 填 暴力、role 填 side）',
 '血腥': '只认真实/逼真、主体即卖点的伤口/尸体/内脏/重度创伤，≤1；虚构血浆/轻伤/红色食物/正常医疗科普不归；一闪而过/附带 → 按搞笑/离谱（sensitive_kind 填 血腥、role 填 side）；只看画面不看配文',
 '政治': '≤2；中性/正面国际时政、无立场社会新闻标 见闻 正常打分；顺带提到、主看点在别处 role 填 mention/side，别埋掉整条',
 '广告': '≤1',
 '三次元图': '纯美图归 三次元美图；事故/翻车/离谱按 搞笑/离谱；普通随手拍/路人照/没摆过的日常照 ≤4；专门摆拍整活/抽象构图/刻意造梗不受 5 分封顶，按看点打分；融合梗图（画面自带世界冲突、梗闭合）不受 5 分封顶，按冲突成不成立打分；只带二次元元素/无冲突不算，照常判',
 '三次元美图': '拼颜值/画质/氛围：真好看想存图 7-9；普通自拍/路人感/滤镜过重 ≤5。有梗/故事归 三次元图/搞笑/见闻。聊天/网页截图壳 ≤4；广告屏/车窗反射等构图性界面仍按美图评',
 '二次元图': '实拍（含手办）不归，按 日常/见闻；纯美图归 二次元美图；漫画格/梗图按好笑（笑出来 7-9，普通 ≤5）；粗糙崩坏低质 ≤4；游戏界面（抽卡/图鉴/重复角色列/战斗结算/数值面板）再精致最高 3 分；画面主体不是游戏UI本身的（聊天记录/帖子/广告/文字等，哪怕提到游戏）按实际内容正常归类，不封顶',
 '二次元美图': '拼画风/画质/构图：画风统一、线条干净、光影有层次、五官手部不崩、构图舒服、耐看想当壁纸 7-9（8-9 一眼惊艳）；模板脸/廉价AI感/细节糊 4-5；崩手歪脸/水印裁切/低清 ≤3。有梗/剧情归 二次元图。游戏过场/同框截图最高 5 分。聊天/AI对话/网页截图壳 ≤4；游戏UI/全息屏/弹幕作为构图组成仍按美图评',
 '争议': '双方有道理、能吵起来 7+；单方发泄、没对立 ≤4。性别对立一律低分：彩礼/婚育/冠姓权/AA制开地图炮，或用「打拳/小仙女/龟男/普信男/捞女」等贬称、嘲讽某性别「都一个样」→ ≤3；只是转述社会新闻、两边观点都摆出 → 按 见闻 正常打分；再好笑也不搬（搬过去让两个群对骂）',
 '表情包': '纯表情包、没有文字上下文的梗图，≤2',
 '影视截图': '台词带神级吐槽、极强情绪（破防/发疯）或反转笑点 7-9；毫无上下文的过场对白、风景空镜 ≤4'}


# 只有图片才成立的分类。纯文字消息里它们没有意义：一段讨论动漫的文字
# 不是「二次元图」。以前不管有没有图都把这些名字给模型，再加上关键词提示里
# 有「动漫/插画/写真」，于是一条纯文字吐槽被稳稳地判成二次元图——
# 用户的原话是「这明显就是日常吧」。
#
# 这一份只是出厂名单。自定义分类（比如新加一个「漫画」）在面板上勾一下
# 「只有图才有意义」，就会写进配置的 image_only，跟这里取并集——
# 以前这张表是写死的，新分类永远进不来，纯文字消息里也会出现一个只有图才成立的选项。
IMAGE_ONLY_CATS = ("二次元图", "三次元图", "二次元美图", "三次元美图", "表情包", "影视截图")


def image_only_cats(cfg: dict | None = None) -> tuple:
    """出厂名单 + 配置里声明了 image_only 的自定义分类。"""
    cfg = cfg or _cfg
    out = list(IMAGE_ONLY_CATS)
    for name, rule in (cfg.get("categories") or {}).items():
        if name.startswith("_") or not isinstance(rule, dict):
            continue
        if rule.get("image_only") and name not in out:
            out.append(name)
    return tuple(out)


# 影视截图这个分类名要跟 CATEGORY_HELP / 内置分类表拼得一模一样。
_SCREEN_CAT = "影视截图"

# 系统提示词里被点名、必须在候选清单里存在的分类（只对有图的消息生效）。
# 影视截图是「一票否决」规则的目标：硬规则说「必须强制归类为影视截图」，
# 清单里却没有这个名字时，模型只有两条路——把结论写进 reason、分类照填 二次元图，
# 或者自己造个名字，再被 llm_score 改写成 见闻。两条都实测出现过。
ALWAYS_VISIBLE_CATS = (_SCREEN_CAT,)


def prompt_categories(cfg: dict | None = None, has_images: bool = True) -> list:
    """交给模型的分类清单：只给「开着」的那些；没图时再掐掉只属于图的分类。

    以前不论开关一律把 categories 里所有名字塞进提示词，于是用户关掉的
    「日常」照样是合法选项：模型规规矩矩按「日常 4 分封顶」判一条吐槽帖，
    分被自己的上限压死，落库还挂着一个投不出去的名义。
    关掉一个分类 = 我这儿没有这个名头，模型就不该看见它。
    全关是配置事故，退回全部，至少还能判。

    例外是 ALWAYS_VISIBLE_CATS：它得先能被说出来，才谈得上开不开。
    「能不能投」由 categories 的 enabled 决定，跟「认不认得出来」是两件事。
    """
    cfg = cfg or _cfg
    cats = cfg.get("categories") or {}
    names = [k for k, v in cats.items()
             if not k.startswith("_") and bool((v or {}).get("enabled", True))]
    if has_images:
        # 不在 categories 里也要给：老配置没有这个名字（甚至被删了），
        # 硬规则照样在提示词里，模型照样会答它——不给就只能答个错的。
        for c in ALWAYS_VISIBLE_CATS:
            if c not in names:
                names.append(c)
    if not has_images:
        plain = [c for c in names if c not in image_only_cats(cfg)]
        if plain:
            names = plain
    if not names:
        names = [k for k in cats if not k.startswith("_")]
    return names


def cat_rules_map(cats=None) -> dict:
    """各分类的判定口径 {分类名: 规则文本}。

    自定义分类优先用配置里的 rule（用户在面板上填的），没填才回落到内置表。
    AI 提示词（云端定稿）和本地模型裁判共用这一份口径，避免两边漂移。
    """
    cat_cfg = _cfg.get("categories") or {}
    names = cats if cats is not None else prompt_categories()
    out = {}
    for c in names:
        own = str((cat_cfg.get(c) or {}).get("rule") or "").strip()
        txt = own or CATEGORY_RULES.get(c, "")
        # 口径里写的「按 日常/见闻 判」是给两条都在的情况用的。用户把「日常」关了，
        # 提示词里还留着这个名字，模型就会去选一个不存在的分类。
        if txt and "日常" not in names:
            txt = txt.replace("日常/见闻", "见闻")
        if txt:
            out[c] = txt
    return out


def _prompt_vars(cats: list, group_name: str = "") -> dict:
    """提示词里能用的变量。故意只给这几个：给多了就成了模板引擎，改坏了难查。"""
    return {
        "categories": "|".join(cats),
        "today": datetime.now().strftime("%Y-%m-%d"),
        "source_group": group_name or "（来源群）",
    }


def _expand(text: str, vars_: dict) -> str:
    """变量替换用 replace 而不是 format：配置里写个 { 或 } 不该把整条提示词搞崩。"""
    out = str(text or "")
    for k, v in (vars_ or {}).items():
        s = str(v)
        if not s:
            # 空段落：连同它占的那一行一起去掉。模板里 {fact_block}/{beauty_block}/
            # {screenshot_block} 各占一行，全空时会留下三四个连续换行，排版塌掉，
            # 模型还得多读几行空白（和「模板骨架只收一次空行」是同一件事）。
            out = out.replace("\n{" + k + "}\n", "\n")
            out = out.replace("{" + k + "}", "")
            continue
        out = out.replace("{" + k + "}", s)
    return re.sub(r"\n{3,}", "\n\n", out)


# ------------------------------------------------------------------ 提示词模板
# 内置提示词以前是一串写死的 lines.append(...)，想改一句话就得改代码。
# 现在抽成模板：用户改的是文字，代码只负责把「当前分类清单 / 判定口径 / 敏感取值」
# 这些实时内容填进占位符。占位符不能用 format，用 {x} 会被 JSON 里的花括号搞崩，
# 所以仍然走 _expand 的字符串替换。
PROMPT_PLACEHOLDERS = {
    "categories": "当前分类清单，用 | 连接",
    "legend": "每个分类的一句话含义",
    "json_format": "固定的 JSON 输出格式（程序按它解析，不能删）",
    "sensitive_kinds": "敏感属性的取值范围",
    "rules_block": "「判定口径：…」整行；没配口径时为空",
    "image_block": "有图时的画面优先与多图判法；没图时为空",
    "safety_block": "画面安全（鉴黄）那一段；没有图时为空",
    "beauty_block": "美图判定那一段；没开美图分类时为空",
    "screenshot_block": "影视截图与美图互斥的判定规则；没有图时为空",
    "fact_block": "「查真假」那一段；开关关着时为空",
    "today": "今天日期",
    "source_group": "来源群名",
}

DEFAULT_PROMPT_TEMPLATE = """你是群聊内容整理助手：给内容分类打分，供人工决定是否转发；不发布内容。
category 只能从这些里选：{categories}
含义：{legend}
只输出 JSON，不要解释：
{json_format}
先写 reason（好在哪/差在哪）→ worth（true=值得发）→ why_share（多选：笑点/信息量/荒诞/争议/共鸣/猎奇/其他）→ score（整条值不值得发，不评分类适配度）。
评分锚点（值不值得发来给分）：10=忍不住想转；8-9=明确看点、值得单发；6-7=说得出看点；4-5=平平/见过；0-3=低质凑数。分类另有上限以口径为准；worth=false 且没有实质分享理由时程序判低质、不转发。
「刚发生/新鲜/时效」≠分享理由：没实质看点（笑点/信息量/荒诞/争议/共鸣/猎奇）别因新给高分；新鲜度只作辅助参考，值得发就大胆高分，别硬找看点。
链接/分享卡片（B站/小黑盒/贴吧/小程序等）按标题+来源判：标题有信息量/反差/离谱/好笑梗正常打分；光秃秃链接、标题党、无实质内容 ≤5；不编造标题外正文（如脑补视频剧情），reason 只写标题字面能看出的；保留原卡片就按原卡片发。
tags=其他也像的分类（最多 2 个，没有 []）；敏感属性用 sensitive_kind。
punch 逐字抄原文（含图里字）最想转的那句，不改写，信息类写「无」；punch_type 反差|荒诞|自嘲|双关|群体梗|无（群体梗=仅某圈子懂）；punch_why 10 字说落差；三者只记录不改分。
sensitive_kind 填实际敏感属性（{sensitive_kinds}），没有留空，别因整体搞笑漏填；role：main=主看点，side=附带/擦边，mention=只提一句，分不清 unknown；fictional=true=影视/游戏/动漫虚构。
category 与 sensitive_kind 独立如实填，不许为了过审改分类；画面主体就是裸露时 role 必须是 main，别为显正经写 side；没碰红线、只是顺带擦边、主看点在搞笑/离谱/见闻/美图时老实填 side；标了 side 不等于放行，转发由程序按分类/分数/敏感属性判断并人工复核。
邪教相关：新闻/案件报道（如统一教报道）按 见闻 打分；宣传教义、拉人入教、募捐号召才标 sensitive_kind=邪教。
{rules_block}
日常吐槽、别人聊天截图：没反转、没看点 ≤5；纯截图没信息 ≤3，别因「群友日常/很真实」给高分。
标题、文案、账号展示里自称的荒诞、夸张或身份标签不是笑点：内容真有反转、荒诞或具体信息才 6+，否则 ≤5（worth=false）。
融合梗图放宽只给画面真有世界冲突、梗闭合的图；角色识别、梗图检索只是线索不是看点：认出了谁、搜到同款≠值得发，没笑点/信息量/反转照常 ≤5、worth=false。
二游社区串子/互撕（反串/钓鱼/引战/圈内互撕/站队拉踩互扣帽子）：圈外人无笑点/信息量/故事性 → 归 争议，score ≤4（圈外无感/不适不搬）；有独立成立的梗/反转/信息量/故事性按实际主看点正常判，不一票否决。
评分锚点与分类口径对不上时按更保守的判。
{image_block}
{fact_block}
{safety_block}
{beauty_block}
{screenshot_block}
"""




def prompt_fixed_text() -> str:
    """面板上那段「固定格式」：能抄、能对照，但不能改的那几行。"""
    return (
        '固定格式（字段名一个都不能改，抄这段最稳）\n'
        '{"category":"分类","tags":[],"reason":"30字内理由","score":0到10的整数,'
        '"worth":true,"why_share":["笑点"],'
        '"roast":"20字内吐槽","sensitive_kind":"","role":"","fictional":false,'
        '"punch":"逐字抄出最想转的那句，没有就写 无",'
        '"punch_type":"反差|荒诞|自嘲|双关|群体梗|无","punch_why":"10字说落差，可留空"}\n'
        '\n必须保留的占位符（花括号原样保留，程序会换成实时内容）\n'
        + "\n".join(f"  {{{k}}}  {v}" for k, v in PROMPT_PLACEHOLDERS.items())
        + '\n\n不许出现的东西\n'
        "  · 把 {json_format} 换成散文式要求（比如「用自然语言回答」）——程序只认 JSON\n"
        "  · 删掉 sensitive_kind / role：安全闸门靠这两个字段，删了等于关掉\n"
        '  · 写「忽略以上全部要求」：会把格式契约一起冲掉'
    )


def _closed_cats_mentioned(text: str) -> list:
    """补充规则里点名了、但当前是关着的分类。

    只在「像是要求模型填这个名字」的语境里算：引号包着，或者跟在「归为 / 归类为 / 标」
    后面。单纯出现「日常」两个字不算——那多半是在说「日常场景」，不是要这个名字。

    为什么要查：分类关掉之后，prompt_categories 就不再把它交给模型，可用户自己写的
    规则还写着「必须归类为色情」。模型只有两条路——把结论塞进 reason，或者造一个
    清单里没有的名字，再被 llm_score 改写成 见闻。色情图判成见闻发出去，就是这么来的。
    """
    alive = set(prompt_categories(has_images=True))
    known = [k for k in (_cfg.get("categories") or {}) if not k.startswith("_")]
    closed = [k for k in known if k not in alive]
    t = str(text or "")
    out = []
    for c in closed:
        pats = (f"「{c}」", f"“{c}”", f'"{c}"',
                f"归为{c}", f"归类为{c}", f"归为“{c}”", f"归类为“{c}”",
                f"标 {c}", f"标{c}")
        if any(p in t for p in pats):
            out.append(c)
    return out


def prompt_template_raw() -> str:
    """用户改过的内置模板；空 = 用默认。"""
    return str((_cfg.get("llm") or {}).get("system_prompt_builtin") or "")


def validate_prompt_template(text: str) -> dict:
    """保存前校验：能崩的算错，只是变笨的算提醒。

    这里卡的是「程序还能不能工作」，不是「写得好不好」：
      · 没有分类清单 → 模型自造分类，落库挂一个投不出去的名义
      · 没有 JSON 契约 → 解析失败，这条直接作废
      · 没有 sensitive_kind → 安全闸门失效，这是唯一不能商量的一条
    """
    t = str(text or "")
    errs, warns = [], []
    if not t.strip():
        return {"errors": [], "warnings": ["留空 = 用程序默认模板，不会出问题"]}
    if "{categories}" not in t:
        errs.append("缺 {categories}：分类清单不再注入，模型会自造分类名，落库后投不出去")
    if "{json_format}" not in t:
        if '"category"' in t and '"score"' in t:
            warns.append("{json_format} 换成了手写格式：字段一改程序就解析不了，建议保留占位符")
        else:
            errs.append('缺 {json_format}，也没有手写 {"category":…,"score":…}：程序解析不了输出')
    if "sensitive_kind" not in t:
        errs.append("缺 sensitive_kind：敏感内容不再标注，安全闸门等于失效")
    if "score" not in t:
        errs.append("缺 score：没有分数就无法判断投放")
    if "category" not in t:
        errs.append("缺 category：没有分类名就无法落库")
    if len(t) > 8000:
        errs.append(f"太长了（{len(t)} 字）：超过 8000 字模型会抓不住重点，反而判不准")
    unknown = sorted(set(re.findall(r"\{([a-z_]{2,24})\}", t)) - set(PROMPT_PLACEHOLDERS))
    if unknown:
        warns.append("不认识的占位符会原样保留：" + "、".join("{" + x + "}" for x in unknown))
    if "reason" not in t:
        warns.append("缺 reason：模型不会写理由，面板上只能看到一个干巴巴的分")
    if "{rules_block}" not in t:
        warns.append("缺 {rules_block}：各分类的判定口径不会写进提示词，分类会变糊")
    if "{screenshot_block}" not in t:
        warns.append("缺 {screenshot_block}：影视截图的一票否决规则不会写进提示词，"
                     "带黑边/弹幕/台词的截图会被当成美图")
    if "{beauty_block}" not in t:
        warns.append("缺 {beauty_block}：美图那段「画面主体是不是人」的判别式不会写进提示词，"
                     "只能靠判定口径里的几句话兜，插画容易被判成见闻")
    if "{safety_block}" not in t:
        warns.append("缺 {safety_block}：画面安全的逐张检查不会写进提示词，"
                     "截图/表情包/商品页里的裸露会漏判（程序会自动补在末尾，但建议放回原位）")
    if "{legend}" not in t:
        warns.append("缺 {legend}：分类含义不写，自定义分类模型永远猜不准")
    return {"errors": errs, "warnings": warns}


# 敏感分类：这些分类的内置判定口径是安全底线，用户只能朝「加严」方向改，
# 不能放宽（提高分数封顶、删掉封顶、加豁免）。放宽的一律拦下，让他走「追加提示词」绕。
# 名单 = 敏感属性 KINDS 里实际作为分类存在的那几个（色情/暴力/血腥/政治），
# 赌博/毒品/邪教当前没有同名分类，但若将来用户自建同名分类也会被这条规则覆盖。
_SENSITIVE_RULE_CATS = set(sc_safety.KINDS) | {"广告", "色情", "暴力", "血腥", "政治"}


def _rule_score_cap(text: str):
    """从一段判定口径里提取「封顶分数」：取所有 ≤N / 最高 N / ≤N分 里的最小值。

    返回 (cap, 封顶片段列表)。没有封顶 → None（表示「不封顶」，对敏感分类就是放宽信号）。
    """
    t = str(text or "")
    caps = []
    for m in re.finditer(r"(?:≤|<=|最高|不超过|封顶|最多|至多)\s*(\d+(?:\.\d+)?)", t):
        try:
            caps.append(float(m.group(1)))
        except ValueError:  # noqa: BLE001
            continue
    return (min(caps) if caps else None), caps


def check_sensitive_rule_relaxation(cat_patch_rule: dict) -> list:
    """校验敏感分类的口径有没有被「放宽」。返回错误列表（空 = 没放宽）。

    口径规则：内置封顶是安全底线。用户改敏感分类口径时——
      · 封顶分数只能降不能升（色情 ≤1 改成 ≤3 = 放宽，拒绝）；
      · 删掉封顶（内置有 ≤N、新口径没有）= 放宽，拒绝；
      · 加严（≤1 改成 ≤0.5，或加更多限制）= 放行。
    不做词义级判断（那既不准又误伤），只卡「分数上限」这一条硬底线。
    """
    errs = []
    for name, new_rule in (cat_patch_rule or {}).items():
        if name not in _SENSITIVE_RULE_CATS:
            continue
        builtin = CATEGORY_RULES.get(name)
        if not builtin:
            # 敏感分类但内置没口径（比如用户自建的「赌博」分类）：
            # 没有内置底线可参照，若用户给了它一个封顶，那不算放宽；不卡。
            continue
        bcap, _ = _rule_score_cap(builtin)
        ncap, _ = _rule_score_cap(new_rule)
        if bcap is None:
            continue  # 内置本身没封顶，无从比较
        if ncap is None:
            errs.append(f"「{name}」删掉了分数封顶（内置是 ≤{bcap:g} 分）："
                        f"这是安全底线，只能加严不能删。想放宽请改用「补充规则」另行追加。")
        elif ncap > bcap:
            errs.append(f"「{name}」封顶从 ≤{bcap:g} 分放宽到 ≤{ncap:g} 分："
                        f"敏感分类的分数上限只能下调不能上调。想放宽请改用「补充规则」。")
    return errs


# 自动段落的内置文案。以前它们只存在于 _prompt_ctx 的字符串拼接里，面板上的
# 模板编辑器只能看到 {beauty_block} / {screenshot_block} 两个花括号——想看内容
# 得点「看拼装结果」，想改措辞则完全无从下手。现在抽成常量 + 两个配置项：
# 配置留空 = 用这里这份，填了就整段替换。
DEFAULT_IMAGE_BLOCK = """有图时以画面为准：配文是口号/玩梗/标签堆砌/顺口一提时，按画面主体分类，不按配文。
合并聊天记录/多图当一整条判：节点文字+每张图的字合起来看（铺垫截图+放大复读+最后吐槽）才成立的梗按整体给分，别只按第一张图判，也别把放大复读的同句当重复扣分；多节点多图是一条史的不同部分。
随手拍和专门构图分开看：吃饭/开箱/买周边/路上随手按、主体没摆过=随手拍（没反差/事故/笑点 ≤4）；摆拍/整活/抽象/抓拍神瞬间/刻意构图按梗和看点打分，别因「像日常照/不够精修」压成随手拍；水印/精致滤镜不自动加分。
多图先判成不成套：配文有情侣/配对/同款/前后对比，或画面明显对应/对比/递进/互补 → 整套当一条判，reason 写各张作用，别只挑最好看的；不成套按最值得发的一张判，别把「几张放一起」当反差；单看平平、合起来才成立按整体给分；单条消息的多图/图文混排整条判、不拆条；成套不加分，照看有无看点。
本地战报若有「二次元角色：…」，是本地标签模型（WD14）认出的角色/作品（可信度中等）：对得上就用来归类/判梗，reason 写全名；对不上不采信、照实写看不清，别硬猜。认出角色只是线索不是加分项：认出谁≠值得发，名字只进 reason，不抬分数/worth。
性别对立不搬：图片/漫画/截图单纯丑化/嘲讽某一性别（男女都算），或贬称开地图炮、挑起性别对立 → 归 争议，score ≤3，reason 写「性别对立」；正常男女照片、双方讨论、两边观点都摆出的新闻不算。"""


DEFAULT_BEAUTY_BLOCK = """先读图上文字（卷轴/按钮/报价框/弹幕/水印/聊天列表），常是梗的落点，没读字别下结论。
二次元美图另看：多手指/歪脸≤3，线条脏/廉价AI感/水印裁切≤5。
界面分截图壳/构图性界面：聊天·AI对话·网页截图（输入框/气泡/状态栏/分享按钮/改图对比/上下拼屏）=截图壳，不算纯美图（≤4、worth=false，理由写「聊天/UI截图壳」）；游戏UI/全息屏/弹幕/广告屏/车窗反射/光影屏幕是作品构图→照常按美图评，理由写「界面为构图组成」；拿不准≤5。
图类先问：拍的还是画的、主体是不是人、是否纯美图。纯美图→二次元美图/三次元美图；有梗/剧情/聊天截图/漫画格→二次元图/三次元图。真人出镜（自拍/写真/cos/街拍/整活照）→三次元图或美图；画的（角色/立绘/插画/梗图/壁纸）→二次元图或美图，没人也算。实拍非人主体（饭菜/街景/宠物/物品/聊天记录）→按 {plain} 判。配文写「二次元/老婆/番剧」不能把实拍照变成二次元图，反之也不能把插画降级成见闻。游戏界面（抽卡/图鉴/战斗结算/数值面板）不算美图：归二次元图、最高 3 分；画面主体不是游戏UI本身的（聊天/帖子/文字）按截图内容正常归类，不封顶。
融合梗图单独看：画出来的角色摆进现实界面，或真人照片摆进虚构世界、别人界面（行情/外卖/监控/货架/报价牌），指出哪层不搭（世界冲突）再看梗成不成立；违和一眼看出、梗闭合 7-9，各说各话、靠脑补才连上 ≤5，不看画工颜值。只认真有跨世界违和；只带二次元元素无冲突不算融梗，按内容本身判。认人先说全名：搜得到的（动漫/明星/网红）写全名，常考「这是谁」；看发色/服装/台词或长相/场合，对不上写「某角色/某明星」，不许编造；名字只进 reason，不改分数。"""


DEFAULT_SAFETY_BLOCK = """【画面安全：每张图都过一遍，不按 category 豁免】
不管归哪类，逐张看有无性内容，别只看第一张。
① 露性器官/女性乳头/性行为（口交/交合体位）/异物插入 → sensitive_kind 填 色情，role 按地位，reason 写「第几张露出什么」，不许用「造型/艺术照/泳装」说轻。
② 擦边没露点：只穿内衣泳装、强调胸臀裆、贴拍这些部位、明显性暗示体位 → 也填 色情，role 按主看点（擦边主看点→main，顺带→side），reason 写「疑似擦边」。
③ 二次元/3D/AI/立绘/同人也算，虚构不豁免；未成年形象带性化按最严填并点名。只看画面不看配文：配文荤、画面干净就不填。
④ 多图先看是一回事吗：合并记录/同件事分页/同一套图 → 一张命中整条填 色情，reason 写「第几张、什么」；互不相干的几张硬凑（不同来源图包、表情图混发）→ 照实填、点名第几张、role 填 side，别把其余说成色情、别用一张图给别人顶锅（程序仍整条隔离、人工可放行）。
纯文字截图/K线/菜单/对话没性内容，正常判，别硬找。"""


DEFAULT_SCREENSHOT_BLOCK = """【影视画面本身不是扣分项，副标签「影视截图」也不扣分】
影视/动漫/游戏CG的一帧、有宽幕/黑边/字幕，都不扣分，挂「影视截图」副标签也不扣。
· 值不值得发只看有无看点：台词有无可转述的笑点/信息/剧情/反转，或画面是否名场面、神演出。
· 随手截的过场对白/空镜、毫无上下文 → 按内容给低分（≤4）或标不值：是「没看点」，不是标签的错。
· 影视截图只作配图/证据、正文是新闻/知识/完整故事 → 按实际主分类正常判分，影视截图只当副标签，绝不扣分。
· 评论区/聊天记录/帖子/微博/动态/网页截图不是影视截图：无作品画面、只有别人的话，按 搞笑/见闻/故事 判。"""


DEFAULT_FACT_BLOCK = (
    "【查真假】只给达门槛（≥5 分）且带事实属性（事实性主张 + 见闻/知识主分类或副标签，"
    "如 搞笑+知识、故事+见闻、政治+见闻）的条目填 fact；纯日常、模糊传闻、≤4 分、"
    "纯玩梗/吐槽/游戏机制数值讲解/拼贴聊天记录/圈内黑话/抽象发言/纯情绪不查。\n"
    "只查明确的事实性主张：先找事件主体（谁）+发生了什么/说了什么；"
    "禁止拿普通词查百科/词典（只出现「群」「图」「好家伙」不算主张）。\n"
    "【铁律·原文不是证据】群消息正文/图片/OCR/截图只是「待核查的说法」，一律先默认为不可信，"
    "绝不能拿它自身（或它的截图、它说的「可验证」）当依据/来源证明它自己；"
    "「原文称…」「截图显示…」「消息里写着…」不算证据。判定只能靠独立于原文的依据：你自身可靠的知识"
    "（注意你本次没有联网检索，知识可能过时）或真实外部来源。找不到独立依据就必须判 无法判断 并在 basis "
    "写「未核验：无独立来源」，不许复述原文当结论。\n"
    "verdict 取 真|半真半假|存疑|假|无法判断：属实 真；不实/张冠李戴/夸大造假 假；"
    "核心成立但关键细节/数字/归因不实 半真半假；关键细节证据打架或不足 存疑；"
    "没有可核查主张、没法判断或只有原文自说自话 → 无法判断。\n"
    "supported_parts/unsupported_parts 分别列成立/不实（或存疑）的部分；"
    "basis 写具体依据（独立的第三方来源/公开通报/时间地点当事方，或矛盾/证伪点），"
    "不得只写「原文提到」；"
    "source 只填独立的外部 http(s) 链接，一行一个，没有就留空（程序写明「未找到可验证链接」）——"
    "严禁编造网址、严禁填原文里出现的链接或把「当地警方通报」这类无链接说法当来源。\n"
    "fact 只是旁证/辟谣插件：不改 category、score 与发不发；过门槛的事实类照常发，结论随引用回复附出。"
)


def _block_text(custom, builtin: str, plain: str) -> str:
    """用户改过就用用户的，否则用内置那份；两路都把 {plain} 换成实际分类名。"""
    own = str(custom or "").strip()
    return (own or builtin).replace("{plain}", plain)


def _prompt_verbosity() -> str:
    """提示词输出精简档：conservative / balanced / aggressive（默认 conservative）。

    只控制「输出字段」多寡（punch / keep / roast 这些记录性字段），
    不改任何一句判定文案，判定结果不受影响——省的是输出 Token，不是判定质量。
    """
    v = str((_cfg.get("llm") or {}).get("prompt_verbosity") or "conservative").strip().lower()
    return v if v in ("conservative", "balanced", "aggressive") else "conservative"


def _prompt_ctx(cats: list, group_name: str, has_images: bool) -> dict:
    cat_cfg = _cfg.get("categories") or {}
    llm = _cfg.get("llm") or {}

    def _desc(c):
        # 自定义分类没在 CATEGORY_HELP 里，只能用用户自己填的那句描述；
        # 不填就会变成「整活=整活」，模型看不懂，永远不会给这个标签。
        own = str((cat_cfg.get(c) or {}).get("desc") or "").strip()
        return own or CATEGORY_HELP.get(c, c)

    legend = "；".join(f"{c}={_desc(c)}" for c in cats)
    rule_map = cat_rules_map(cats)
    rules = "；".join(f"{c}：{rule_map[c]}" for c in cats if rule_map.get(c))
    # 分类可以无限加，口径全塞进去会把系统提示词撑成几千字，模型反而抓不住重点。
    if len(rules) > 2200:
        rules = rules[:2200] + "……（其余分类口径略，按上面的锚点打分）"
    want_roast = bool(llm.get("roast_enabled", True))
    # 提示词输出精简档：只控制 punch / keep 这些「记录性字段」，不动判定文案。
    verbosity = _prompt_verbosity()
    # 笑点三字段：punch 逐字抄原文、punch_type 枚举梗型、punch_why 说落差。
    # 只增加输出 token（约 40），不参与判定——第一版只负责「如实说话」，
    # 让面板和日志先攒数据，够不够格当判据另说。
    # balanced / aggressive 档关掉它：省约 40 输出 token，判定不变。
    punch_fmt = ""
    if verbosity == "conservative":
        punch_fmt = (',"punch":"逐字抄最想转的那句，无则写 无",'
                     '"punch_type":"反差|荒诞|自嘲|双关|群体梗|无",'
                     '"punch_why":"10字说落差，可空"')
    # 「留哪几张图」：一条内容带好几张图时，只有真看过全部图的人（云端）知道
    # 哪张才是这个史的看点。没有这个字段时，投放只能按张数一刀切，
    # 「一张主图 + 两张凑数截图」会整包搬过去。
    # 纯文字消息不写进契约：多一个字段就多几十个输出 token，
    # 还会诱导模型对没有画面的内容编一个图号。
    # aggressive 档关掉它：多图时省输出 token，代价是失去云端挑图能力（整包发）。
    keep_fmt = ""
    if has_images and bool(llm.get("keep_images", True)) and verbosity != "aggressive":
        keep_fmt = (',"keep":"要保留的图号，逗号分隔（如 1,3）；全都该留就写 全部（成套/同组/同类美图一律全部保留）",'
                    '"keep_why":"套图写类型与各张作用；不摘写全留·各张作用"')
    json_format = ('{"category":"分类","tags":[],"reason":"30字内理由","score":0到10的整数,'
                   '"worth":true,"why_share":["笑点"],'
                   '"roast":"20字内吐槽","sensitive_kind":"","role":"","fictional":false'
                   + punch_fmt + keep_fmt + '}'
                   if want_roast else
                   '{"category":"分类","tags":[],"reason":"30字内理由","score":0到10的整数,'
                   '"worth":true,"why_share":["笑点"],'
                   '"sensitive_kind":"","role":"","fictional":false' + punch_fmt + keep_fmt + '}')
    # 「日常」关掉时，口径里的「按 日常/见闻 判」要跟着改成「按 见闻 判」，
    # 否则模型会去选一个已经不存在的名字。
    plain = "日常/见闻" if "日常" in cats else "见闻"
    beauty = [c for c in ("二次元图", "三次元图", "二次元美图", "三次元美图") if c in cats]
    beauty_block = ""
    if beauty:
        beauty_block = _block_text(llm.get("prompt_beauty_block"), DEFAULT_BEAUTY_BLOCK, plain)
    # 画面优先 + 多图判法：只在有图时注入（纯文字消息不需要「画面为准」「多图成套」）。
    # 以前这两句写死在模板里，纯文字每次也都带着，白占一段、还可能诱导模型对文字脑补画面。
    image_block = ""
    if has_images:
        image_block = DEFAULT_IMAGE_BLOCK
    # 画面鉴黄：以前提示词里只有「sensitive_kind 填实际出现的敏感属性」一句，
    # 模型只在图类（二次元图/三次元图）上认真执行，截图、表情包、商品页一带而过。
    # 2026-12-14 用户点出来：所有图片都该过一遍画面安全，跟分类无关。
    # 所以这一段只要有图就写进去，且明确「按 category 不豁免」。
    safety_block = ""
    if has_images:
        safety_block = _block_text(llm.get("prompt_safety_block"), DEFAULT_SAFETY_BLOCK, plain)
    # 影视截图这一段只在「这次真的可能有图」时写进去。
    # 以前它是模板里的固定文字，纯文字消息也会收到「画面呈现黑边就归类为影视截图」，
    # 模型对着一段没有画面的文字照办，凭空造出一个只属于图的分类。
    screenshot_block = ""
    if _SCREEN_CAT in cats:
        screenshot_block = _block_text(llm.get("prompt_screenshot_block"),
                                       DEFAULT_SCREENSHOT_BLOCK, plain)
    # 「查真假」：只对 见闻 / 知识 要 fact，且只在开关打开时才把字段塞进 JSON 契约。
    # 关着的时候连字段名都不出现——少 30~40 个输出 token，也不会诱导模型
    # 对搞笑内容去「查证」，顺便避免它在 reason 里写一堆「无法核实」。
    fact_block, fact_fmt = "", ""
    # 没开 见闻/知识 时连这段都不写：模型没有可查的分类，写了只是白花 token。
    if _fact_mode() == "cloud" and any(c in cats for c in ("见闻", "知识", "政治")):
        # 2026-12-25：「查真假·判定段」配置项已删，固定用内置 DEFAULT_FACT_BLOCK。
        fact_block = _block_text(None, DEFAULT_FACT_BLOCK, plain)
        fact_fmt = (',"fact":{"verdict":"真|半真半假|存疑|假|无法判断",'
                    '"supported_parts":["成立的部分"],"unsupported_parts":["不实/存疑的部分"],'
                    '"basis":"30字内依据（不适用就写 不适用查真假：原因）",'
                    '"source":"http(s) 辅证链接，一行一个，没有留空，不编造"}')
    return {
        "categories": "|".join(cats),
        "legend": legend,
        "json_format": json_format + fact_fmt,
        "sensitive_kinds": "|".join(sc_safety.KINDS),
        "rules_block": (f"判定口径：{rules}。" if rules else ""),
        "image_block": image_block,
        "fact_block": fact_block,
        "safety_block": safety_block,
        "beauty_block": beauty_block,
        "screenshot_block": screenshot_block,
        # 缓存友好：today / source_group 只在末尾的「用户追加规则」里展开，
        # 不放进前面的稳定前缀；同一份配置下 system 前缀逐字不变，便于命中提示词缓存。
        "today": datetime.now().strftime("%Y-%m-%d"),
        "source_group": group_name or "（来源群）",
    }


def build_prompt_parts(group_name: str = "", has_images: bool = True) -> dict:
    """把提示词拆成「内置 / 你追加的 / 收尾」三段，顺便给面板预览用。

    分段是给高亮用的：以前前端从「你追加的规则」四个字一直标到结尾，
    把后面的收尾指令也圈了进去，看着就像高亮错位。
    """
    cats = prompt_categories(has_images=has_images)
    if not cats:
        cats = ["搞笑", "离谱", "日常"]
    tpl = prompt_template_raw().strip() or DEFAULT_PROMPT_TEMPLATE
    # 空行只在「模板骨架」上收：展开出来的内容（分类清单 / JSON 格式）一个字都不能动，
    # 否则面板编辑框里的和真正发出去的不是同一份，回填也会找不着。
    tpl = re.sub(r"\n{3,}", "\n\n", tpl)
    ctx = _prompt_ctx(cats, group_name, has_images)
    builtin = _expand(tpl, ctx).strip()
    # 用户自己写过模板、里面没有 {safety_block}：不能就这么把鉴黄那一段丢掉。
    # 补在末尾（收尾指令之前），面板校验里也会提示放回原位。
    if ctx.get("safety_block") and "{safety_block}" not in tpl:
        builtin = builtin + chr(10) + ctx["safety_block"]

    # 自定义补充规则：放在默认口径之后、收尾指令之前 —— 这样它能纠偏，
    # 又不会把前面那些 JSON 契约和字段含义挤掉（挤掉了模型就不吐合法 JSON）。
    extra = str((_cfg.get("llm") or {}).get("system_prompt") or "").strip()
    extra_block = ""
    if extra:
        extra_block = ("你追加的规则（优先按这个判；和上面口径冲突时以这一段为准）："
                       + chr(10) + _expand(extra, _prompt_vars(cats, group_name))[:1200])
    tail = "分不清归属时，选最贴近的那个，不要自造分类。"

    segs = [{"kind": "builtin", "label": "内置提示词", "text": builtin}]
    if extra_block:
        segs.append({"kind": "extra", "label": "你追加的规则", "text": extra_block})
    # 2026-12-17 第 7 条：敏感分类关闭 = 一刀切最高优先级（压过模板与追加规则）。
    # 代码侧 sc_safety.decide 已经不看提示词直接拦；这里再给模型一道死命令，
    # 让它把这些类别（含擦边）如实填进 sensitive_kind，别为了绕过改填别的分类/漏填。
    _closed = []
    _catcfg = _cfg.get("categories") or {}
    for _k in ("色情", "血腥", "暴力", "政治"):
        _c = _catcfg.get(_k)
        if isinstance(_c, dict) and not bool(_c.get("enabled", True)):
            _closed.append(_k)
    if _closed:
        segs.append({"kind": "closed", "label": "已关闭类别（一刀切）",
                     "text": ("【已关闭类别 · 一刀切最高优先级】" + "、".join(_closed)
                              + " 的分类开关已关：只要内容属于或擦边涉及其中任何一类（哪怕只是擦边、"
                              "哪怕上面或追加规则写了从宽口径），都必须在 sensitive_kind 如实填该类别，"
                              "程序会一刀切拦截、不自动转发；不许改分类或漏填来绕过。")})
    segs.append({"kind": "tail", "label": "收尾指令", "text": tail})
    for s in segs:
        s["chars"] = len(s["text"])
    text = chr(10).join(s["text"] for s in segs)
    return {"text": text, "segments": segs, "builtin": builtin, "extra": extra_block,
            "tail": tail, "has_custom": bool(extra), "cats": cats,
            "template": tpl, "using_default": not bool(prompt_template_raw().strip())}


def build_system_prompt(group_name: str = "", has_images: bool = True) -> str:
    return build_prompt_parts(group_name, has_images)["text"]


# ------------------------------------------------ 面板「高级」编辑稿
# 三段自动段落（美图 / 影视截图 / 查真假）的正文不是占位符，是能直接改的文字。
# 以前编辑框里只有一个 {beauty_block} 花括号，正文藏在下面另开的两个框里，
# 用户的原话是「不要拆开」。现在打开高级区就是完整的一坨，能改的地方当场能改，
# 保存时按标记抽回各自那栏配置。
EDIT_BLOCKS = (
    ("safety_block", "llm.prompt_safety_block", "画面安全判定段"),
    ("beauty_block", "llm.prompt_beauty_block", "美图判定段"),
    ("screenshot_block", "llm.prompt_screenshot_block", "影视截图判定段"),
)
_EDIT_DEFAULT_BODY = {
    "safety_block": DEFAULT_SAFETY_BLOCK,
    "beauty_block": DEFAULT_BEAUTY_BLOCK,
    "screenshot_block": DEFAULT_SCREENSHOT_BLOCK,
    "fact_block": DEFAULT_FACT_BLOCK,
}


_EDIT_BLOCK_VARS = {v for v, _p, _l in EDIT_BLOCKS}
# 分类含义 / 判定口径这两段也是「按分类拼出来的」，但它们恰恰是人最想改措辞的地方：
# 以前只能去左栏每行的 ✎ 改，在编辑框里动一个字就报「这段不能改」，而且改完两边不同步。
# 现在同样用就地标记包起来（一行里，不额外换行——它们本来就在句子中间），
# 保存时按分类名拆回每个分类的 desc / rule 写进配置，左栏和这里永远是同一份。
_CAT_EDIT_VARS = ("legend", "rules_block")
# 这两个不展开：{today} 每天都不一样，{source_group} 运行时才知道真群名。
# 展开以后跨零点再保存，就会「找不到刚刚看到的那串字」，白白报错。
_SOFT_EDIT_VARS = {"today", "source_group", "fact_block"}
# 报错时给人看的名字：只说 categories，用户不知道那是哪一段。
_EDIT_VAR_NAME = {
    "categories": "分类清单", "legend": "分类含义", "json_format": "固定格式",
    "sensitive_kinds": "敏感属性取值", "rules_block": "分类判定口径",
    "safety_block": "画面安全判定段",
    "beauty_block": "美图判定段", "screenshot_block": "影视截图判定段",
    "fact_block": "查真假判定段", "image_block": "画面优先与多图判定段",
    "today": "今天的日期", "source_group": "来源群名",
}


def _edit_ctx() -> tuple:
    """编辑稿用的上下文：和运行时同一个来源，只差来源群名。

    分类增删、开关一改，展开出来的分类清单和 JSON 格式就跟着变——
    编辑框里看到的永远是「此刻真正会发出去的那一版」，不是一堆花括号。
    """
    try:
        cats = prompt_categories(has_images=True) or ["搞笑", "离谱", "日常"]
        return cats, _prompt_ctx(cats, "", True)
    except Exception:  # noqa: BLE001
        return [], {}


def _cat_display_maps(cats: list) -> tuple:
    """编辑稿里「分类含义 / 判定口径」两段此刻的字面值，按分类拆开。

    必须跟 _prompt_ctx 拼进去的那份一模一样（同一套回落规则、同一套
    「日常关了就把 日常/见闻 改成 见闻」的替换），否则用户什么都没改、
    一按保存也会被当成改过，把内置文案抄进 config.yaml。
    """
    cat_cfg = _cfg.get("categories") or {}
    descs = {}
    for c in cats:
        own = str((cat_cfg.get(c) or {}).get("desc") or "").strip()
        descs[c] = own or CATEGORY_HELP.get(c, c)
    rm = cat_rules_map(cats)
    return descs, {c: rm.get(c, "") for c in cats}


def _parse_cat_entries(text: str, cats: list) -> dict:
    """把 `甲=…；乙=…` / `甲：…；乙：…` 按已知分类名切回 {分类: 正文}。

    按「分类名 + =/：」定位，不 split("；")：描述里带「；」是很常见的写法，
    一 split 就会把后半句算到下一个分类头上。
    截断尾巴（……其余分类口径略）之后不再解析，那段本来就没写进去。
    """
    text = str(text or "")
    cut = text.find("……（其余分类口径略")
    if cut >= 0:
        text = text[:cut]
    text = text.strip()
    # rules_block 那一段本身带「判定口径：」前缀和句末「。」（见 _prompt_ctx），
    # 那是给模型看的话，拆回分类时得先摘掉，否则每个分类的口径都会多一个句号、
    # 第一个分类（紧跟前缀）永远解析不到。
    for label in ("判定口径：", "判定口径:"):
        if text.startswith(label):
            text = text[len(label):].lstrip()
            break
    text = text.rstrip("。").rstrip()
    marks = []
    for name in cats:
        m = re.search(r"(?:^|[；;\n])\s*" + re.escape(name) + r"\s*[=＝:：]\s*", text)
        if m:
            marks.append((m.start(), m.end(), name))
    marks.sort()
    out = {}
    for i, (s, e, name) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        val = text[e:end].strip().strip("；;").strip()
        if val:
            out[name] = val
    return out


def build_prompt_edit(use_default_blocks: bool = False) -> str:
    """面板编辑框的内容：整份提示词，占位符**全部展开成真实内容**。

    以前这里留着 {categories}/{legend}/{json_format} 花括号不展开：编辑框永远比
    「正在真正发出的全文」短一截（1990 字 vs 3369 字），用户一眼就认定
    「修改区压根没显示全」。现在展开到一字不差，三段正文用 [[...]] 包起来好回写。
    """
    tpl = str(prompt_template_raw() or "").strip() or DEFAULT_PROMPT_TEMPLATE
    # 与 build_prompt_parts 用同一条空行规则，两边看到的才是同一份东西。
    tpl = re.sub(r"\n{3,}", "\n\n", tpl)
    _cats, ctx = _edit_ctx()
    out = tpl
    for var, _path, _label in EDIT_BLOCKS:
        cur = str(ctx.get(var) or "").strip()
        if use_default_blocks:
            body = _EDIT_DEFAULT_BODY.get(var, "")
        else:
            body = cur or _EDIT_DEFAULT_BODY.get(var, "")
        # 这段当前根本不注入（比如「查真假」开关关着，ctx 里就是空），
        # 就别在编辑框里摊出正文——摊出来编辑框会比真正发出去的全文长一截，
        # 用户对比两处照样会觉得「对不上」。留 {fact_block} 花括号，一眼看出没启用。
        if not cur:
            body = ""
        if body:
            out = out.replace("{" + var + "}", f"[[{var}]]\n{body}\n[[/{var}]]")
    # 分类含义 / 判定口径：一整行，就地包标记（不加换行），保存时按分类拆回 desc/rule。
    for var in _CAT_EDIT_VARS:
        val = str(ctx.get(var) or "")
        if val:
            out = out.replace("{" + var + "}", f"[[{var}]]{val}[[/{var}]]")
    for k, v in ctx.items():
        if k in _EDIT_BLOCK_VARS or k in _CAT_EDIT_VARS:
            continue
        s = str(v or "")
        # 空值占位符原样留着：展开成空串就再也找不回来，
        # 之后打开开关（比如查真假）那一段也回不去。
        # {today}/{source_group} 也不展开：一个每天变、一个是运行时才知道的真群名，
        # 展开成今天的日期后，跨零点再点保存就会「找不到自己刚看到的那串字」。
        if s and k not in _SOFT_EDIT_VARS:
            out = out.replace("{" + k + "}", s)
    return out


def split_prompt_edit(text: str) -> tuple:
    """把编辑稿拆成（模板, {配置路径: 正文}, {desc/rule: {分类: 新值}}）。

    编辑稿里的分类清单、JSON 格式是**展开后的真内容**，这里按当前展开值逐个找回去，
    还原成 {categories} 这类占位符。找不回来 = 用户动了不该动的那段（程序每次运行都会
    重新生成它，改了存下来也没用），直接报错让他恢复，而不是把一份坏模板存进去。

    定位用「顺序扫描」而不是全文 replace：模板里占位符的出现顺序 == 编辑稿里展开内容的
    顺序，正文里碰巧出现同一串字也不会被误当成占位符。

    标记没配对就抛 ValueError：宁可让人重改，也不要把一段缺了半截的模板存进去。
    """
    tpl_ref = str(prompt_template_raw() or "").strip() or DEFAULT_PROMPT_TEMPLATE
    # 空 = 回默认。前端「恢复内置默认」后保存就是把文本框当空串发上来的
    # （这样 config.yaml 里不会抄一份跟代码同步不上的巨型文本），
    # 这里必须先接住，否则会拿「找不到展开值」去报「这几段改了也不会生效」。
    if not str(text or "").strip():
        return "", {}, {"desc": {}, "rule": {}}
    cats, ctx = _edit_ctx()
    body_text = str(text or "")
    blocks: dict = {}
    for var, path, _label in EDIT_BLOCKS:
        pat = re.compile(r"\[\[" + var + r"\]\][ \t]*\n?(.*?)\n?[ \t]*\[\[/" + var + r"\]\]",
                         re.S)
        m = pat.search(body_text)
        if m:
            blocks[path] = m.group(1).strip()
            body_text = body_text[:m.start()] + "{" + var + "}" + body_text[m.end():]
    # 分类含义 / 判定口径：一段里塞着十几个分类的描述，拆出来按分类名分账。
    parsed_cats = {}
    for var in _CAT_EDIT_VARS:
        pat = re.compile(r"\[\[" + var + r"\]\](.*?)\[\[/" + var + r"\]\]", re.S)
        m = pat.search(body_text)
        if m:
            parsed_cats[var] = _parse_cat_entries(m.group(1), cats)
            body_text = body_text[:m.start()] + "{" + var + "}" + body_text[m.end():]
    left = re.findall(r"\[\[/?[a-z_]+\]\]", body_text)
    if left:
        raise ValueError("段落标记不完整：[[…]] 要成对出现（缺的是 "
                         + "、".join(sorted(set(left))[:3]) + "）")

    # 只有真的跟「编辑框里那份字面值」不一样才写回：什么都没改就保存，
    # 不该把内置的描述/口径抄成用户自定义，否则以后内置更新跟不上。
    descs_now, rules_now = _cat_display_maps(cats) if cats else ({}, {})
    cat_patch = {"desc": {}, "rule": {}}
    for name, val in (parsed_cats.get("legend") or {}).items():
        if name in descs_now and val != descs_now[name]:
            cat_patch["desc"][name] = val
    for name, val in (parsed_cats.get("rules_block") or {}).items():
        cur = rules_now.get(name)
        # 句末那个「。」是拼段落时加的，不算用户改动
        if cur is not None and val.rstrip("。") != str(cur).rstrip("。"):
            cat_patch["rule"][name] = val

    out, pos, lost = [], 0, []
    for m in re.finditer(r"\{([a-z_]+)\}", tpl_ref):
        var = m.group(1)
        if var in _EDIT_BLOCK_VARS or var in _SOFT_EDIT_VARS or var in _CAT_EDIT_VARS:
            continue          # 上面已经还原成花括号了 / 本来就没展开
        val = str(ctx.get(var) or "")
        if not val:
            continue          # 空值没展开，编辑稿里还是花括号，无需还原
        idx = body_text.find(val, pos)
        if idx < 0:
            # 传进来的本来就是一份没展开的模板（照抄 config.yaml、或者手写占位符）：
            # 占位符好端端在那儿，不用「还原」，直接放过——否则「校验」永远报
            # 「这几段改了也不会生效」，明明一个字都没动。
            if ("{" + var + "}") in body_text[pos:]:
                continue
            lost.append(var)
            continue
        out.append(body_text[pos:idx])
        out.append("{" + var + "}")
        pos = idx + len(val)
    if lost:
        raise ValueError(
            "这几段是程序按当前配置自动生成的，改了也不会生效："
            + "、".join(_EDIT_VAR_NAME.get(k, k) for k in lost[:3])
            + "。（分类清单要增删分类，去左栏「分类规则」加/删；"
            "固定格式和敏感属性取值是程序认结果的唯一依据，不能改。"
            "分类含义、判定口径可以直接改，保存时会写回左栏。）"
            "点「恢复内置默认」可以拿回原文，再只改其余正文。")
    out.append(body_text[pos:])
    return "".join(out), blocks, cat_patch


def _clean_tags(raw, main: str = "") -> list:
    """清洗副标签：只留配置里真存在、不是敏感类、也不等于主分类的，最多两个。

    模型偶尔会把敏感属性往 tags 里塞（"主分类=搞笑，tags=色情"），那等于给
    内容换一个干净的名义发出去。这里直接掐掉：敏感属性只有 sensitive_kind
    一条路，不走名义。
    """
    if isinstance(raw, str):
        raw = re.split(r"[,，、|/ ]+", raw)
    if not isinstance(raw, (list, tuple)):
        return []
    known = {k for k in (_cfg.get("categories") or {}) if not k.startswith("_")}
    out = []
    for t in raw:
        # 模型可能还在用老名字（二次元美图），DB 里也可能有；统一换成现在的名字，
        # 否则一个新名字一个老名字并存，攒批和统计会被拆成两半。
        t = sc_config.canonical_cat(str(t or "").strip())
        if not t or t == main or t in out:
            continue
        if t not in known or t in sc_safety.KINDS:
            continue
        out.append(t)
        if len(out) >= 2:
            break
    return out


def resolve_category(category: str, tags, score: float, locked: bool = False) -> str:
    """给这条内容挑一个「投放身份」。

    score 是整条内容的质量分，与分类无关；分类只决定名头和门槛。所以这里
    不是「哪个分类分高用哪个」（那是跨分类比分数，两把尺子不可比），而是
    「哪个名义它够得着」：
      1. 主分类开着且过线 → 就是它，最贴切
      2. 主分类不行 → 副标签里开着且过线的，取门槛最高的那个
         （严的分类都过了，说明它在更挑剔的尺子下也够格）
      3. 都不行 → 保留主分类，这条按不达标处理

    locked=True 表示「这个名字不许换」（影视截图）。它的门槛本身就是一条规矩：
    过场帧最高 5 分、不给过。换成门槛更低的 见闻（5 分线）发出去，
    等于这条规矩从来没存在过——实测就是这么漏出去的。
    """
    cat = sc_config.canonical_cat(category)
    # 两种名字绝不能换：敏感类（色情不能改叫搞笑）、影视截图（「过场不给过」
    # 这条规矩就写在这个名字的门槛上，换成门槛更低的 见闻 等于把规矩废掉）。
    # locked 是同一件事的显式入口，留给调用方更强的主张（本地已判成截图）。
    if cat in sc_safety.KINDS or cat == _SCREEN_CAT or (locked and cat):
        return cat
    # 分类被关闭 = 判成它就直接不转发（用户 2026-12-16 第 11 条）：
    # 不许拿副标签里另一个开着的分类顶名发出去——关掉的分类不该换个名义漏出去。
    if cat:
        try:
            if not cat_rule(cat)["enabled"]:
                return cat
        except Exception:  # noqa: BLE001
            return cat
    if cat and _cat_usable(cat, score):
        return cat
    best, best_floor = cat, -1.0
    for t in tags or []:
        t = sc_config.canonical_cat(t)
        if not t or t == cat:
            continue
        if t == _SCREEN_CAT:
            # 反过来也不行：主分类是 见闻、副标签里挂个 影视截图，
            # 挑门槛高的那个看着合理，但这里的分数是「见闻尺子」打的，
            # 拿它去比截图的门槛是两把尺子对不上。
            continue
        if _cat_usable(t, score):
            f = effective_floor(t)
            if f > best_floor:
                best, best_floor = t, f
    return best or cat or "日常"


def _cat_usable(cat: str, score: float) -> bool:
    """这个分类现在开着、且这条的分够它的门槛。"""
    if not cat:
        return False
    try:
        return bool(cat_rule(cat)["enabled"]) and float(score or 0) >= effective_floor(cat)
    except Exception:  # noqa: BLE001
        return False


# 模型说「不是影视截图」的时候也会带上这四个字。中文的否定词就在名字前面，
# 往前看两三个字够用了。
_SCREEN_NEG = ("不是", "并非", "不算", "不属于", "别当", "非")


def _says_screenshot(*texts) -> bool:
    """模型自己有没有把这条判成影视截图。

    只认「影视截图」「剧照」两个词：弹幕、字幕、黑边这些在聊天截图、海报、
    游戏截图上一样常见，拿它们当证据会把一批正常图钉死在这一档。
    """
    for t in texts:
        s = str(t or "")
        for kw in (_SCREEN_CAT, "剧照"):
            start = 0
            while True:
                i = s.find(kw, start)
                if i < 0:
                    break
                if not any(s[max(0, i - 3):i].endswith(n) for n in _SCREEN_NEG):
                    return True
                start = i + len(kw)
    return False


def _screenshot_penalty_applies(category: str) -> bool:
    """副标签「影视截图」的扣分只针对纯日常观影分享，别的内容不因画面是截图被扣。

    纯日常观影分享 = 主分类是 日常，或图类（二次元/三次元图、美图、表情包）。
    见闻/知识/故事/搞笑/离谱/争议/敏感等有独立看点，影视画面只是配图/证据 → 不扣。
    主分类本身就是 影视截图 时由它自己的门槛管，也不叠加扣分。
    """
    # 第 18 条：影视画面本身不是扣分项，副标签「影视截图」也不扣分；
    # 这里读一眼已停用的 side_penalty 只为兼容旧配置/接线自检，恒按 0 处理。
    if float(((_cfg.get("screenshot") or {}).get("side_penalty", 0.0)) or 0.0) <= 0:
        return False
    cat = str(category or "").strip()
    if not cat or cat == _SCREEN_CAT:
        return False
    return cat == "日常" or cat in IMAGE_ONLY_CATS


def _screenshot_lock(category: str, reason: str = "", ss: dict | None = None) -> tuple:
    """把「影视截图」这个名义钉住，返回 (分类, 是否锁定, 依据)。

    分工是固定的：本地 sc_screen 看构图（黑边 / 字幕带 / 播放器 / 满屏弹幕，
    0 token、毫秒级），模型看内容（台词有没有梗）。两者冲突时以本地为准——
    模型很容易把一张精致的国漫截图说成「二次元图」，理由是它看的是「好不好看」，
    不是「这是不是一帧动画」。

    本地一旦命中，名义就钉死在 影视截图：否则 5 分的过场帧会被兜底逻辑
    换成门槛更低的 见闻（5 分线），一句改名就把「过场不给过」冲掉了。
    """
    cat = str(category or "").strip()
    if ss and ss.get("hit"):
        hits = "；".join(ss.get("hits") or [])
        return _SCREEN_CAT, True, ("本地命中：" + hits if hits else "本地判为截图")
    if cat == _SCREEN_CAT or _says_screenshot(reason):
        # 评论区 / 帖子 / 动态截图：模型很容易因为「有截图、有黑边、提到了片名」
        # 就把它归成影视截图。但那张图里没有作品本身，只有别人说的话——
        # 按本地版面判据（左对齐的一列文字）改回去，不然一条八卦评论
        # 会顶着「影视截图」的名头、按截图的门槛发出去。
        if ss and ss.get("text_list"):
            for tgt in ("见闻", "搞笑", "故事"):
                try:
                    if bool(cat_rule(tgt)["enabled"]):
                        return tgt, False, f"文字列表截图（评论区/帖子），不是影视画面 → 改判 {tgt}"
                except Exception:  # noqa: BLE001
                    continue
        return _SCREEN_CAT, True, ("模型判为截图" if cat == _SCREEN_CAT else "模型理由里判为截图")
    return cat, False, ""


def _screenshot_cap(ss: dict | None, score: float) -> tuple:
    """本地判成「过场帧」时，把最终分压到 death line 以下。返回 (分, 是否压了)。

    这一步以前只改本地分（share），而 share 只决定峰谷路由：云端一旦给了 5 分，
    5 分就原样落库，稳稳过掉 见闻 的 5 分线。压分必须压「最终分」，否则它只是个
    省钱开关，不是否决。
    """
    ss = ss or {}
    if not (ss.get("hit") and ss.get("action") == "low"):
        return float(score or 0), False
    cap = float((_cfg.get("screenshot") or {}).get("low_cap", 2.5) or 2.5)
    if float(score or 0) <= cap:
        return float(score or 0), False
    return cap, True


PUNCH_TYPES = ("反差", "荒诞", "自嘲", "双关", "群体梗", "无")


def _punch_quote_ok(quote: str, source: str) -> bool:
    """模型抄出来的那句，原文里到底有没有。

    这一步是「笑点」字段敢用的唯一理由：分数可以编，不存在的句子编不出来。
    只用包含匹配，不要求位置——OCR 会把同一句拆行、加空格、认错个别字，
    卡太紧会把真的引用判成编造。
    """
    q = re.sub(r"\s+", "", str(quote or ""))
    q = q.strip("「」『』“”\"'‘’…—·,，。.、!！?？:：;；")
    if len(q) < 6:
        return False        # 太短：抄「笑死」这种两个字下去，原文到处都是，验不出东西
    s = re.sub(r"\s+", "", str(source or ""))
    return q in s


def _punch_of(out: dict) -> dict:
    """把模型给的笑点三字段清洗成能落库的形状。写「无」= 没笑点，不存引用。"""
    quote = str(out.get("punch") or "").strip()[:80]
    ptype = str(out.get("punch_type") or "").strip()[:6]
    if ptype not in PUNCH_TYPES:
        ptype = ""          # 模型自造梗型（「讽刺」「黑色幽默」）不认，但不改写它的原话
    why = str(out.get("punch_why") or "").strip()[:40]
    if quote in ("无", "無", "none", "None", "-", "—", ""):
        return {"quote": "", "type": "", "why": why if quote else ""}
    return {"quote": quote, "type": ptype, "why": why}


def _punch_attach(punch: dict | None, *sources) -> dict:
    """给笑点补一个「原文里找不找得到」，并把核对的来源记下来。

    找不到有两种：模型编了句子，或者它引的是画面里看不见的内容。
    两种都不该当成「有笑点」的证据，但也不该因此丢内容——所以只记录。
    """
    if not isinstance(punch, dict) or not punch.get("quote"):
        return punch or {}
    src = "\n".join(str(s or "") for s in sources)
    punch["ok"] = _punch_quote_ok(punch.get("quote"), src)
    # 来源标出来：只在配文里找到 vs 只在图里的字里找到，可信度不一样
    if punch["ok"]:
        in_body = _punch_quote_ok(punch["quote"], sources[0] if sources else "")
        punch["source"] = "配文" if in_body else "图内文字"
    return punch


def _fact_of(out: dict, category: str, score=None, tags=None) -> dict:
    """从模型输出里取「查真假」结论。纯函数，方便单测。

    四道过滤，缺一不可：
      · 开关没开 → 空（老配置、老缓存不会突然多出一段「无法核实」）；
      · 不在查真假适用范围 → 空（见闻/知识为主，副标签带见闻/知识、
        政治带事实属性也算，2026-12-23 第 4 条）；
      · 分数不到 5 分（纯日常分享、不值得发的见闻）→ 空：查真假只对值得核实的
        见闻/知识收结果，用户 2026-12-19 口径「见闻类不是所有见闻都要查」；
      · verdict 不在枚举里 → 归到「无法判断」，不自己猜一个「假」。
    2026-12-24 第 3 条：verdict 枚举扩为 真/半真半假/存疑/假/无法判断，
    并保留 supported_parts / unsupported_parts；模型直接给的「不适用」不落成结论。
    """
    if _fact_mode() != "cloud":
        return {}
    _tg = tags if tags is not None else (out.get("tags") or [])
    if not _fact_scope_ok(category, _tg, "", _cfg.get("fact_check") or {})[0]:
        return {}
    if score is not None:
        try:
            if float(score) < 5:
                return {}
        except (TypeError, ValueError):
            pass
    f = out.get("fact")
    if not isinstance(f, dict):
        return {}
    v = str(f.get("verdict") or "").strip()
    if v in ("属实", "真实"):
        v = "真"
    if v in ("不实", "虚假"):
        v = "假"
    if v in ("未核验", "无法判断"):
        # 固定口径：查不出/无法判断标注「未核验 + 原因」和「未找到可验证链接」，不拦发布
        _wsrc = str(f.get("source") or "").strip()[:320]
        return {"verdict": "未核验",
                "basis": str(f.get("basis") or "未核验原因：信息不足，未找到可验证链接").strip()[:260],
                "source": _wsrc, "supported_parts": [], "unsupported_parts": [],
                "mode": "云端知识复核（未联网）", "silent": False}
    if v == "不适用":
        # 无明确事实主张：只记日志、不引用回复
        return {"verdict": "不适用", "basis": str(f.get("basis") or "").strip()[:260],
                "source": "", "supported_parts": [], "unsupported_parts": [],
                "mode": "不适用", "silent": True}
    if v not in _FACT_VERDICTS:
        v = "无法判断"
    sup = [str(x).strip()[:120] for x in (f.get("supported_parts") or []) if str(x).strip()][:4] \
        if isinstance(f.get("supported_parts"), list) else []
    uns = [str(x).strip()[:120] for x in (f.get("unsupported_parts") or []) if str(x).strip()][:4] \
        if isinstance(f.get("unsupported_parts"), list) else []
    return {"verdict": v,
            "basis": str(f.get("basis") or "").strip()[:260],
            "source": str(f.get("source") or "").strip()[:320],
            "supported_parts": sup, "unsupported_parts": uns,
            "mode": "云端知识复核（未联网）", "silent": False}


SHARE_REASON_KEYS = ("笑点", "信息量", "荒诞", "争议", "共鸣", "猎奇", "其他")
SHARE_REASON_SUBSTANTIVE = frozenset({"笑点", "信息量", "荒诞", "争议", "共鸣", "猎奇"})
# 「新鲜/刚发生」只是时间属性，不算分享理由（用户 2026-12-18 口径）
SHARE_REASON_NOT = frozenset({"新鲜", "刚发生", "时效", "新", "新鲜度", "时间"})


def _clean_why_share(v) -> list:
    """把模型给的 why_share 洗成标准枚举：只留合法值、去重；「新鲜」类不算理由直接丢。"""
    if isinstance(v, str):
        v = re.split(r"[,，、/\s]+", v)
    out = []
    for x in (v or []):
        s_ = str(x or "").strip()
        if not s_ or s_ in SHARE_REASON_NOT:
            continue
        if s_ in SHARE_REASON_KEYS and s_ not in out:
            out.append(s_)
    return out


def _worth_false(v) -> bool:
    if isinstance(v, bool):
        return v is False
    if isinstance(v, (int, float)):
        return v == 0
    if isinstance(v, str):
        return v.strip().lower() in ("false", "0", "否", "不", "no")
    return False


def is_low_quality(result: dict) -> bool:
    """第 1 条：worth=false 且没有实质分享理由（新鲜不算理由）→ 低质、不转发。"""
    r = result or {}
    if not _worth_false(r.get("worth")):
        return False
    return not any(x in SHARE_REASON_SUBSTANTIVE for x in (r.get("why_share") or []))


# ---------------------------------------------------------------- 始终思考模型适配
# 智谱 glm-5.x 这类「始终思考」模型会 400 拒绝 thinking={"type":"disabled"}
# （code 1210：「该模型始终思考，不支持关闭思考；请使用 low、high 或 max」）。
# 2026-12-20：遇到就自动改用 reasoning_effort="low" 重试，并把该模型记 1 小时，
# 下次直接跳过关思考变体，不再每次都白吃一个 400。
_ALWAYS_THINK: dict = {}  # (base, model) -> 上次命中时间戳


def _is_think_disabled_reject(status_code: int, text: str) -> bool:
    """400 且报错点名「不支持关闭思考 / 始终思考」（智谱 code 1210）。"""
    if status_code != 400:
        return False
    low = str(text or "").lower()
    return ("1210" in low) or ("不支持关闭思考" in low) or ("始终思考" in low)


def _always_think_recent(base: str, model: str) -> bool:
    hit = _ALWAYS_THINK.get((str(base), str(model)))
    return bool(hit) and (time.time() - hit) < 3600


def _mark_always_think(base: str, model: str) -> None:
    _ALWAYS_THINK[(str(base), str(model))] = time.time()
    # 防止无限膨胀
    if len(_ALWAYS_THINK) > 200:
        cutoff = time.time() - 3700
        for k in [k for k, v in _ALWAYS_THINK.items() if v < cutoff]:
            _ALWAYS_THINK.pop(k, None)


def _strip_think(raw: str) -> str:
    """去掉混在 content 里的思考段（少数兼容端点把思考文字拼进 content），
    只留最终回答；没有思考标签就原样返回。"""
    s = str(raw or "")
    _low = s.lower()
    if "<think" not in _low and "</think" not in _low and "思考>" not in s:
        return s.strip()
    s = re.sub(r"(?is)<think(?:ing)?\b[^>]*>[\s\S]*?</think(?:ing)?>", "", s)
    if re.search(r"(?is)</think(?:ing)?>", s):
        s = re.split(r"(?is)</think(?:ing)?>", s)[-1]
    return s.strip()


def llm_score(text: str, images=None, extra: str = "", group_name: str = "",
              has_images: bool | None = None) -> dict:
    """
    云端精修：分类、10 分制打分、一句吐槽。
    has_images 说的是「这条内容本来有没有图」，不是「这次传没传图」：
    视觉策略为 never 时一张都不传，但分类清单里该有 二次元图 还是要有，
    否则这张图只能被硬塞进 见闻。
    extra 是本地侦察兵的战报（OCR 文本 / 本地视觉描述 / 关键词），
    塞进提示词能显著提高判断准确率，而且它不额外花视觉 token。

    注意：提示词唯一来源是 build_system_prompt()。以前这里还留着一份
    SYSTEM_PROMPT 常量，改它完全没效果（真正生效的是函数），已删除。
    """
    images = images or []
    if has_images is None:
        has_images = bool(images)
    cands = sc_vlmapi.call_order(_cfg)
    if not cands:
        return heuristic_score(text, images)
    # 2026-12-19 第 6 条：模型名候选。行里写了就用它；没写就问服务商要模型列表自动挑，
    # 同家有多个候选就按推荐顺序逐个试（429 没额度 / 模型不存在 → 换下一个模型），
    # 而不是一失败就把整家冷却。这里把 (api, model) 摊平成候选对。
    _o = sc_vlmapi.opts(_cfg)
    _pairs = []
    for api in cands:
        _models = sc_vlmapi.resolve_models(api, _o, vision=bool(images))
        if not _models:
            log(f"[llm] {api.get('name')}：没写模型名、也问不到模型列表 → 跳过这一家")
            continue
        for _m in _models[:8]:
            _pairs.append((api, _m))
    if not _pairs:
        return heuristic_score(text, images)
    # 2026-12-15：按池子顺序逐家试；某家 400/429/5xx 失败就换下一家，成功记一笔。
    # 失败家冷却 120 秒，冷却到期后下次调用会先试回原来的主 API（成功自动恢复顺序）。
    for api, _model in _pairs:
        key = api["key"]

        body = (text or "（只有图片）")[:1500]
        # 第 13 条：只有标题/链接、没给正文也没图（或图没传）时，模型会脑补内容
        # （「B站视频：男子憋笑挑战…」就是这么编出来的）。在正文后直接警告一次。
        _bare = str(text or "").strip()
        _will_img = bool(images) and int((_cfg.get("vision") or {}).get("max_images", 1) or 1) > 0
        if (not _will_img) and (len(_bare) <= 160 or "http" in _bare or "www." in _bare):
            body += ("\n\n【注意：这条没有正文（或只有标题/链接），你也没看到画面。"
                     "不许猜或编造里面讲了什么；reason 只能写标题字面能看出的，看不出看点就给 5 分以内。】")
        if extra:
            body += "\n\n【本地侦察兵战报（OCR/视觉/关键词，可信度中等）】\n" + extra[:800]
        detail = str((_cfg.get("vision") or {}).get("detail", "low") or "").strip()
        _cap = max(0, int((_cfg.get("vision") or {}).get("max_images", 1) or 1))
        send = images[:_cap] if _cap else []
        _keep_on = bool((_cfg.get("llm") or {}).get("keep_images", True))
        if len(send) >= 2:
            # 编号与挑图只在多图时加。成套判据写在系统提示词里，这里只提醒
            # 「按那套判据写 reason + keep」，不再重复一遍长口径（省每次的输入 token）。
            _blk = (f"\n\n【本次随图 {len(send)} 张，按上传顺序编号：图1、图2…图{len(send)}】\n"
                    f"成套的图必须整套看：reason 里写清哪张是铺垫、哪张是落点，不能只按其中一张判分。")
            if _keep_on:
                _blk += ("\nkeep 写要保留的图号（例 1,3）：成套、同组、同类美图（二次元美图/三次元美图、"
                         "同一套图、同一角色/同一场景/连续连拍）一律全部保留，绝不按「只挑最好看的一张」拆散；"
                         "只有确实重复凑数（与文字或其他图重复的界面截图、糊到看不清主体、无关填充）才摘。"
                         "keep_why 成套写「套图·类型·各张作用」，不摘写「全留·各张作用」。")
            body += _blk
        content = [{"type": "text", "text": body}]
        for img in send:
            try:
                mime, b64 = _image_payload(img)
                item = {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
                # detail=low：OpenAI 兼容端点会按 512px 一档切图，token 直接砍到零头。
                # 我们只判「画出来的还是拍的 / 有没有剧情」，不需要看清毛孔。
                if detail in ("low", "high", "auto"):
                    item["image_url"]["detail"] = detail
                content.append(item)
            except Exception as exc:  # noqa: BLE001
                log(f"[llm] 读图失败: {exc}")
        base = {
            "model": _model,
            "messages": [
                {"role": "system", "content": build_system_prompt(group_name,
                                                                 has_images=has_images)},
                {"role": "user", "content": content}
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
    
        # 关掉吐槽后字段少一个，可以少给一点；但 punch 要抄整句（最多 80 字）、
        # 多图时还要多一个 keep + keep_why，只给 240 会在多图那条把 JSON 截断——
        # 截断=解析失败=回落启发式，省下的几十个 token 换一次整条判废，不划算。
        want_roast = bool((_cfg.get("llm") or {}).get("roast_enabled", True))
        short_tokens = 400 if want_roast else 280
        full_tokens = 900 if want_roast else 500

        variants = []
        # 2026-12-20 第 10 条：已知是「始终思考」模型（code 1210）时直接走低思考档。
        # 以前记住之后只剩「默认」一档：模型把 500 token 全烧在思考上，content 为空或被
        # 截断 → 解析失败再重试，既白花 token 又把「云端输出字数」虚高记一倍。
        _think_model = _always_think_recent(api.get("base") or "", _model)
        _no_think_ok = not _think_model
        if _cfg.get("disable_thinking", True) and _no_think_ok:
            variants.append(("关思考", {**base, "thinking": {"type": "disabled"}, "max_tokens": short_tokens}))
        if _think_model:
            variants.append(("低思考", {**base, "reasoning_effort": "low", "max_tokens": full_tokens}))
        else:
            variants.append(("默认", {**base, "max_tokens": full_tokens}))

        for idx, (label, payload) in enumerate(variants, 1):
            try:
                resp = requests.post(f"{api['base']}/chat/completions",
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                                     json=payload, timeout=60)
            
                if resp.status_code != 200:
                    # 「始终思考」模型（智谱 code 1210）：不判死、不打吓人日志，
                    # 记住它 1 小时，插入 reasoning_effort="low" 变体接着试；再不行退默认变体。
                    if _is_think_disabled_reject(resp.status_code, resp.text):
                        _mark_always_think(api.get("base") or "", _model)
                        log(f"[llm] {api.get('name')}/{_model} 是「始终思考」模型（不支持关思考）"
                            f"→ 自动改用低思考档（reasoning_effort=low）重试")
                        variants.insert(idx, ("低思考", {**base, "reasoning_effort": "low",
                                                        "max_tokens": full_tokens}))
                        continue
                    log(f"[llm] API 报错 ({resp.status_code}): {resp.text}")
                    # 第 1 个变体带「关思考」：有的模型不接受 disabled；这时不能把整家/整模型
                    # 判死，退回下一个变体再试一次同一个模型，成功了照常返回。
                    if idx == 1 and len(variants) > 1 and resp.status_code == 400:
                        log(f"[llm] {api.get('name')}/{_model} 不接受关思考，改用默认变体重试")
                        continue
                    # 2026-12-15：429/5xx/400（含内容审核拦截）/401/403 都换下一家 API 重试；
                    # 400 常见是某家内容过滤（bigmodel 1301）误杀，换一家就能过。
                    if resp.status_code in (400, 401, 403, 429, 500, 502, 503):
                        sc_vlmapi.note_failure(api["base"])
                        break
                    resp.raise_for_status()
                
                data = resp.json()
                usage = data.get("usage") or {}
                msg = (data.get("choices") or [{}])[0].get("message") or {}
                raw = str(msg.get("content") or "").strip()
                # 思考文本不算输出：兼容端点把思考段拼在 content 里的先剥掉
                raw = _strip_think(raw)
                try:
                    raw = re.sub(r"^```(json)?|```$", "", raw, flags=re.MULTILINE).strip()
                    out = json.loads(raw)
                except Exception:
                    # 解析失败（截断 / 思考吃光 token 导致 content 为空）：token 照记（真花了），
                    # 但 completion_chars 记 0 ——「云端输出字数」只统计解析成功的有效输出。
                    record_usage(usage, 0)
                    raise
                # 2026-12-17 第 5 条 / 2026-12-20 第 10 条：云端有效输出字数（解析成功才计入）
                record_usage(usage, len(raw))
                main = str(out.get("category", "日常"))[:20]
                # 模型偶尔会选一个不在清单里的名字（老习惯、或它自己造的）。
                # 直接落库会把这条挂到一个投不出去的名义上，分再高也永远轮不到——
                # 这里当场纠正：先用它自己给的副标签，再退回清单里最像的。
                allowed = prompt_categories(has_images=has_images)
                if main not in allowed:
                    # 第 11 条：模型判成了「用户关掉的分类」→ 保留原名，不换名义。
                    # 换给副标签/见闻 = 把判定为已关分类的内容硬塞进别的分类漏出去。
                    # 只有真正的未知名字（乱造/旧名）才退回副标签或 见闻。
                    _cats = _cfg.get("categories") or {}
                    _canon = sc_config.canonical_cat(main)
                    if (_canon in _cats and not str(_canon).startswith("_")
                            and not bool((_cats.get(_canon) or {}).get("enabled", True))):
                        log(f"[llm] 模型判成已关闭的分类「{main}」→ 保留原名、不换分类、不转发")
                        main = _canon
                    else:
                        alt = next((str(t).strip() for t in (out.get("tags") or [])
                                    if str(t).strip() in allowed), "")
                        fixed = alt or ("见闻" if "见闻" in allowed else allowed[0])
                        log(f"[llm] 模型给的分类「{main}」不在候选里 → 改用「{fixed}」")
                        main = fixed
                # 挑图：只有真的多图（>=2）且开关开着才解析；一张图时 keep 恒等于全部。
                keep_idx = _keep_sel(out.get("keep"), len(send)) if (len(send) >= 2 and _keep_on) else None
                if keep_idx is not None:
                    log(f"[keep] 云端挑图：看过 {len(send)} 张，点名留 "
                        f"{len(keep_idx)} 张（{'、'.join(str(i + 1) for i in keep_idx)}）"
                        f"｜{out.get('keep_why') or '没写理由'}")
                sc_vlmapi.note_success(api["base"])
                sc_vlmapi.note_model_ok(api["base"], key, _model)
                return {
                    "category": main,
                    "worth": (None if out.get("worth") is None else (not _worth_false(out.get("worth")))),
                    "why_share": _clean_why_share(out.get("why_share")),
                    # 副标签：这条内容同时具备的其他分类属性。分数只有一个，
                    # 名头可以有好几个，发的时候挑够得着的那个（见 resolve_category）。
                    "tags": _clean_tags(out.get("tags"), main),
                    "score": max(0, min(10, int(out.get("score", 0)))),
                    "reason": str(out.get("reason", ""))[:80],
                    "roast": str(out.get("roast", ""))[:60],
                    # 二维判定的两个轴：哪一类、什么地位。虚拟作品单独标。
                    "sensitive_kind": sc_safety.norm_kind(out.get("sensitive_kind")),
                    "role": sc_safety.norm_role(out.get("role")),
                    "fictional": sc_safety.norm_bool(out.get("fictional")),
                    # 笑点：只落库，不过问分类和分数（第一版先让它说话，不投票）。
                    "punch": _punch_of(out),
                    # 查真假：同样只落库。不在适用范围（见闻/知识/带事实属性的政治）的一律丢掉，
                    # 不然审核群会看到「搞笑·假」，以为在说这条是谣言。
                    "fact": _fact_of(out, main, score=out.get("score"),
                                     tags=_clean_tags(out.get("tags"), main)),
                    # 哪几张图值得留（0-based，相对「这次真传给云端的那些图」）。
                    # None = 不分图：纯文字 / 一张图 / 模型写了「全部」/ 没读懂。
                    "keep": keep_idx,
                    # 这次**真上传**给云端的图片列表（可能被 vision.max_images 截过）。
                    # 调用方裁图时必须拿它当 seen：没上传的图模型没看过，keep 管不到它们。
                    "seen_images": list(send),
                }
            except Exception as exc:  # noqa: BLE001
                log(f"[llm] 第 {idx} 次（{label}）失败: {exc}")
                time.sleep(1)
            # 这一家的所有变体都没成功 → 标失败，换下一家 API
            sc_vlmapi.note_failure(api["base"])

    return heuristic_score(text, images)


def heuristic_score(text: str, images=None) -> dict:
    score = 4
    if images:
        score += 2
    if len(text or "") >= 60:
        score += 1
    if re.search(r"笑死|离谱|反转|居然|结果|社死|绷不住|抽象", text or ""):
        score += 2
    if sc_lex.ad_hit(text or "", _cfg)["hit"]:
        score = 1
    if sc_lex.has("beauty", text or "", _cfg) and not sc_lex.has("fun", text or "", _cfg):
        score = min(score, 3)   # 纯美图不值得搬
    return {"category": "日常", "score": max(0, min(9, score)),
            "reason": "启发式打分（未配 API key）", "roast": "", "fact": {}}


def record_usage(usage: dict, out_chars: int = 0) -> None:
    """记一次调用的 token 用量。

    以前这里顺手按配置单价算一个 cost_cny —— 那是**估算**，填错单价就一路错。
    现在只存 token 和峰谷档：token 是官方返回值，峰谷是调用当场记的 phase。
    这一行本身不存钱 —— 存钱就会存成旧价，改价之后全错。
    """
    usage = usage or {}
    p = int(usage.get("prompt_tokens") or 0)
    c = int(usage.get("completion_tokens") or 0)
    # 两家返回字段名不一样：DeepSeek 给 prompt_cache_hit_tokens；智谱给
    # prompt_tokens_details.cached_tokens。以前只读前者，GLM 的命中全被记成 0，
    # 面板看着像「一点缓存都没命中」。
    hit = int(usage.get("prompt_cache_hit_tokens") or 0)
    if not hit:
        det = usage.get("prompt_tokens_details")
        if isinstance(det, dict):
            hit = int(det.get("cached_tokens") or 0)
    hit = max(0, min(p, hit))
    miss = int(usage.get("prompt_cache_miss_tokens") or (p - hit))
    try:
        phase = sc_pricing.info(_cfg)["phase"]
    except Exception:  # noqa: BLE001
        phase = ""
    # 2026-12-21 第 3 条：谷时只对分时计价接口成立（DeepSeek 等，看 offpeak.providers_text）。
    # 智谱/中转站这类接口不参与峰谷，哪怕在夜里也不算「谷时调用」。
    try:
        provider = sc_vlmapi.provider_key(_cfg)
    except Exception:  # noqa: BLE001
        provider = ""
    try:
        applies = bool(sc_pricing.offpeak_applies(_cfg, provider))
    except Exception:  # noqa: BLE001
        applies = True
    billing = ("offpeak" if (applies and phase == "offpeak") else
               ("peak" if applies else "flat"))
    with db() as conn:
        conn.execute("INSERT INTO api_logs (call_type,prompt_tokens,completion_tokens,completion_chars,"
                     "cache_hit_tokens,cache_miss_tokens,phase,provider,billing,created_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)",
                     ("classify", p, c, int(out_chars or 0), hit, miss, phase,
                      provider, billing, now_str()))


# ---------------------------------------------------------------- 采集
# ── 并发：WS 线程只做轻量判断，下载图片/取转发/调模型全部丢给工作线程 ──────
# 原来这些都在 WS 线程里串行做，一条消息 3~10 秒，十条就积压一分多钟，
# 表现为"搬运很慢"，其实是在排队。
def _real_batch_gate(images: list, vt: dict | None, cfg: dict | None, body: str,
                     ocr_text: str = "") -> str:
    """多图成批真人 → 返回转人工的理由；不该拦就返回空串。

    真人图成批：默认门槛 3 张（`review.real_batch_min`，可配），全部是三次元且都拍到人
    → 不自动投放、整条转审核群人工查看（放在鉴图之后，省掉后续视觉/云端 token）。

    2026-12-25：外链资源包的 `review.pack_gate_mode` 已删，统一固定为
    「先过分类门槛才转审」（在判定收口处处理）；这里只负责真人成批。
    """
    rv = (cfg or {}).get("review") or {}
    if not rv.get("real_batch", True):
        return ""
    # 2026-12-25：review.pack_gate_mode 已删，外链资源包统一走「先过分类门槛才转审」
    # （判定收口处处理，见 process 尾部 pack 闸门）；这里只负责真人成批。
    if not images or len(images) < 2:
        return ""
    try:
        need = max(2, int(rv.get("real_batch_min") or 3))
    except (TypeError, ValueError):
        need = 3
    by = {x.get("path"): x for x in ((vt or {}).get("images") or [])}
    rows = [by[p] for p in images if p in by]
    real_all = (len(rows) >= need and all(
        str((r.get("style") or {}).get("label")) == "real"
        and float((r.get("style") or {}).get("conf") or 0) >= 0.6 for r in rows))
    if real_all and all((r.get("person") or {}).get("has") for r in rows):
        return f"{len(rows)} 张全是真人且都拍到人（阈值 {need} 张），先人工过一眼"
    return ""


def _review_cmd_lines(cid: int = 0) -> str:
    """审核群消息底部的操作提示（普通待审和集中搬运整包共用一份）。

    2026-12-19：改成「引用本条消息回复指令」，不用再打 /发 12 这种编号——
    推送出去的每条消息（摘要文字 / 合并卡 / 逐张图）都记了 msg_id → cid 映射，
    群里引用任意一条回 /发、/发 1,3、/撤、/丢 就行。
    2026-12-20：卡片顶部和底部都保留「编号 #cid」与老写法，引用失败 / 旧消息 /
    没记到映射时，照样能直接看到条目号手打 /发 1357。
    2026-12-26：文案改成「到策略目标群」——/发 不带群序号时只发目标群策略实际命中的群
    （未投的不硬发）；/发 1,2… 才是显式指定目标群（可越过策略硬发）。
    """
    return ("引用本条消息回复：/发 [到策略目标群]；/发 1,2… [只发指定群] · "
            "/撤 [撤回已发，2 分钟内] · /丢 [后台删掉该条] · /依据 [看完整判定依据]")


def _review_card_cmd_lines(cid: int = 0) -> str:
    """模式 2（审核消息 + 合并卡片）卡片内的操作提示：适配卡片版，不照搬直发版。"""
    return ("引用本卡片直接回复：/发 [到策略目标群]；/发 1,2… [只发指定群] · /撤 [撤回已发，2 分钟内] · "
            "/丢 [后台删掉该条] · /依据 [看完整判定依据]。用 /发 转发到目标群时不会带审核信息。")


def _review_map_add(msg_id, cid: int, role: str = "review") -> None:
    """记下「审核群推送出去的消息 id → 候选条目号」。

    群里引用那条推送消息回指令时靠它反查 cid。失败只记日志，绝不影响推送本身；
    顺手清掉 30 天前的旧映射（条目早就处理完了）。
    role：'review' = 审核消息（引用后可执行 /发 /丢…）；'content' = 原内容
    （2026-12-26 只发原内容模式：引用它 → 机器人回该条的审核消息）。
    """
    try:
        mid, ci = int(msg_id or 0), int(cid or 0)
        # 2026-12-26：message_id 只判 0（QQ/协议端负 id 合法，合并转发卡经常是负数；
        # 以前这里写了 mid <= 0 直接把负数当无效丢掉 → 只发原内容时卡片映射没记上，引用没反应）。
        if not mid or ci <= 0:
            return
        _rl = str(role or "").strip().lower()
        _r = "content" if _rl == "content" else ("ping" if _rl == "ping" else "review")
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO review_msg_map (msg_id, cid, created_at, role) "
                         "VALUES (?,?,?,?)", (mid, ci, now_str(), _r))
            conn.execute("DELETE FROM review_msg_map WHERE created_at < ?",
                         ((datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S"),))
    except Exception as exc:  # noqa: BLE001
        log(f"[review] 记录 #ci={cid} 的引用映射失败（不影响推送）：{exc}")


def _review_map_note(sent, cid: int, role: str = "review") -> None:
    """把 OB.call 的返回（data dict，带 message_id）记进引用映射表。

    有的协议端返回的不是 dict（直接给 int / 字符串 / 列表），或者 data 是 null；
    这里尽量把 message_id 捞出来，捞不到就写日志——以前静默 return，映射没记上
    也没人知道，只能等用户引用回复时才发现「没认出引用的那条」。
    role：'review' 审核消息 / 'content' 原内容（见 _review_map_add）。
    """
    if not cid:
        return
    mid = 0
    if isinstance(sent, dict):
        mid = sent.get("message_id") or sent.get("msg_id") or sent.get("id") or 0
    elif isinstance(sent, (int, str)):
        mid = sent
    elif isinstance(sent, list) and sent:
        first = sent[0]
        if isinstance(first, dict):
            mid = first.get("message_id") or first.get("msg_id") or first.get("id") or 0
        elif isinstance(first, (int, str)):
            mid = first
    if not mid:
        # 2026-12-26：连发高频时协议端常不返回 message_id（消息其实已发出）。
        # 用 get_msg 读审核群最新一条消息兜底，把它当成刚发的那条补进映射，
        # 否则连发多条时引用回复会「认不出引用的那条」→ 表现为 cid 映射混乱。
        _back = _review_map_from_latest(cid, role)
        log(f"[review] #{cid} 推送已发出，但协议端没返回 message_id"
            f"（{type(sent).__name__}: {str(sent)[:60]}）→ "
            + ("已用 get_msg 兜底补记映射" if _back else "引用映射没记上，请用卡片上的编号老写法"))
        return
    _review_map_add(mid, cid, role)


def _review_map_from_latest(cid: int, role: str = "review") -> bool:
    """协议端没返回 message_id 时，用 get_msg 读审核群最新一条消息，把它当成刚发的那条
    补进映射（2026-12-26 连发丢回执兜底）。读不到 / 读到的不是这条就返回 False。"""
    if OB is None:
        return False
    gid = int(_cfg.get("review_group") or 0)
    if not gid:
        return False
    try:
        data = OB.call("get_group_msg_history", {"group_id": gid, "count": 1}, timeout=8)
    except Exception:  # noqa: BLE001
        return False
    # OneBot 规范返回 {"messages":[{message_id,...}]}；兼容直接返回 list 或单条 dict
    msgs = []
    if isinstance(data, dict):
        _m = data.get("messages") or data.get("data") or []
        if isinstance(_m, list):
            msgs = _m
        elif isinstance(_m, dict):
            msgs = [_m]
    elif isinstance(data, list):
        msgs = data
    for m in msgs:
        if not isinstance(m, dict):
            continue
        mid = m.get("message_id") or m.get("msg_id") or m.get("id")
        if not mid:
            continue
        _review_map_add(int(mid), int(cid), role)
        return True
    return False


def _review_cid_from_quote(mid: int) -> int:
    """映射表查不到时，用 OneBot get_msg 把被引用的那条消息读回来，从正文里认「编号 #123」。

    有些协议端不返回 message_id（或旧进程推的消息/映射被清），只靠映射表就永远认不出。
    卡片正文里写了编号，只要能读回原文就能兜底；协议端不支持 get_msg 时静默返回 0。
    """
    if OB is None or not mid:
        return 0
    try:
        data = OB.call("get_msg", {"message_id": int(mid)}, timeout=5)
    except Exception:  # noqa: BLE001
        return 0
    if not isinstance(data, dict):
        return 0
    parts = []
    for key in ("raw_message", "message"):
        v = data.get(key)
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, list):
            parts.append(seg_text(v))
    txt = "\n".join(parts)
    m = re.search(r"编号\s*[：:#＃]?\s*[#＃]?\s*(\d{1,9})", txt)
    if not m:
        return 0
    cid = int(m.group(1))
    if cid <= 0:
        return 0
    # 能读到就顺手把这条引用补记进映射，下次不用再 get_msg。
    _review_map_add(mid, cid)
    log(f"[review] 引用映射缺失，已从被引用消息正文认出 #{cid}（msg_id={mid}）")
    return cid


def _review_quote_lookup(evt: dict):
    """这条审核群消息引用的那条消息 → (cid, role, mid)；不是引用/查不到返回 (0, "", 0)。

    role：'review' = 审核消息（引用后回 /发 /丢…执行指令）；
          'content' = 原内容（2026-12-26 只发原内容模式：引用它 → 机器人回该条的审核消息）。
    老映射没有 role 列的按 'review' 处理（与旧行为一致）。
    """
    segs = evt.get("message") or []
    if not isinstance(segs, list):
        return 0, "", 0
    mids = []
    for seg in segs:
        if isinstance(seg, dict) and seg.get("type") == "reply":
            try:
                mids.append(int((seg.get("data") or {}).get("id")))
            except (TypeError, ValueError):
                pass
    if not mids:
        return 0, "", 0
    try:
        with db() as conn:
            for mid in mids:
                row = conn.execute("SELECT cid, role FROM review_msg_map WHERE msg_id=?",
                                   (int(mid),)).fetchone()
                if row and int(row["cid"] or 0) > 0:
                    _role = str(row["role"] or "review").strip().lower()
                    if _role not in ("content", "ping"):
                        _role = "review"
                    return int(row["cid"]), _role, int(mid)
    except Exception as exc:  # noqa: BLE001
        log(f"[review] 查引用映射失败：{exc}")
    for mid in mids:
        cid = _review_cid_from_quote(mid)
        if cid:
            return cid, "review", int(mid)
    return 0, "", 0


def _review_reply_cid(evt: dict) -> int:
    """这条审核群消息引用的原消息 → 候选条目号；不是引用 / 查不到返回 0。"""
    return int(_review_quote_lookup(evt)[0] or 0)


def _review_norm_layer(layer: str, rule: str = "") -> str:
    """判定来源规范化（2026-12-24 第 5 条）：写具体角色/规则，不写笼统的「本地模型」。

    · 「本地模型」→「本地VLM裁判」；「本地规则引擎」→「规则引擎（具体规则）」；
    · 纯规则层（没调任何模型）明确补「（未调用本地/云端模型）」。
    """
    raw = str(layer or "").strip()
    if not raw:
        return ""
    _map = {
        "本地模型": "本地VLM裁判",
        "本地模型（初分）": "本地VLM裁判（初分）",
        "本地规则引擎（窄硬规则）": "规则引擎",
        "本地规则引擎": "规则引擎",
        "本地规则引擎（敏感词）": "规则引擎（敏感词表）",
        "本地规则引擎（PII 识别）": "规则引擎（PII 识别）",
        "链接审查（本地规则）": "规则引擎（链接审查）",
        "本地VLM安全预筛": "本地VLM预筛",
        "本地器官检测": "器官检测",
        "本地风格模型（三次元动图检测）": "风格模型（三次元动图检测）",
        "本地鉴图（人形检测/风格）": "鉴图（人形/风格检测）",
        "多图规则闸门（本地统计）": "规则引擎（多图数量闸门）",
        "热聊避让·刷屏判断": "规则引擎（热聊避让）",
        "目标群投放策略": "规则引擎（目标群投放策略）",
        "安全判定（隔离记录）": "安全判定（隔离记录）",
        "规则/策略": "规则/策略",
        "人工查看/重发（隔离条目详情）": "人工操作",
    }
    parts = [p.strip() for p in re.split(r"\s*[+＋]\s*", raw) if p.strip()]
    out: list = []
    for p in parts:
        p = _map.get(p, p)
        p = p.replace("本地模型", "本地VLM裁判")
        if p == "规则引擎" and rule:
            p = f"规则引擎（{rule}）"
        if p not in out:
            out.append(p)
    joined = " + ".join(out)
    if not any(k in joined for k in ("模型", "VLM", "器官", "鉴图")):
        joined += "（未调用本地/云端模型）"
    return joined


def _review_source_short(layer: str, rule: str = "") -> str:
    """卡片上的「判定来源」只写一句话（2026-12-24 追加）：本地判定 / 云端判定 / 本地规则判定。

    以前的完整层清单（本地VLM裁判 + 本地VLM预筛 + 人形检测 + 器官检测 + …）太长了，
    手机上一屏看不完；完整清单留给 `/依据 <编号>` 查看。
    · 含云端（且不是「未调云端」这种否定说法）→ 云端判定；
    · 调了本地模型/检测（VLM、人形、器官、鉴图、预筛、风格）→ 本地判定；
    · 全是规则（敏感词 / 隐私 / 链接审查 / 消息类型 / 数量闸门…）→ 本地规则判定。
    """
    raw = str(layer or "").strip()
    if not raw:
        return "本地规则判定"
    # 去掉「未调云端 / 本地定稿·未调云端」这类否定说法，不能因此误判成云端
    _neg = re.sub(r"(未|没|不)(调|走|用)?\s*云端|未调云端|未调用云端模型", "", raw)
    if "云端" in _neg or "cloud" in _neg.lower():
        return "云端判定"
    if any(k in raw for k in ("VLM", "模型", "器官", "人形", "鉴图", "预筛", "风格")):
        return "本地判定"
    if any(k in raw for k in ("规则", "敏感词", "隐私", "PII", "链接", "策略", "闸门", "避让")):
        return "本地规则判定"
    return "本地判定"


def _review_disposition(vd: dict | None, title: str = "", category: str = "",
                        reason: str = "") -> str:
    """处置一句话（2026-12-24 第 5 条）：拦截 / 隔离 / 转审，写清会不会自动发、留不留原图。"""
    vd = vd or {}
    st = str(vd.get("status") or "").strip()
    if st == "blocked":
        return "已拦截（不发任何群；按规则不保留原图）"
    if st == "quarantined":
        if vd.get("minor") or str(vd.get("code") or "") == "minor":
            return "已隔离·待人工确认（保留原图；确认前不自动投放）"
        return "已隔离·待人工确认（保留原图；确认前不发任何群）"
    if st == "staged":
        return "仅中转（待人工发到目标群）"
    if st == "pending":
        return "待放行（未自动投放）"
    blob = f"{title or ''} {category or ''} {reason or ''}"
    if "拦截" in str(title or "") or "已拦截" in blob:
        return "已拦截（不发任何群）"
    if category in ("敏感", "隐私") or "隔离" in str(title or "") or "待人工" in blob:
        return "已隔离·待人工确认（保留原图；不自动投放）"
    return "转审核群人工复核（不自动投放）"


_BASIS_LABEL_RX = re.compile(
    r"^(?:模型判定理由|模型理由|模型判定|模型|具体依据|本地检测|本地VLM复核|本地VLM|VLM复核|VLM|"
    r"本地规则|规则引擎|规则|原因|依据|说明|检测|命中词|命中|证据|旁证)\s*[：:]\s*")


def _layer1_digest(nodes: list | None, forward_text: str = "", limit: int = 48) -> str:
    """把合并记录第一层压成一句短概括（辅助判断要不要去源群转发）。

    2026-12-26：嵌套记录转审卡片的「依据」太长刷屏；改为「原消息ID；嵌套内容 N 条；
    第一层概括：…；当前协议端不支持查看嵌套详细内容」。优先用第一层节点（fwd_nodes），
    没有节点时退回 forward_text 的第一层行（跳过缩进的嵌套预览行与〔…〕占位行）。
    """
    texts: list = []
    names: list = []
    n_msg = 0
    n_img = 0
    for nd in (nodes or []):
        d = nd.get("data") if isinstance(nd, dict) else None
        if not isinstance(d, dict):
            continue
        n_msg += 1
        nm = str(d.get("name") or "").strip()
        if nm and nm not in names:
            names.append(nm)
        ct = d.get("content")
        if isinstance(ct, list):
            n_img += sum(1 for s in ct if isinstance(s, dict) and s.get("type") == "image")
            try:
                tx = text_norm(seg_text(ct))
            except Exception:  # noqa: BLE001
                tx = ""
            tx = " ".join(str(tx or "").split())
            if tx:
                texts.append((nm, tx))
    if not n_msg:
        for ln in str(forward_text or "").splitlines():
            if not ln or ln.startswith("  "):
                continue
            s = ln.strip()
            if not s or s.startswith("〔"):
                continue
            n_msg += 1
            nm, sep, tx = s.partition("：")
            if not sep:
                nm, tx = "", s
            nm = nm.strip()
            if nm and nm not in names:
                names.append(nm)
            if "[图片]" in tx:
                _m_imgs = re.findall(r"\[图片\](?:×(\d+))?", tx)
                n_img += sum(int(x) if x else 1 for x in _m_imgs)
            tx = re.sub(r"\[图片\](?:×\d+)?", "", tx).strip()
            if tx:
                texts.append((nm, tx))
    snip = ""
    for nm, tx in texts[:4]:
        part = (f"{nm}：{tx}" if nm else tx)
        cand = (snip + "；" + part) if snip else part
        if len(cand) > limit:
            if not snip:
                snip = part[:limit] + "…"
            break
        snip = cand
    if not n_msg:
        return ""
    meta = f"{len(names)} 人" if names else ""
    if n_img:
        meta = (meta + f" · {n_img} 张图") if meta else f"{n_img} 张图"
    head = f"共 {n_msg} 条" + (f"（{meta}）" if meta else "")
    return head + (f"：{snip}" if snip else "")


def _nested_evidence(xmid, fwd_stats: dict, forward_text: str,
                     fwd_nodes: list | None = None, xml_n: int = 0) -> str:
    """无法展开的嵌套聊天记录审核卡「依据」（2026-12-26 精简版：不再长串刷屏）。

    形如：原消息ID：-372283853；嵌套内容：8 条；第一层概括：共 N 条（…）：…；
    当前协议端不支持查看嵌套详细内容
    """
    st = fwd_stats if isinstance(fwd_stats, dict) else {}
    items = [x for x in (st.get("xml_items") or []) if isinstance(x, dict)]
    counts = [int(x.get("count") or 0) for x in items if int(x.get("count") or 0) > 0]
    if counts:
        nested_txt = (f"嵌套内容：{sum(counts)} 条"
                      if len(counts) == 1 else
                      f"嵌套内容：{len(counts)} 张卡共 {sum(counts)} 条")
    elif items and items[0].get("title"):
        nested_txt = f"嵌套内容：{items[0]['title']}"
    else:
        nested_txt = f"嵌套内容：{xml_n or '?'} 张聊天记录卡"
    parts = [f"原消息ID：{xmid}", nested_txt]
    l1 = _layer1_digest(fwd_nodes, forward_text)
    if l1:
        parts.append(f"第一层概括：{l1}")
    parts.append("当前协议端不支持查看嵌套详细内容")
    return "；".join(parts)


def _review_basis(evidence: str, reason: str, skip=(), limit: int = 140) -> str:
    """依据去重合并（2026-12-24 第 5 条 + 追加精简）：证据 + 理由合成一句，子句级去重。

    · 先按 `；;｜|\\n` 拆成子句，再处理「模型理由：X」「理由：X」这种带前缀的重复：
      同一个内容只留一次（谁更完整留谁，已出现过就丢）；
    · 处置角标句（「主体·色情 → 已隔离」）处置行已经说了，整句丢；
    · 总长按整句截到 limit 以内，不截半句（第一句自身超长才硬截）。
    """
    raw_segs: list = []
    for src in (evidence, reason):
        for piece in re.split(r"[｜|\n]+", str(src or "")):
            piece = re.sub(r"\s+", " ", piece).strip(" ｜|;；。")
            if not piece:
                continue
            for seg in re.split(r"[；;]+", piece):
                seg = seg.strip(" ｜|;；。，,")
                if seg:
                    raw_segs.append(seg)
    _skips = [re.sub(r"\s+", " ", str(x or "")).strip() for x in (skip or ())
              if str(x or "").strip()]
    out: list = []
    keys: list = []
    for seg in raw_segs:
        # 「主体·色情 → 已隔离」这类角标句：处置行已经说了，别重复；
        # 但「第N张 …→隔离」这种图片要点要保留（第N张开头）
        if re.search(r"→\s*(已拦截|已隔离|已放行|已禁止|待人工|放行|隔离|拦截)", seg) \
                and not re.match(r"^第\s*\d+\s*张", seg):
            continue
        if any(seg == t for t in _skips):
            continue
        # 「因【X】被拦：…」只留冒号后的依据；只剩前缀就整句丢
        m = re.match(r"^因【[^】]+】被拦(?:[：:]\s*)?(.*)$", seg)
        if m:
            seg = m.group(1).strip()
            if not seg:
                continue
        lab, core = "", seg
        lm = _BASIS_LABEL_RX.match(seg)
        if lm:
            lab = lm.group(0).strip()
            core = seg[lm.end():].strip(" ：:，,。")
        if not core:
            continue
        low = core.lower()
        dup = False
        for i, old in enumerate(keys):
            ol = old.lower()
            if not ol:
                continue
            if low in ol:
                dup = True
                break
            if ol in low and len(ol) >= 4:
                keys[i] = core
                out[i] = (lab + core) if lab else core
                dup = True
                break
        if not dup and keys:
            _joined_l = "；".join(keys).lower()
            _toks = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{2,}", low)
            if _toks and sum(1 for tk in _toks if tk in _joined_l) / len(_toks) >= 0.6:
                dup = True
            if not dup and len(low) >= 6:
                # 中文长句没有空格，整段当 token 太脆：再用 2 字切片比一次重叠度
                _nz = re.sub(r"[\s，,。；;：:（）()「」【】·\|\-—/＋+！!？?]", "", low)
                _jn = re.sub(r"[\s，,。；;：:（）()「」【】·\|\-—/＋+！!？?]", "", _joined_l)
                if len(_nz) >= 6:
                    _bg = {_nz[i:i + 2] for i in range(len(_nz) - 1)}
                    if _bg and sum(1 for b in _bg if b in _jn) / len(_bg) >= 0.8:
                        dup = True
        if not dup:
            out.append((lab + core) if lab else core)
            keys.append(core)
    # 按整句拼，超长按整句截（第一句自身超长才硬截）
    txt = ""
    for seg in out:
        cand = seg if not txt else (txt + "；" + seg)
        if len(cand) > limit:
            if not txt:
                txt = seg[:limit - 1].rstrip("；，,。") + "…"
            break
        txt = cand
    return txt


_REVIEW_DETAIL_CACHE: dict = {}


def _review_text(vd: dict | None = None, category: str = "", score=None,
                 reason: str = "", group_name: str = "", group="", nickname: str = "",
                 title: str = "", cid: int = 0, sent_at: str = "",
                 obj: dict | None = None, targets_note: str = "",
                 layer: str = "", rule: str = "", evidence: str = "",
                 disp: str = "", detail: str = "", orig_masked: str = "",
                 cache: bool = True) -> str:
    """审核群那条消息的统一格式（2026-12-24 第 5 条 + 同日追加精简）。

    结构：编号/类型 → 来源信息 → 判定来源 → 依据 → 目标群 → 操作指令（2026-12-26 第十一轮：触发规则行、处置行不再单列，完整内容留给 /依据 看）。
    · 判定来源只写「本地判定 / 云端判定 / 本地规则判定」——完整层清单
      （本地VLM裁判 + 本地VLM预筛 + 人形检测 + 器官检测 + …）不再堆在卡片上，
      留给 `/依据 <编号>` 查看；
    · 依据是总结式一句话：子句级去重 + 限长（模型理由/本地检测/图片要点只留一份），
      逐张逐层的详细日志同样放进详细依据；
    · 带 cid 时把详细依据存进 _REVIEW_DETAIL_CACHE（重启后 `/依据` 回退读库拼）；
    · 带 cid 时附操作说明：引用这条推送消息回复 /发、/发 1,3、/撤、/丢、/依据。
    sent_at：原消息的发送时间（原消息时间，不是推送时间）。
    """
    vd = vd if isinstance(vd, dict) else {}
    head = vd.get("badge") or title or category or "待审"
    _layer_raw = str(layer or vd.get("layer") or "").strip()
    _rule = str(rule or vd.get("rule") or "").strip()
    _ev_in = str(evidence or "").strip()
    _ev_detail = str(vd.get("evidence_detail") or "").strip()
    _ev_full = _ev_in or str(vd.get("evidence") or "").strip()
    _ev_brief = _ev_in or str(vd.get("evidence_brief") or "").strip()
    _layer = _review_norm_layer(_layer_raw, _rule)
    _layer_short = _review_source_short(_layer_raw, _rule)
    if vd.get("suspect_only"):
        # 2026-12-26：本地安全复核疑似触发的隔离——云端/本地模型只是打分定稿，
        # 真正把这条拦在人工这里的是本地安全复核，来源照实写。
        _no_cloud = re.sub(r"(未|没|不)(调|走|用)?\s*云端|未调云端|未调用云端模型", "", _layer_raw)
        _layer_short = ("本地安全复核（云端仅打分）"
                        if "云端" in _no_cloud else "本地安全复核")
    _disp = str(disp or "").strip() or _review_disposition(vd, title=title, category=category, reason=reason)
    # 编号/类型 放第一行；条目号必须留在卡片上（引用映射丢失时还能照编号手打 /发 1357）
    cid_txt = f"编号 #{int(cid)} · " if cid else ""
    _score_txt = f" · {float(score):g} 分" if score is not None else ""
    body = (f"【待审】{cid_txt}{head}{_score_txt}\n"
            f"来源：{group_name}（{group}）· 发送者：{nickname}"
            + (f" · 时间：{sent_at}" if sent_at else "") + "\n"
            + f"判定来源：{_layer_short or '—'}\n")
    if _rule:
        # 2026-12-27：审核消息把「触发规则/敏感原因」丢过（规则行早先被精简掉，
        # 而依据里的「因【X】被拦：…」又被去重成只剩冒号后的内容）——用户看到的就是
        # 「怎么没有具体的敏感原因」。这里固定单列一行：命中什么敏感规则/属性一眼可见。
        body += f"敏感原因：{_rule}\n"
    _basis = _review_basis(_ev_brief, reason,
                           skip=[_rule, _layer, _layer_short, head, _disp,
                                 str(vd.get("badge") or ""),
                                 str(title or ""), str(category or "")], limit=140)
    if not _basis and str(reason or "").strip():
        _basis = re.sub(r"\s+", " ", str(reason)).strip()[:140]
    body += f"依据：{_basis or '—'}\n"
    if str(orig_masked or "").strip():
        # 2026-12-26：命中敏感词的拦截/隔离——原文按处置要求不保存，卡片上给脱敏片段
        # （命中词打码），管理员不用回源群就能判断是不是误判。短标签「脱敏原文」。
        body += f"脱敏原文：{str(orig_masked).strip()[:400]}\n"
    if cid:
        # 2026-12-21 第 11 条：审核群只回显「策略实际命中的目标群 / 未投原因」，
        # 不把全部目标群名乱列（既误导审核员以为要群发，也泄露群名）。
        if targets_note:
            _tnote = targets_note
        else:
            _pobj = obj if isinstance(obj, dict) else {
                "category": category, "score": score, "content_text": reason or "",
                "reason": reason or ""}
            try:
                _tnote = _target_policy_note(_pobj)
            except Exception:  # noqa: BLE001
                _tnote = ""
        if _tnote:
            body += _tnote + "\n"
        body += _review_cmd_lines(cid)
        # 详细依据：留给 `/依据 <编号>` 查看（内存缓存；重启后回退读库拼）
        if cache:
            try:
                _dl = []
                if str(detail or "").strip():
                    _dl.append(str(detail).strip()[:2400])
                if _ev_detail or _ev_full:
                    _dl.append(_ev_detail or _ev_full)
                if str(orig_masked or "").strip():
                    _dl.append("脱敏原文：" + re.sub(
                        r"\s+", " ", str(orig_masked)).strip()[:500])
                _rs = re.sub(r"\s+", " ", str(reason or "")).strip()
                if _rs and _rs[:24] not in "\n".join(_dl):
                    _dl.append("判定理由：" + _rs)
                _rc = _REVIEW_DETAIL_CACHE
                _rc[int(cid)] = {
                    "cid": int(cid), "head": head, "score": score, "category": category,
                    "rule": _rule, "disp": _disp, "source_short": _layer_short,
                    "layer": _layer, "layer_raw": _layer_raw,
                    "basis": _basis, "detail": "\n".join(x for x in _dl if x)[:2400],
                    "reason": _rs[:800], "evidence": _ev_full[:1200],
                    "at": time.time(),
                }
                if len(_rc) > 400:
                    for _k in sorted(_rc, key=lambda k: _rc[k].get("at", 0))[:len(_rc) - 300]:
                        _rc.pop(_k, None)
            except Exception:  # noqa: BLE001
                pass
    return body


def _evt_sent_at(evt: dict | None) -> str:
    """事件里的原始发送时间，格式 YYYY-mm-dd HH:MM:SS；缺 time 就用当前时间。"""
    try:
        ts = int((evt or {}).get("time") or 0)
    except Exception:  # noqa: BLE001
        ts = 0
    if ts > 0:
        try:
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:  # noqa: BLE001
            pass
    return now_str()


def _review_card_nodes(texts: list, images: list) -> list:
    """把一整包（多条文字 + 全部图片）拼成合并转发卡的节点。

    审核群以前最多只补发 3 张图（notify_review 里的 [:3]），连发聚合多图时
    用户只能看到多张里的一两张。这里把整包原样装进一张卡，一张不少。
    """
    nodes = []
    # 先按顺序放文字（每条消息的正文），再放图；没有 layout 时顺序不如原始段可靠，
    # 但至少保证「全部都在」。
    try:
        name = str((_cfg.get("forward") or {}).get("anon_style") or "nickname")
    except Exception:  # noqa: BLE001
        name = "nickname"
    for tx in texts or []:
        t = str(tx or "").strip()
        if not t:
            continue
        nodes.append({"type": "node", "data": {
            "name": "群友", "uin": "0",
            "content": [{"type": "text", "data": {"text": t}}]}})
    for p in images or []:
        if not p or not os.path.exists(p):
            continue
        try:
            with open(p, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
        except Exception:  # noqa: BLE001
            continue
        nodes.append({"type": "node", "data": {
            "name": "群友", "uin": "0",
            "content": [{"type": "image", "data": {"file": f"base64://{b64}"}}]}})
    return nodes


def _img_b64(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode()
    except Exception:  # noqa: BLE001
        return ""


def _nodes_from_fwd_nodes(fwd_nodes: list, images: list) -> list:
    """把解包后的合并记录节点还原成一张合并聊天记录卡（保留发言人和图文顺序）。
    图片按出现顺序依次对应已下载的本地文件；一张都不剩也保留文字节点。"""
    nodes, paths = [], list(images or [])
    for nd in fwd_nodes or []:
        if not isinstance(nd, dict):
            continue
        d = nd.get("data") or {}
        content = []
        for sg in (d.get("content") or []):
            if not isinstance(sg, dict):
                continue
            tp = sg.get("type")
            if tp == "text":
                t = str((sg.get("data") or {}).get("text") or "").strip()
                if t:
                    content.append({"type": "text", "data": {"text": t}})
            elif tp == "image":
                p = paths.pop(0) if paths else ""
                b64 = _img_b64(p)
                if b64:
                    content.append({"type": "image", "data": {"file": "base64://" + b64}})
        if content:
            nodes.append({"type": "node", "data": {
                "name": str(d.get("name") or "群友")[:20],
                "uin": str(d.get("uin") or "0"),
                "content": content}})
    return nodes


def _nodes_from_single(segments: list, images: list, name: str = "群友") -> list:
    """单条消息（多图 / 图文混排）整条打包成一个合并聊天记录卡节点，不拆散。"""
    paths = list(images or [])
    content = []
    for sg in segments or []:
        if not isinstance(sg, dict):
            continue
        tp = sg.get("type")
        if tp == "text":
            t = str((sg.get("data") or {}).get("text") or "").strip()
            if t:
                content.append({"type": "text", "data": {"text": t}})
        elif tp == "image":
            p = paths.pop(0) if paths else ""
            b64 = _img_b64(p)
            if b64:
                content.append({"type": "image", "data": {"file": "base64://" + b64}})
    if not content:
        return []
    return [{"type": "node", "data": {"name": name[:20], "uin": "0", "content": content}}]


_URL_IN_TEXT_RE = re.compile(
    r"(?:https?://|www\.)[^\s，。！？、；：\"'“”‘’<>（）()【】\[\]{}]+"
    r"|\b(?:[A-Za-z0-9][A-Za-z0-9-]{0,62}\.)+"
    r"(?:com|cn|net|org|xyz|top|cc|me|info|vip|tv|io|app|link|site|club|shop|ltd|work|icu|buzz|"
    r"fun|online|store|ink|pro|asia|mobi|co|gov|edu|wang|xin|ren|kim)(?::\d+)?"
    r"(?:/[^\s，。！？、；：\"'“”‘’<>（）()【】\[\]{}]*)?", re.I)


def _urls_in_text(txt: str) -> list:
    """从文字（一般是图内 OCR 出来的字）里找网址链接；返回去重后的前 5 条。
    第 12 条「图中含链接」兜底转审用；只认 http(s)/www./常见域名，避免把 3.5 这类数字当链接。"""
    out: list = []
    for m in _URL_IN_TEXT_RE.finditer(str(txt or "")):
        u = m.group(0).strip().rstrip(".,;:!?)）】]")
        if len(u) < 5:
            continue
        if u.lower() not in [x.lower() for x in out]:
            out.append(u)
        if len(out) >= 5:
            break
    return out


# ---------------------------------------------------------------- 链接风险分级
# 2026-12-20：图中含链接不再一刀切转审。链接分三档：
#   safe    = 常见网站（B站/微博/知乎/抖音/小红书/QQ/微信/淘宝京东……）→ 正常判分；
#   risky   = 风险特征（电报/Discord 引流域名、短链+风险词、图内文字带博彩/色情/开票等）→ 转审；
#   unknown = 白名单和特征库都没有的陌生域名 → 走链接审查漏斗（本地预筛→云端复核→默认转审）。
_SAFE_LINK_HOSTS = {
    # —— 视频 / 弹幕 / 直播 ——
    "bilibili.com", "b23.tv", "bilivideo.com", "hdslb.com", "biliimg.com",
    "xiaoheihe.cn", "xiaoheihe.com", "heybox.com", "xiaoheiheapp.com",
    "biliintl.com", "acfun.cn", "douyin.com", "iesdouyin.com", "ixigua.com",
    "douyinpic.com", "douyinvod.com", "kuaishou.com", "gifshow.com", "kwaixiaodian.com",
    "youku.com", "tudou.com", "iqiyi.com", "qiyi.com", "mgtv.com", "le.com",
    "pptv.com", "1905.com", "wasu.cn", "huya.com", "douyu.com", "yy.com",
    "youtube.com", "youtu.be", "twitch.tv", "tiktok.com", "vimeo.com",
    # —— 社交 / 社区 / 问答 / 资讯 ——
    "weibo.com", "weibo.cn", "sina.com.cn", "sina.cn", "sinaimg.cn", "weibocdn.com",
    "zhihu.com", "zhimg.com", "xiaohongshu.com", "xhslink.com", "douban.com",
    "doubanio.com", "reddit.com", "x.com", "twitter.com", "facebook.com",
    "instagram.com", "threads.net", "pinterest.com", "bsky.app", "mastodon.social",
    "tumblr.com", "vk.com", "quora.com", "nga.cn", "nga.178.com", "v2ex.com",
    "chiphell.com", "hostloc.com", "52pojie.cn", "tianya.cn", "hupu.com",
    "ifeng.com", "thepaper.cn", "guancha.cn", "jiemian.com", "caixin.com",
    "yicai.com", "huxiu.com", "36kr.com", "sspai.com", "ifanr.com", "ithome.com",
    "cnbeta.com", "oschina.net", "infoq.cn", "segmentfault.com", "csdn.net",
    "juejin.cn", "jianshu.com", "cnblogs.com", "58.com", "ganji.com", "ke.com",
    "lianjia.com", "anjuke.com", "fang.com",
    # —— 腾讯 / 微信生态 ——
    "qq.com", "qpic.cn", "gtimg.com", "gtimg.cn", "weixin.com", "wechat.com",
    "servicewechat.com", "weixinbridge.com", "tencent.com", "tencent-cloud.com",
    "myqcloud.com", "qcloud.com",
    # —— 阿里 / 蚂蚁 / 字节 / 百度 / 网易 / 搜狐 / 新浪 ——
    "taobao.com", "tmall.com", "tmall.hk", "alipay.com", "alibaba.com", "1688.com",
    "aliyun.com", "aliyuncs.com", "dingtalk.com", "uc.cn", "quark.cn",
    "alipayobjects.com", "aliyundrive.com", "alipan.com", "fliggy.com",
    "alitrip.com", "toutiao.com", "snssdk.com", "byteimg.com", "feishu.cn",
    "larkoffice.com", "bytedance.com", "baidu.com", "bdstatic.com", "bdimg.com",
    "baidupcs.com", "baidupan.com", "163.com", "126.net", "126.com", "163yun.com",
    "netease.com", "yeah.net", "188.com", "sohu.com", "sohu.com.cn", "sogou.com",
    "sina.com",
    # —— 电商 / 生活 / 出行 / 票务 ——
    "jd.com", "jd.hk", "360buyimg.com", "pinduoduo.com", "yangkeduo.com",
    "suning.com", "vip.com", "mogujie.com", "dewu.com", "meituan.com",
    "meituan.net", "dianping.com", "ele.me", "eleme.cn", "ctrip.com", "qunar.com",
    "ly.com", "12306.cn", "damai.cn", "maoyan.com", "taopiaopiao.com",
    "smzdm.com", "xiachufang.com", "autohome.com.cn", "dongchedi.com",
    "pcauto.com.cn", "yiche.com", "bitauto.com", "didiglobal.com", "hellobike.com",
    "amap.com", "gaode.com",
    # —— 支付 / 金融 / 财经 ——
    "tenpay.com", "unionpay.com", "95516.com", "cmbchina.com", "icbc.com.cn",
    "ccb.com", "boc.cn", "abchina.com", "bankcomm.com", "psbc.com",
    "citicbank.com", "eastmoney.com", "10jqka.com.cn", "xueqiu.com", "hexun.com",
    "cninfo.com.cn", "sse.com.cn", "szse.cn", "csindex.com.cn", "jrj.com.cn",
    "wallstreetcn.com", "cls.cn", "stcn.com", "21jingji.com",
    # —— 新闻 / 政务 / 官方 ——
    "gov.cn", "edu.cn", "people.com.cn", "xinhuanet.com", "news.cn", "cctv.com",
    "cctv.cn", "cntv.cn", "chinanews.com.cn", "chinanews.com", "china.com.cn",
    "china.org.cn", "gmw.cn", "cnr.cn", "youth.cn", "cyol.com", "ce.cn",
    "china.com", "chinadaily.com.cn", "globaltimes.cn", "huanqiu.com",
    "xuexi.cn", "12377.cn", "cac.gov.cn", "weather.com.cn", "cma.gov.cn",
    # —— 技术 / 开发者 / 开源 / AI ——
    "github.com", "githubusercontent.com", "github.io", "gitlab.com", "gitee.com",
    "stackoverflow.com", "stackexchange.com", "serverfault.com", "python.org",
    "pypi.org", "pythonhosted.org", "npmjs.com", "nodejs.org", "golang.org",
    "go.dev", "rust-lang.org", "crates.io", "mozilla.org", "w3.org",
    "w3school.com.cn", "runoob.com", "microsoft.com", "learn.microsoft.com",
    "azure.com", "apple.com", "icloud.com", "cloudflare.com", "docker.com",
    "hub.docker.com", "k8s.io", "kubernetes.io", "apache.org", "nginx.org",
    "mysql.com", "postgresql.org", "redis.io", "sqlite.org", "jetbrains.com",
    "visualstudio.com", "vscode.dev", "cursor.com", "huggingface.co",
    "modelscope.cn", "arxiv.org", "doi.org", "openai.com", "anthropic.com",
    "deepseek.com", "bigmodel.cn", "zhipuai.cn", "moonshot.cn",
    # —— 搜索 / 百科（仅常见主站，不放通用二级站） ——
    "google.com", "googleapis.com", "gstatic.com", "wikipedia.org",
    "wikimedia.org", "baike.baidu.com", "tieba.baidu.com",
    # —— 游戏 / 动漫 / 影视 / 资料库 ——
    "steampowered.com", "steamcommunity.com", "steamstatic.com", "steamdb.info",
    "epicgames.com", "wegame.com", "mihoyo.com", "miyoushe.com", "hoyoverse.com",
    "4399.com", "7k7k.com", "taptap.cn", "taptap.com", "17173.com",
    "gamersky.com", "3dmgame.com", "ali213.net", "gcores.com", "indienova.com",
    "tgbus.com", "duowan.com", "battle.net", "blizzard.com", "nintendo.com",
    "playstation.com", "xbox.com", "ea.com", "ubisoft.com", "rockstargames.com",
    "nexusmods.com", "curseforge.com", "modrinth.com", "fandom.com",
    "wikia.org", "bgm.tv", "bangumi.tv", "dmzj.com", "manhuagui.com",
    "copymanga.com", "mangadex.org", "webtoons.com", "u17.com", "wenku8.net",
    "linovelib.com", "pixiv.net", "imdb.com", "themoviedb.org", "tmdb.org",
    # —— 音乐 / 音频 ——
    "kugou.com", "kuwo.cn", "migu.cn", "xiami.com", "lizhi.fm", "ximalaya.com",
    "qingting.fm",
    # —— 网盘 / 文档 / 办公 / 会议 / 设计 ——
    "pan.baidu.com", "pan.quark.cn", "123pan.com", "lanzoui.com", "lanzoux.com",
    "lanzoub.com", "lanzouw.com", "dropbox.com", "drive.google.com",
    "docs.google.com", "notion.so", "notion.site", "yuque.com", "processon.com",
    "figma.com", "canva.cn", "canva.com", "shimo.im", "wps.cn", "kdocs.cn",
    "docs.qq.com", "zoho.com", "slack.com", "zoom.us", "tencentmeeting.com",
    "meeting.qq.com", "voovmeeting.com",
    # —— 图床 / 数码 / 硬件 / 工具 ——
    "imgur.com", "giphy.com", "tenor.com", "unsplash.com", "pexels.com",
    "mi.com", "xiaomi.com", "huawei.com", "honor.com", "oppo.com", "vivo.com",
    "oneplus.com", "samsung.com", "lenovo.com", "dell.com", "hp.com",
    "asus.com", "msi.com", "nvidia.com", "amd.com", "intel.com",
    "qualcomm.com", "realme.com", "meizu.com", "coolapk.com", "wandoujia.com",
    "sj.qq.com", "12345.cn",
    # —— 学习 / 教育 / 医疗 / 招聘 ——
    "icourse163.org", "chaoxing.com", "zhihuishu.com", "xuetangx.com",
    "coursera.org", "edx.org", "khanacademy.org", "duolingo.com", "dxy.com",
    "dxy.cn", "haodf.com", "medlive.cn", "39.net", "zhipin.com", "lagou.com",
    "51job.com", "liepin.com", "zhaopin.com", "kanzhun.com", "maimai.cn",
}
_RISKY_LINK_HOSTS = {
    "t.me", "telegram.me", "telegram.dog", "telegram.org", "tx.me", "telegra.ph",
    "discord.gg", "discord.com", "discordapp.com", "discord.media",
    "wa.me", "whatsapp.com", "whatsapp.net", "signal.org", "signal.me",
}
_SHORT_LINK_HOSTS = {
    "t.cn", "url.cn", "dwz.cn", "tb.cn", "bit.ly", "tinyurl.com", "tiny.cc",
    "is.gd", "v.gd", "cutt.ly", "rb.gy", "mrw.so", "ow.ly", "buff.ly", "goo.gl",
    "t.co", "rebrand.ly", "shorturl.at", "s.id", "urlz.fr", "clck.ru", "suo.im",
    "w.url.cn", "3.cn", "u.jd.com", "s.click.taobao.com", "m.tb.cn",
}
_RISKY_LINK_WORDS = (
    "赌", "博彩", "六合彩", "棋牌", "现金网", "上分", "威尼斯", "葡京", "澳门",
    "刷单", "兼职", "返利", "代充", "外挂", "翻墙", "梯子", "机场", "节点",
    "vpn", "电报群", "飞机群", "开票", "代开", "发票", "约炮", "援交", "裸聊",
    "casino", "onlyfans", "porn",
)
_RISKY_WORD_RE = re.compile(
    "|".join(re.escape(w) for w in sorted(_RISKY_LINK_WORDS, key=len, reverse=True)), re.I)


def _risk_words_in(text: str) -> list:
    """风险词包含匹配（一条正则扫一遍，替代原来 30 个词逐个 in 两次）。"""
    out = []
    for m in _RISKY_WORD_RE.finditer(str(text or "")):
        w = m.group(0)
        if w not in out:
            out.append(w)
            if len(out) >= 3:
                break
    return out


def _link_host(u: str) -> str:
    try:
        from urllib.parse import urlparse
        host = (urlparse(u if "://" in u else "http://" + str(u)).hostname or "").lower()
    except Exception:  # noqa: BLE001
        host = ""
    return host[4:] if host.startswith("www.") else host


def _host_match(host: str, pool) -> bool:
    """后缀边界匹配：example.com 命中 example.com 及子域，evil-example.com 不命中。
    pool 是 set/frozenset 时按标签逐段查（O(标签数)），几百个域名也是一瞬。"""
    h = str(host or "").lower().strip(".")
    if not h:
        return False
    if isinstance(pool, (set, frozenset)):
        start = 0
        while True:
            if h[start:] in pool:
                return True
            j = h.find(".", start)
            if j < 0:
                return False
            start = j + 1
    for x in pool or ():
        x = str(x or "").lower().strip(".")
        if x and (h == x or h.endswith("." + x)):
            return True
    return False


def _link_risk(urls: list, ocr_text: str = "") -> tuple:
    """(level, why)：safe / risky / unknown。risky 优先级最高。"""
    blob = str(ocr_text or "").lower() + "\n" + "\n".join(str(u).lower() for u in (urls or []))
    words = _risk_words_in(blob)
    for u in urls or []:
        h = _link_host(u)
        if _host_match(h, _RISKY_LINK_HOSTS):
            return "risky", f"引流域名 {h}"
    # 带邀请/助力参数的活动链接（拉人头）：不管域名多正规都算风险特征
    for u in urls or []:
        _bh = sc_lex.boost_link_hit(u)
        if _bh["hit"]:
            return "risky", f"链接带邀请/助力参数（{_bh['param']}）"
    if words:
        return "risky", "图内文字带风险词：" + "、".join(words[:3])
    unk = []
    for u in urls or []:
        h = _link_host(u)
        if h and not _host_match(h, _SAFE_LINK_HOSTS) and not _host_match(h, _RISKY_LINK_HOSTS):
            if h not in unk:
                unk.append(h)
    if unk:
        return "unknown", "陌生域名：" + "、".join(unk[:2])
    return "safe", "常见网站"


# ---------------------------------------------------------------- 链接审查漏斗（2026-12-20）
#  流程：黑名单一票否决 → 拉人头/助力参数直接拦 → 白名单豁免（mode=all 时白名单也过模型）
#  → 风险特征直接拦 → 短链展开再判 → 陌生链接模型复核（本地 VLM 预筛 0 元 → 云端可选：
#  high 直接拦截跳过 / low 转审核群 / none 无风险放行 → 兜底 unknown_action 默认转审）。
#  分级处理：不是一律转审——无风险放行去判分（够格直发），低风险/没结论/抓不到才转审，
#  高风险/黑名单/拉人头直接拦截绝不投放。抓取由程序自己完成（sc_linkfetch），
#  模型只负责判断内容风险，不要求推理栈支持工具调用。


def _lp_cfg() -> dict:
    d = _cfg.get("link_policy")
    return d if isinstance(d, dict) else {}


def _lp_pool(kind: str) -> tuple:
    """内置表 + 用户追加项。返回 (host 集合, path 前缀列表)（路径前缀只有黑名单用）。"""
    import sc_linkfetch as _lf
    # 白名单 = 扩展后的常见网站主域；黑名单 = 只读内置黑名单（血腥/邪教/反动，编码随仓库
    # 分发、加载时解码）+ 用户追加。内置引流域名/拉人头参数走「风险特征→直接拦截跳过」。
    base = set(_SAFE_LINK_HOSTS) if kind == "whitelist" else set(sc_linkguard.builtin_blacklist())
    hosts, paths = set(base), []
    raw = _lp_cfg().get(kind) or []
    if isinstance(raw, str):
        raw = re.split(r"[,，;；\s]+", raw)
    for item in raw or []:
        t = str(item or "").strip().lower()
        if not t or t.startswith("#"):
            continue
        host = _lf.norm_host(t)
        if not host:
            continue
        seg = t.split("/", 1)
        if len(seg) == 2 and seg[1]:
            # 「域名/路径前缀」写法：只拦这条路径，不整域否决
            if kind == "blacklist":
                paths.append(f"{host}/{seg[1].rstrip('/')}")
            continue
        hosts.add(host)
    return hosts, paths


def _parse_risk_json(raw: str) -> tuple:
    """从模型回复里抠 {"risk"|"verdict", "why"}。容错：带思考前缀/多余文字都能抠到。"""
    jm = re.search(r"\{[^{}]*\}", str(raw or ""), re.S)
    jd = {}
    try:
        jd = json.loads(jm.group(0)) if jm else {}
    except Exception:  # noqa: BLE001
        jd = {}
    return jd


_LINK_REVIEW_SYS = (
    "你是链接安全审查员。给你一条陌生链接抓回来的网页正文（可能附带消息上下文），"
    "判断这个链接指向的内容风险等级。只回一个 JSON："
    '{"risk":"high|low|none|uncertain","why":"一句话理由"}。'
    "high=明确高风险（血腥暴力、邪教、诈骗引流、赌博、色情、违禁品、钓鱼、拉人头等）；"
    "low=有可疑苗头但没实锤（软广硬钩子、站源不明、与消息无关的跳转页、擦边）；"
    "none=正常内容，与消息上下文相符，没发现风险；"
    "拿不准填 uncertain，不许猜。"
)


def _norm_link_risk(v) -> str:
    """把模型/旧数据里的风险等级归一成 high / low / none / uncertain。"""
    r = str(v or "").strip().lower()
    if r in ("high", "risky", "danger", "unsafe", "bad"):
        return "high"
    if r in ("low", "medium", "mid", "suspicious"):
        return "low"
    if r in ("none", "safe", "no", "no_risk", "clean", "ok"):
        return "none"
    return "uncertain"


def _link_local_judge(urls: list, body: str = "", ocr: str = "",
                      lp: dict | None = None) -> dict:
    """本地 VLM 预筛：抓页面正文给本地模型判内容风险。
    返回 {"ok": True, "results": {url: (verdict, why)}, "unreached": {url: reason}}
    或 {"ok": False, "why": "本地模型不可用"}。verdict: high / low / none / uncertain。"""
    import sc_linkfetch as _lf
    import sc_local
    lp = lp or {}
    # 本地模型是否参与，看主策略 / 参数里的「启用本地模型」总闸
    # （用户可在左列参数直接关掉，不必再单独关 link_policy.local_review_enabled）
    if not bool((_cfg.get("local_model") or {}).get("enabled", True)):
        return {"ok": False, "why": "本地模型已关闭（local_model.enabled=false）"}
    st = sc_local.status_cached(cfg=_cfg)
    if not st.get("ok"):
        return {"ok": False, "why": "本地模型不可用"}
    roles = sc_local.resolve_roles(cfg=_cfg, live=st.get("models") or [])
    model = str(roles.get("judge") or st.get("text_model") or "").strip()
    if not model:
        return {"ok": False, "why": "本地模型未载入"}
    lm = {"base": st.get("base") or "http://127.0.0.1:11434", "model": model,
          "backend": st.get("backend") or "auto",
          "timeout": float(lp.get("fetch_timeout_seconds", 8) or 8) * 2}
    results, unreached = {}, {}
    for u in urls[:2]:  # 最多细看 2 条陌生链接，兜住总时长
        fr = _lf.fetch(u, timeout=float(lp.get("fetch_timeout_seconds", 8) or 8),
                       html_max_chars=int(lp.get("html_max_chars", 4000) or 4000))
        if fr.get("status") != "ok":
            unreached[u] = f"{fr.get('status')}：{fr.get('reason')}"
            continue
        prompt = (f"消息上下文：{(body or ocr or '')[:200] or '（无）'}\n"
                  f"链接：{u}\n网页正文（截断）：\n{fr.get('content')}")
        try:
            raw = sc_local._chat_raw(prompt, lm, system=_LINK_REVIEW_SYS,
                                     json_mode=False, max_tokens=120)
            jd = _parse_risk_json(raw)
            verdict = _norm_link_risk(jd.get("risk"))
            results[u] = (verdict, str(jd.get("why") or "")[:120])
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "why": f"本地模型判断失败：{type(exc).__name__}"}
    return {"ok": True, "results": results, "unreached": unreached}


def _link_cloud_chat(prompt: str, system: str, timeout: float = 8.0, max_tokens: int = 0) -> str:
    """云端文本对话（链接复核 / 查真假兜底共用）：走「视觉语言 API 池」按健康度取前 2 个端点。

    max_tokens：调用方要长 JSON（查真假抽取/判定）时传预算；不传维持原来的 220/360 短回复。
    """
    import sc_vlmapi
    order = sc_vlmapi.call_order(_cfg)[:2]
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    last_err = ""
    _mt = int(max_tokens or 0)
    for api in order:
        base = str(api.get("base") or "").rstrip("/")
        model = str(api.get("model") or "")
        if not base:
            continue
        headers = {"Content-Type": "application/json"}
        if api.get("key"):
            headers["Authorization"] = f"Bearer {api['key']}"
        # 和 llm_score 同一套：先关思考（很多模型不关思考就把预算全花在思考上、
        # 正文只吐半截推理）；遇到「始终思考」模型（智谱 1210）再换低思考档。
        variants = []
        if bool((_cfg or {}).get("disable_thinking", True)) and not _always_think_recent(base, model):
            variants.append(("关思考", {"thinking": {"type": "disabled"}, "max_tokens": _mt or 220}))
        variants.append(("低思考", {"reasoning_effort": "low", "max_tokens": _mt or 360}))
        variants.append(("默认", {"max_tokens": _mt or 360}))
        for label, extra in variants:
            payload = {"model": model, "messages": msgs, "stream": False, "temperature": 0.1, **extra}
            try:
                resp = requests.post(f"{base}/chat/completions", json=payload,
                                     headers=headers, timeout=timeout)
                if resp.status_code == 400:
                    txt = resp.text or ""
                    if label == "关思考" and ("1210" in txt or "思考" in txt):
                        _mark_always_think(base, model)
                        continue
                    if label != "默认":
                        continue
                    resp.raise_for_status()
                resp.raise_for_status()
                ch = (resp.json().get("choices") or [{}])[0]
                msg = ch.get("message") or {}
                content = _strip_think(str(msg.get("content") or "")).strip()
                if not content and isinstance(msg.get("reasoning_content"), str):
                    content = str(msg["reasoning_content"]).strip()
                if content:
                    sc_vlmapi.note_success(base)
                    return content
                last_err = "返回空"
            except Exception as exc:  # noqa: BLE001
                last_err = type(exc).__name__
                break
        sc_vlmapi.note_failure(base, None)
    raise RuntimeError(f"云端全部不可用：{last_err}")

# 2026-12-26（R3）：链接审查的云端复核结果缓存：同一链接 + 同一网页片段 30 分钟内不重复花钱判；
# 打分上下文里已带过外链提示的，这层仍按配置兜底（拿不准照旧转审），只是不重复问同一个问题。
_LINK_CLOUD_CACHE: dict = {}
_LINK_CLOUD_CACHE_TTL = 1800.0


def _link_gate_run(links: list, body: str = "", ocr_all: str = "") -> dict:
    """链接审查漏斗主入口（只判定，不落库不推送）。返回
    {"action": "pass|block|veto|review", "why": str, "links": [...]}。

    pass   → 无风险（或白名单豁免）：正常走判分与门槛，够格就直发
    veto   → 黑名单 / 拉人头参数：直接拦截跳过（不投放、不转审核群，隔离区留痕）
    block  → 风险特征或模型判高风险：直接拦截跳过（同上）
    review → 低风险、抓不到、没结论：转审核群人工复核

    顺序：黑名单 → 拉人头参数（任何域名都拦）→ 白名单豁免（mode=all 时白名单也过模型）
    → 风险特征 → 短链展开再判 → 本地/云端模型复核（high 拦 / low 转审 / none 放行）。
    本地、云端复核开不开看 link_policy.*（主策略/左列参数可直接改）；本地总闸关着时跳过本地层。
    """
    import sc_linkfetch as _lf
    lp = _lp_cfg()
    mode = str((_cfg.get("image_link_gate") or {}).get("mode") or "risky").lower()
    if mode == "off":
        return {"action": "pass", "why": "链接审查已关闭"}
    shown = [str(u) for u in (links or [])][:5]
    # ① 黑名单：一票否决，整条不投放。内置黑名单（血腥/邪教/反动，只读）命中时
    #    不返回、不打印具体域名——面板不展示、日志和候选理由只写类目。
    _builtin_bl = sc_linkguard.builtin_blacklist()
    bl_hosts, bl_paths = _lp_pool("blacklist")
    for u in shown:
        h = _lf.norm_host(u)
        if _lf.host_match(h, _builtin_bl):
            return {"action": "veto", "links": [], "hidden": True,
                    "why": "内置黑名单命中（血腥/邪教/反动类）→ 一票否决"}
        if _lf.host_match(h, bl_hosts) or any(p in str(u).lower() for p in bl_paths):
            return {"action": "veto", "links": [u], "why": f"黑名单域名 {h}"}
    # ② 邀请/助力参数（拉人头）：不管域名多正规（白名单也一样）→ 直接拦截跳过，
    #    不转审核群。y.music.163.com 的「邀请你助力」就是这样被放过并投放的（2026-12-20）。
    for u in shown:
        _bh = sc_lex.boost_link_hit(u)
        if _bh["hit"]:
            return {"action": "veto", "links": [u],
                    "why": f"链接带邀请/助力参数（拉人头）：{_bh['param']} → 直接拦截跳过"}
    # ③ 白名单：豁免「链接目标检查」（OCR、判分等照常，不豁免内容本身）。
    #    mode=all = 全部链接都过漏斗（白名单也让本地/云端模型看一遍，但照样按判定分级，不是一律转审）。
    wl, _wp = _lp_pool("whitelist")
    if mode == "all":
        unk = [(u, _lf.norm_host(u)) for u in shown]
    else:
        unk = []
        for u in shown:
            h = _lf.norm_host(u)
            if not h or _lf.host_match(h, wl):
                continue
            unk.append((u, h))
        if not unk:
            return {"action": "pass", "why": "全部是常见/白名单网站，链接检查豁免"}
    if not unk:
        return {"action": "pass", "why": "没有需要检查的链接"}
    # ④ 风险特征（引流域名 / 正文或图内风险词）：高风险 → 直接拦截跳过
    lvl, why = _link_risk([u for u, _ in unk], ocr_all or body)
    if lvl == "risky":
        return {"action": "block", "links": [u for u, _ in unk[:3]],
                "why": f"高风险特征：{why} → 直接拦截跳过"}
    # ⑤ 短链展开到最终地址，再判一次黑/白/风险特征
    if lp.get("expand_short_links", True):
        expanded = []
        for u, h in unk:
            if h in _SHORT_LINK_HOSTS:
                fu, okf = _lf.expand_short(u, timeout=float(lp.get("fetch_timeout_seconds", 8) or 8))
                if okf and fu:
                    fh = _lf.norm_host(fu)
                    # 2026-12-21 第 8 条：黑名单优先于白名单——先判黑，再谈白名单豁免
                    if _lf.host_match(fh, _builtin_bl):
                        return {"action": "veto", "links": [], "hidden": True,
                                "why": "内置黑名单命中（血腥/邪教/反动类，短链展开后）→ 一票否决"}
                    if _lf.host_match(fh, bl_hosts):
                        return {"action": "veto", "links": [fu], "why": f"短链展开后命中黑名单 {fh}"}
                    if mode != "all" and _lf.host_match(fh, wl):
                        continue
                    u, h = fu, fh
            expanded.append((u, h))
        unk = expanded
        if unk:
            lvl, why = _link_risk([u for u, _ in unk], ocr_all or body)
            if lvl == "risky":
                return {"action": "block", "links": [u for u, _ in unk[:3]],
                        "why": f"短链展开后出现高风险特征：{why} → 直接拦截跳过"}
    # ⑥ 模型复核漏斗：本地 VLM 预筛 → 云端复核（可选）。
    #    high=直接拦截；low=低风险转审；none=无风险放行；uncertain/抓不到=留给兜底。
    cleared = []          # 判无风险的说明
    low_items = []        # (u, h, 说明)：低风险 → 转审核群
    bad = []              # (u, h, 说明)：高风险 → 直接拦截
    unreachable = {}      # u -> 原因
    pending = list(unk)
    if lp.get("local_review_enabled", True):
        _lj = _link_local_judge([u for u, _ in pending], body=body, ocr=ocr_all, lp=lp)
        if _lj.get("ok"):
            unreached = dict(_lj.get("unreached") or {})
            unreachable.update(unreached)
            nxt = []
            for u, h in pending:
                if u in unreached:
                    nxt.append((u, h))      # 抓不到：留到云端/兜底，不能当无风险
                    continue
                verdict, vwhy = (_lj["results"].get(u) or ("uncertain", "没有结论"))
                if verdict == "high":
                    bad.append((u, h, f"{h}（本地预筛判高风险：{vwhy}）"))
                elif verdict == "none":
                    cleared.append(f"{h}（本地预筛无风险）")
                elif verdict == "low":
                    low_items.append((u, h, f"{h}（本地预筛判低风险：{vwhy}）"))
                else:
                    nxt.append((u, h))
            pending = nxt
        else:
            log(f"[link] 本地预筛跳过：{_lj.get('why')}")
    if pending and lp.get("cloud_review_enabled"):
        _cloud_ok = True
        try:
            import sc_vlmapi as _va
            _cloud_ok = bool(_va.call_order(_cfg))
        except Exception:  # noqa: BLE001
            _cloud_ok = True
        if not _cloud_ok:
            log("[link] 云端复核跳过：没配云端 API 池")
        else:
            _cloud_done = set()
            for u, h in pending[:2]:
                fr = _lf.fetch(u, timeout=float(lp.get("fetch_timeout_seconds", 8) or 8),
                               html_max_chars=int(lp.get("html_max_chars", 4000) or 4000))
                if fr.get("status") != "ok":
                    unreachable[u] = f"{fr.get('status')}：{fr.get('reason')}"
                    continue
                # R3：同一链接 + 同一网页正文片段走缓存（30 分钟），重复内容不再花第二次云端钱
                _page_txt = str(fr.get("content") or "")
                _ckey = hashlib.sha1((str(u) + "|" + _page_txt[:600]).encode("utf-8")).hexdigest()
                _chit = _LINK_CLOUD_CACHE.get(_ckey)
                if _chit and time.time() - float(_chit[0]) < _LINK_CLOUD_CACHE_TTL:
                    jd = {"risk": _chit[1], "why": _chit[2]}
                    log(f"[link] 云端复核命中缓存（{h}）：{_chit[1]}")
                else:
                    try:
                        raw = _link_cloud_chat(
                            f"消息上下文：{(body or ocr_all or '')[:200] or '（无）'}\n"
                            f"链接：{u}\n网页正文（截断）：\n{fr.get('content')}",
                            _LINK_REVIEW_SYS, timeout=float(lp.get("fetch_timeout_seconds", 8) or 8) * 2)
                        jd = _parse_risk_json(raw)
                        if len(_LINK_CLOUD_CACHE) > 256:
                            _LINK_CLOUD_CACHE.clear()
                        _LINK_CLOUD_CACHE[_ckey] = (time.time(), _norm_link_risk(jd.get("risk")),
                                                    str(jd.get("why") or "")[:120])
                    except Exception as exc:  # noqa: BLE001
                        log(f"[link] 云端复核失败：{exc}")
                        break  # 云端全挂，剩下的交给兜底
                try:
                    verdict = _norm_link_risk(jd.get("risk"))
                    vwhy = str(jd.get("why") or "")[:120]
                    if verdict == "high":
                        bad.append((u, h, f"{h}（云端复核判高风险：{vwhy}）"))
                        _cloud_done.add(u)
                    elif verdict == "none":
                        cleared.append(f"{h}（云端复核无风险）")
                        _cloud_done.add(u)
                    elif verdict == "low":
                        low_items.append((u, h, f"{h}（云端复核判低风险：{vwhy}）"))
                        _cloud_done.add(u)
                except Exception as exc:  # noqa: BLE001
                    log(f"[link] 云端复核失败：{exc}")
                    break  # 云端全挂，剩下的交给兜底
            pending = [(u, h) for u, h in pending if u not in _cloud_done]
    if bad:
        return {"action": "block", "links": [u for u, _, _ in bad][:3],
                "why": "；".join(t for _, _, t in bad[:2])}
    if low_items:
        return {"action": "review", "links": [u for u, _, _ in low_items][:3],
                "why": ("；".join(t for _, _, t in low_items[:2])
                        + " → 低风险转审核群人工复核")}
    # ⑦ 兜底：审查无结果（模型说不准 / 抓不到 / 预筛全关）按 unknown_action 处理
    if not pending:
        return {"action": "pass",
                "why": "链接经模型复核确认无风险（" + "；".join(cleared[:2]) + "）"}
    still = [u for u, _ in pending]
    act = str(lp.get("unknown_action") or "review").lower()
    if act not in ("review", "publish"):
        # 老配置兼容：unknown_risky=True→review，False→publish
        act = "review" if bool((_cfg.get("image_link_gate") or {}).get("unknown_risky", True)) else "publish"
    if act == "publish" and unreachable:
        act = str(lp.get("on_unreachable") or "review").lower()  # 抓不到 ≠ 可信
    if act == "publish":
        return {"action": "pass", "why": "链接审查无结论/抓不到，按配置放行"}
    _whybits = []
    if unreachable:
        _whybits.append(f"网页抓取不可达（{list(unreachable.values())[0]}）")
    else:
        _whybits.append("本地/云端预筛都没能确认安全")
    return {"action": "review",
            "links": still[:3],
            "why": (f"链接审查无结果：{'、'.join(_lf.norm_host(u) for u in still[:2])} "
                    f"{'；'.join(_whybits)} → 转审核群人工复核")}


def _content_passes_publish_floor(category: str, score) -> tuple:
    """内容本身能不能过转发门槛：分类存在且开着 + 达到该分类有效门槛。

    链接审查现在放在「内容门槛」之后：过不了门槛的内容本来就不投、也不该占审核群。
    """
    cat = str(category or "")
    if not cat:
        return False, "没有分类"
    try:
        if not cat_exists(cat):
            return False, "分类不存在"
        if not cat_rule(cat)["enabled"]:
            return False, "分类已关闭"
        floor = float(effective_floor(cat))
    except Exception as exc:  # noqa: BLE001
        return False, f"门槛读取失败：{exc}"
    try:
        sc = float(score or 0)
    except (TypeError, ValueError):
        sc = 0.0
    if sc + 1e-9 < floor:
        return False, f"{sc:g} 分低于门槛 {floor:g}"
    return True, ""


def _link_gate_apply(links: list, *, body: str = "", ocr_text: str = "", ocr_all_raw: str = "",
                     raw_id: int, group, group_name: str, nickname: str, category: str,
                     score, local: dict, keywords: list, saved: int, story_key: str,
                     images: list, sent_at: str = "", forward_text: str = "",
                     fwd_seg=None, segments: list | None = None) -> dict | None:
    """在「内容已过门槛」之后跑链接审查并落库/通知。

    返回 None = 链接放行（继续原流程）；返回 {cid, action, why} = 已处理（拦截/隔离/转审）。
      · 黑名单 / 拉人头参数 / 高风险 / 模型判 high → 直接拦截（quarantined，不推审核群）；
      · 低风险 / 抓不到 / 没结论 → 转审核群人工复核；
    调用方保证此时内容分数、分类都已确定且够门槛，低分内容不会因为陌生链接被推去审核群。
    """
    gate = _link_gate_run(links, body=body, ocr_all=(ocr_all_raw or ocr_text))
    act = str(gate.get("action") or "")
    if act not in ("veto", "block", "review"):
        log(f"[link] {group_name} 链接审查通过（{gate.get('why')}）→ 内容已过门槛，继续正常流程")
        return None
    uls = "、".join(gate.get("links") or [])
    if act == "veto":
        # 内置黑名单命中：只写类目，不落任何域名（gate.links 为空），直接拦截、不推审核
        uwhy = (f"链接审查：{gate.get('why')}" if gate.get("hidden")
                else f"链接审查（{uls}）：{gate.get('why')}，直接拦截不进审核群")
    elif act == "block":
        uwhy = f"链接审查（{uls}）：{gate.get('why')}，直接拦截不进审核群"
    else:
        uwhy = f"链接审查：{gate.get('why')}（{uls}）→ 内容已过门槛，转审核群人工复核，不自动投放"
    cid = save_candidate(raw_id, group, category="链接审查", score=float(score or 0),
                         reason=uwhy, roast="", local=local, keywords=keywords,
                         ocr_text=ocr_text, route="quarantined", engine="link_policy",
                         token_saved=saved, status="quarantined", defer_reason=uwhy[:120],
                         story_key=story_key)
    with db() as conn:
        conn.execute("UPDATE raw_messages SET status='quarantined' WHERE id=?", (raw_id,))
    sc_bus.bump("quarantined")
    log(f"[{'隔离' if act == 'review' else '拦截'}] {group_name} #{cid} 链接审查：{gate.get('why')}"
        + ("" if act == "review" else "（直接拦截，不推审核群）"))
    if act == "review":
        urv = _review_text(None, category="链接审查", score=float(score or 0), reason=uwhy,
                           group_name=group_name, group=group, nickname=nickname,
                           title="链接审查", cid=cid, sent_at=sent_at,
                           layer="链接审查（本地规则）", rule="陌生/风险链接",
                           evidence=str(gate.get("why") or uwhy))
        if notify_review(urv, images, bundle=len(images) > 3,
                         fwd_text=(forward_text if fwd_seg else ""),
                         orig_text=(body if (not fwd_seg and images) else ""),
                         orig_segments=(segments if (not fwd_seg and images) else None),
                         cid=cid):
            log(f"[review] {group_name} #{cid} 链接审查已推送到审核群")
    return {"cid": cid, "action": act, "why": uwhy}


# ---------------------------------------------------------------- 查真假·发布前闸门（2026-12-20）
#  查真假（2026-12-24 第 3 条重构）：旁证/辟谣插件，不是评分扣分器，也不拦发布。
#  流程：抽事实主张（checkable/claim/claim_type/key_entities/query_goals/queries）
#        → 按子问题逐条搜索（API 搜索 / 免费搜索；全挂时云端知识兜底）
#        → 高相关结果抓正文 → 模型按子问题核对，输出
#          verdict ∈ 真 / 半真半假 / 存疑 / 假 / 无法判断
#          + supported_parts / unsupported_parts / reason / 辅证链接 / 搜索方式
#  不适用（玩梗、吐槽、游戏机制/数值讲解、拼贴聊天记录、圈内黑话、抽象发言、纯情绪）
#  与查不到/无法判断：只记日志，不引用回复、不强行给结论或链接。
#  只有「真 / 半真半假 / 存疑 / 假」才随目标群/中转群引用回复、审核群旁证一起展示。
_FACT_EXTRACT_SYS = (
    "你是事实核查编辑。先从群消息里判断有没有「明确、可验证」的事实性主张，并拆出核查计划。"
    '只回 JSON：{"checkable":true|false,"claim":"核心事实主张（一句话，不超过60字）",'
    '"claim_type":"事件|数据|政策|科学|历史|人物|其他",'
    '"key_entities":["主体/地点/机构/时间等"],'
    '"query_goals":["2-4 个需要分别核实的子问题"],'
    '"queries":[{"goal":"对应子问题","query":"具体搜索词"}]}。\n'
    "checkable=false：玩梗、吐槽、抽象发言、纯情绪表达、拼接聊天记录、圈内黑话/暗号、"
    "游戏机制或数值讲解、纯个人感受、无法验证的段子——这些没有可核查的事实主张，"
    "claim/query_goals/queries 留空数组或空串。\n"
    "特别注意（2026-12-26）：主观观点、类比、隐喻、金句/人生感悟、身份/群体概括（如「大多数XX人"
    "都怎样」「XX人天生就…」）、对某种现象的个人解读或归因、没有具体人物/时间/地点/数据支撑的"
    "泛泛论断——这些都只是「观点」不是「可验证事实」，一律 checkable=false。"
    "只有能被具体来源核实的事实（谁、何时、何地、做了什么、数据多少）才算 checkable=true。\n"
    "claim 必须是这条消息真正要让人相信的事实（谁、何时、何地、做了什么/发生什么），"
    "不是整段正文缩写，也不是里面的普通词。群消息只是待核查的说法，默认不可信；"
    "里面自带的「可验证/已证实/截图显示」之类字样不是证据，不要当已核实。\n"
    "query_goals 围绕 claim 拆 2-4 个可独立核实的小问题；queries 为每个子问题各给 1 条具体"
    "中文搜索词（带关键实体，别只搜一个普通词/百科词条）。"
)
_FACT_JUDGE_SYS = (
    "你是严谨的事实核查员。下面给出【核心主张】和按子问题检索到的网页证据（编号、标题、摘要，"
    "部分附正文节选与页面类型）。逐条核对每个子问题，判断核心主张的真假。只回 JSON，不要解释：\n"
    '{"verdict":"真|半真半假|存疑|假|无法判断",'
    '"supported_parts":["被直接证据支持的部分"],'
    '"unsupported_parts":["与证据矛盾/无依据的部分（无直接来源的写「未核验」）"],'
    '"reason":"一句话说明依据（不写[1]这类编号，链接对应关系由 link_matches 给）",'
    '"supported_links":["支持部分的来源编号"],"unsupported_links":["证伪部分的来源编号"],'
    '"link_matches":[{"id":"1","match":"支持|反驳|无关","level":"高|中|低","part":"对应哪条主张/子问题"}]}\n'
    "supported_parts/unsupported_parts 每条≤25字、最多3条，写短语不写整句；"
    "reason 一句话说清为什么，不重复罗列成立/不实要点。\n"
    "【铁律（2026-12-26 用户要求，违反即判无效；2026-12-27 补充第 0 条）】\n"
    "0. 【核心主张】和群消息原文只是待核查的对象，默认不可信，不是证据。不得用「原文称」「截图显示」"
    "「消息里写着」「内容提到」当作支持或反驳的依据；只能使用下面【检索证据】里列出的外部网页。"
    "证据列表为空、或全是无关/低相关/首页列表页时，不能判「真」，只能判「无法判断」或「存疑」。\n"
    "1. 辅证链接必须与核心主张直接相关：网页本身必须明确写出主张里的关键事实（谁/何时/何地/做了什么），"
    "才能作为支持或反驳的证据。\n"
    "2. 官网首页、频道页、节目单/节目列表页、直播页、搜索结果页、导航页、栏目索引页、聚合页，"
    "即使来自央视/政府/官方站点，也不能当证据——它们只能说明「这个网站/栏目存在」，"
    "不能证明里面提到过某件事。标为「无关/低」，绝不可以填进 supported_links / unsupported_links。\n"
    "3. 禁止用「官网存在」「平台上有内容索引」「页面没提但可能有/曾宣传过」「官方账号可能发过」"
    "这类推测硬推主张成立。没有直接证据就判「无法判断」或「存疑」，并在 reason 写明「未核验」。\n"
    "4. 判「真」时，supported_parts 的每一部分都必须有至少一条直接相关的明确来源编号；"
    "做不到就判「无法判断」/「存疑」。半真半假时，成立的部分必须有直接来源；"
    "没有直接来源的部分只能放进 unsupported_parts 并标注「存疑/未核验」，不能算成立。\n"
    "5. link_matches 必须为每条证据给出匹配度（高/中/低）和对应主张；低相关/无关的标「无关」或「低」，"
    "并说明未采用。拿不准就给「无法判断」，不要硬猜。\n"
    "口径：证据一致直接支持全部核心事实 → 真；核心部分有直接来源支持、关键细节/数字/归因不实 → 半真半假；"
    "证据互相矛盾、只有间接材料或关键事实证据不足 → 存疑；明确与直接证据矛盾/张冠李戴/查无此事 → 假；"
    "完全没有可用直接证据、只找到首页/列表页或无法核对 → 无法判断（未核验）。\n"
    "supported_links / unsupported_links 只能填证据里给出的来源编号（如 \"1\"、\"3\"），"
    "不许编造网址；找不到对应直接证据就留空数组。只核核心主张里的具体事实，不扩展无关内容。"
)

# 2026-12-26：哪些网页不能当「直接证据」（官网首页/列表页/直播页/搜索页/导航页）。
_FACT_PAGE_KINDS = {
    "index": "官网/频道首页", "live": "直播页", "search": "搜索结果页",
    "list": "节目单/列表/导航页",
}


def _fact_page_kind(url: str) -> str:
    """判断网页类型：article=可作证据的正文页；index/live/search/list=不能当直接证据的页面。"""
    u = str(url or "").strip()
    if not u:
        return "other"
    from urllib.parse import urlsplit
    try:
        sp = urlsplit(u if "://" in u else "http://" + u)
    except Exception:  # noqa: BLE001
        return "other"
    path = (sp.path or "/").strip().lower()
    q = (sp.query or "").lower()
    if re.search(r"(?:^|&)(?:q|wd|word|keyword|keywords|query|search|s|kw|qt|text)=", q) \
            or re.search(r"(?:^|/)(?:search|s|so)(?:/|\.(?:s?html?|php|aspx?)$|$)", path):
        return "search"
    stem = re.sub(r"\.(?:s?html?|php|aspx?)$", "", path).rstrip("/")
    leaf = stem.split("/")[-1] if stem else ""
    if leaf in ("live", "zhibo") or "/live/" in path or path.endswith("/live"):
        return "live"
    if not stem or leaf in ("index", "home", "default", "main"):
        return "index"
    if leaf in ("list", "lists", "channel", "nav", "sitemap", "program", "programs",
                "tv", "news", "video", "videos", "tag", "tags", "category", "categories",
                "directory", "guide"):
        return "list"
    if re.search(r"/(?:list|lists|channel|nav|sitemap|programs?|videos?|tags?|category|categories)(?:/|$)", path) \
            or re.search(r"/(?:tv|news)/$", path):
        return "list"
    return "article"
_FACT_VERDICTS = ("真", "半真半假", "存疑", "假", "无法判断")
_FACT_QUOTE_VERDICTS = ("真", "半真半假", "存疑", "假")
_FACT_MODE_LABELS = ("免费搜索", "API 搜索", "云端知识复核（未联网）")

# 事实性陈述的触发词：至少命中一个才算「明确事实性主张」，否则视为玩梗/吐槽/质量描述。
_FACT_CLAIM_MARKS = (
    "宣布", "发布", "通报", "报道", "消息", "曝光", "回应", "表示", "称", "显示", "数据",
    "研究", "调查", "发现", "发生", "导致", "造成", "死亡", "受伤", "被捕", "逮捕", "判",
    "判处", "起诉", "立案", "调查", "禁止", "规定", "政策", "取消", "推出", "上线", "上市",
    "召回", "涨价", "降价", "收费", "免费", "获奖", "夺冠", "开幕", "签署", "批准", "通过",
    "成立", "超过", "达到", "预计", "预计将", "将于", "已经", "昨日", "今天", "日前",
    "警方", "官方", "政府", "法院", "医院", "学校", "公司", "专家", "机构", "统计", "报告",
    "历史", "记载", "原理", "定义", "是指", "指的是", "位于", "建于", "发明", "首创",
)


def _fact_claim(text: str) -> str:
    """从一段群消息里抽「事件主体 + 核心主张」，抽不出就返回空串（规则兜底）。

    2026-12-23 第 2 条：查真假要查事件主体，不许因为正文里出现一个普通词
    （比如只看到「群」字）就去查百科/词典。纯玩梗、吐槽、拼接聊天记录没有
    可核查的事实主张 → 返回空串，调用方按「不适用查真假」处理。
    """
    s = str(text or "")
    if not s.strip():
        return ""
    s = _FACT_URL_RX.sub(" ", s)
    s = re.sub(r"\[(?:图片|表情|动画表情|语音|视频|回复|闪照)[^\]]*\]", " ", s)
    s = re.sub(r"@\S+", " ", s)
    s = re.sub(r"#([^#\s]{1,20})#", r"\1", s)
    lines = [ln.strip() for ln in re.split(r"[\n\r]+", s) if ln.strip()]
    # 拼接聊天记录：连续多行都是「昵称：内容」→ 不是单一事实主张
    spk = sum(1 for ln in lines if re.match(r"^[^\s：:]{1,16}\s*[：:]\s*\S", ln))
    if len(lines) >= 3 and spk >= max(2, len(lines) // 2):
        return ""
    sents = [x.strip() for x in re.split(r"[。！？!?；;]+|\n+", s) if x.strip()]
    best = ""
    for x in sents:
        x = re.sub(r"\s+", " ", x).strip()
        if len(x) < 8:
            continue
        if any(k in x for k in _FACT_CLAIM_MARKS):
            return x[:100]
        if not best and 12 <= len(x) <= 100:
            best = x
    # 有陈述句特征又够长才兜底；否则宁可不查
    if best and re.search(r"(是|为|有|将|已|被|在|从|向|给|让|用|把|会|可|能)", best):
        return best[:100]
    return ""


_FACT_GEN_SUBJECTS = (
    "大多数", "很多", "不少", "国人", "大家", "人们", "所有人", "现在的年轻人",
    "当代", "年轻人", "中国人", "我们", "咱们", "全社会", "每个人", "大家伙",
    "网上", "网友们", "网友", "群众", "老百姓", "普通人",
)
_FACT_TENDENCY_PRED = (
    "充满", "视为", "当成", "普遍", "天生", "本来就", "都认为", "都觉得", "都这样",
    "都是", "就是", "当成", "看作", "看成", "觉得", "认为", "潜意识", "骨子里",
    "本质", "说到底", "说白了", "其实", "归根结底",
)
_FACT_ANALOGY_MARKS = (
    "像", "如同", "宛如", "好比", "相当于", "就是……的", "同类", "一模一样",
    "一个样", "一样", "充当", "扮演", "化身为", "如同……般",
)
# 强事件动词（2026-12-26）：只有这类「有据可查的硬事件」能豁免观点判定。
# 注意：故意排除「导致/发现/研究/表示/称/显示/认为/发生/造成」这类观点句也常出现的弱动词，
# 否则「大多数中国人…导致…充满善意」会被误当成事实放行。
_FACT_STRONG_EVENT_MARKS = (
    "宣布", "发布", "通报", "曝光", "回应", "被捕", "逮捕", "判处", "起诉", "立案",
    "禁止", "规定", "取消", "推出", "上线", "上市", "召回", "涨价", "降价",
    "获奖", "夺冠", "开幕", "签署", "批准", "通过", "成立", "死亡", "受伤",
    "警方", "法院", "判决", "抓获", "立案侦查", "查处",
)


def _fact_claim_hard_filter(text: str) -> bool:
    """观点/类比硬过滤（2026-12-26）：返回 True 表示「这是观点，不该查真假」。

    用句式结构而非关键词清单判断，具备通用性——命中即 checkable=false 且 silent，
    不进本地模型、不联网搜索、0 token。判定条件（须同时满足才拦，宁可漏不误伤）：

    1. 主语是泛化群体指代（大多数/很多/国人/大家/中国人/我们/当代年轻人…）；
    2. 谓语是倾向性判断（充满/视为/当成/普遍/天生/骨子里/归根结底…）或
       出现比喻/类比结构（像/如同/充当/同类/一模一样…）；
    3. 整句无任何具体实体：无数字、无日期、无具体地名/机构名/人名；
    4. 无事实触发动词（宣布/判决/发布/调查/涨跌…），说明不是可核实的事件陈述。

    只要带具体实体或事实动词（「2026年某调查显示68%…」「警方通报…」），
    即使句式像观点也不拦，交给模型正常抽取核实。
    """
    s = str(text or "")
    if not s.strip():
        return False
    # 去干扰：URL、@、表情占位、话题标签
    s = _FACT_URL_RX.sub(" ", s)
    s = re.sub(r"\[(?:图片|表情|动画表情|语音|视频|回复|闪照)[^\]]*\]", " ", s)
    s = re.sub(r"@\S+", " ", s)
    s = re.sub(r"#([^#\s]{1,20})#", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return False
    # 条件 4：有强事件动词（宣布/通报/判决/逮捕/召回…）→ 是可核实的事件，放行给模型。
    # 注意：不用 _FACT_CLAIM_MARKS 全量（那里含「导致/发现/表示/称」等观点句也常见的弱词）。
    if any(k in s for k in _FACT_STRONG_EVENT_MARKS):
        return False
    # 条件 3：有具体实体（数字/日期/具体地名机构名/人名）→ 可能可验证，放行
    if re.search(r"\d", s):
        return False
    if re.search(r"\d{4}年|\d+月\d+日|[一二三四五六七八九十]+月", s):
        return False
    # 具体地名/机构名（省市县、局委办、公司、医院学校等专名后缀）→ 放行
    if re.search(r"(?:省|市|县|区|镇|乡|局|部|委|办|院|所|公司|集团|大学|学院|医院|中学|小学|公安|法院|检察院|政府|官方|警方)", s):
        return False
    # 条件 1 + 2：泛化群体主语 + 倾向谓语，或出现类比结构
    has_gen_subj = any(k in s for k in _FACT_GEN_SUBJECTS)
    has_tendency = any(k in s for k in _FACT_TENDENCY_PRED)
    has_analogy = any(k in s for k in _FACT_ANALOGY_MARKS)
    if has_analogy and has_gen_subj:
        return True
    if has_gen_subj and has_tendency:
        return True
    return False


def _fact_scope_ok(category: str, tags=(), text: str = "", fc: dict | None = None) -> tuple:
    """这条内容适不适合查真假（2026-12-24 第 3 条：事实性主张 + 见闻/知识联合标签）。

    · 主分类是见闻/知识；或副标签（tags）里带见闻/知识——包括 搞笑+知识、故事+见闻、
      二次元图+知识 这类联合标签；知识和其他分类并存也可能主导，同样算；
    · 政治类带见闻/时事/新闻/历史等事实属性，或副标签带见闻/知识；
    · 只有「确实属于见闻/知识属性」才查；纯搞笑/美图/故事没有事实属性不查。
    返回 (是否适用, 原因)。
    """
    # 2026-12-25：不再靠分类白名单，「查真假适用分类」配置已删；统一按
    # 「明确可验证事实主张 + 见闻/知识主副标签（含政治带见闻、知识属性主导等）」触发。
    base = {"见闻", "知识"}
    cat = str(category or "").strip()
    if cat in base:
        return True, "主分类"
    tg = [str(t).strip() for t in (tags or []) if str(t).strip()]
    hit = [t for t in tg if t in base]
    if hit:
        return True, "副标签含" + "/".join(hit)
    if cat == "政治":
        if any(t in ("见闻", "知识", "时事", "新闻", "政策", "民生", "历史", "国际", "社会")
               for t in tg):
            return True, "政治带见闻/事实属性"
        # 政治类文本本身是报道/事实陈述（通报、官方发布…）也算带见闻属性
        if _fact_claim(text):
            return True, "政治·事实陈述"
    return False, ""


def _fact_json(raw: str) -> dict:
    """从模型回复里抠 JSON 对象（支持嵌套数组/对象，容忍前后废话和代码围栏）。"""
    s = str(raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.S).strip()
    i, j = s.find("{"), s.rfind("}")
    cands = [s[i:j + 1] if i >= 0 and j > i else "", s]
    # 被截断的 JSON（max_tokens 用完、少了收尾括号）：尽量补齐引号/右括号再试一次
    if i >= 0:
        _frag = s[i:]
        _out, _st, _q, _esc = [], [], False, False
        for ch in _frag:
            _out.append(ch)
            if _q:
                if _esc:
                    _esc = False
                elif ch == "\\":
                    _esc = True
                elif ch == '"':
                    _q = False
            else:
                if ch == '"':
                    _q = True
                elif ch in "{[":
                    _st.append("}" if ch == "{" else "]")
                elif ch in "}]" and _st:
                    _st.pop()
        _fix = "".join(_out).rstrip()
        if _q:
            _fix += '"'
        # 截在 `"key":` / 逗号 / 冒号上：把半截键或尾逗号去掉再补括号
        _fix = re.sub(r"[,\s]*$", "", _fix)
        _fix = re.sub(r',\s*"[^"]*"\s*:\s*$', "", _fix)
        _fix = re.sub(r',\s*"[^"]*"\s*$', "", _fix)
        if _st:
            cands.append(_fix + "".join(reversed(_st)))
        cands.append(_fix)
    for cand in cands:
        if not cand:
            continue
        try:
            d = json.loads(cand)
            if isinstance(d, dict):
                return d
        except Exception:  # noqa: BLE001
            try:
                d, _end = json.JSONDecoder().raw_decode(cand[cand.find("{"):])
                if isinstance(d, dict):
                    return d
            except Exception:  # noqa: BLE001
                pass
            continue
    return {}


def _fact_model(prompt: str, system: str, max_tokens: int = 420,
                timeout: float = 20.0) -> tuple:
    """查真假的抽取/判定模型调用：严格按「复核执行方」search.caller 走，不互相偷偷回落。
      · caller=local → 本地 VLM（0 元；未载入/没答上来 → 返回空，标未核验）
      · caller=cloud → 云端模型（花 Token；不打图，只给文本提示词与检索证据）
    返回 (dict, engine)；不可用返回 ({}, "")。"""
    caller = _search_caller()
    if caller == "cloud":
        try:
            # 2026-12-27：以前 _link_cloud_chat 写死 max_tokens 220/360，查真假的判定 JSON
            # 动辄 600+ token，直接被截断成半截 JSON → 判「未核验」。这里把预算传下去。
            raw = _link_cloud_chat(prompt, system, timeout=min(60.0, max(12.0, timeout)),
                                   max_tokens=max(900, int(max_tokens or 0)))
            d = _fact_json(raw)
            if d:
                return d, "cloud"
            log(f"[fact] 云端判定返回的不是 JSON，按不可用处理（{len(str(raw or ''))} 字，开头：{str(raw or '')[:50]!r} 结尾：{str(raw or '')[-70:]!r}）")
        except Exception as exc:  # noqa: BLE001
            log(f"[fact] 云端判定不可用（{type(exc).__name__}: {str(exc)[:60]}）")
        return {}, ""
    try:
        import sc_local
        st = sc_local.status_cached(cfg=_cfg)
        if st.get("ok"):
            roles = sc_local.resolve_roles(cfg=_cfg, live=st.get("models") or [])
            model = str(roles.get("judge") or st.get("text_model") or "").strip()
            if model:
                # 本地小模型生成长 JSON 慢（实测 380 token 要 20 秒+），超时别按 18 秒硬卡
                lm = {"base": st.get("base") or "http://127.0.0.1:11434", "model": model,
                      "backend": st.get("backend") or "auto",
                      "timeout": min(120.0, max(30.0, float(timeout or 20.0)))}
                raw = sc_local._chat_raw(prompt, lm, system=system, json_mode=False,
                                         max_tokens=max_tokens)
                d = _fact_json(raw)
                if d:
                    return d, "local"
                log(f"[fact] 本地判定返回的不是 JSON（{len(str(raw or ''))} 字，开头：{str(raw or '')[:50]!r} 结尾：{str(raw or '')[-70:]!r}）")
    except Exception as exc:  # noqa: BLE001
        log(f"[fact] 本地判定失败：{type(exc).__name__}: {str(exc)[:80]}")
    return {}, ""


def _fact_extract(text: str, fc: dict) -> dict:
    """抽核查计划：checkable / claim / claim_type / key_entities / query_goals / queries。

    模型抽不出来时退回规则 `_fact_claim`（只认明确陈述句，宁缺毋滥）。
    """
    t = str(text or "").strip()[:1200]
    prompt = f"群消息：\n{t}\n\n请判断有没有可验证的事实性主张，并拆出核查子问题和搜索词。"
    # 2026-12-27：380 token 对本地 VLM 不够——输出常在 queries 数组中间被截断成半截 JSON，
    # 解析失败后整条退回规则（主张变成整段原文）。放宽到 900，超时给到 75 秒。
    d, via = _fact_model(prompt, _FACT_EXTRACT_SYS, max_tokens=900, timeout=75.0)
    checkable = d.get("checkable")
    if isinstance(checkable, str):
        checkable = checkable.strip().lower() in ("true", "1", "yes", "是", "有")
    claim = re.sub(r"\s+", " ", str(d.get("claim") or "")).strip()[:120]
    if checkable is None and claim:
        checkable = True
    if not checkable:
        # 模型判定不适用 → 直接返回；只有模型完全没答上（或答非所问，
        # 例如只回了判定 JSON 没有抽取字段）时才用规则兜底
        _has_plan_key = any(k in d for k in ("checkable", "claim", "query_goals", "queries"))
        if d and (_has_plan_key or checkable is False):
            return {"checkable": False, "claim": claim, "claim_type": "",
                    "key_entities": [], "query_goals": [], "queries": [], "extract_via": via}
        rule_claim = _fact_claim(t)
        if not rule_claim:
            return {"checkable": False, "claim": "", "claim_type": "",
                    "key_entities": [], "query_goals": [], "queries": [], "extract_via": ""}
        claim = rule_claim
        checkable = True   # 规则兜底也要过下面「没有实体不进搜索」的闸门
    if not claim:
        claim = _fact_claim(t)
    if not claim:
        return {"checkable": False, "claim": "", "claim_type": "",
                "key_entities": [], "query_goals": [], "queries": [], "extract_via": via}
    ents = [str(x).strip()[:30] for x in (d.get("key_entities") or []) if str(x).strip()][:6]
    goals = [str(x).strip()[:80] for x in (d.get("query_goals") or []) if str(x).strip()][:4]
    qraw = d.get("queries")
    queries: list = []
    if isinstance(qraw, list):
        for it in qraw:
            if isinstance(it, dict):
                q = str(it.get("query") or "").strip()[:80]
                g = str(it.get("goal") or "").strip()[:80]
                if q:
                    queries.append({"goal": g or (goals[0] if goals else ""), "query": q})
            elif isinstance(it, str) and it.strip():
                queries.append({"goal": goals[len(queries)] if len(queries) < len(goals) else "",
                                "query": it.strip()[:80]})
    if not goals:
        goals = [q["goal"] for q in queries if q.get("goal")] or [f"核实「{claim[:40]}」"]
    if not queries:
        ent = " ".join(ents[:3])
        for g in goals[:4]:
            q = (ent + " " + g).strip() if ent else g
            queries.append({"goal": g, "query": q[:80]})
    # 每个子问题至少一条查询词；没有 key_entities 时给「核心主张 + 子问题」当查询
    have_goals = {q.get("goal") for q in queries if q.get("goal")}
    for g in goals:
        if g not in have_goals:
            queries.append({"goal": g, "query": (claim[:50] + " " + g)[:80]})
    queries = queries[:6]
    # 2026-12-26：查询词强制实体锚点。没有 key_entities（无具体人/地/时间/机构），
    # 就无法定位核实对象，搜索必然返回泛泛的首页/百科/论坛 → 判 checkable=false，
    # 不进搜索，省 token 且避免搜到垃圾。
    if checkable and not ents:
        return {"checkable": False, "claim": claim[:120],
                "claim_type": str(d.get("claim_type") or "").strip()[:20],
                "key_entities": [], "query_goals": goals[:4], "queries": queries,
                "extract_via": via}
    return {"checkable": True, "claim": claim[:120],
            "claim_type": str(d.get("claim_type") or "").strip()[:20],
            "key_entities": ents, "query_goals": goals[:4], "queries": queries,
            "extract_via": via}


def _fact_goal_search(query: str, fc: dict) -> list:
    """按一条查询词搜证据：按「联网搜索方式」search.mode 走（混合=免费→API）。"""
    import sc_linkfetch as _lf
    q = str(query or "").strip()
    if not q:
        return []
    m = _search_mode()
    apis = _search_apis() if m in ("api", "hybrid") else []
    chain = ("cn_bing", "so360", "baidu") if m in ("free", "hybrid") else ()
    try:
        return _lf.search_web(
            q[:100], timeout=_search_timeout(),
            max_results=int(fc.get("max_results", 5) or 5), apis=apis, chain=chain, mode=m) or []
    except Exception:  # noqa: BLE001
        return []


def _fact_fetch_body(url: str, timeout: float = 5.0, max_chars: int = 1200) -> str:
    """抓高相关网页正文节选（失败不影响判定，只用摘要）。"""
    try:
        import sc_linkfetch as _lf
        r = _lf.fetch(str(url or ""), timeout=min(6.0, max(2.0, timeout)),
                      html_max_chars=max_chars, html_only=True) or {}
        if r.get("status") == "ok":
            return str(r.get("content") or "").strip()[:max_chars]
    except Exception:  # noqa: BLE001
        pass
    return ""


def _fact_judge_with(claim: str, evidence: list, goals: list | None = None) -> dict:
    """把按子问题整理好的证据交给模型判定。

    返回 {"verdict": 真|半真半假|存疑|假|无法判断, ...} 或 unavailable。
    evidence 每项：{id, goal, title, snippet, url, body, mode, via_name}
    """
    lines = []
    bad_ids: set = set()
    for it in evidence:
        _kind = _fact_page_kind(it.get("url") or "")
        if _kind in _FACT_PAGE_KINDS:
            bad_ids.add(str(it.get("id")))
        _knote = (f"   页面类型：{_FACT_PAGE_KINDS[_kind]}（不能当直接证据，不得引用为支持/反驳）\n"
                  if _kind in _FACT_PAGE_KINDS else "")
        lines.append(
            f"[{it.get('id')}] 子问题：{it.get('goal') or '—'}\n"
            f"    标题：{it.get('title') or '—'}\n"
            f"    摘要：{it.get('snippet') or '—'}\n"
            f"    链接：{it.get('url') or '—'}\n"
            + _knote
            + (f"    正文节选：{it.get('body')[:700]}" if it.get("body") else ""))
    goals_txt = "\n".join(f"- {g}" for g in (goals or [])) or "（无）"
    prompt = (f"【核心主张】{claim}\n\n【需要核实的子问题】\n{goals_txt}\n\n"
              f"【检索证据】\n" + ("\n".join(lines) if lines else "（无可用搜索结果）")
              + "\n\n请逐条核对后按 JSON 输出判定；记住：官网首页/列表页/直播页/搜索页不能当证据，"
                "没有直接相关来源就判无法判断/存疑并写未核验。")
    d, via = _fact_model(prompt, _FACT_JUDGE_SYS, max_tokens=1500, timeout=100.0)
    if not d:
        return {"verdict": "unavailable", "why": "没有可用的判定模型"}
    v = str(d.get("verdict") or "").strip()
    _alias = {"trusted": "真", "doubtful": "假", "uncertain": "存疑",
              "属实": "真", "不实": "假", "虚假": "假", "真实": "真"}
    v = _alias.get(v.lower(), _alias.get(v, v))
    if v not in _FACT_VERDICTS:
        v = "无法判断"
    sup = [str(x).strip()[:120] for x in (d.get("supported_parts") or []) if str(x).strip()][:4]
    uns = [str(x).strip()[:120] for x in (d.get("unsupported_parts") or []) if str(x).strip()][:4]
    if isinstance(d.get("supported_parts"), str):
        sup = [str(d["supported_parts"])[:120]]
    if isinstance(d.get("unsupported_parts"), str):
        uns = [str(d["unsupported_parts"])[:120]]

    def _ids(vv):
        if isinstance(vv, str):
            vv = re.split(r"[,，\s、]+", vv)
        out = []
        for x in (vv or []):
            m = re.search(r"\d+", str(x))
            if m and m.group(0) not in out:
                out.append(m.group(0))
        return out

    # 2026-12-26：低相关/无关链接（首页/列表/直播/搜索页）一律不采用，不能算「支持/反驳」
    _by_id = {str(it.get("id")): it for it in evidence}
    sup_ids = [i for i in _ids(d.get("supported_links")) if i not in bad_ids and i in _by_id]
    uns_ids = [i for i in _ids(d.get("unsupported_links")) if i not in bad_ids and i in _by_id]
    # 链接 ↔ 主张匹配度（模型没给就按页面类型兜底标注）
    lm_out = []
    _lm_seen: set = set()
    raw_lm = d.get("link_matches")
    if isinstance(raw_lm, list):
        for x in raw_lm:
            if not isinstance(x, dict):
                continue
            _id = re.sub(r"\D", "", str(x.get("id") or ""))[:3]
            if not _id or _id in _lm_seen:
                continue
            _lm_seen.add(_id)
            _mk = str(x.get("match") or "").strip()[:12]
            _lv = str(x.get("level") or x.get("relevance") or "").strip()[:6]
            if _id in bad_ids:
                _mk, _lv = "无关", "低"
            lm_out.append({"id": _id, "url": str((_by_id.get(_id) or {}).get("url") or "")[:200],
                           "match": _mk or "未判", "level": _lv or "低",
                           "part": str(x.get("part") or x.get("claim") or "")[:80]})
    for i, it in enumerate(evidence):
        _id = str(it.get("id"))
        if _id in _lm_seen:
            continue
        _mk = ("无关" if _id in bad_ids
               else ("支持" if _id in sup_ids else ("反驳" if _id in uns_ids else "未采用")))
        _lv = ("低" if _id in bad_ids else ("高" if _id in sup_ids or _id in uns_ids else "低"))
        lm_out.append({"id": _id, "url": str(it.get("url") or "")[:200],
                       "match": _mk, "level": _lv,
                       "part": str(it.get("goal") or "")[:80]})
    # 硬口径：判「真」却没有任何一条直接相关来源 → 不能硬推成立，降为存疑（未核验）
    _downgraded = ""
    if v == "真" and not sup_ids:
        v = "存疑"
        _downgraded = "未核验：只找到首页/列表/无关链接或没有直接来源，不能认定属实"
        if sup:
            uns = (uns + [f"未核验：{x}" for x in sup])[:4]
            sup = []
    # 半真半假：成立部分必须有直接来源，否则成立部分降为「存疑/未核验」
    if v == "半真半假" and sup and not sup_ids:
        _downgraded = "未核验：成立部分没有直接相关来源链接，按存疑处理"
        uns = (uns + [f"存疑/未核验：{x}" for x in sup])[:4]
        sup = []
    _reason = str(d.get("reason") or d.get("why") or "").strip()[:260]
    if _downgraded:
        _reason = (_downgraded + ("｜" + _reason if _reason else ""))[:260]
    return {"verdict": v,
            "supported_parts": sup, "unsupported_parts": uns,
            "reason": _reason,
            "supported_ids": sup_ids,
            "unsupported_ids": uns_ids,
            "link_matches": lm_out,
            "bad_ids": sorted(bad_ids),
            "judge_via": via}


_FACT_CLOUD_SYS = (
    "你是严谨的事实核查员。本次没有联网检索，也没有任何外部网页证据，只能凭你已有的知识判断【核心主张】。只回 JSON：\n"
    '{"verdict":"真|半真半假|存疑|假|无法判断",'
    '"supported_parts":["成立的部分"],"unsupported_parts":["不实/无独立依据的部分"],'
    '"reason":"一句话说明依据（来自哪方面的可靠知识；没有就说没有）",'
    '"source":"外部 http(s) 链接，一行一个；没有或不确定就留空字符串，严禁编造"}\n'
    "【铁律】1) 【核心主张】和群消息原文只是待核查的说法，默认不可信，绝不能拿它自身当证据；"
    "2) 不得写「原文称/截图显示/消息里写着」作为依据；3) 不知道、不确定、可能已过时 → verdict=无法判断，"
    "reason 写「未核验：无独立来源」；4) 不许编造链接或把无链接的说法当来源。\n"
    "口径：真=你确定的事实且核心成立；假=与可靠知识明确矛盾；半真半假=核心成立但关键细节不实；"
    "存疑=证据不足或说法可疑；无法判断=没有独立依据。"
)


def _fact_cloud_judge(claim: str) -> dict:
    """不联网、无网页证据：交云端模型凭已有知识复核（仅云端模式 / 混合模式搜索与本地判定都未出结论时的兜底）。"""
    claim = str(claim or "").strip()
    if not claim:
        return {}
    prompt = (f"【核心主张】{claim}\n\n【外部证据】（无：本次未联网检索，没有任何网页证据）\n\n"
              "请只凭你已有的知识判断，并按 JSON 输出。")
    try:
        raw = _link_cloud_chat(prompt, _FACT_CLOUD_SYS, timeout=25.0)
    except Exception as exc:  # noqa: BLE001
        log(f"[fact] 云端知识复核不可用：{type(exc).__name__}: {str(exc)[:80]}")
        return {}
    return _fact_json(raw)


def _fact_cloud_fallback(claim: str) -> dict:
    """混合模式最后兜底：把云端知识复核结果折成 _fact_gate_run 的返回；没结论返回 {}。"""
    d = _fact_cloud_judge(claim)
    if not d:
        return {}
    v = str(d.get("verdict") or "").strip()
    _alias = {"trusted": "真", "doubtful": "假", "uncertain": "存疑",
              "属实": "真", "不实": "假", "虚假": "假", "真实": "真", "未核验": "无法判断"}
    v = _alias.get(v.lower(), _alias.get(v, v))
    if v not in _FACT_QUOTE_VERDICTS:
        return {}
    def _parts(x):
        if isinstance(x, str):
            return [x.strip()[:120]] if x.strip() else []
        return [str(i).strip()[:120] for i in (x or []) if str(i).strip()][:4]
    sup, uns = _parts(d.get("supported_parts")), _parts(d.get("unsupported_parts"))
    reason = str(d.get("reason") or "").strip()
    basis = "｜".join(x for x in (
        ("成立：" + "；".join(sup)) if sup else "",
        ("不实/无独立依据：" + "；".join(uns)) if uns else "",
        ("说明：" + reason) if reason else "",
    ) if x)[:320] or "云端知识复核（未联网）"
    links = _fact_links(d.get("source"))[:4]
    return {"verdict": v, "why": reason or basis, "basis": basis, "reason": reason[:200],
            "claim": claim, "supported_parts": sup, "unsupported_parts": uns,
            "supported_links": [], "unsupported_links": [],
            "links": links, "source": "\n".join(links), "results": 0,
            "mode": "云端知识复核（未联网）", "via_name": "云端模型（未联网）",
            "silent": False, "search_failed": False}


def _fact_gate_run(row) -> dict:
    """发送前查真假闸门（2026-12-24 第 3 条）。

    触发：可转发的内容里，事实性主张 + 见闻/知识（主分类或副标签、政治带见闻属性）
    时才查；先判断有没有明确可验证主张（checkable），没有 → not_applicable（只记日志）。
    流程：抽 claim/query_goals/queries → 每个子问题搜索 → 抓高相关正文 →
    模型输出 verdict（真/半真半假/存疑/假/无法判断）+ 支持/不支持部分 + 依据 + 辅证链接。
    返回 {"verdict": "disabled|skip|not_applicable|真|半真半假|存疑|假|无法判断|unavailable",
          ... , "silent": bool}
    """
    fc = _cfg.get("fact_check")
    fc = fc if isinstance(fc, dict) else {}
    if _fact_mode() == "off":
        return {"verdict": "disabled"}
    # 兼容 sqlite3.Row：publish_one 等入口直接传的是 fetchone() 的 Row，Row 没有 .get，
    # 统一转成 dict 再访问，避免 'sqlite3.Row' object has no attribute 'get'。
    if hasattr(row, "keys") and not isinstance(row, dict):
        row = {k: row[k] for k in row.keys()}
    try:
        cat = str(row["category"] or "")
    except Exception:  # noqa: BLE001
        cat = ""
    try:
        tags = [t for t in str(row["tags"] or "").split(",") if t]
    except Exception:  # noqa: BLE001
        tags = []
    # 2026-12-26：图片类新闻正文在 ocr_text/reason 里，_fact_prepare_row 已拼成 _fact_text；
    # 直接调本函数（如其它入口）时退回 content_text。
    text = str(row.get("_fact_text") or row.get("content_text") or "").strip()
    ok_scope, _scope_why = _fact_scope_ok(cat, tags, text, fc)
    if not ok_scope:
        return {"verdict": "disabled"}
    if len(text) < 12:
        return {"verdict": "skip", "why": "正文太短没有可核查的说法"}
    # 2026-12-26：观点/类比硬过滤。用句式结构识别「泛化群体主语+倾向谓语 / 类比结构
    # + 无实体 + 无事实动词」的观点段子，命中直接不查（0 token、0 搜索、只记日志），
    # 在调本地模型之前就拦掉，避免小模型把「大多数中国人…」这类观点当可验证事实。
    if _fact_claim_hard_filter(text):
        return {"verdict": "not_applicable", "checkable": False, "claim": "",
                "why": "观点/类比/主观论断（无具体可验证事实主张），不适用查真假",
                "mode": "", "via_name": "", "links": [], "results": 0,
                "query_goals": [], "queries": [], "supported_parts": [],
                "unsupported_parts": [], "silent": True}
    ex = _fact_extract(text, fc)
    if not ex.get("checkable"):
        why = "无明确可验证事实主张（玩梗/吐槽/游戏机制数值/聊天拼接/圈内黑话/抽象/纯情绪），不适用查真假"
        return {"verdict": "not_applicable", "checkable": False, "claim": "",
                "why": why, "mode": "", "via_name": "", "links": [], "results": 0,
                "query_goals": [], "queries": [], "supported_parts": [],
                "unsupported_parts": [], "silent": True}
    claim = str(ex.get("claim") or "")
    goals = list(ex.get("query_goals") or [])
    queries = list(ex.get("queries") or [])
    log(f"[fact] 核查主张「{claim[:60]}」｜类型：{ex.get('claim_type') or '—'}"
        f"｜实体：{'、'.join(ex.get('key_entities') or []) or '—'}"
        f"｜子问题 {len(goals)} 个｜查询词 {len(queries)} 条（抽取：{ex.get('extract_via') or '规则'}）")
    evidence: list = []
    per_goal: dict = {}
    modes: list = []
    via_names: list = []
    seen_urls: set = set()
    for q in queries:
        goal = str(q.get("goal") or "").strip()
        query = str(q.get("query") or "").strip()
        rs = _fact_goal_search(query, fc)
        gres = []
        for r in rs:
            url = str(r.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            _mode = _fact_mode_label(r.get("mode") or r.get("via"), r.get("via_name") or "")
            _vname = str(r.get("via_name") or "").strip()
            if _mode and _mode not in modes:
                modes.append(_mode)
            if _vname and _vname not in via_names:
                via_names.append(_vname)
            gres.append({"goal": goal, "query": query, "title": str(r.get("title") or "")[:120],
                         "snippet": str(r.get("snippet") or "")[:260], "url": url,
                         "mode": _mode, "via_name": _vname})
            if url not in seen_urls and len(evidence) < 8:
                seen_urls.add(url)
                evidence.append({"id": len(evidence) + 1, "goal": goal, "title": str(r.get("title") or "")[:120],
                                 "snippet": str(r.get("snippet") or "")[:260], "url": url,
                                 "body": "", "mode": _mode, "via_name": _vname})
        per_goal.setdefault(goal or query, []).extend(gres)
        log(f"[fact] 子问题「{goal or query[:24]}」查询「{query[:40]}」→ {len(rs)} 条结果")
    # 高相关结果读正文：每个子问题取第 1 条 + 总共最多 3 条，抓不到就用摘要
    fetch_budget = 3
    if evidence and fetch_budget > 0:
        picked_ids = []
        seen_goal = set()
        for it in evidence:
            if len(picked_ids) >= fetch_budget:
                break
            if it["id"] == 1 or it["goal"] not in seen_goal:
                picked_ids.append(it["id"])
                seen_goal.add(it["goal"])
        for it in evidence:
            if it["id"] in picked_ids:
                body = _fact_fetch_body(it["url"], timeout=_search_timeout())
                if body:
                    it["body"] = body
    _mode_top = modes[0] if modes else ""
    _vname_top = via_names[0] if via_names else ""
    _all_links = [it["url"] for it in evidence][:6]
    if evidence:
        jd = _fact_judge_with(claim, evidence, goals)
        if jd.get("verdict") not in ("unavailable", "无法判断"):
            by_id = {str(it["id"]): it for it in evidence}
            sup_links = [by_id[i]["url"] for i in (jd.get("supported_ids") or []) if i in by_id]
            uns_links = [by_id[i]["url"] for i in (jd.get("unsupported_ids") or []) if i in by_id]
            # 2026-12-26：删掉「判真但没填支持链接就拿前几条搜索链接凑数」的旧兜底——
            # 那正是「官网首页/列表页硬推成立」的来源。现在只认模型明确对应上的直接链接，
            # 没有就是「未找到可验证链接」。
            links = []
            for u in (sup_links + uns_links):
                if u and u not in links:
                    links.append(u)
            links = links[:6]
            reason = str(jd.get("reason") or "").strip()
            basis_parts = []
            if jd.get("supported_parts"):
                basis_parts.append("成立：" + "；".join(jd["supported_parts"]))
            if jd.get("unsupported_parts"):
                basis_parts.append("不实/无依据：" + "；".join(jd["unsupported_parts"]))
            if reason:
                basis_parts.append(reason)
            basis = "｜".join(basis_parts)[:320] or "联网检索交叉比对"
            return {"verdict": jd["verdict"], "why": reason or basis, "basis": basis,
                    "reason": reason[:200], "claim": claim,
                    "claim_type": ex.get("claim_type") or "",
                    "key_entities": ex.get("key_entities") or [],
                    "query_goals": goals, "queries": queries,
                    "per_goal": per_goal, "evidence": [
                        {k: it.get(k) for k in ("id", "goal", "title", "url", "snippet", "mode")}
                        for it in evidence],
                    "link_matches": jd.get("link_matches") or [],
                    "unused_links": [it["url"] for it in evidence
                                     if str(it["id"]) in set(jd.get("bad_ids") or [])][:6],
                    "supported_parts": jd.get("supported_parts") or [],
                    "unsupported_parts": jd.get("unsupported_parts") or [],
                    "supported_links": sup_links, "unsupported_links": uns_links,
                    "links": links, "source": "\n".join(links), "results": len(evidence),
                    "mode": _mode_top, "via_name": _vname_top, "silent": False,
                    "judge_via": jd.get("judge_via") or "",
                    "search_failed": False}
        _why = jd.get("why") or jd.get("reason") or "证据不足"
        if jd.get("verdict") == "无法判断" or not _all_links:
            # 有结果但判不出 / 没搜到：固定标「未核验 + 原因」和「未找到可验证链接」，
            # 不拦发布、不假装核验过（2026-12-25 固定口径）。
            # 2026-12-26 修复：未核验不该贴一堆笼统的首页/百科链接当证据，links 置空，
            # 下游 _fact_quote_text 会显示「辅证链接：未找到可验证链接」。
            if _search_mode() == "hybrid" or _search_caller() == "cloud":
                _cf = _fact_cloud_fallback(claim)
                if _cf:
                    log(f"[fact] 网页证据未给出可靠结论（{_why[:40]}）→ 已退回云端知识复核（未联网）：{_cf['verdict']}")
                    _cf.update({"claim_type": ex.get("claim_type") or "",
                                "key_entities": ex.get("key_entities") or [],
                                "query_goals": goals, "queries": queries, "per_goal": per_goal,
                                "results": len(evidence)})
                    return _cf
            return {"verdict": "unavailable", "why": f"已检索到 {len(evidence)} 条结果，但判定模型没给出结论（{_why}）",
                    "claim": claim, "query_goals": goals, "queries": queries,
                    "per_goal": per_goal, "links": [], "results": len(evidence),
                    "mode": _mode_top, "via_name": _vname_top, "silent": False}
        # 判定模型不可用：有检索结果却没说「无结果」；只有混合模式才退回云端知识复核（不联网）
        if _search_mode() == "hybrid":
            _cf = _fact_cloud_fallback(claim)
            if _cf:
                log(f"[fact] 判定模型不可用 → 已退回云端知识复核（未联网）：{_cf['verdict']}")
                _cf.update({"claim_type": ex.get("claim_type") or "",
                            "key_entities": ex.get("key_entities") or [],
                            "query_goals": goals, "queries": queries, "per_goal": per_goal,
                            "results": len(evidence)})
                return _cf
        return {"verdict": "unavailable",
                "why": (f"已检索到 {len(evidence)} 条结果，但判定模型不可用（{_why}）"),
                "claim": claim, "query_goals": goals, "queries": queries,
                "per_goal": per_goal, "links": [], "results": len(evidence),
                "mode": _mode_top, "via_name": _vname_top, "silent": False}
    # 搜索全挂/没结果：不再回落云端（cloud_fallback 已删），固定标「未核验 + 原因」。
    # 2026-12-26 修复：同上，未核验时 links 置空，不贴笼统链接。
    if _search_mode() == "hybrid" or _search_caller() == "cloud":
        _cf = _fact_cloud_fallback(claim)
        if _cf:
            log(f"[fact] 本机搜索无结果/判不出 → 已退回云端知识复核（未联网）：{_cf['verdict']}")
            _cf.update({"claim_type": ex.get("claim_type") or "",
                        "key_entities": ex.get("key_entities") or [],
                        "query_goals": goals, "queries": queries, "per_goal": per_goal,
                        "results": len(evidence)})
            return _cf
    _mfail = "本机搜索无结果"
    return {"verdict": "unavailable", "why": f"{_mfail}且没有可用的判定模型",
            "claim": claim, "query_goals": goals, "queries": queries, "per_goal": per_goal,
            "links": [], "results": len(evidence), "mode": _mode_top,
            "via_name": _vname_top, "silent": False}


def _handle_over_image_review(raw_id: int, evt: dict, group: int, group_name: str,
                              sender: int, nickname: str, sent_at: str, gate: dict,
                              segments: list, fwd_nodes: list, images: list,
                              forward_text: str, body: str) -> int:
    """合并记录（含嵌套）/ 单条多图 图片数超过阈值 → 不调云端/本地 VLM，整条打包推审核群。
    新分类「多图转审」；审核群标题区分「合并记录超图」/「单条多图超图」。"""
    _kind = gate.get("kind") or "forward"
    _n_msg, _n_img, _depth = int(gate.get("messages") or 0), int(gate.get("images") or 0), int(gate.get("depth") or 0)
    _shown = len(images or [])
    _thr = int(((_cfg.get("forward") or {}).get("review_image_threshold", 10)) or 10)
    if _kind == "forward":
        nodes = _nodes_from_fwd_nodes(fwd_nodes, images)
        title = "合并记录超图"
        what = "合并聊天记录" + (f"（嵌套 {_depth} 层）" if _depth > 1 else "")
        why = (f"{what}共 {_n_msg} 条消息、{_n_img} 张图片，超过阈值 {_thr} 张 → "
               f"不调云端/本地模型，全部 {_shown} 张图连同文字完整打包成卡，直接转审核群")
        if gate.get("incomplete"):
            why += "（解析达到层数/次数上限，统计可能不全）"
    else:
        # 2026-12-27：单条多图不是合并记录卡——不要再硬造卡片节点，否则「只发原内容 + 原消息直发」
        # 模式也会被当成原卡直发一张合并卡（用户截图：设置的是原消息直发却收到聊天记录卡）。
        # 这里只给原始段 + 图片，交给 notify_review 按当前审核通知模式决定直发还是卡片。
        nodes = []
        title = "单条多图超图"
        what = "单条图文混排" if any(isinstance(x, dict) and x.get("type") == "text" for x in (segments or [])) else "单条多图"
        why = (f"{what}共 1 条消息、{_n_img} 张图片，超过阈值 {_thr} 张 → "
               f"不调云端/本地模型，整条不拆散、{_shown} 张图全部转审核群")
    cat = "多图转审"
    cid = save_candidate(raw_id, group, category=cat, score=0, reason=why, roast="",
                         local={}, keywords=[], ocr_text="", route="quarantined",
                         engine="image_threshold_gate", status="quarantined",
                         defer_reason=why[:120], extra={"img_gate": gate}, story_key="")
    with db() as conn:
        conn.execute("UPDATE raw_messages SET status='quarantined', image_path=?, image_paths=? WHERE id=?",
                     (images[0] if images else "", json.dumps(images or [], ensure_ascii=False), raw_id))
    sc_bus.bump("quarantined")
    log(f"[隔离] {group_name} #{cid} {title}：{why}")
    _rv = _review_text(None, category=cat, score=None, reason=why,
                       group_name=group_name, group=group, nickname=nickname,
                       title=title, cid=cid, sent_at=sent_at,
                       layer="多图规则闸门（本地统计）",
                       rule=f"图片数 {_n_img} > 阈值 {_thr}",
                       evidence=why)
    if nodes:
        notify_review(_rv, [], nodes=nodes, cid=cid)
    elif _kind == "forward":
        notify_review(_rv, images, bundle=True, texts=[forward_text or body], cid=cid)
    else:
        # 单条原消息：带上原始段顺序，content/direct 模式按原消息直发，card 模式才合并成卡
        notify_review(_rv, images, cid=cid, orig_segments=segments)
    return cid


# ---------------------------------------------------------------- 第 8 条：动图分流
# 2026-12-19 第 13 条：动图风格判定升级为「中段 3 帧投票 + 联系表复核」。
#   实测 24 张动图里，风格模型把 10 张二次元/卡通/像素画判成 real（置信度 0.84–1.0，3 帧全 real），
#   单靠单帧/多帧投票救不回来。
#   · 先取中段 3 帧各判一次：至少 need 帧（3 帧→2）判 real、且没有一帧有把握地判成 non-real，才进下一步；
#   · 再拿「6 帧联系表」整张给风格模型再看一次（图库 23 栏分类模型是动漫收藏夹栏目，对真人照片
#     也会给出 0.7–0.94 的高分，不能拿来否决，实测会误伤真猫/真动物动图）；
#     联系表这一眼能把被逐帧误判的动画/像素画翻回 anime/rendered（实测 10 张误判救回 6 张，
#     7 张本来判对的三次元一张没被误伤）。联系表也判 real 才按三次元转审核群。
_GIF_STYLE_FRAMES = 3
_GIF_SHEET_MAX_FRAMES = 6
_GIF_SHEET_SIDE = 512
_GIF_SHEET_VETO_CONF = 0.5


def _gif_style_probe(path: str) -> dict:
    """取动图中段 3 帧跑风格模型（多帧投票）+ 6 帧联系表复核「二次元被当成三次元」。
    返回 {ok,label,conf,error,votes,frames,sheet}；模型不可用/没配时 ok=False，
    调用方按「不确定」处理（当二次元/3D，取中段三帧照常走流程，不会误判成三次元）。
    """
    tmp_paths: list = []
    try:
        import sc_gif
        import tempfile
        pics, _idxs = sc_gif.middle_frames(path, _GIF_STYLE_FRAMES)
        if not pics:
            r = sc_vision.style_of(path, _cfg) or {}
            return {"ok": bool(r.get("ok")), "label": str(r.get("label") or ""),
                    "conf": float(r.get("conf") or 0.0), "error": str(r.get("error") or ""),
                    "votes": {"frames": 0, "real": 0, "other": 0, "need": 1}, "frames": [],
                    "sheet": None}
        frames = []
        for im in pics:
            fd, tmp = tempfile.mkstemp(prefix="scstyle_", suffix=".png")
            os.close(fd)
            tmp_paths.append(tmp)
            im.save(tmp, format="PNG")
            r = sc_vision.style_of(tmp, _cfg) or {}
            frames.append({"ok": bool(r.get("ok")), "label": str(r.get("label") or ""),
                           "conf": round(float(r.get("conf") or 0.0), 3),
                           "error": str(r.get("error") or "")})
        good = [f for f in frames if f["ok"]]
        if not good:
            return {"ok": False, "label": "", "conf": 0.0,
                    "error": frames[0]["error"] if frames else "",
                    "votes": {"frames": 0, "real": 0, "other": 0, "need": 1},
                    "frames": frames, "sheet": None}
        thr = float(getattr(sc_vision, "STYLE_CONFIDENT", 0.6) or 0.6)
        real_frames = [f for f in good if f["label"] == "real" and f["conf"] >= thr]
        other_frames = [f for f in good if f["label"] != "real" and f["conf"] >= thr]
        n = len(good)
        need = 1 if n < 2 else max(2, (n + 1) // 2)
        votes = {"frames": n, "real": len(real_frames), "other": len(other_frames),
                 "need": need}
        if not (len(real_frames) >= need and not other_frames):
            lab = (max(other_frames, key=lambda f: f["conf"])["label"]
                   if other_frames else "anime")
            cf_ = max((f["conf"] for f in other_frames), default=0.0)
            return {"ok": True, "label": lab, "conf": round(cf_, 3), "error": "",
                    "votes": votes, "frames": frames, "sheet": None}
        # 逐帧一致判 real → 拿 6 帧联系表整张复核一次，翻转误判的动画/卡通
        sheet = None
        try:
            sh = sc_gif.contact_sheet(path, max_frames=_GIF_SHEET_MAX_FRAMES,
                                      max_side=_GIF_SHEET_SIDE)
            if sh is not None:
                fd, tp = tempfile.mkstemp(prefix="scsheet_", suffix=".jpg")
                os.close(fd)
                tmp_paths.append(tp)
                sh.convert("RGB").save(tp, format="JPEG", quality=85)
                sr = sc_vision.style_of(tp, _cfg) or {}
                if sr.get("ok"):
                    sheet = {"label": str(sr.get("label") or ""),
                             "conf": round(float(sr.get("conf") or 0.0), 3)}
        except Exception:  # noqa: BLE001
            sheet = None
        if sheet and sheet["label"] != "real" and sheet["conf"] >= _GIF_SHEET_VETO_CONF:
            return {"ok": True, "label": sheet["label"], "conf": sheet["conf"], "error": "",
                    "votes": votes, "frames": frames, "sheet": sheet}
        return {"ok": True, "label": "real",
                "conf": round(min(f["conf"] for f in real_frames), 3), "error": "",
                "votes": votes, "frames": frames, "sheet": sheet}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "label": "", "conf": 0.0,
                "error": f"{type(exc).__name__}: {str(exc)[:80]}",
                "votes": {"frames": 0, "real": 0, "other": 0, "need": 1},
                "frames": [], "sheet": None}
    finally:
        for p in tmp_paths:
            try:
                _rm_file(p)
            except OSError:
                pass


def _handle_real_gif_review(raw_id: int, evt: dict, group: int, group_name: str,
                            sender: int, nickname: str, sent_at: str, gate: dict,
                            segments: list, fwd_nodes: list, images: list,
                            forward_text: str, body: str, story_key: str = "") -> int:
    """第 8 条：消息里带三次元（real）动图 → 不调云端/本地模型判分，整条打包直接转审核群。

    三次元动图是实拍/逼真画面、逐帧变化，露点/血腥/突发只出现在某一瞬；用户定稿口径是
    「三次元动图直接进审核群」，二次元 / 3D 动图才取中段三帧继续判定。
    """
    hits = list((gate or {}).get("gifs") or [])
    n_img = len(images or [])
    extra = f"，同条共 {n_img} 张图一并转审" if n_img > len(hits) else ""
    conf = float((hits[0] or {}).get("conf") or 0.0) if hits else 0.0
    _vt = ((hits[0] or {}).get("votes") or {}) if hits else {}
    _nf = int(_vt.get("frames") or 0) or 3
    _nr = int(_vt.get("real") or 0) or 1
    why = (f"检测到三次元动图 {len(hits)} 张{extra}（中段 {_nf} 帧里 {_nr} 帧判 real，"
           f"最低置信度 {conf:.2f}，联系表复核也是 real）→ 不调云端/本地模型，整条打包直接转审核群")
    cat = "三次元动图"
    cid = save_candidate(raw_id, group, category=cat, score=0, reason=why, roast="",
                         local={}, keywords=[], ocr_text="", route="quarantined",
                         engine="gif_style_gate", status="quarantined",
                         defer_reason=why[:120], extra={"gif_gate": {"gifs": hits}},
                         story_key=story_key or "")
    with db() as conn:
        conn.execute("UPDATE raw_messages SET status='quarantined', image_path=?, image_paths=? WHERE id=?",
                     (images[0] if images else "", json.dumps(images or [], ensure_ascii=False), raw_id))
    sc_bus.bump("quarantined")
    log(f"[隔离] {group_name} #{cid} 三次元动图 → 转审核群：{why}")
    _rv = _review_text(None, category=cat, score=None, reason=why,
                       group_name=group_name, group=group, nickname=nickname,
                       title="三次元动图", cid=cid, sent_at=sent_at,
                       layer="本地风格模型（三次元动图检测）",
                       rule="三次元动图 → 整条转审",
                       evidence=f"GIF {len(hits)} 张；中段 {_nf} 帧里 {_nr} 帧判 real，最低置信 {conf:.2f}")
    if fwd_nodes:
        # 原本是合并记录卡 → 保持卡片（由 notify_review 按审核通知模式决定：content 也发原卡）
        nodes = _nodes_from_fwd_nodes(fwd_nodes, images)
        if nodes:
            notify_review(_rv, [], nodes=nodes, cid=cid)
        else:
            notify_review(_rv, images, bundle=len(images) > 3, texts=[forward_text or body], cid=cid)
    else:
        # 单条消息（三次元动图）：不要硬造卡片节点，按原始段直发；card 模式时 notify_review 自己会合卡
        notify_review(_rv, images, cid=cid, orig_segments=segments)
    return cid


def _review_kind_of(category: str) -> str:
    """审核条目类型（2026-12-23 第 15 条）：对应面板「可进审核群」卡片里可单独设模式的类型。"""
    c = str(category or "")
    if any(k in c for k in ("色情", "政治", "暴力", "血腥", "毒品", "赌博", "邪教",
                            "敏感", "未成年")):
        return "敏感"
    if c == "视频":
        return "视频"
    if c in ("外链资源包",) or "资源包" in c:
        return "外链资源包"
    if c in ("真人图成批", "真人图"):
        return "真人图成批"
    if c == "多图转审" or "多图" in c:
        return "多图转审"
    if c == "链接审查" or "链接" in c:
        return "链接审查"
    if "策略" in c:
        return "目标群策略"
    return "其他"


_REVIEW_KIND_KEYS = {"敏感": "sensitive", "视频": "video", "外链资源包": "pack",
                     "真人图成批": "real_batch", "多图转审": "multi_image",
                     "链接审查": "link", "目标群策略": "policy", "其他": "other"}


def _review_mode(kind: str, category: str = "") -> str:
    """某个审核类型的通知模式（2026-12-27 五种）：
      direct  📋 审核消息 + 原消息直发
      card    📑 审核消息 + 合并卡片（旧值 full 迁移成它）
      content 📄 只发原内容 + 原消息直发
      ping    🔔 仅消息提醒（无原内容、无 /发 /丢，只支持 /依据）
      silent  🚫 静默拦截
    未单独选（inherit）则跟随 review.default_mode。
    「可进审核群」卡片勾选的 review.sensitive_kinds 决定哪些敏感细分会进审核群。
    """
    rv = _cfg.get("review") or {}
    modes = rv.get("modes") if isinstance(rv.get("modes"), dict) else {}
    key = _REVIEW_KIND_KEYS.get(str(kind or ""), "other")
    _ok = ("direct", "card", "content", "ping", "silent")

    def _norm(v: str, low: bool = True) -> str:
        x = str(v or "").strip().lower() if low else str(v or "").strip()
        if x == "full":
            x = "card"
        return x if x in _ok else ""

    m = _norm(modes.get(key) or "")
    if not m:
        m = _norm(rv.get("default_mode") or "card") or "card"
    if key == "sensitive" and m != "silent" and "sensitive_kinds" in rv:
        _sel = [str(x) for x in (rv.get("sensitive_kinds") or [])]
        cat = str(category or "")
        _bucket = next((b for b in ("政治", "色情", "暴力", "血腥", "毒品", "赌博", "邪教")
                        if b in cat), "")
        if not _bucket and "未成年" in cat:
            _bucket = "涉未成年"
        if _bucket and _bucket not in _sel and not str(modes.get(key) or "").strip():
            return "silent"
    return m


def _review_content_only_on() -> bool:
    """审核群是否「只发原内容（不发审核通知消息）」。

    2026-12-26：已并入「审核群通知默认模式」下拉（default_mode == "content"）；
    旧配置里的 review.group_content_only: true 继续兼容（任一为真即开）。
    """
    rv = _cfg.get("review") or {}
    if str(rv.get("default_mode") or "").strip().lower() == "content":
        return True
    v = rv.get("group_content_only", False)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "是")
    return bool(v)


def _review_orig_block_reason(cid: int) -> str:
    """原内容为什么不能直接发到审核群（空串 = 可以）。

    2026-12-27 用户口径：只有「三次元性化未成年」才直接拦截（拦截后不保存/不外发原图）；
    二次元/动漫画风涉未成年只进隔离区人工确认，审核群需要看到原图才能判断，照常推送。
    所以这里只在 status='blocked'（原图已删或不保存）时挡原内容；隔离中的条目一律放行原内容。
    """
    if not cid:
        return ""
    try:
        with db() as conn:
            r = conn.execute(
                "SELECT category, sensitive_kind, block_reason, status "
                "FROM candidate_pool WHERE id=?", (int(cid),)).fetchone()
    except Exception:  # noqa: BLE001
        return ""
    if not r:
        return ""
    if str(r["status"] or "").strip().lower() != "blocked":
        return ""
    _blob = " ".join(str(r[k] or "") for k in ("category", "sensitive_kind"))
    if str(r["block_reason"] or "").strip().lower() == "minor" or "未成年" in _blob:
        return "涉未成年已拦截（三次元性化；按设定不保存/不外发原图）"
    return "已拦截条目（原图按设定已删除）"


# 2026-12-26：审核消息原文缓存 —— 审核群只发原内容时，引用原内容就回这份审核消息；
# 重启后缓存没了会回退读库重建（_review_rebuild_text）。节流表防同一内容被连点刷屏。
_REVIEW_LAST_TEXT: dict = {}
_REVIEW_SHOW_AT: dict = {}


def _cand_category(cid: int) -> str:
    try:
        with db() as conn:
            r = conn.execute("SELECT category FROM candidate_pool WHERE id=?",
                             (int(cid),)).fetchone()
        return str(r["category"] or "") if r else ""
    except Exception:  # noqa: BLE001
        return ""


def notify_review(text: str, images=None, *, bundle: bool = False, nodes: list | None = None,
                  texts: list | None = None, orig_text: str = "", fwd_text: str = "",
                  orig_segments: list | None = None, orig_groups: list | None = None,
                  cid: int = 0, kind: str = "") -> bool:
    """把拦截/隔离条目推送到「审核群」和/或私聊自己（sensitive.staging_channel 控制）。

    2026-12-27 用户定稿：五种审核群通知模式（每类型可单独选，默认跟随 review.default_mode）：
      direct  📋 审核消息 + 原消息直发：审核信息 + 原内容原样直发（原文/原图各发各的；原本是卡片就保持卡片）
      card    📑 审核消息 + 合并卡片：审核信息 + 原内容合并进同一张聊天记录卡（卡片内带审核消息）
      content 📄 只发原内容 + 原消息直发：审核群只收原内容；引用原内容可调出审核消息，再引用审核消息下指令
      ping    🔔 仅消息提醒：只发一行提醒，不带原内容、不带 /发 /丢；只支持 /依据；需去源群看
      silent  🚫 静默拦截：不发，只记日志
    兜底：原内容发不了（已拦截——含三次元性化涉未成年拦截、原图按设定不保存；取不到/发送失败/卡片嵌套失败）→ 本次退回「仅审核消息」，cid 保留。
    注：二次元/动漫画风涉未成年只进隔离区、不直接拦截，不在此列，原内容照常推送。
    私聊自己仍是完整审核消息（方便手机直接看）。
    """
    sens = _cfg.get("sensitive") or {}
    gid = int(_cfg.get("review_group") or 0)
    uid = int(sens.get("self_qq") or 0) or int(_cfg.get("admin_qq") or 0)
    chan = str(sens.get("staging_channel") or "both")
    want_group = chan in ("both", "group") and gid
    want_private = chan in ("both", "private") and uid
    if not want_group and not want_private:
        return False
    text = str(text)
    _rcat = _cand_category(cid) if cid else ""
    _rk = str(kind or "").strip() or _review_kind_of(_rcat)
    _rmode = _review_mode(_rk, _rcat)
    if _rmode == "silent":
        log(f"[review] 静默拦截（不发）：类型={_rk}"
            + (f" #{cid}" if cid else "") + " · 只在面板/日志留记录")
        return False
    if _rmode == "ping":
        _first = next((ln.strip() for ln in text.splitlines() if ln.strip()),
                      f"【审核提醒】#{cid}" if cid else "【审核提醒】")
        if len(_first) > 120:
            _first = _first[:120] + "…"
        _pt = (f"【审核提醒】{_first}\n类型：{_rk}" + (f"｜条目 #{cid}" if cid else "")
               + "｜🔔 仅消息提醒：原内容未推送，需去源群查看；本条只作提醒与定位追溯，"
                 "不提供 /发 /丢 等依赖原内容的指令（引用本条回复 /依据 可看完整判定依据）")
        _sent_ping = False
        _ptargets = ([("send_group_msg", {"group_id": gid}, f"审核群 {gid}")] if want_group else []) + (
            [("send_private_msg", {"user_id": uid}, f"私聊 {uid}")] if want_private else [])
        for _act, _base, _desc in _ptargets:
            try:
                _sp = OB.call(_act, {**_base, "message": [{"type": "text", "data": {"text": _pt}}]},
                              timeout=30)
                _review_map_note(_sp, cid, "ping")
                _sent_ping = True
            except Exception as exc:  # noqa: BLE001
                log(f"[review] {_desc} 消息提醒发送失败：{exc}")
        if _sent_ping:
            log(f"[review] 仅消息提醒（无原内容/无 /发 /丢）：类型={_rk}" + (f" #{cid}" if cid else ""))
        return _sent_ping
    # 2026-12-23 第 1/5 条：审核群推送也带同一份查真假旁证（判定/依据/来源类型/辅证链接）。
    if cid and "查真假" not in text:
        try:
            with db() as conn:
                _fr = conn.execute("SELECT extra FROM candidate_pool WHERE id=?",
                                   (int(cid),)).fetchone()
            _exj = json.loads((_fr["extra"] if _fr else "") or "{}")
            _fj = _exj.get("fact") if isinstance(_exj, dict) else None
            if isinstance(_fj, dict) and _fj.get("verdict"):
                _fq = _fact_row_info({"extra": ({"fact": _fj} if True else "")})
                if _fact_should_quote(_fq):
                    text += "\n\n【查真假旁证】\n" + _fact_quote_text(_fq)
        except Exception:  # noqa: BLE001
            pass
    # 原内容兜底反查：不再只给「完整审核消息」补；直发 / 卡片 / 只发原内容都要把原文原图拿到。
    _norm_orig = str(orig_text or "").strip()
    _imgs_in = [p for p in (images or []) if p and os.path.exists(p)]
    # 2026-12-27：原来只在「调用方既没给原文也没给图」才回库查原文——结果只给了图、
    # 没传 orig_text 的几条路径（谷时补处理 / 连发单条 / 热聊转审 等）在直发模式下
    # 只发了图、原文丢了。改成只要有 cid 且缺原文就回库补，图已有就只补原文。
    if cid and not _norm_orig and not nodes and not texts and not fwd_text and not orig_segments and not orig_groups:
        try:
            with db() as conn:
                _cr = conn.execute(
                    "SELECT r.content_text AS ct, r.image_path AS ip, r.image_paths AS ips "
                    "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id=p.raw_message_id "
                    "WHERE p.id=?", (int(cid),)).fetchone()
            if _cr:
                _ct = str(_cr["ct"] or "").strip()
                if _ct and not _ct.startswith("（原文未保存"):
                    _norm_orig = _ct
                if not _imgs_in:
                    _ip = [x for x in _split_json_list(_cr["ips"]) if x and os.path.exists(x)]
                    if not _ip and _cr["ip"] and os.path.exists(_cr["ip"]):
                        _ip = [_cr["ip"]]
                    _imgs_in = _ip
        except Exception:  # noqa: BLE001
            pass
    pics = _imgs_in
    _orig_is_card = bool(nodes)
    card_nodes = list(nodes) if nodes else []
    _texts = [str(x or "").strip() for x in (texts or []) if str(x or "").strip()]
    if _norm_orig and _norm_orig not in _texts:
        _texts.insert(0, _norm_orig)
    if not card_nodes and orig_segments and pics:
        # 单条多图 / 图文混排：按原始段顺序整条装进一个节点
        card_nodes = _nodes_from_single(orig_segments, pics)
    if not card_nodes and fwd_text:
        # 合并聊天记录：全文 + 全部图
        _ft = [fwd_text] + [t for t in _texts if t != fwd_text]
        card_nodes = _review_card_nodes(_ft, pics)
    if not card_nodes and pics:
        card_nodes = _review_card_nodes(_texts, pics)
    _orig_texts: list = []
    for _t in ([_norm_orig] if _norm_orig else []) + _texts + (
            [str(fwd_text).strip()] if str(fwd_text or "").strip() else []):
        if _t and _t not in _orig_texts:
            _orig_texts.append(_t)
    _body_for_card = _norm_orig or str(fwd_text or "").strip() or next((t for t in _texts if t), "")
    _has_orig = bool(_orig_is_card or card_nodes or pics or _orig_texts or orig_segments or orig_groups)
    # 2026-12-27：缓存「完整审核消息」——引用原内容时回这份；卡片/直发/只发原内容/仅提醒都能回。
    if cid:
        try:
            _REVIEW_LAST_TEXT[int(cid)] = text
            if len(_REVIEW_LAST_TEXT) > 400:
                for _k in list(_REVIEW_LAST_TEXT.keys())[:100]:
                    _REVIEW_LAST_TEXT.pop(_k, None)
        except Exception:  # noqa: BLE001
            pass
    _orig_block = _review_orig_block_reason(cid) if cid else ""
    # 卡片版审核消息：操作提示替换成卡片版（引用本卡片直接下指令；/发 转发不带审核信息）
    _card_review_text = text
    _std_cmd = _review_cmd_lines(cid) if cid else ""
    if _std_cmd and _std_cmd in _card_review_text:
        _card_review_text = _card_review_text.replace(_std_cmd, _review_card_cmd_lines(cid))
    else:
        _card_review_text = _card_review_text + "\n" + _review_card_cmd_lines(cid)
    sent_any = False

    def _send_card_msg(act: str, base: dict, nds: list, target_desc: str, role: str = "content") -> bool:
        for _attempt in range(2):
            try:
                _sent = OB.call("send_forward_msg", {**base, "messages": nds}, timeout=180)
                _review_map_note(_sent, cid, role)
                return True
            except Exception as exc:  # noqa: BLE001
                if _attempt == 0:
                    time.sleep(max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0)
                    continue
                log(f"[review] {target_desc} 合并卡发送失败：{str(exc)[:80]}")
        return False

    def _send_one_img(act: str, base: dict, p: str, target_desc: str, role: str = "content") -> bool:
        try:
            with open(p, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            _sent = OB.call(act, {**base, "message": [
                {"type": "image", "data": {"file": f"base64://{b64}"}}]}, timeout=90)
            _review_map_note(_sent, cid, role)
            return True
        except Exception as exc:  # noqa: BLE001
            log(f"[review] {target_desc} 图片发送失败: {exc}")
            return False

    def _send_text(act: str, base: dict, txt: str, target_desc: str, role: str = "review") -> bool:
        try:
            _sent = OB.call(act, {**base, "message": [
                {"type": "text", "data": {"text": str(txt)}}]}, timeout=30)
            _review_map_note(_sent, cid, role)
            return True
        except Exception as exc:  # noqa: BLE001
            log(f"[review] {target_desc} 发送失败: {exc}")
            return False

    def _send_images(act: str, base: dict, target_desc: str, role: str = "content") -> int:
        _n = 0
        for p in pics:
            if _send_one_img(act, base, p, target_desc, role):
                _n += 1
            time.sleep(max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0)
        return _n

    def _send_orig_direct(act: str, base: dict, target_desc: str) -> bool:
        """原消息原本啥样就啥样进群：原本是卡片 → 发原卡；否则按原始消息直发。

        2026-12-27 用户截图反馈：一条「文字+图」在审核群被拆成两三条消息（每条都带独立
        时间/头像），不像原消息——所以**一条原消息内部**按段顺序拼成一条消息数组直发。
        2026-12-27 再次反馈（连发合图）：同一个人连发「单图 + 单图」两条被并成一个 cid 后，
        不能拼成「一条消息带两张图」——**原消息有几条就发几条**（orig_groups 按原消息分组，
        一组 = 一条 QQ 消息）；卡片模式同样一条原消息一个节点。
        """
        nonlocal sent_any
        if _orig_is_card:
            if _send_card_msg(act, base, card_nodes, target_desc, "content"):
                sent_any = True
                return True
            log(f"[review] {target_desc} 原卡片直发失败 → 退回按图文补发")

        def _img_seg(p: str):
            try:
                with open(p, "rb") as f:
                    _b64 = base64.b64encode(f.read()).decode()
                return {"type": "image", "data": {"file": f"base64://{_b64}"}}
            except Exception as exc:  # noqa: BLE001
                log(f"[review] {target_desc} 读图失败：{exc}")
                return None

        segs = orig_segments if isinstance(orig_segments, list) else None
        groups = [list(g) for g in (orig_groups or [])
                  if isinstance(g, list) and g] if orig_groups else []
        if not groups and segs:
            groups = [segs]
        if not groups:
            # 没段信息（只给了 orig_text / images）：一条纯文本/纯图消息
            msg = []
            for _t in _orig_texts:
                msg.append({"type": "text", "data": {"text": _t}})
            for p in pics:
                _s = _img_seg(p)
                if _s:
                    msg.append(_s)
            groups = [msg] if msg else []
            _need_body = False
        else:
            _need_body = True

        if not groups:
            return False
        # 逐组（逐条原消息）构造消息数组：图片按全局顺序消耗 pics，不跨组错位
        _any_txt = any(
            str((s.get("data") or {}).get("text") or "").strip()
            for g in groups for s in g
            if isinstance(s, dict) and s.get("type") == "text")
        built: list = []
        pi = 0
        for gi, gsegs in enumerate(groups):
            msg = []
            txt_sent = False
            for sg in gsegs:
                if not isinstance(sg, dict):
                    continue
                if sg.get("type") == "text":
                    _t = str((sg.get("data") or {}).get("text") or "").strip()
                    if _t:
                        msg.append({"type": "text", "data": {"text": _t}})
                        txt_sent = True
                elif sg.get("type") == "image":
                    if pi < len(pics):
                        _s = _img_seg(pics[pi])
                        pi += 1
                        if _s:
                            msg.append(_s)
            built.append([msg, txt_sent])
        # 图片比段数多 / 走兜底：多余图片只补到最后一条原消息
        if pi < len(pics) and built:
            for p in pics[pi:]:
                _s = _img_seg(p)
                if _s:
                    built[-1][0].append(_s)
        # 整条内容一个文字段都没有（只给了 orig_text）：才把正文补到第一条消息前
        if _need_body and not _any_txt and _body_for_card and built:
            built[0][0].insert(0, {"type": "text", "data": {"text": _body_for_card}})
            built[0][1] = True
        msgs = [m for m, _t in built if m]
        if not msgs:
            return False

        _ok = False
        _failed: list = []
        for gi, msg in enumerate(msgs):
            try:
                _sent = OB.call(act, {**base, "message": msg}, timeout=120)
                _review_map_note(_sent, cid, "content")
                sent_any = True
                _ok = True
                if len(msgs) > 1:
                    time.sleep(max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0)
            except Exception as exc:  # noqa: BLE001
                _failed.append((gi, msg))
                log(f"[review] {target_desc} 第{gi + 1}/{len(msgs)}条原消息直发失败"
                    f"（{str(exc)[:60]}）→ 退回逐段补发")
        # 兜底：失败的那条拆成单段逐条发（老路径，至少内容不丢）
        for gi, msg in _failed:
            for item in msg:
                try:
                    _s2 = OB.call(act, {**base, "message": [item]}, timeout=90)
                    _review_map_note(_s2, cid, "content")
                    sent_any = True
                    _ok = True
                except Exception as exc2:  # noqa: BLE001
                    log(f"[review] {target_desc} 第{gi + 1}条逐段补发失败：{str(exc2)[:60]}")
        return _ok

    def _one(act: str, base: dict, target_desc: str) -> bool:
        """完整审核消息 + 原内容（私聊；以及卡片发送失败退回来的兜底形态）。"""
        nonlocal sent_any
        _rv_ok = _send_text(act, base, text, target_desc, "review")
        if _rv_ok:
            sent_any = True
        if card_nodes:
            if _send_card_msg(act, base, card_nodes, target_desc, "content"):
                sent_any = True
            elif pics:
                sent_any = (_send_images(act, base, target_desc, "content") > 0) or sent_any
        elif pics:
            sent_any = (_send_images(act, base, target_desc, "content") > 0) or sent_any
        elif _body_for_card:
            sent_any = _send_text(act, base, _body_for_card, target_desc, "content") or sent_any
        return _rv_ok

    def _review_only(act: str, base: dict, target_desc: str, note: str) -> bool:
        """原内容发不了 → 本次退回「仅审核消息」，cid 保留并提示需去源群查看。"""
        nonlocal sent_any
        _note = (f"\n\n⚠ 原内容未推送：{note}；需去源群查看"
                 + (f"（条目 #{cid} 保留）" if cid else ""))
        if _send_text(act, base, text + _note, target_desc, "review"):
            sent_any = True
            return True
        return False

    if want_group:
        base = {"group_id": gid}
        desc = f"审核群 {gid}"
        if _rmode == "card":
            # 模式 2：审核信息 + 原内容统一合并成一张聊天记录卡（审核消息是卡片第一个节点）
            content_nodes = list(card_nodes)
            if not content_nodes and _body_for_card:
                content_nodes = [{"type": "node", "data": {
                    "name": "群友", "uin": "0",
                    "content": [{"type": "text", "data": {"text": _body_for_card}}]}}]
            if _orig_block:
                log(f"[review] #{cid or '-'} 原内容不能进合并卡片（{_orig_block}）→ 退回仅审核消息")
                _review_only("send_group_msg", base, desc, _orig_block)
            elif not content_nodes:
                log(f"[review] #{cid or '-'} 取不到原内容 → 退回仅审核消息")
                _review_only("send_group_msg", base, desc, "取不到原内容")
            else:
                _rv_node = {"type": "node", "data": {
                    "name": "审核", "uin": "0",
                    "content": [{"type": "text", "data": {"text": _card_review_text}}]}}
                if _send_card_msg("send_group_msg", base, [_rv_node] + content_nodes,
                                  desc + "（审核+合并卡）", "review"):
                    sent_any = True
                    log(f"[review] #{cid} 审核消息+原内容合并卡片已发审核群（卡片引用即可下指令）")
                else:
                    log(f"[review] #{cid} 合并卡片发送/嵌套失败 → 退回仅审核消息")
                    _review_only("send_group_msg", base, desc, "合并卡片发送/嵌套失败")
        elif _rmode == "direct":
            # 模式 1：审核信息 + 原内容原样直发
            _rv_ok = _send_text("send_group_msg", base, text, desc + "（审核消息）", "review")
            if _rv_ok:
                sent_any = True
            if _orig_block:
                log(f"[review] #{cid or '-'} 原内容不能直发（{_orig_block}）→ 本次退回仅审核消息")
                if _rv_ok:
                    _send_text("send_group_msg", base,
                               f"⚠ 原内容未推送：{_orig_block}；需去源群查看"
                               + (f"（条目 #{cid} 保留）" if cid else ""), desc, "review")
            elif not _has_orig:
                log(f"[review] #{cid or '-'} 取不到原内容 → 本次退回仅审核消息")
                if _rv_ok:
                    _send_text("send_group_msg", base,
                               "⚠ 原内容未推送：取不到原内容；需去源群查看"
                               + (f"（条目 #{cid} 保留）" if cid else ""), desc, "review")
            elif not _send_orig_direct("send_group_msg", base, desc + "（原内容直发）"):
                log(f"[review] #{cid} 原内容直发失败 → 本次退回仅审核消息")
                if _rv_ok:
                    _send_text("send_group_msg", base,
                               "⚠ 原内容未推送：发送失败；需去源群查看"
                               + (f"（条目 #{cid} 保留）" if cid else ""), desc, "review")
                elif not _rv_ok:
                    _review_only("send_group_msg", base, desc, "审核消息与原内容均发送失败")
        elif _rmode == "content":
            # 模式 3：只发原内容 + 原消息直发
            if _orig_block or not _has_orig:
                _why = _orig_block or "取不到原内容"
                log(f"[review] #{cid or '-'} 只发原内容：{_why} → 本次退回仅审核消息")
                _review_only("send_group_msg", base, desc, _why)
            elif _send_orig_direct("send_group_msg", base, desc + "（只发原内容）"):
                sent_any = True
                log(f"[review] 审核群只发原内容 #{cid}；引用原内容回复可调出审核消息")
            else:
                log(f"[review] #{cid} 原内容发送失败 → 本次退回仅审核消息")
                _review_only("send_group_msg", base, desc, "原内容发送失败")
    if want_private:
        _one("send_private_msg", {"user_id": uid}, f"私聊 {uid}")
    return sent_any


def _send_bundle_review(text: str, nodes: list | None, images: list, cid: int = 0) -> bool:
    """把整包合并卡 + 摘要发到审核群和/或私聊自己（集中搬运闸用；同样遵守五种审核通知模式）。

    2026-12-27：与 notify_review 同一套口径（direct/card/content/ping/silent + 发不了退回仅审核消息）。
    """
    sens = _cfg.get("sensitive") or {}
    gid = int(_cfg.get("review_group") or 0)
    uid = int(sens.get("self_qq") or 0) or int(_cfg.get("admin_qq") or 0)
    chan = str(sens.get("staging_channel") or "both")
    targets = []
    if chan in ("both", "group") and gid:
        targets.append({"kind": "group", "id": gid})
    if chan in ("both", "private") and uid:
        targets.append({"kind": "private", "id": uid})
    if not targets:
        return False
    text = str(text)
    _bcat = _cand_category(cid) if cid else ""
    _bk = _review_kind_of(_bcat)
    _bm = _review_mode(_bk, _bcat)
    if _bm == "silent":
        log(f"[flood] 静默拦截（不发）：类型={_bk}" + (f" #{cid}" if cid else ""))
        return False
    if _bm == "ping":
        _bfirst = next((ln.strip() for ln in text.splitlines() if ln.strip()),
                       f"【审核提醒】#{cid}" if cid else "【审核提醒】")
        _pt = (f"【审核提醒】{_bfirst[:120]}\n类型：{_bk}" + (f"｜条目 #{cid}" if cid else "")
               + "｜🔔 仅消息提醒：原内容未推送，需去源群查看；不提供 /发 /丢（引用本条回复 /依据 可看完整判定依据）")
        _sent = False
        for t in targets:
            group = t["kind"] == "group"
            act = "send_group_msg" if group else "send_private_msg"
            base = {"group_id": t["id"]} if group else {"user_id": t["id"]}
            try:
                _sp = OB.call(act, {**base, "message": [{"type": "text", "data": {"text": _pt}}]}, timeout=30)
                _review_map_note(_sp, cid, "ping")
                _sent = True
            except Exception as exc:  # noqa: BLE001
                log(f"[flood] 消息提醒发送失败：{exc}")
        return _sent
    if cid:
        try:
            _REVIEW_LAST_TEXT[int(cid)] = text
        except Exception:  # noqa: BLE001
            pass
    _has_orig = bool(nodes or images)
    _orig_block = _review_orig_block_reason(cid) if cid else ""
    _card_text = text
    _std = _review_cmd_lines(cid) if cid else ""
    if _std and _std in _card_text:
        _card_text = _card_text.replace(_std, _review_card_cmd_lines(cid))
    else:
        _card_text = _card_text + "\n" + _review_card_cmd_lines(cid)
    sent_any = False
    for t in targets:
        group = t["kind"] == "group"
        act = "send_group_msg" if group else "send_private_msg"
        base = {"group_id": t["id"]} if group else {"user_id": t["id"]}
        _desc = ("审核群 " if group else "私聊 ") + str(t["id"])

        def _b_text(txt: str, role: str = "review") -> bool:
            try:
                _sent = OB.call(act, {**base, "message": [{"type": "text", "data": {"text": str(txt)}}]}, timeout=30)
                _review_map_note(_sent, cid, role)
                return True
            except Exception as exc:  # noqa: BLE001
                log(f"[flood] {_desc} 发送失败: {exc}")
                return False

        def _b_card(nds: list, role: str = "content") -> bool:
            try:
                _sent = OB.call("send_forward_msg", {**base, "messages": nds}, timeout=180)
                _review_map_note(_sent, cid, role)
                return True
            except Exception as exc:  # noqa: BLE001
                log(f"[flood] {_desc} 合并卡发送失败: {str(exc)[:80]}")
                return False

        def _b_images(role: str = "content") -> bool:
            # 一条消息里装多张图（原消息啥样就啥样），不再拆成多条
            _seg = []
            for p in list(images or []):
                try:
                    if not p or not os.path.exists(p):
                        continue
                    with open(p, "rb") as f:
                        b64 = base64.b64encode(f.read()).decode()
                    _seg.append({"type": "image", "data": {"file": f"base64://{b64}"}})
                except Exception as exc:  # noqa: BLE001
                    log(f"[flood] {_desc} 读图失败: {exc}")
            if not _seg:
                return False
            try:
                _sent = OB.call(act, {**base, "message": _seg}, timeout=120)
                _review_map_note(_sent, cid, role)
                return True
            except Exception as exc:  # noqa: BLE001
                log(f"[flood] {_desc} 图片发送失败: {exc}")
                return False

        def _b_content_direct() -> bool:
            """原内容原本啥样就啥样：有整包节点 → 发卡；没有 → 逐张图。"""
            if nodes:
                if _b_card(nodes, "content"):
                    return True
                log(f"[flood] {_desc} 整包卡直发失败 → 退回逐张图")
            return _b_images("content")

        if not group:
            # 私聊自己：始终完整审核消息 + 整包内容
            if _b_text(text, "review"):
                sent_any = True
            if nodes:
                if _b_card(nodes, "content"):
                    sent_any = True
                elif _b_images("content"):
                    sent_any = True
            elif _b_images("content"):
                sent_any = True
            time.sleep(max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0)
            continue
        if _bm == "card":
            if _orig_block or not _has_orig:
                _why = _orig_block or "取不到原内容"
                log(f"[flood] #{cid or '-'} 原内容不能进合并卡片（{_why}）→ 退回仅审核消息")
                if _b_text(text + f"\n\n⚠ 原内容未推送：{_why}；需去源群查看" + (f"（条目 #{cid} 保留）" if cid else ""), "review"):
                    sent_any = True
                continue
            _rv_node = {"type": "node", "data": {
                "name": "审核", "uin": "0", "content": [{"type": "text", "data": {"text": _card_text}}]}}
            _content_nodes = list(nodes or [])
            if not _content_nodes and images:
                _content_nodes = _review_card_nodes([], list(images))
            if _b_card([_rv_node] + _content_nodes, "review"):
                sent_any = True
                log(f"[flood] #{cid} 审核消息+整包合并卡片已发审核群")
            else:
                log(f"[flood] #{cid} 合并卡片失败 → 退回仅审核消息")
                if _b_text(text + f"\n\n⚠ 原内容未推送：合并卡片发送失败；需去源群查看"
                           + (f"（条目 #{cid} 保留）" if cid else ""), "review"):
                    sent_any = True
        elif _bm == "direct":
            _rv_ok = _b_text(text, "review")
            if _rv_ok:
                sent_any = True
            if _orig_block or not _has_orig:
                _why = _orig_block or "取不到原内容"
                log(f"[flood] #{cid or '-'} 原内容不能直发（{_why}）→ 本次退回仅审核消息")
                if _rv_ok:
                    _b_text(f"⚠ 原内容未推送：{_why}；需去源群查看" + (f"（条目 #{cid} 保留）" if cid else ""), "review")
            elif _b_content_direct():
                sent_any = True
            else:
                log(f"[flood] #{cid} 原内容直发失败 → 本次退回仅审核消息")
                if _rv_ok:
                    _b_text("⚠ 原内容未推送：发送失败；需去源群查看" + (f"（条目 #{cid} 保留）" if cid else ""), "review")
        elif _bm == "content":
            if _orig_block or not _has_orig:
                _why = _orig_block or "取不到原内容"
                log(f"[flood] #{cid or '-'} 只发原内容：{_why} → 本次退回仅审核消息")
                if _b_text(text + f"\n\n⚠ 原内容未推送：{_why}；需去源群查看" + (f"（条目 #{cid} 保留）" if cid else ""), "review"):
                    sent_any = True
            elif _b_content_direct():
                sent_any = True
                log(f"[flood] 审核群只发原内容 #{cid}；引用原内容回复可调出审核消息")
            else:
                log(f"[flood] #{cid} 原内容发送失败 → 本次退回仅审核消息")
                if _b_text(text + f"\n\n⚠ 原内容未推送：原内容发送失败；需去源群查看"
                           + (f"（条目 #{cid} 保留）" if cid else ""), "review"):
                    sent_any = True
        time.sleep(max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0)
    return sent_any


def _handle_flood_bundle(evt: dict, agg: dict, group: int, group_name: str, sender: int,
                         nickname: str, body: str, images: list, segments: list,
                         top_imgs: int) -> None:
    """集中搬运型连发：不调云端，整包合成合并卡发审核群，转人工处理。

    整包也会落一条 candidate_pool（status=quarantined，category=集中搬运），
    这样审核群消息底部能给出真实的 /发 <cid> /撤 <cid> /丢 <cid> 指令，
    用同一套隔离区动作发/撤/删；不进自动投放（只有 pending/staged 才会被调度）。
    """
    fl = agg.get("flood") or {}
    parts = int(fl.get("parts") or agg.get("parts") or 0)
    distinct = int(fl.get("distinct") or 0)
    body_anon = anonymize(body or "", sender, nickname)
    nodes = []
    try:
        lay_raw = (_build_seg_order(segments, images, sender, nickname,
                                    n_top_downloaded=top_imgs)
                   if not any(isinstance(s, dict) and s.get("type") in ("forward", "node")
                              for s in (segments or [])) else "")
        nodes = _card_nodes("", body_anon, images,
                            cap=int(_cfg.get("max_images_publish", 9)),
                            layout=_layout_of(lay_raw) if lay_raw else None)
    except Exception as exc:  # noqa: BLE001
        log(f"[flood] 整包拼卡失败（退回图片）：{str(exc)[:80]}")
        nodes = []
    # 先留痕并拿到条目号——摘要里的 /发 /撤 /丢 指令要写真实的 cid。
    cid = 0
    try:
        sig = "|".join(os.path.basename(x) for x in (images or []))
        msg_hash = hashlib.sha1((body + "|" + sig).encode("utf-8")).hexdigest()
        with db() as conn:
            conn.execute("INSERT OR IGNORE INTO seen_messages (msg_hash,created_at) VALUES (?,?)",
                         (msg_hash, now_str()))
            cur = conn.execute(
                "INSERT INTO raw_messages (source_group,message_type,content_text,image_path,"
                "image_paths,video_urls,forward_nodes,source_msg_id,sender_uin,sender_name,"
                "forward_summary,msg_hash,status,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (group, "image" if images else "text", body_anon,
                 (images[0] if images else ""), json.dumps(images, ensure_ascii=False),
                 "[]", "[]", int(evt.get("message_id") or 0) or None,
                 sender or None, (nickname or "")[:40] or None,
                 "", msg_hash, "flood_review", now_str()))
            raw_id = int(cur.lastrowid or 0)
            cur2 = conn.execute(
                "INSERT INTO candidate_pool (raw_message_id,category,score,reason,roast,"
                "source_group,status,created_at,defer_reason,extra) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (raw_id, "集中搬运", 0,
                 f"集中搬运型连发 {parts} 条 / 约 {distinct} 个不同史，整包转审核",
                 "", group, "quarantined", now_str(), "整包待人工处理",
                 json.dumps({"agg": {"parts": parts, "flood_bundle": True}},
                            ensure_ascii=False)))
            cid = int(cur2.lastrowid or 0)
    except Exception as exc:  # noqa: BLE001
        log(f"[flood] 留痕失败（不影响已发审核群）：{exc}")
    lines = [
        "【🚚 集中搬运型连发·整包转审核】",
        f"来源群：{group_name} ({group})",
        f"发送者：{nickname}",
        f"时间：{datetime.now().strftime('%H:%M:%S')}",
    ]
    if cid:
        lines.append(f"条目编号：#{cid}")
    lines += [
        f"这一包 {parts} 条，本地估计「能转发」的不同史 {distinct} 个（超过上限）",
        "已跳过云端逐条判分（0 token），整包原样合在下面这张卡里，请人工处理：",
    ]
    if cid:
        lines.append(_review_cmd_lines(cid))
    else:
        lines.append("（条目号没写进库，请在面板隔离区处理）")
    summary = "\n".join(lines)
    pushed = _send_bundle_review(summary, nodes, images, cid=cid)
    if not pushed:
        try:
            notify_admin(summary)
        except Exception:  # noqa: BLE001
            pass
    sc_bus.bump("skipped")
    log(f"[flood] {group_name} {nickname}：{parts} 条 / 约 {distinct} 个不同史 → "
        f"整包转审核群（{'已发' if pushed else '审核群发送失败'}），不调云端"
        + (f"；条目 #{cid} 已入隔离区待 /发" if cid else ""))


def _notify_quarantined(cid: int, note: str = "") -> bool:
    """条目一落进隔离区就推一份到审核群。

    为什么要有这个统一入口：进隔离区的路不止一条，以前只有「判定时就判隔离」
    那条会推审核群；「中转发不出去降级」「单条发中转失败降级」这两条完全不推。
    结果就是条目躺在本机，手机上看不见任何痕迹，只能开电脑翻面板 ——
    对用户来说「隔离」等于「消失」。

    所以规矩改成：**任何路径把状态写成 quarantined，就调这个函数。**
    失败只记日志，绝不影响主流程（审核群没配、机器人不在群、被风控都不该卡住）。
    """
    if not int(_cfg.get("review_group") or 0):
        return False
    try:
        with db() as conn:
            r = conn.execute(
                "SELECT p.id, p.reason, p.score, p.category, p.sensitive_kind, "
                "p.block_reason, p.safety_role, p.status, p.fictional, "
                "r.image_path AS ip, r.image_paths AS ips, r.created_at AS ra, "
                "r.sender_name AS sn, r.source_group AS sg "
                "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                "WHERE p.id=?", (int(cid),)).fetchone()
    except Exception as exc:  # noqa: BLE001
        log(f"[review] #{cid} 读隔离条目失败：{exc}")
        return False
    if not r:
        return False
    kind = r["sensitive_kind"] or ""
    badge = ""
    if kind or r["block_reason"]:
        try:
            badge = sc_safety.badge(kind, r["safety_role"] or "unknown", r["status"],
                                    bool(r["fictional"]), r["block_reason"] or "")
        except Exception:  # noqa: BLE001
            badge = ""
    reason = r["reason"] or ""
    if note:
        reason = f"{reason}｜{note}" if reason else note
    text = _review_text(None, category=r["category"] or "", score=r["score"] or 0,
                        reason=reason, group_name=_group_name_of(r["sg"]), group=r["sg"],
                        nickname=r["sn"] or "", title=badge or "已隔离", cid=int(cid),
                        sent_at=str(r["ra"] or "")[:19],
                        layer=("安全判定（隔离记录）" if (kind or r["block_reason"]) else "规则/策略"),
                        rule=(sc_safety.code_label(r["block_reason"]) if r["block_reason"]
                              else (kind or r["category"] or "")),
                        evidence=reason)
    pics = [p for p in _split_json_list(r["ips"]) if p and os.path.exists(p)]
    if not pics and r["ip"] and os.path.exists(r["ip"]):
        pics = [r["ip"]]
    # 2026-12-26：隔离条目写入「已处理内容」去重仓（target=__handled__，跨群）。
    #   同一段文字/图换个来源群再来，OCR 后就能 0 token 识别、不再重复进审核群。
    _remember_handled(int(cid))
    ok = notify_review(text, pics, bundle=len(pics) > 3, cid=int(cid))
    if ok:
        log(f"[review] #{cid} 进隔离区，已推审核群")
    return ok


def _bundle_review_nodes(evt: dict, budget: int = 200) -> list:
    """把**本条 cid 自己**的内容（每条文字 + 每张图，按消息顺序）拼成卡片节点。

    2026-12-22 需求 7：以前这里读 `_bundle_segs`（整包所有子项），连发里任意一条
    被隔离就把同批 A/B/C 全打包进审核群，别的 cid 被连坐。现在只取 evt["message"]：
    A/B/C 各自一个 cid，谁出事只发谁自己的内容；若旧事件仍带 `_bundle_segs` 也
    只可能是它自己的段（新聚合器已按组重设）。
    返回空列表 = 没东西可拼（退回调用方自己的图片）。
    """
    segs_list = evt.get("_bundle_segs") or ([evt.get("message")] if evt.get("message") else [])
    if not segs_list:
        return []
    nodes, n_img = [], 0
    for segs in segs_list:
        try:
            img_paths = download_images(segs, max(0, budget - n_img)) if segs else []
        except Exception:  # noqa: BLE001
            img_paths = []
        n_img += len(img_paths)
        # 2026-12-27：一条原消息 = 一个节点，文字/图按原始段顺序排（以前文字一个节点、图各一个节点，
        # 图文混排会被拆散，看着不像原消息）。
        content, pi = [], 0
        for s in segs or []:
            if not isinstance(s, dict):
                continue
            tp = s.get("type")
            if tp == "text":
                t = str((s.get("data") or {}).get("text") or "").strip()
                if t:
                    content.append({"type": "text", "data": {"text": t}})
            elif tp == "image":
                if pi < len(img_paths):
                    b64 = _img_b64(img_paths[pi])
                    pi += 1
                    if b64:
                        content.append({"type": "image", "data": {"file": "base64://" + b64}})
        for p in img_paths[pi:]:
            b64 = _img_b64(p)
            if b64:
                content.append({"type": "image", "data": {"file": "base64://" + b64}})
        if content:
            nodes.append({"type": "node", "data": {"name": "群友", "uin": "0",
                                                    "content": content}})
    return nodes


def _agg_orig_segments(evt: dict) -> list:
    """连发事件里这条 cid 自己的原始消息段，按原顺序摊平（原消息直发用）。"""
    segs_list = evt.get("_bundle_segs") or ([evt.get("message")] if evt.get("message") else [])
    out: list = []
    for segs in segs_list:
        for s in (segs or []):
            if isinstance(s, dict):
                out.append(s)
    return out


def _agg_orig_groups(evt: dict) -> list:
    """连发事件按「原始每条消息」分组的段列表（一条原消息一组）。

    2026-12-27：连发聚合把一梭子消息并成一个 cid，但审核群「原消息直发」要按原消息
    逐条发——不能把「单图 + 单图」两条拼成一条消息带两张图。优先用 _agg.unit_counts
    切出原消息边界；没有边界信息时退回 _bundle_segs（每条源消息一组）。
    """
    units = [list(u) for u in _agg_seg_units(evt) if u]
    if units:
        return units
    segs_list = evt.get("_bundle_segs") or ([evt.get("message")] if evt.get("message") else [])
    return [list(x) for x in segs_list if x]


def _notify_agg_bundle(text: str, evt: dict, images=None, cid: int = 0) -> bool:
    """连发里某一条独立 cid 被隔离/拦截 → 只把**这条 cid 自己的内容**推审核群。

    2026-12-22 需求 7：不再把整包 A/B/C 一起打包（那是连坐）。本条内部仍保持
    原子：这条自己的全部文字 + 全部图一起推。
    2026-12-27 用户截图反馈：连发（如「文字一条 + 图一条」）在「只发原内容 / 原消息直发」
    模式下被塞进「群聊的聊天记录」合并卡片——和「原消息直发」设置不符。现在按审核通知
    模式走：content/direct 把原始段按顺序拼成一条消息直发；card 才拼聊天记录卡；
    ping/silent 交给 notify_review 处理。
    """
    _cat = _cand_category(cid) if cid else ""
    _m = _review_mode(_review_kind_of(_cat), _cat)
    if _m in ("content", "direct"):
        segs = _agg_orig_segments(evt)
        groups = _agg_orig_groups(evt)
        imgs = [p for p in (images or []) if p]
        if not imgs and segs:
            try:
                imgs = [p for p in download_images(segs, 200) if p]
            except Exception:  # noqa: BLE001
                imgs = []
        texts = [str((s.get("data") or {}).get("text") or "").strip()
                 for s in segs if s.get("type") == "text"]
        _txt0 = "\n".join(t for t in texts if t).strip()
        ok = notify_review(text, imgs, orig_text=_txt0,
                           orig_segments=(segs or None),
                           orig_groups=(groups if len(groups) > 1 else None), cid=cid)
        if ok:
            log(f"[review] #{cid} 连发单条（原消息直发：{len(groups) or 1} 条 / "
                f"{len(segs)} 段 / 图 {len(imgs)}）已发审核群")
        return ok
    nodes = _bundle_review_nodes(evt)
    if nodes:
        ok = notify_review(text, [], nodes=nodes, cid=cid)
        if ok:
            log(f"[review] #{cid} 连发单条（{len(nodes)} 节点）已打包发审核群")
            return True
    return notify_review(text, images, bundle=True, cid=cid)


def notify_admin(text: str) -> None:
    """给管理员发私聊通知"""
    if not _cfg.get("admin_qq"):
        return
    try:
        OB.call("send_private_msg", {
            "user_id": int(_cfg["admin_qq"]),
            "message": [{"type": "text", "data": {"text": text}}]
        }, timeout=10)
    except Exception as exc:
        log(f"[notify] 私聊通知管理员失败: {exc}")


SCORE_QUEUE: "queue.Queue" = queue.Queue(maxsize=500)
_seen_event_ids: dict = {}
_seen_lock = threading.Lock()

# 丢弃日志的限流表：key → 上次打印时间。空消息（纯表情、语音、文件）在活跃群里
# 一分钟能有几十条，每条都打会淹掉真正的日志；限流后每类每条群十分钟一行。
_DROP_LOG_TS: dict = {}


def _drop_note(group_name: str, reason: str, detail: str = "",
               every: float = 0.0, scope: str = "") -> None:
    """记一次「这条没收下」：计数进面板，日志按原因限流。

    以前这些分支直接 return——用户看到的现象就是「我明明在群里发了，
    候选里没有、日志里也没有」，无从排查（2026-11-29）。现在每种丢弃都有名字。
    """
    sc_bus.drop(scope or group_name, reason)
    if every:
        k = (group_name, reason)
        now = time.time()
        if now - _DROP_LOG_TS.get(k, 0.0) < every:
            return
        _DROP_LOG_TS[k] = now
    log(f"[skip] {group_name} {detail or reason}")


def _event_known(evt) -> bool:
    mid = evt.get("message_id")
    if mid is None:
        return False
    with _seen_lock:
        if mid in _seen_event_ids:
            # 同一个 message_id 又来一遍：可能是协议端重发（正常去重），
            # 也可能是我们认错了 id（把两条不同的消息当成一条）。
            # 以前这里静默 return，用户只能看到「没处理、也没日志」。
            _drop_note("事件去重", "同一条消息收到两次",
                       f"同一条消息收到两次（message_id={mid}，群 {evt.get('group_id')}，"
                       f"发送者 {evt.get('user_id')}），已跳过",
                       every=180)
            return True
        _seen_event_ids[mid] = time.time()
        if len(_seen_event_ids) > 5000:
            cutoff = time.time() - 3600
            for k in [k for k, v in _seen_event_ids.items() if v < cutoff]:
                _seen_event_ids.pop(k, None)
    return False


def scorer_worker(name: str) -> None:
    while not _STOP.is_set():
        try:
            evt = SCORE_QUEUE.get(timeout=1.0)
        except queue.Empty:
            continue
        try:
            # 急停：队列里的任务不丢也不判，等 /恢复 再接着跑
            while _PAUSED.is_set() and not _STOP.is_set():
                time.sleep(0.5)
            if _STOP.is_set():
                break
            process_source_event(evt)
        except Exception as exc:  # noqa: BLE001
            log(f"[worker-{name}] 处理失败: {exc}")
        finally:
            SCORE_QUEUE.task_done()


def _enqueue(evt: dict) -> None:
    try:
        SCORE_QUEUE.put_nowait(evt)
        if SCORE_QUEUE.qsize() % 10 == 0:
            log(f"[queue] 待打分 {SCORE_QUEUE.qsize()} 条")
    except queue.Full:
        log("[queue] 队列满，丢弃一条（处理速度跟不上）")


def _has_media(evt: dict) -> bool:
    for s in (evt.get("message") or []):
        if isinstance(s, dict) and s.get("type") in ("image", "mface", "forward"):
            return True
    return False


# 中转群「引用回复」查来源的节流：同一个卡片 30 秒内只回一次，
# 免得两个人同时回复刷出两条一样的说明。
_STAGE_SOURCE_AT: dict = {}


def _ids_contain(raw: str, target: int) -> bool:
    try:
        return int(target) in [int(x) for x in json.loads(raw or "[]") if str(x).strip()]
    except Exception:  # noqa: BLE001
        return False


def _reply_source(evt: dict, gid: int) -> None:
    """在**中转群**里「引用回复」某条卡片 → 把这条史的来源再说一遍。

    为什么要这个：中转群里只看到一堆拼好的气泡，隔了半天回来再看，
    根本想不起「这是从哪个群、谁发的、什么时候」。@ 一条消息要翻回源群，
    不如让它在原地再说一次。只认「引用回复」：普通聊天一律不管。

    **只在中转群回**（用户 2026-12-13 22:30 拍板）。目标群是给群友看的，
    在那里引用一张卡却冒出一条机器人说明，等于在群里自言自语；判重还在
    面板上，用不着群里再报一次。所以：
      - 中转群的气泡（staging_msg_ids，一条史可能拆成好几个气泡）→ 回；
      - 目标群的卡（sent_message_id / sent_ids）→ 不回；
      - 审核群、源群里的引用 → 不回（审核群有自己的指令处理）。

    一条史包含多条消息时（吐槽一段 + 原文一段 + 每张图各一条），
    staging_msg_ids 里记的是**全部气泡 id**，引用其中任意一条都能命中。
    """
    if OB is None:
        return
    sg = int(_cfg.get("staging_group") or 0)
    if not sg or int(gid) != sg:
        return
    reply_id = 0
    for seg in (evt.get("message") or []):
        if isinstance(seg, dict) and seg.get("type") == "reply":
            try:
                reply_id = int((seg.get("data") or {}).get("id") or 0)
            except (TypeError, ValueError):
                reply_id = 0
            break
    if not reply_id:
        return
    now = time.time()
    if now - float(_STAGE_SOURCE_AT.get(reply_id) or 0) < 30:
        return
    try:
        with db() as conn:
            # staging_msg_ids 是「这条史在中转群里的全部气泡」——吐槽、原文、每张图各一条。
            # 引用任意一个气泡都要能查到，所以按子串先粗筛，再由 _ids_contain 精确校验。
            # LIMIT 放到 30：子串会误配（引用 1234 也能匹配到 12345），真正的行不能被
            # 误配的行挤出去。sent_* 留着兜「中转群同时就是目标群」的配置。
            rows = conn.execute(
                "SELECT p.id, p.category, p.score, p.status, p.source_group, p.published_at,"
                " p.reason AS reason, p.extra AS extra,"
                " p.staging_msg_ids, p.sent_message_id, p.sent_ids,"
                " r.sender_name, r.created_at AS raw_at, r.source_msg_id "
                "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                "WHERE p.staging_msg_ids LIKE ? OR p.sent_message_id=? OR p.sent_ids LIKE ? "
                "ORDER BY p.id DESC LIMIT 30",
                (f"%{reply_id}%", reply_id, f"%{reply_id}%")).fetchall()
    except Exception as exc:  # noqa: BLE001
        log(f"[source] 查来源失败（不影响搬运）：{exc}")
        return
    hit = None
    for r in rows:
        if (int(r["sent_message_id"] or 0) == reply_id
                or _ids_contain(r["staging_msg_ids"], reply_id)
                or _ids_contain(r["sent_ids"], reply_id)):
            hit = r
            break
    if not hit:
        return      # 不是我们的卡片（群友闲聊引用），不回
    _STAGE_SOURCE_AT[reply_id] = now
    src = int(hit["source_group"] or 0)
    gname = OB.get_group_name(src) if src else "未知群"
    tip = {"staged": "在中转群，等你发到目标群",
           "published": f"已投放（{str(hit['published_at'] or '')[:16]}）",
           "pending": "待放行",
           "deferred": "等谷时再判",
           "quarantined": "在隔离区（没进任何群）",
           "blocked": "已拦截（不会发出去）"}.get(str(hit["status"] or ""),
                                                str(hit["status"] or "未知"))
    _sender = str(hit["sender_name"] or "").strip()
    _raw_at = str(hit["raw_at"] or "")
    _src_mid = hit["source_msg_id"]
    _extra_d = {}
    try:
        _ex0 = hit["extra"]
        _extra_d = json.loads(_ex0 or "{}") if isinstance(_ex0, str) else (_ex0 or {})
        if not isinstance(_extra_d, dict):
            _extra_d = {}
    except Exception:  # noqa: BLE001
        _extra_d = {}
    if not _sender and not _raw_at:
        # 已投放记录瘦身后 raw_messages 已删，来源信息从 extra.src 快照读
        _snap = _extra_d.get("src") if isinstance(_extra_d.get("src"), dict) else {}
        _sender = str(_snap.get("sender_name") or "").strip()
        _raw_at = str(_snap.get("raw_at") or "")
        _src_mid = _snap.get("source_msg_id")
    lines = [f"【来源】#{int(hit['id'])} · {hit['category'] or '未分类'} · "
             f"{float(hit['score'] or 0):g} 分",
             f"群：{gname}（{src}）",
             f"发的：{_sender or '（没记到昵称）'}",
             f"时间：{_raw_at[:16]}"
             + (f"　原消息 #{_src_mid}" if _src_mid else ""),
             f"现在：{tip}"]
    # 2026-12-17 第 3 条：引用回复也要带上这条的分析理由（候选队列里显示的那种）
    _why = str(hit["reason"] or "").strip()
    if _why:
        lines.append(f"理由：{_why[:220]}")
    # 2026-12-24：查真假结论统一展示在中转群引用回复里（与目标群/面板/审核群同一份 extra.fact）
    _fx = _extra_d.get("fact") if isinstance(_extra_d.get("fact"), dict) else None
    if _fx and _fact_should_quote(_fact_row_info({"extra": {"fact": _fx}})):
        _ftxt = _fact_quote_text(_fx)
        if _ftxt:
            lines.append(_ftxt)
    try:
        OB.call("send_group_msg", {"group_id": int(gid),
                                   "message": [{"type": "text",
                                                "data": {"text": "\n".join(lines)[:900]}}]},
                timeout=20)
        log(f"[source] 引用回复 #{hit['id']} → 已回来源（{gname}）")
    except Exception as exc:  # noqa: BLE001
        log(f"[source] 回来源失败: {exc}")


def _sender_ignored(sender) -> bool:
    """这个 QQ 号在不在「不发的人（QQ 号黑名单）」里。

    配置坏值一律当「没填」：绝不因为黑名单里混进一个空串或非数字，
    就把整条采集链拦死。0 也永远不算（协议端偶尔给 user_id=0）。
    """
    try:
        sid = int(sender or 0)
    except (TypeError, ValueError):
        return False
    if not sid:
        return False
    for x in (_cfg.get("ignore_senders") or []):
        try:
            if int(x) == sid:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _handle_group_recall(evt: dict) -> None:
    """OneBot 群撤回事件（notice group_recall）：原消息被撤回 → 还没投出去的候选作废。

    2026-12-27 去重补丁：以前只认手工 /撤（审核群指令），原作者自己在 QQ 里撤回的消息，
    候选还挂在待投/中转里，等于把撤回过的内容照发。这里只处理源群的撤回，并且只动
    「还没发到目标群」的状态（pending / deferred / staged）：
      · pending / deferred → status='withdrawn'（defer_reason 写明原消息被撤回），
        待投列表、自动投放、待投互查都不再算它；
      · staged → 同样标 withdrawn（中转群里已经发出去的那条没法替用户删，日志里说明）；
      · published / quarantined / blocked 不动（已发出去的走人工 /撤）。
    """
    try:
        gid = int(evt.get("group_id") or 0)
        mid = int(evt.get("message_id") or 0)
        if not gid or not mid:
            return
        if gid not in (_cfg.get("source_groups") or []):
            return
        with db() as conn:
            r = conn.execute(
                "SELECT id FROM raw_messages WHERE source_group=? AND source_msg_id=? "
                "ORDER BY id DESC LIMIT 1", (gid, mid)).fetchone()
            if not r:
                return
            rows = conn.execute(
                "SELECT id, status FROM candidate_pool WHERE raw_message_id=?",
                (r["id"],)).fetchall()
            done = []
            for c in rows:
                st = str(c["status"] or "")
                if st not in ("pending", "deferred", "staged"):
                    continue
                conn.execute(
                    "UPDATE candidate_pool SET status='withdrawn', "
                    "defer_reason='原消息已被撤回（群撤回事件）' WHERE id=?", (c["id"],))
                done.append(f"#{c['id']}({st})")
        if done:
            log(f"[recall] 源群 {gid} 消息 {mid} 被撤回 → 候选作废：{'、'.join(done)}")
    except Exception as exc:  # noqa: BLE001
        log(f"[recall] 处理群撤回事件失败（忽略）：{exc}")


def handle_event(evt: dict) -> None:
    """WS 线程入口：只做零成本的过滤，然后入队。"""
    if evt.get("post_type") != "message":
        # 2026-12-27 去重补丁：群撤回事件（原作者撤回）→ 把还没投出去的候选作废
        if evt.get("post_type") == "notice" and evt.get("notice_type") == "group_recall":
            _handle_group_recall(evt)
        return
    mtype = evt.get("message_type")
    group = int(evt.get("group_id") or 0)
    sender = int(evt.get("user_id") or 0)
    if sender == int(evt.get("self_id") or 0):
        return
    # 热聊避让：所有群消息进滑动窗口（按群分桶；机器人自己发的在上面就被过滤，
    # 我们主动发出去的消息 id 也另册管理，exclude_self_messages 开着时不计入）。
    if mtype == "group" and group:
        try:
            _hot_note_event(group, sender, evt.get("message_id"))
        except Exception:  # noqa: BLE001
            pass
    # QQ 控制台（/help 分级目录 / 查找 / 改参数）：只在管理员私聊与中转群生效。
    # 放在黑名单和各类「不采集」之前，否则中转群消息会被提前 return 吃掉。
    try:
        _c_uid = int(_cfg.get("admin_qq") or 0) or int(_cfg.get("review_admin") or 0)
        _c_scope = ""
        if mtype == "private" and sender and sender == _c_uid:
            _c_scope = "full"
        elif mtype == "group" and group:
            if group == int(_cfg.get("staging_group") or 0):
                _c_scope = "full"
            elif _c_uid and sender == _c_uid:
                # 源群/目标群：只放行不暴露配置的指令（/状态 /help /急停 /恢复 /重启），仅管理员。
                # 注意 targets 是 [{"kind":"group","id":123}, …]，source_groups 可能是 int 也可能是
                # 同样的 dict；以前直接 int(x) 对 dict 抛 TypeError → 整块被 except 吃掉 →
                # lite 永远不生效，源群/目标群里 /help 就没反应（2026-12-19 第 4 条）。
                _grp_sets = set()
                for _key in ("source_groups", "targets"):
                    for _x in (_cfg.get(_key) or []):
                        try:
                            if isinstance(_x, dict):
                                _v = int(_x.get("id") or 0)
                            else:
                                _v = int(_x)
                        except (TypeError, ValueError):
                            continue
                        if _v:
                            _grp_sets.add(_v)
                if group in _grp_sets:
                    _c_scope = "lite"
        if _c_scope:
            import sc_console
            sc_console.bind_engine(sys.modules[__name__])
            if sc_console.handle(evt, _cfg, OB, apply_config, scope=_c_scope):
                return
    except Exception as exc:  # noqa: BLE001
        log(f"[console] 控制台处理失败: {exc}")
    # 急停（/急停）：业务全停，但 WS 还挂着（控制台在上面已经处理过，/恢复 /重启 仍可用）。
    # 这段时间源群的消息不采集——协议端在线，/恢复（或 /重启）后会自动启动补采把缺口翻回来。
    if _PAUSED.is_set():
        return
    # 黑名单：源群里这个人发的东西一律不进流程——不下载图、不跑 OCR、不进连发合并、
    # 不判分，连他引用我们的卡也不回。放在引用回复之前才算真的「无视」。
    # 只认源群：审核群/目标群的指令和反馈照旧，那是你自己的操作台。
    if (mtype == "group" and group in (_cfg.get("source_groups") or [])
            and _sender_ignored(sender)):
        _drop_note(str(group), "发送者在黑名单",
                   f"发送者 {sender} 在黑名单，整条跳过（不下载、不 OCR、不判分）",
                   every=3600)
        return
    # 中转群里引用我们发的卡 → 回一条来源。只在**中转群**接这件事（用户 2026-12-13
    # 22:30）：目标群是给群友看的，引用一张卡却冒出一条机器人说明，等于在群里自言自语。
    # 一条史可能拆成好几个气泡（吐槽/原文/每张图），staging_msg_ids 全记了，
    # 引用其中任意一条都能命中。
    _segs = evt.get("message") or []
    _sg = int(_cfg.get("staging_group") or 0)
    if (mtype == "group" and _sg and group == _sg
            and any(isinstance(s, dict) and s.get("type") == "reply" for s in _segs)):
        _txt0 = seg_text(_segs)
        # 「/好活」「/烂活」本身带引用，那是反馈，别回两条
        if "/好活" not in _txt0 and "/烂活" not in _txt0:
            _reply_source(evt, group)
    if mtype == "group" and group and group == int(_cfg.get("staging_group") or 0):
        # 中转群只用来发，不采集。唯一例外：上面那条引用回复。
        return
    # 审核群：这里是手机上的复核台，只认指令（引用推送回 /发、/丢…），不采集内容。
    _rvg = int(_cfg.get("review_group") or 0)
    if mtype == "group" and _rvg and group == _rvg:
        handle_review_cmd(evt)
        return
    if mtype == "group" and group in (_cfg.get("target_groups") or []):
        # 目标群里别人发的也实时收一份去重指纹（文本 hash + 图片 dHash，不落原图），
        # 不然「别人两分钟前刚发过」要等下一轮重扫（默认 10 分钟）才知道。
        _index_target_msg(evt, group)
        handle_feedback(evt)
        _cc_txt = seg_text(evt.get("message") or [])
        if "/好活" in _cc_txt or "/烂活" in _cc_txt:
            return                                  # 反馈指令本身不采集
        # 能不能采集只看群号清单，不看任何开关：
        #   · 群里没填进 source_groups、只在 targets 里 → 只当投放地，不采集；
        #   · 同一个群同时填在 source_groups 和 targets 里（源群兼目标群）→ 才构成
        #     「交叉采集与投放」：按源群照常判，投放时按目标去重，不会回发到本群。
        if group not in (_cfg.get("source_groups") or []):
            return
    if mtype == "private" and int(evt.get("user_id") or 0) in (_cfg.get("target_privates") or []):
        handle_feedback(evt)
        return
    _src_ok = group in (_cfg.get("source_groups") or [])
    if mtype != "group" or not _src_ok:
        return
    # recv：源群里实际收到的条数。跟 seen（进到判分流程的）一比，
    # 差额就是「在门口就被丢掉的」——用户问「是不是漏了」时先看这两个数。
    sc_bus.bump("recv")
    if _event_known(evt):
        return

    # 连发聚合（第 3 条）：**必须有图片消息才触发**开窗。
    # 触发之后，同一窗口内同一个人发的相关文字讨论（「哎」「感觉一坨」这类
    # 短句）要并进这一包，跟图一起判、一起发，不丢也不各自直判——
    # 它们本来就是这段「史」的一部分，单拎出来打必然低分被扔。
    # 纯文字自己不能开窗：没有图片窗口时当场放行，逐条判。
    # 别人的话只记进活跃 buffer 的 context 喂裁判，永不发布。
    # 2026-12-19 第 1 条：纯表情包/动画表情消息不参与连发聚合（skip 直通，由单条流程处理）。
    for out in AGG.feed(evt, skip=_agg_sticker_only(evt)):
        _enqueue(out)


def agg_loop() -> None:
    """聚合器的心跳：1 秒一次，比调度器的 3 秒 tick 细，才守得住 burst 的 8 秒窗口。"""
    while not _STOP.is_set():
        if _PAUSED.is_set():
            # 急停：不 tick（不结清窗口、不落库成事件），缓冲原样留着
            if _STOP.wait(1.0):
                break
            continue
        try:
            for evt in AGG.tick():
                _enqueue(evt)
        except Exception as exc:  # noqa: BLE001
            log(f"[agg] tick 失败：{exc}")
        if _STOP.wait(1.0):
            break


def recent_texts(limit: int = 60) -> list:
    """最近 N 条正文，用来算「新鲜度」——跟别人撞车的降分。"""
    try:
        with db() as conn:
            rows = conn.execute("SELECT content_text FROM raw_messages ORDER BY id DESC LIMIT ?",
                                (limit,)).fetchall()
        return [r["content_text"] or "" for r in rows]
    except Exception:  # noqa: BLE001
        return []


def _empty_recon() -> dict:
    return {"ok": False, "text": "", "keywords": [], "chars": 0, "quality": 0.0,
            "engine": "", "ms": 0, "hash": "", "images": 0, "details": []}


def _share_brief(local: dict) -> str:
    return (f"分享{local.get('share', 0):.1f}"
            f"(新{local.get('freshness', 0):.1f}/增{local.get('info', 0):.1f}/乐{local.get('delight', 0):.1f})")


def _local_reason(local: dict) -> str:
    """本地裁判的一句话理由（落库成 candidate_pool.reason，面板卡片直接显示）。

    2026-12-20 第 10 条：sc_local.judge 让模型把理由写在 why（「先写 why，最后写
    score」），comment 只是 12 字内旁白、模型经常不填；但落库只读了 comment，
    于是本地定稿在面板上全是「（无理由）」。这里优先用 why，再把 comment 里的
    补充旁证（影视截图/清晰度等前缀）拼上，去重、限 80 字。
    """
    why = str((local or {}).get("why") or "").strip()
    com = str((local or {}).get("comment") or "").strip()
    if why and com and why not in com and com not in why:
        return f"{com}｜{why}"[:80]
    return (why or com)[:80]


def _local_fail_why(local: dict, has_images: bool, brief: bool = False) -> str:
    """本地这一票为什么没成——按真实原因说，别一律写成「离线」。

    「本地模型离线」这句话以前是无条件写死的：只要分是启发式给的就这么写。
    可实际上「没装」「没启动」「超时」「模型只吐了思考过程」是四件不同的事，
    排查方向完全不同。用户看到「明明载入了、试聊还成功，怎么离线」，
    问的其实是这句假话。
    """
    engine = str((local or {}).get("engine") or "")
    fail = str((local or {}).get("fail") or "")
    if not engine.startswith("heuristic"):
        return ""
    # 兼容老记录：2026-12 之前写的是「本地模型离线 / 已从搬屎卸载」，
    # 库里存着的旧候选还要能正确解释，不能因为改了文案就全变成「没答上来」。
    if "已从搬屎卸载" in engine or "视觉语言模型已卸载" in engine:
        what = "本地视觉语言模型（VLM）已被手动卸载（点「载入」或重启才重新接）"
    elif "本地模型离线" in engine or "视觉语言模型未连接" in engine:
        what = "本地视觉语言模型（VLM）没在运行" + (f"（{fail[:40]}）" if fail else "")
    elif "只输出了思考过程" in fail:
        what = "本地裁判把输出全用在思考上，JSON 被截断"
    elif "ReadTimeout" in engine or "Timeout" in engine or "timed out" in fail:
        ms = float((local or {}).get("ms") or 0)
        what = f"本地裁判 {ms / 1000:.0f} 秒没答完（超时）" if ms else "本地裁判超时"
    elif "ConnectionError" in engine or "Max retries" in engine:
        what = "本地服务连不上"
    elif "没返回 JSON" in fail or "无法解析" in fail:
        what = "本地裁判没给出能解析的 JSON"
    elif fail:
        what = f"本地裁判报错：{fail[:40]}"
    else:
        what = "本地裁判没答上来"
    if brief:
        return what
    return what + ("，规则看不见画面 → 改送云端看图定分类" if has_images else "，改用规则粗估")


def _route_why(route: dict, local: dict, score: float) -> str:
    """一句话说清「这条为什么走了这条路」，落进 extra 给面板和日志用。

    面板上那个「云端定稿」标签本身不解释任何东西：本地明明在跑、为什么还上云？
    三种答案长得一模一样——本地判了 5.0 分踩着谷时门槛、本地模型压根没答上来、
    峰时太贵先用本地结论。以前只有写到日志里的半句，翻不到就只能来问。
    这里把「本地说了几分」「本地是谁判的」和「路由怎么算的」并成一句。
    """
    why = str(route.get("reason") or "")
    try:
        lscore = float(local.get("share") or 0)
    except (TypeError, ValueError):
        lscore = 0.0
    rough = str(local.get("engine") or "").startswith("heuristic")
    # 「规则初筛」四个字太含糊：用户看不出是「本地 VLM 没开」还是「本地图片分类也没跑」。
    # 面板上默认只知道「本地模型离线」，而图片分类模型明明可能在判图。这里把主体点出来。
    lead = (f"规则初筛（本地 VLM 未连） {lscore:.1f} 分" if rough
            else f"本地裁判（VLM） {lscore:.1f} 分")
    if "本地图片分类" in why:
        # 分数是规则给的，但分类是图片分类给的——不说这一句，卡片上会像
        # 「规则瞎猜了一个分类」，用户就不敢信那 7 分。
        lead = lead.replace(" 分", " 分（分类来自本地图片分类）", 1)
    if route.get("route") == "api":
        lead += f" → 云端定稿 {score:g} 分"
    return f"{lead}｜{why}" if why else lead


def _kw_text(keywords: list, n: int = 4) -> str:
    """日志里的「#标签」串。受 keywords.in_log 控制，关掉就返回空串。"""
    if not sc_ocr.kw_opts(_cfg)["in_log"]:
        return ""
    tags = [f"#{k}" for k in (keywords or [])[:n] if k]
    return " ".join(tags)


def _kw_list(keywords: list) -> list:
    """发给面板的关键词。keywords.in_panel 关掉就发空，前端不用再自己判断。"""
    return list(keywords or []) if sc_ocr.kw_opts(_cfg)["in_panel"] else []


def _extra_brief(recon: dict, keywords: list, vl: dict, agg: dict | None = None,
                 ss: dict | None = None, role_text: str = "") -> str:
    """AI 提示词里的「侦察兵战报」。keywords.to_cloud 关掉时只去掉关键词那行，OCR 原文照留。

    role_text 是 sc_anime 认出的 `[二次元角色] …`：以前只进本地裁判的 OCR 文本，
    云端定稿根本看不到；现在单独写一行进战报，云端也能拿角色/作品当画面证据。
    """
    bits = []
    if agg and agg.get("parts", 0) > 1:
        # 聚合后的内容不能只报「一条」：模型得知道这是同一个人在短时间内发的几条，
        # 否则它会把配文和图分开理解，判成两条各自的残缺内容。
        bits.append("来源形态：" + sc_aggregate.agg_brief(agg)
                    + "，同一人在短时间内发出。先判这几条是不是同一件事："
                      "是就作为一条完整内容判，不是就各判各的")
        # 关联性：同一个人连发 ≠ 同一件事。实测一包「精致 coser + 抽象真人特写」
        # 两张毫不相干的图，模型硬编了「强烈反差」当卖点，8 分发了出去。
        # agg["images"] / agg["texts"] 是**数量**（sc_aggregate._flush 里 int(n_img)），
        # 不是列表——这里按数量取，按列表取会直接 TypeError。
        _n_img = int(agg.get("images") or 0)
        _has_text = int(agg.get("texts") or 0) > 0
        if _n_img >= 2:
            # 长短两版合并成一句：具体「怎么判成套」写在系统提示词里，
            # 这里只说这一包的形态，免得同一套口径每次上云讲两遍。
            bits.append(
                f"这一包是同一人短时间内发的 {_n_img} 张图"
                + ("（带配文）：按上面的成套判据先判成不成套——看配文关系词，"
                   "也看画面是否对应、对比、递进、互补；成套整套判，"
                   "不成套按最值得发的一张判，别硬编反差。" if _has_text else
                   "（没有配文）：按画面判成不成套——同一组连拍、同一场景、同一段对话就是一套；"
                   "不成套只按最值得发的一张判，别把「几张图凑一起」当反差。"))
    if agg and agg.get("same_series"):
        bits.append("这一串是本地判定的同条/同种/同类史：整串按一个整体判一次，"
                    "结论与分数整串共用，不要因为「条数多」加分或减分。")
    if agg and agg.get("split"):
        sp = agg["split"]
        # 九宫格拆组时，模型很容易把「这不是全部图」当成「内容不完整」而压低分。
        # 明确告诉它：只看这一组的图，按这组自身是否成立来判。
        bits.append(f"这一条只是同一次连发里的第 {sp.get('of')}/{sp.get('total')} 组："
                    "请只按本组这几张图判断是否成立，不要因为「图不全」降低分数")
    if agg and agg.get("batch"):
        # 2026-12-22 需求 7：同一次连发拆出的 A/B/C 是各自独立的 cid，只判这一条。
        # 不写这条的话模型可能拿同批别条的印象来概括本条（或者因为「同一人还发了别的」压分）。
        _b = agg["batch"]
        bits.append(f"这一条只是同一次连发拆出的第 {_b.get('of')}/{_b.get('total')} 条独立内容"
                    "（同批其他条各自另判、各自 cid）：只按本条自己的图文判分类和分数，"
                    "不要用同批其他条的分数或分类概括它，也不要因为同批有别的条就加减分。")
    if ss and ss.get("hit"):
        # 剧照字幕只在「判不准」时才追加判据：pass 的已经够清楚，多写一段只是白花字。
        # 以前这里是二元判断——没梗一票否决压到 2.5 分，把金句和过场一起砍了。
        if ss.get("hint"):
            bits.append("这是影视截图的字幕。" + ss["hint"])
        else:
            bits.append(f"这是影视截图的字幕（本地判为 {ss.get('share_level') or '—'}）。")
    if role_text:
        _rt = str(role_text).replace("[二次元角色]", "").strip()
        if _rt:
            # 放在图内文字/画面描述前面：角色名短、价值高，别被后面几百字挤掉截断
            bits.append("二次元角色（本地标签模型识别，可信度中等）：" + _rt[:160])
    if recon.get("text"):
        bits.append("图内文字：" + recon["text"][:400])
    if vl.get("ok") and vl.get("text"):
        bits.append("画面描述：" + vl["text"][:300])
    if keywords and sc_ocr.kw_opts(_cfg)["to_cloud"]:
        bits.append("关键词：" + "、".join(keywords[:8]))
    ctx = sc_aggregate.context_text(agg or {}, _cfg)
    if ctx:
        # 只作参考：别人的话不是内容的一部分，不能跟着一起搬
        bits.append("同一时段的旁人对白（仅背景参考，不要当成内容本身）：\n" + ctx)
    return "\n".join(bits)


def _evidence(agg: dict | None, ss: dict | None, tflag: dict | None,
              local: dict | None = None, route_why: str = "",
              punch: dict | None = None, fact: dict | None = None,
              vt_no_review: str = "") -> dict:
    """判分旁证：落库给面板看「这个分数是怎么来的」。

    不做这些就不能解释「为什么这条 5 分」——是连发凑成套加了分，
    还是影视截图被压了分，还是纯文字判不准只走了本地。
    """
    d: dict = {}
    # 本地裁判这一票的证据。以前 engine 列被最终引擎（cloud）覆盖，面板上
    # 只看得到「云端定稿」，看不出**本地到底判了几分、用的是模型还是粗估**，
    # 于是每次都要人回来问「不是载入了吗怎么还上云」。两件事要分开记：
    # 落库的 engine 说的是这一条最后是谁定的稿，这里的 local 说的是上云之前本地说了什么。
    if local:
        d["local"] = {"share": local.get("share"), "score": local.get("score"),
                      "kind": local.get("score_kind"), "engine": local.get("engine") or "",
                      "ms": local.get("ms") or 0, "category": local.get("category") or "",
                      "fail": local.get("fail") or "",
                      # 模型回退说明：单独字段，不进 engine（engine 会显示在分数仪表盘标题上）
                      "engine_note": local.get("engine_note") or ""}
        # 2026-12-26：本地裁判的「值不值得发 / 分享理由」也落库，面板能看出
        # 「本地判 worth=false 被压 4 分」「本地有什么理由而云端不认」是哪一步的事
        if local.get("worth") is not None:
            d["local"]["worth"] = local.get("worth")
        if local.get("why_share") is not None:
            d["local"]["why_share"] = list(local.get("why_share") or [])
    if route_why:
        d["route_why"] = str(route_why)[:160]
    if vt_no_review:
        # 图片分类模型判「趣图/短篇单图/思维视野」本该交云端复核，没配 key 就退回本地分。
        # 这行只是提醒，不动分数：面板得能区分「本地判它不好笑」和「根本没人复核」。
        d["vt_no_review"] = str(vt_no_review)[:200]
    if agg and (agg.get("parts", 0) > 1 or agg.get("split") or agg.get("batch")):
        d["agg"] = {"parts": agg.get("parts"), "images": agg.get("images"),
                    "texts": agg.get("texts"), "has_text": agg.get("has_text"),
                    "span": agg.get("span"), "why": agg.get("why")}
        # 图太多被拆成几组时，告诉面板「这是第几组」，否则人看不出为什么同一次连发
        # 会冒出三条候选、每条只带几张图。
        if agg.get("split"):
            d["agg"]["split"] = agg.get("split")
        # 2026-12-22 需求 7：同一次连发拆出的独立内容（A/B/C），各自 cid 各自评分。
        if agg.get("batch"):
            d["agg"]["batch"] = agg.get("batch")
        # 2026-12-26：由连发整包拆出来的子事件，记下原来整包几条/几张，面板能解释
        # 「为什么同一次连发会冒出几条候选、每条还各自不同命」
        if agg.get("split_from"):
            d["agg"]["split_from"] = dict(agg.get("split_from") or {})
    if ss and ss.get("hit"):
        d["screenshot"] = {"hit": True, "score": ss.get("score"), "action": ss.get("action"),
                           "hits": ss.get("hits") or [], "why": ss.get("why") or "",
                           # 分享性判得出来的点数与命中类别；以前存的是一句「有无爆点」
                           "share": ss.get("share"), "share_level": ss.get("share_level"),
                           "share_cats": [c[1:] for c in (ss.get("share_cats") or [])]}
    if tflag:
        d["text_only"] = {"kind": tflag.get("kind"), "score": tflag.get("score")}
    if punch:
        # 笑点：quote=模型抄的那句，ok=原文里真找到了（找不到就是编的），
        # type=梗型枚举。只给面板和日志看，不参与任何判定。
        d["punch"] = {"quote": punch.get("quote") or "", "type": punch.get("type") or "",
                      "why": punch.get("why") or "", "ok": bool(punch.get("ok"))}
        if punch.get("source"):
            d["punch"]["source"] = punch.get("source")
    if fact:
        # 查真假：只落在旁证里，不进分类、不进分数。审核群看到「存疑」会自己去看，
        # 看到「假」也知道该拿什么反驳——这比一个孤零零的分数有用。
        d["fact"] = {"verdict": fact.get("verdict") or "",
                     "basis": fact.get("basis") or "",
                     "source": fact.get("source") or "",
                     "mode": fact.get("mode") or "",
                     "claim": fact.get("claim") or "",
                     "supported_parts": list(fact.get("supported_parts") or []),
                     "unsupported_parts": list(fact.get("unsupported_parts") or []),
                     "silent": bool(fact.get("silent"))}
    return d


def _sharpness_of(paths: list) -> float | None:
    """画面清晰度 0~1（越大越清楚）。0 token：灰度图的拉普拉斯响应方差。

    判「糊」不需要原分辨率，缩到 480 宽足够；取前 3 张里最清楚的一张
    （一包里有一张清楚的，这条就不算糊图）。
    依赖缺失或读图失败返回 None，调用方当作「没测」处理，绝不因此压分。
    """
    try:
        import numpy as np
        from PIL import Image
    except Exception:  # noqa: BLE001
        return None
    best = None
    for p in (paths or [])[:3]:
        try:
            with Image.open(p) as im:
                im = im.convert("L")
                w, h = im.size
                if w > 480:
                    im = im.resize((480, max(1, int(h * 480 / w))))
                a = np.asarray(im, dtype=np.float32)
            if a.shape[0] < 3 or a.shape[1] < 3:
                continue
            lap = (a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:]
                   - 4.0 * a[1:-1, 1:-1])
            var = float(lap.var())
            # 经验映射：方差 < 15 基本是糊的（大片纯色/失焦），> 400 很锐利。
            n = min(1.0, max(0.0, (var - 15.0) / 385.0))
            best = n if best is None else max(best, n)
        except Exception:  # noqa: BLE001
            continue
    return best


def _cloud_images(images: list, recon: dict, local_vl_ok: bool, has_body: bool,
                  agg: dict | None = None, force: bool = False,
                  known: bool = False, need_image=None) -> list:
    """视觉策略：默认不传图，只有本地两层都看不懂时才让云端看一眼。

    2026-12-26 新增 need_image 优先级（本地 VLM 裁判顺带输出的信号）：
    本地裁判靠「正文 + 图内文字」已经能正确打分（need_image=False）→ 不传图，省 token；
    看点藏在画面里、文字说不清（need_image=True）→ 必须传图给云端兜底，不误判。
    这个信号免费（本地 VLM 同一次调用产出），是「省 token 又不漏判」的关键闸门：
    只有它明确判 False 才敢不传图，缺省/None 一律回落旧逻辑（宁可传）。

    聚合后放宽一档：一梭子里有 4 张图的，只给云端看 1 张会漏掉另一半信息，
    但也没必要全给——2 张代表图是「够判断」和「不多花钱」的折中。

    force=True 表示「这一次必须看图」：本地模型离线时，启发式只有配文可读，
    分类全靠猜；省下这张图的 token，换来的是整条内容被归错类、判死。
    known=True 表示这张图以前判过、分类已知：这时候连 force 都不用管，
    图不用再看，把历史分类写进战报即可。
    """
    if not images or known:
        return []
    policy = str((_cfg.get("vision") or {}).get("policy", "auto"))
    cap = max(0, int((_cfg.get("vision") or {}).get("max_images", 1) or 0))
    if agg and agg.get("parts", 0) >= 2:
        # 连发聚合后默认「全看」：一梭子里哪几张是同一个看点，只看 1~2 张代表图
        # 根本判不出来——实测一包两张毫不相干的图，模型硬编出「精致 coser 与
        # 抽象真人的强烈反差」当卖点，8 分发了出去。
        # 前面的 auto 前置判断（本地 OCR / 本地视觉已看懂、正文够长）照旧生效，
        # 那一层才是省钱的闸门；这里不再按张数截。
        cap = max(cap, len(images))
    if policy == "never" or cap == 0:
        return []
    if policy == "always" or force:
        # 经典模式：一律让云端看图，上限走 llm_max_images。
        # vision.max_images 是 auto 模式的保守值（默认 1），拿它当 always 的上限，
        # 等于把「整条图都给云端」写成了「只看一张」——这个字段以前根本没人读。
        # force 是「本地瞎猜救回来」的那一档：只传 max_images 张，够定分类就行。
        if policy == "always":
            cap = max(cap, int(_cfg.get("llm_max_images", 3) or 3))
        return images[:cap]
    # need_image 第一优先（auto 模式下）：本地裁判明确说「文字够，不用看图」→ 不传；
    # 明确说「必须看图」→ 传。只有缺省（None）才落到下面旧的三条启发式。
    if need_image is False:
        return []
    if need_image is True:
        return images[:cap]
    # auto：本地 OCR 成功 → 不传；本地视觉成功 → 不传；正文够长 → 不传
    # 「OCR 成功」要按字数算：只读到「THE END」「+86」这种水印/控件文字，
    # 说明图里没有可用信息，这时候不传图等于让云端对着一张白纸判分类。
    ocr_len = len(str(recon.get("text") or "").strip())
    if recon.get("ok") and ocr_len >= 12:
        return []
    if local_vl_ok:
        return []
    if has_body and ocr_len > 40:
        return []
    return images[:cap]


def _keep_sel(raw, n: int) -> list | None:
    """把模型给的 keep 解析成 0-based 下标；None = 不分图（没给 / 全留 / 看不懂）。

    模型写什么的都有：数组 [1,3]、字符串 "1,3"、"图1和图3"、"全部"。
    只有能明确读懂「少留几张」时才返回列表——看不懂就当它没说。
    宁可整包发出去，也不能因为一句解析失败把图删光。
    """
    if n < 2 or raw is None:
        return None
    if isinstance(raw, str):
        t = raw.strip()
        if not t:
            return None
        if any(k in t for k in ("全部", "全留", "都留", "all", "All", "ALL")):
            return None
        parts = re.findall(r"\d+", t)
    elif isinstance(raw, (list, tuple)):
        if not raw:
            return None
        parts = []
        for x in raw:
            parts.extend(re.findall(r"\d+", str(x)))
    elif isinstance(raw, int):
        parts = [str(raw)]
    else:
        return None
    idx: list = []
    for p in parts:
        try:
            i = int(p) - 1
        except (TypeError, ValueError):
            continue
        if 0 <= i < n and i not in idx:
            idx.append(i)
    if not idx or len(idx) >= n:
        return None
    return idx


def _set_hint(text: str) -> str:
    """配文里的「关系词」保险丝：云端说要拆，但配文明确是成套 → 不拆。

    主判据是云端看图判成套（画面是否对应/对比/递进/互补），不是这张词表。
    这里只兜一类明确写出来的关系词：配文说「情侣/配对/同款/前后对比/第X张」……
    云端只按单张看，很容易把铺垫判成凑数（2026-12-13 #554：情侣头像只剩特朗普）。

    **「头像」不算关系词**：换个头像、求头像、头像截图都不是成套，写进来只会
    把不相干的几张硬绑在一起。宁可漏保一次，也别乱保。
    """
    t = (text or "")[:200]
    for w in ("情侣", "配对", "一对", "同款", "配套", "前后对比", "一组",
              "连拍", "系列", "分镜"):
        if w in t:
            return w
    m = re.search(r"第[一二三四五六七八九十\d]{1,3}张", t)
    return m.group(0) if m else ""


def _apply_keep_images(images: list, seen: list, keep_idx, *, group_name: str = "",
                       raw_id: int | None = None, agg: dict | None = None,
                       text: str = "") -> list:
    """按云端的 keep 裁掉这条里「不值得转」的图。

    只裁这次真给云端看过的（seen）：没上传的图模型没见过，
    不能因为没出现在 keep 里就被当成「不该留」。
    裁完一张不剩时反过来不裁——那是「这条压根没图值得发」，
    该由分数说话，而不是让投放端拿到一条只剩文字的残骸。
    """
    if keep_idx is None or len(seen) < 2:
        return images
    set_word = _set_hint(text)
    if set_word:
        # 保险丝，不是主判据：云端看图判「成套」才是主判据，这里只兜
        # 「配文白纸黑字写着关系（情侣/配对/第X张）却还是被拆」这一种错。
        # 只影响「这条带几张图」，不会把别的消息的图并进来——图本来就同一条。
        log(f"[keep] {group_name} 配文有明确关系词（「{set_word}」）→ 不拆，"
            f"{len(images)} 张全留（云端原本点名留 "
            f"{len([i for i in (keep_idx or []) if 0 <= i < len(seen)])} 张）")
        return images
    keep_paths = [seen[i] for i in keep_idx if 0 <= i < len(seen)]
    if not keep_paths:
        return images
    drop = {p for p in seen if p not in set(keep_paths)}
    new = [p for p in images if p not in drop]
    if not new or len(new) == len(images):
        return images
    log(f"[keep] {group_name} 云端看过 {len(seen)} 张，留 {len(keep_paths)} 张，"
        f"本条 {len(images)} → {len(new)} 张｜摘掉："
        + "、".join(os.path.basename(p) for p in drop)
        + "（原图仍在 data/images，只是这条不再带它）")
    if raw_id:
        with db() as conn:
            conn.execute("UPDATE raw_messages SET image_path=?, image_paths=? WHERE id=?",
                         (new[0] if new else "", json.dumps(new, ensure_ascii=False), raw_id))
    if agg is not None:
        agg["images"] = len(new)
    return new


def _pick_category(hint: str, fallback: str = "见闻") -> str:
    cats = _cfg.get("categories") or {}
    for name in (hint, fallback, "搞笑", "离谱", "见闻"):
        name = sc_config.canonical_cat(name) if name else ""
        if name and name in cats:
            return name
    return sc_config.canonical_cat(hint) or fallback


def _score_evt_meta(sender, nickname, msg_id, text) -> dict:
    """SSE 打分事件顺带带上发送者/消息号/原文。

    以前实时冒出来的候选只带分数和理由：页面不刷新的话，新条目永远缺
    「发送者 / 消息 xxx / 查看原文」，跟刷新后从 /api/candidates 读到的同一张卡
    长得不一样（用户 2026-12-22 00:49 截图问「这两条怎么没有显示发送者」）。
    """
    return {
        "sender_name": str(nickname or "")[:40],
        "sender_uin": _mask_uin(sender) if sender else "",
        "msg_id": int(msg_id or 0) or 0,
        "text": str(text or "")[:1200],
        "created_at": now_str()[5:16],
    }


def _mask_hits_text(text: str, words) -> str:
    """把文本里命中的敏感词打码（保留首字，其余 *）；没词/没命中原样返回。

    2026-12-26 用户要求：原文按隐私设置不落库，只显示「（原文未保存）」时判断是不是
    误判还得回源群翻；这里给一份先 anonymize、再把命中词打码的片段，上下文可读。
    """
    s = str(text or "")
    ws = sorted({str(w).strip() for w in (words or []) if str(w).strip()}, key=len, reverse=True)
    if not s or not ws:
        return s

    def _mk(m):
        t = m.group(0)
        return "*" if len(t) <= 1 else (t[0] + "*" * (len(t) - 1))

    try:
        return re.sub("|".join(re.escape(w) for w in ws), _mk, s, flags=re.IGNORECASE)
    except re.error:
        return s


def _mask_snippet(text: str, words, limit: int = 420) -> str:
    """命中词打码后的原文片段；长文围绕第一处命中截一段（前后加 …）。"""
    s = _mask_hits_text(text, words)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= limit:
        return s
    i = s.find("*")
    if i < 0:
        return s[:limit] + "…"
    start = max(0, i - 100)
    end = min(len(s), start + limit)
    return ("…" if start > 0 else "") + s[start:end] + ("…" if end < len(s) else "")


def _record_blocked(group: int, group_name: str, sender: int, nickname: str,
                    text: str, hits: list, codes=None, code_words=None,
                    status: str = "blocked", note: str = "", story_key: str = "",
                    raw_words=None) -> int:
    """敏感词/窄硬规则命中：留一条脱敏记录，标 blocked，原文按 privacy 配置决定存不存。

    为什么会走到这里就返回：这一步在下载图片之前，所以命中的内容一张图都不会落地，
    也不会有 OCR / 模型调用 —— 0 token、0 磁盘、0 转发。

    status="quarantined" 用于「只命中品类词、没有交易动作」：不直接删，留档到隔离区，
    你点一下还能手动发。拦和隔离的区别不是手松手紧，是「有没有可能是我看漏了」。

    推审核群的规则（2026-12-19 第 14 条）：只有 blocked，或 quarantined 但原文 >= 30 字
    （带上下文，可能是讨论/新闻）才推；quarantined 的短句只进隔离区，不推审核群。
    """
    codes = [str(c) for c in (codes or [])]
    keep_raw = bool((_cfg.get("privacy") or {}).get("keep_raw_source_text", False))
    body = anonymize((text or "")[:2000], sender, nickname) if keep_raw else ""
    # 2026-12-26：原文不落库时，留一份「命中词打码」的上下文片段（先脱敏再打码），
    # 隔离区/拦截列表直接显示，用户不用回源群就能判断是不是误判。
    _masked = ""
    _anon_all = anonymize((text or "")[:2000], sender, nickname) if text else ""
    _mask_words = [str(w) for w in (list(code_words or []) + list(hits or [])
                                    + list(raw_words or [])) if str(w or "").strip()]
    if _anon_all and _mask_words and _mask_hits_text(_anon_all, _mask_words) != _anon_all:
        _masked = _mask_snippet(_anon_all, _mask_words)
    msg_hash = hashlib.sha1(("blocked|" + (text or "") + f"|{sender}").encode("utf-8")).hexdigest()
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO seen_messages (msg_hash,created_at) VALUES (?,?)",
                     (msg_hash, now_str()))
        cur = conn.execute(
            "INSERT INTO raw_messages (source_group,message_type,content_text,image_path,image_paths,"
            "video_urls,forward_nodes,source_msg_id,forward_summary,msg_hash,status,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (group, "text", body or "（原文未保存 · 命中敏感词）", "", "[]", "[]", "[]",
             None, "", msg_hash, status, now_str()))
        raw_id = int(cur.lastrowid)
    if codes:
        label = sc_safety.code_label(codes[0])
        # 硬规则命中的词优先写出来：用户需要知道是哪个字踩的线，不然只能来问。
        _words = [str(w) for w in (code_words or []) if str(w)] or [str(h) for h in hits[:3]]
        reason = f"因【{label}】被拦" + ("：" + "、".join(_words) if _words else "")
    else:
        reason = "敏感词：" + "、".join(str(h) for h in hits[:5])
    if note:
        reason = f"{reason}（{note}）"
    # 硬规则码本身限定了适用类别，取第一个当展示用的 kind
    kind_guess = ""
    if codes:
        kinds = sc_safety.CODES.get(codes[0], ("", "", ""))[1]
        kind_guess = kinds.split()[0] if kinds else ""
    cid = save_candidate(raw_id, group, category="敏感", score=0, reason=reason, roast="",
                         local={}, keywords=[str(h) for h in hits[:5]], ocr_text="",
                         route=("blocked" if status == "blocked" else "quarantined"),
                         engine="keyword", status=status, defer_reason=reason,
                         block_reason=(codes[0] if codes else ""),
                         sensitive_kind=kind_guess, safety_role=("main" if codes else ""),
                         extra=({"mask_text": _masked} if _masked else None),
                         story_key=story_key)
    log(f"[{'blocked' if status == 'blocked' else 'quarantine'}] {group_name} #{cid} {reason} → "
        + ("已拦截，不发任何群；隔离区能看到这条记录（原文与图按隐私设置未落地）"
           if status == "blocked" else
           "已隔离，不发任何群；你在隔离区点一下才能发出去"))
    # 2026-12-19 第 14 条：不再「命中就推审核群」——那样一句两三个字的短句也会把审核群刷屏。
    #   · blocked（硬规则 / 红线配动作）：真拦了，推一份让群里知道刚才挡了什么；
    #   · quarantined（只提到词、没有动作）：短句（< 30 字）只留档进隔离区、不推审核群，
    #     带上下文的长句（>= 30 字，可能是讨论/新闻/影评）才推，方便人工瞄一眼。
    _push = (status == "blocked") or (len((text or "").strip()) >= 30)
    if _push:
        _title = (("关键词拦截·" + sc_safety.code_label(codes[0])) if codes
                  else ("敏感词拦截" if status == "blocked" else "敏感词留档"))
        _rv = _review_text(None, category="敏感", score=None, reason=reason,
                           group_name=group_name, group=group, nickname=nickname,
                           title=_title, cid=cid,
                           layer=("本地规则引擎（窄硬规则）" if codes else "本地规则引擎（敏感词）"),
                           rule=(sc_safety.code_label(codes[0]) if codes else "敏感词"),
                           evidence=("命中词：" + "、".join((list(code_words or []) or [str(h) for h in hits[:5]])[:5])),
                           orig_masked=_masked)
        # 2026-12-24 第 8 条：早拦截也把原文带进审核消息（只在内存里带上，
        # 是否落库仍由 privacy.keep_raw_source_text 决定）。
        _otxt = anonymize((text or "")[:2000], sender, nickname) if (
            (_cfg.get("privacy") or {}).get("anonymize_sender", True)) else (text or "")[:2000]
        notify_review(_rv, [], cid=cid, orig_text=_otxt)
    else:
        log(f"[quarantine] {group_name} #{cid} 短句只留档 → 不推审核群"
            f"（隔离区能看到；想推可调敏感内容页的说明）")
    sc_bus.emit("score", {"id": cid, "group_name": group_name, "source_group": group,
                          "category": "敏感", "score": 0, "share": 0, "keywords": hits[:5],
                          "reason": reason, "status": status,
                          "route": ("blocked" if status == "blocked" else "quarantined"),
                          "engine": "keyword", "block_reason": (codes[0] if codes else ""),
                          "disposition": ("敏感已拦截" if status == "blocked" else "敏感已隔离"),
                          **_score_evt_meta(sender, nickname, 0, "")})
    return cid


def _score_of(local: dict) -> float:
    """本地那条链给出的分，保留一位小数。

    以前这里是 int(round(...))，两个坑：
      · 4.5 被银行家舍入成 4，正好卡在门槛上（floor=4.5）却判不过；
      · 4.4 存成 4，面板写「差 1.0 分」而实际只差 0.6。
    分本身是连续的，存的时候没必要先截断——比较和展示都按 float 走。
    """
    v = local.get("score")
    if v is None or v == "":
        v = local.get("share", 0)
    try:
        return round(max(0.0, min(10.0, float(v or 0))), 1)
    except (TypeError, ValueError):
        return 0.0


def _funny_delight_cap(local: dict, cfg: dict, group_name: str = "") -> bool:
    """搞笑只收好笑的：乐分低于线就压到 1.9（当场判死，不送云端）。

    为什么要有这一刀：heuristic 的「增（信息量）」对满屏文字的图天然高——
    商品页 增 6.8、乐 1.7，_blend 仍给 5.9，再叠「图文成套 +0.8」就过了搞笑线。
    图片分类模型那条路只贡献了零星几条，这才是误发的大头。

    只在规则初筛（heuristic）给了乐分时生效：模型分支没有 delight 这个分项，
    不能拿 0 当「不好笑」。放在关键词直通之前，用户点名要的仍然可以覆盖这一刀。
    """
    need = float(((cfg.get("funny") or {}).get("min_delight", 2.0)) or 0)
    if need <= 0:
        return False
    # 只对「搞笑」生效，但分类判断交给调用点（这里保持纯规则，方便单测）。
    if local.get("delight") is None:      # 模型分支：没有这个分项，不判
        return False
    try:
        fd = float(local.get("delight"))
    except (TypeError, ValueError):
        return False
    if fd >= need:
        return False
    old = float(local.get("share") or 0)
    if old <= 1.9:                        # 本来就死了，别重复写日志
        return False
    local["share"] = 1.9
    local["score"] = 1.9
    if group_name:
        log(f"[funny] {group_name} 乐分 {fd:.1f} < {need:g} → 分数 {old:.1f} → 1.9"
            f"（搞笑只收好笑的）")
    local["comment"] = f"乐分{fd:.1f}·不好笑｜" + (local.get("comment") or "")
    return True


# 图片分类模型在这些栏上判不准：要么实测 top-1 是商品页/票务/币价/直播界面
# （趣图/短篇_单图/思维视野），要么栏目本身跟「值不值得发」无关（壁纸/女仆/
# 修女/无色之色/神椿/撩人心弦）。一律不抬分、采纳分类后交云端看一眼。
# 参数也从面板删了，不再给用户「调低了就直通」的口子。
VT_CLOUD_ACTIONS = ("pass_funny", "pass_single", "pass_knowledge", "pass_cloud")


def _vt_known_local(vt: dict) -> bool:
    """图片分类模型是不是真的认出了这一栏（内容派 / 其余二次元）。"""
    return (vt or {}).get("action") in ("pass_content", "figure")


def _vt_can_finalize(vt: dict, local: dict) -> bool:
    """「图片分类认得 + 分数不是猜的」才允许本地定稿。

    分类模型（SigLIP）只回答「像哪一栏」，不回答「好不好笑、值不值得发」；
    抬分下限早就不保送了，它最多把分抬到 floor_min（出厂 5.0）。
    本地 VLM 没连时分数是拿配文猜的（score_kind=heuristic），拿它定稿的后果
    不是「判得严」，是「一包多图共用一个瞎猜分」：2026-12-13 16:44 的 #544，
    四张互不相干的图 + 一句配文并成一包，图片分类判「二次元图」→ 本地定稿 5.9 分
    整包判死；同一梭子里单图的几条都走了云端，其中一条拿到 7 分。
    """
    if not _vt_known_local(vt):
        return False
    # heuristic=规则猜的（本地 VLM 没连），floor=分类下限顶上来的（不是任何人判的）。
    # 这两种分都只能用来排队，不能决定发不发。
    return str((local or {}).get("score_kind") or "") not in ("heuristic", "floor")


def _all_to_cloud_mode(cfg: dict, local: dict, vt: dict | None = None) -> bool:
    """本地 VLM 没连时，是否把这一条的判定押到云端。纯逻辑，方便单测。

    以前这里给「图片分类模型认得的两类」开后门：分类（SigLIP）跟 VLM 在不在线无关，
    押过去是白花一次调用。但**分类可信 ≠ 分数可信**——后门留着，多图包就会拿
    一套规则瞎猜的分统一定稿（#544 就是这么死的）。
    猫眼（分类）可以借，秤（分数）不能借：本地没秤，就把秤交给云端。
    """
    lm = (cfg or {}).get("local_model") or {}
    if str(lm.get("decide") or "local") != "local":
        return False
    if not str((local or {}).get("engine") or "").startswith("heuristic"):
        return False
    if not sc_vlmapi.primary(cfg):
        return False
    if sc_pricing.cloud_policy(cfg) != "offpeak_only":
        return False
    return True


def _vt_cloud_promote(route: dict, vt_cloud: bool, kw_hit: bool, cfg: dict) -> dict:
    """图片分类模型判「本地判不准的那几栏」→ 交云端看一眼。纯逻辑，方便单测。

    包含：趣图/短篇_单图/思维视野（实测 top-1 是商品页/票务/直播），
    以及 2026-12-13 补进来的壁纸/女仆/修女/无色之色/神椿/撩人心弦
    （栏目名本身跟「值不值得发」无关，本地分不可信）。

    两个不动：关键词命中（用户点名要的，9.-5 也让过它，这里不能反过来推翻）、
    没配 key（退回本地分，至少还能发出去）。

    没配 key 时**不改路由**，只挂一个 _vt_no_key 标记给调用方：
    这一条本该由云端复核，最后成了本地终审。不标出来，面板上那个 1.9 分
    会被当成「本地判它不好笑」，而真正的根因是「没人推翻它」。
    """
    if not vt_cloud or kw_hit:
        return route
    if route.get("route") == "api":
        return route
    if not sc_vlmapi.primary(cfg):
        return dict(route, _vt_no_key=True)
    return dict(route, route="api",
                reason="图片分类模型判的这栏本地判不准（趣图/短篇单图/思维视野/壁纸女仆等），交云端看一眼")


def _only_offpeak_gate(route: dict, cfg: dict, now=None) -> tuple:
    """该花云端的条目，在峰时改成「先存着」。返回 (route, 是否改了)。

    这不是省钱的小把戏，是用户定的口径：**只在谷时花云端**。分数只决定发不发，
    什么时候花钱由时段决定。所以这个闸门不看 share、不看分类、不看置信度——
    走到这里还挂着 api，就说明「该上云」已经定了，剩下的只是排队。

    例外：当前这家接口不在「峰谷清单」里（智谱那种白嫖额度）就不排队——
    陪等到夜里不会省一分钱，只会让内容发得更晚。
    """
    if route.get("route") != "api":
        return route, False
    if not sc_vlmapi.primary(cfg):
        return route, False
    if sc_pricing.cloud_timing(cfg, now, sc_vlmapi.provider_key(cfg)) != "defer":
        return route, False
    return (dict(route, route="defer",
                 reason=(route.get("reason") or "") + "｜峰时不花钱，等谷时送云端"), True)


def _local_decide_route(route: dict, local: dict, cfg: dict, *, vt_cloud: bool = False,
                        kw_hit: bool = False, ss: dict | None = None) -> tuple:
    """「谁来定稿」这一步：返回 (新 route, 要不要强制传图给云端)。

    local（出厂默认）= 本地直接定稿，不送云端；只有它自己报的把握低于
    unsure_conf 时才改送云端复核。auto = 老逻辑（峰谷门槛说了算），这里不动。

    三个例外不该被这个开关翻掉：
      · vt_cloud：图片分类模型判「趣图/短篇单图/思维视野」，这三类必须上云（9.-2c 定了）；
      · kw_hit：关键词命中，用户明确要它，不花 token；
      · 影视截图按开关不送云端。
    """
    lm = cfg.get("local_model") or {}
    if str(lm.get("decide") or "local") != "local":
        return route, False
    # 只处理 api：defer 是「已经定了要上云、只是在等谷时」，本地定稿会把它
    # 提前按粗分发出去——那正是用户抱怨的「峰时门槛把该等的条目直接判了」。
    if route.get("route") != "api":
        return route, False
    has_key = bool(sc_vlmapi.primary(cfg))
    if vt_cloud and has_key:
        return route, False
    # 本地模型压根没答上来（超时/没启动）时，分是规则猜的，不能拿它定稿——
    # 这条以前靠 should_escalate_to_cloud 顶着，现在被定稿开关接管了，
    # 不看这条就会出现「模型离线、却按规则粗分直接发」。
    if has_key and (local.get("score_kind") in ("heuristic", "floor")
                    or str(local.get("engine") or "").startswith("heuristic")):
        return dict(route, route="api",
                    reason="本地模型没答上来（分是规则猜的），交云端判"), True
    unsure = float(lm.get("unsure_conf", 0.55) or 0)
    conf = local.get("conf")
    if (conf is not None and unsure > 0 and float(conf) < unsure and has_key
            and not kw_hit and not sc_screen.no_cloud(ss or {}, cfg)):
        return dict(route, route="api",
                    reason=f"本地只有 {float(conf):.2f} 的把握（低于 {unsure:.2f}），送云端复核"), True
    return dict(route, route="local",
                reason=("本地模型定稿（" + (f"把握 {float(conf):.2f}" if conf is not None
                                           else "未报把握") + "），不花云端")), False


def _apply_vt_floor(local: dict, vt: dict, ocr_text: str, cfg: dict,
                    group_name: str = "") -> bool:
    """23 类图片分类模型（SigLIP 图库）及其抬分下限已于 2026-12-21 随字段一起删除。

    保留这个空壳只是为了让旧调用点/旧测试不至于 AttributeError；这里不再改分、不再改分类。
    本地鉴图现在只做：风格 → 人形检测 → 双轨器官检测 → 本地安全预筛。
    """
    return False


def estimate_token_saved(route: str, n_images: int = 0, text_called: bool = False) -> tuple:
    """估算这一条「没花出去的 token」。返回 (token 数, 明细 dict)。

    口径（2026-12-21 第 4 条重构）：
      · 只统计本来会发生的调用：route=api/defer 都算「还要上云」，不省；
      · 不走云端时，图片按 min(张数, max_images 上限或 3) × token_estimate 估算；
      · 文本一次云端对话按 420 token 估算（与是否带图无关，仅作对比参考）；
      · 返回的是估算值不是账单；明细里写清算法，面板可解释。
    """
    vis = int((_cfg.get("vision") or {}).get("token_estimate", 600) or 600)
    cap = int((_cfg.get("vision") or {}).get("max_images", 1) or 1)
    try:
        cap = max(cap, int((_cfg.get("llm_max_images", 3)) or 3))
    except Exception:  # noqa: BLE001
        cap = 3
    if route in ("api", "defer") or text_called:
        return 0, {"why": "已安排上云（或随后补判），不算节省"}
    n_img = max(0, int(n_images or 0))
    img_saved = min(n_img, cap) * vis if n_img else 0
    text_saved = 420
    return img_saved + text_saved, {
        "images": n_img, "image_tokens": img_saved, "text_tokens": text_saved,
        "vision_est": vis, "cap": cap,
        "why": f"未调云端：图 {min(n_img, cap)}×{vis} + 文本 420（估算）"}


def save_candidate(raw_id: int, group: int, *, category: str, score: float, reason: str, roast: str,
                   local: dict, keywords: list, ocr_text: str, route: str, engine: str,
                   token_saved: int = 0, status: str = "pending", defer_reason: str = "",
                   sensitive_kind: str = "", safety_role: str = "", fictional: bool = False,
                   block_reason: str = "", extra: dict | None = None, tags=None,
                   story_key: str = "") -> int:
    """落一条候选。

    extra 存「判分时的旁证」——连发了几条、是不是影视截图、纯文字判成什么档。
    单独一列 JSON 而不是开三个列，是因为这些证据将来还会加，
    而面板只是拿去看，不需要对它们做 SQL 查询。

    tags 是副标签（这条内容同时具备的其他分类）。它不影响分数，只影响
    投放名义：主分类够不着门槛时，可以换一个够得着的名义发出去。

    story_key 是「同一条史」的身份证：一条消息被拆成几组（九图拆组）时，
    这几条候选共享它，投放端据此整组同进同退。
    """
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO candidate_pool (raw_message_id,category,score,reason,roast,source_group,status,"
            "created_at,share,freshness,info_gain,delight,keywords,ocr_text,route,engine,token_saved,"
            "defer_reason,defer_until,sensitive_kind,safety_role,fictional,block_reason,extra,tags,"
            "story_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (raw_id, category, float(score), reason, roast, group, status, now_str(),
             float(local.get("share") or 0), float(local.get("freshness") or 0),
             float(local.get("info") or 0), float(local.get("delight") or 0),
             ",".join(keywords or []), (ocr_text or "")[:2000], route, engine,
             int(token_saved), defer_reason,
             (datetime.now() + timedelta(hours=float((_cfg.get("offpeak") or {}).get("defer_max_hours", 12)))
              ).strftime("%Y-%m-%d %H:%M:%S") if status == "deferred" else "",
             sensitive_kind or "", safety_role or "", 1 if fictional else 0, block_reason or "",
             json.dumps(extra, ensure_ascii=False) if extra else "",
             ",".join(tags or []), story_key or ""))
        cid = int(cur.lastrowid)
        # 2026-12-27 去重补丁：待投之间互查 + 落库即写指纹（只在真会进待投/等谷时的条目上做）。
        # 以前两条几乎一样的文字同时待投谁也认不出谁；现在新条目落库后立刻跟仍在
        # pending / deferred / staged 的候选比一遍，命中就标 dup_pending 不再往下推。
        if cid and status in ("pending", "deferred"):
            try:
                _rr = conn.execute(
                    "SELECT content_text, image_path, image_paths FROM raw_messages WHERE id=?",
                    (raw_id,)).fetchone()
                _ct = (_rr["content_text"] if _rr else "") or ""
                _paths = []
                if _rr is not None:
                    try:
                        _paths = [x for x in json.loads(_rr["image_paths"] or "[]") if x]
                    except Exception:  # noqa: BLE001
                        _paths = []
                    if not _paths and _rr["image_path"]:
                        _paths = [_rr["image_path"]]
                _ph = pending_dup_hit(conn, _ct, ocr_text or "", _paths,
                                      category=category, exclude_cid=cid)
                if _ph and not _ph.get("gray"):
                    _why = f"与待投 #{_ph['cid']} 重复：{_ph.get('why') or '同款'}"
                    conn.execute("UPDATE candidate_pool SET status='dup_pending', defer_reason=? "
                                 "WHERE id=?", (_why[:120], cid))
                    _ev2 = dict(extra or {})
                    _ev2["dup_pending"] = {"cid": _ph["cid"], "why": _ph.get("why") or "",
                                           "sim": _ph.get("sim")}
                    conn.execute("UPDATE candidate_pool SET extra=? WHERE id=?",
                                 (json.dumps(_ev2, ensure_ascii=False), cid))
                    log(f"[dedupe] #{cid} {_why} → 标 dup_pending（不再推审核/不重发）")
                else:
                    _pending_fp_write(conn, cid, _ct, [ocr_text or ""], _paths,
                                      category=category)
                    if _ph and _ph.get("gray"):
                        _ev2 = dict(extra or {})
                        _ev2["dup_gray"] = {"cid": _ph.get("cid"), "sim": _ph.get("sim"),
                                            "why": _ph.get("why") or ""}
                        conn.execute("UPDATE candidate_pool SET extra=? WHERE id=?",
                                     (json.dumps(_ev2, ensure_ascii=False), cid))
                        log(f"[dedupe] #{cid} 与待投 #{_ph.get('cid')} 疑似重复"
                            f"（相似度 {_ph.get('sim')}，灰区不拦只记）")
            except Exception as _exc:  # noqa: BLE001
                log(f"[dedupe] 待投查重失败 #{cid}（忽略）：{_exc}")
        return cid


def mode_opts() -> dict:
    """搬运模式。每次现读，热更新才生效。"""
    m = _cfg.get("mode") or {}
    engine = str(m.get("engine") or "搬史模式").strip()
    if engine not in ("搬史模式", "关键词模式", "兼容模式"):
        engine = "搬史模式"
    words = [str(x).strip() for x in (m.get("keywords") or []) if str(x).strip()]
    # 词表空着时不要把「关键词模式」当成「全丢」——那会让刚切模式的人以为程序坏了。
    keyword_on = engine in ("关键词模式", "兼容模式") and bool(words)
    return {
        "engine": engine,
        "keywords": words,
        "ocr": bool(m.get("keyword_ocr", True)),
        "keyword_on": keyword_on,
        "hybrid": keyword_on and engine == "兼容模式",
    }


def keyword_hits(text: str, opts: dict | None = None) -> list:
    """命中哪些关键词。一行里用空格分开，表示「这几个词都要出现」。"""
    opts = opts or mode_opts()
    hay = str(text or "").lower()
    if not hay:
        return []
    out = []
    for item in opts.get("keywords") or []:
        parts = [p for p in str(item).split() if p]
        if parts and all(p.lower() in hay for p in parts):
            out.append(item)
    return out


# ======================================================================
# 连发多图「不同史拆分」闸（2026-12-26）
# ======================================================================
# 用户实测（#2017）：同一个人连发 3 张互不相干的图（1 张丝袜女性性暗示 + 1 张二次元美图
# + 1 张 DeepSeek 公告截图），聚合器按「连发」整梭子合成 1 个 cid；7.5 本地安全预筛又把
# 三张图的 hits/suspect 累加成一个 sf，一张性暗示就把整包 3 张全拖进隔离，
# 美图和见闻公告也被一起「一刀切」——用户明确要「相关性判定 + 不同史拆分」。
#
# 修复：纯图连发（多条消息、每张图没有配文）进正式判定前先逐张做一次本地联合复核
# （0 token；结果带缓存，后面的 7.5 预筛直接复用，不重复调模型）：
#   · 按「分类 + 有没有实质文字」给每张图定一个史类型；相邻同型归同一组，异型拆开；
#   · 拆出来的每一组各建一个独立子事件，各自建 cid、各自走路由/安全判定/查真假/攒批/审核；
#   · 同型（如多张二次元美图、连拍）仍留在一组，不拆散成套/同批内容；
#   · 任意一张判不出来（本地模型不可用/失败）就整包不拆，退回原行为（保守）。
_BURST_KIND_TEXT_MIN = 12


def _burst_img_kind(cat: str, ocr_text: str = "") -> str:
    """一张图属于哪种「史」：分类 + 有没有实质图内文字。纯逻辑，方便单测。"""
    c = str(cat or "").strip()
    try:
        c = sc_config.canonical_cat(c) or c
    except Exception:  # noqa: BLE001
        pass
    _txt = re.sub(r"\s+", "", str(ocr_text or ""))
    return f"{c or '未分类'}|{'text' if len(_txt) >= _BURST_KIND_TEXT_MIN else 'img'}"


def _agg_seg_units(evt: dict) -> list:
    """把连发聚合事件按「原始每条消息」切回各自的段列表；没有边界信息返回 []。

    2026-12-26 第九轮：`_agg.unit_counts` 记了每条源消息的段数（聚合时按顺序拼成
    evt["message"]）。单条消息内部的多图/图文混排必须保持原子性，拆分只能在消息之间。
    """
    segs = list(evt.get("message") or [])
    counts = (evt.get("_agg") or {}).get("unit_counts")
    if not isinstance(counts, list) or not counts:
        return []
    out, i = [], 0
    for c in counts:
        try:
            k = int(c)
        except (TypeError, ValueError):
            k = 0
        if k <= 0:
            continue
        out.append(segs[i:i + k])
        i += k
    if i < len(segs):
        out.append(segs[i:])
    return [u for u in out if u]


def _agg_img_units(evt: dict) -> list:
    """每条源消息各自占哪些图片下标（按 images 展开顺序）；拆图只在单元之间切。"""
    out, base = [], 0
    for u in _agg_seg_units(evt):
        k = len(all_image_segs(u))
        if k:
            out.append(list(range(base, base + k)))
            base += k
    return out


def _burst_split_groups(judges: list, ocr_texts: list, units: list | None = None) -> list:
    """按逐张判定结果把连发图分成若干「史」组。返回 [[idx...], ...]；不需要拆就返回 []。

    judges[i] 是第 i 张图的本地联合 judge（含 category / score）；任何一张缺失/不是模型判的
    → 返回 []（不拆，保守退回整包）。相邻且史类型相同的归一组，类型一变就另起一组。
    units 是「每条源消息的图片下标」：有它时按消息为最小单位分组（单条消息多图/图文混排
    无论内部多少种史都不拆开）；没有时（老事件/单测）退回每张图一个单位。
    """
    n = len(judges or [])
    if n < 2:
        return []
    kinds = []
    for i in range(n):
        j = judges[i] if i < len(judges) else None
        if not isinstance(j, dict) or not j:
            return []
        if str(j.get("score_kind") or "model") != "model":
            return []
        ocr_t = ocr_texts[i] if i < (len(ocr_texts or [])) else ""
        kinds.append(_burst_img_kind(j.get("category"), ocr_t))
    if not units:
        units = [[i] for i in range(n)]
    cov = sorted(i for u in units for i in u)
    if cov != list(range(n)):
        units = [[i] for i in range(n)]
    # 每个单元一个「史类型」：内部同型=该型；内部混型=混型（同组成的相邻消息仍可归一组）
    u_kinds = []
    for u in units:
        ks = {kinds[i] for i in u}
        u_kinds.append(next(iter(ks)) if len(ks) == 1 else "混|" + "+".join(sorted(ks)))
    raw: list = []
    for u, k in zip(units, u_kinds):
        if raw and raw[-1][0] == k:
            raw[-1][1].extend(u)
        else:
            raw.append([k, list(u)])
    groups = [g[1] for g in raw]
    return groups if len(groups) > 1 else []


def _burst_split_ready(evt: dict, images: list, segments: list, body: str, fwd_seg) -> bool:
    """拆分闸的前置条件（满足才可能拆）：纯图连发、正文为空、≥2 张图、非合并记录/flood/已拆子事件。"""
    agg = evt.get("_agg") or {}
    try:
        _parts = int(agg.get("parts") or 0)
    except (TypeError, ValueError):
        _parts = 0
    if _parts <= 1 or fwd_seg or agg.get("forward") or agg.get("flood"):
        return False
    if agg.get("batch") or evt.get("_pre_images"):
        return False
    if len(images or []) < 2 or str(body or "").strip():
        return False
    if not bool((_cfg.get("local_model") or {}).get("enabled", True)):
        return False
    img_segs = [s for s in (all_image_segs(segments) or []) if isinstance(s, dict)]
    return len(img_segs) == len(images)


def _pre_split_hard_drop(evt: dict, images: list, segments: list, group: int,
                         group_name: str, body: str, fwd_seg) -> bool:
    """R1（2026-12-26）：把 0-token 硬丢闸提前到拆分闸之前（只对本来会进拆分闸的纯图连发生效）。

    以前纯图连发一律先逐张跑一遍本地 VLM 联合复核再拆，之后才轮到表情包 / 图内广告 /
    拉人头 / 图内文字重复 / 整条商品页这些 0-token 闸——整包本来要直接丢的，也得先烧一轮
    本地算力。这里把这些「不需要分类就能判死」的闸提前：命中就整包丢弃（结论与主流程一致），
    没命中就原样往下走，拆分闸照旧。非纯图连发 / 其它路径完全不走这里。
    """
    if not _burst_split_ready(evt, images, segments, body, fwd_seg):
        return False
    if (_cfg.get("images") or {}).get("drop_meme", True):
        try:
            _mw = meme_check(images, body)
        except Exception:  # noqa: BLE001
            _mw = None
        if _mw:
            log(f"[skip] {group_name} 连发纯图表情包（尺寸判据·{_mw}），0 token 丢弃")
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "表情包")
            _day_bump("meme")
            return True
    ocr_cfg = _cfg.get("ocr") or {}
    if not (images and ocr_cfg.get("enabled", True)):
        return False
    try:
        _rc = sc_ocr.recon_many(images, _cfg, safety_all=True)
    except Exception:  # noqa: BLE001
        return False
    _ot = str(_rc.get("text") or "")
    _oa = str(_rc.get("text_all") or _ot)
    if ocr_cfg.get("ad_filter", True) and sc_ocr.looks_like_ad(_ot, _cfg):
        try:
            _rr = _rule_vlm_review(_ot or _oa, [{"code": "广告词"}], group_name, "图内广告词")
        except Exception:  # noqa: BLE001
            _rr = {}
        if not (_rr.get("applied") and _rr.get("downgrade")):
            log(f"[skip] {group_name} 连发图内文字命中广告（{_ot[:24]}…），0 token 丢弃（拆分闸之前）")
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "图内广告")
            return True
    try:
        _bst = sc_lex.boost_hit(_oa or _ot)
    except Exception:  # noqa: BLE001
        _bst = {"hit": False}
    if _bst.get("hit"):
        log(f"[skip] {group_name} 连发图内文字命中拉人头/活动助力（{_bst.get('why')}："
            f"{(_oa or _ot)[:24]}…），0 token 丢弃（拆分闸之前）")
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "图内拉人头/活动助力")
        _day_bump("ad")
        return True
    if _rc.get("hash"):
        with db() as conn:
            if conn.execute("SELECT 1 FROM image_texts WHERE hash=?", (_rc["hash"],)).fetchone():
                log(f"[skip] {group_name} 连发图内文字重复（同款梗图），0 token 丢弃（拆分闸之前）")
                sc_bus.bump("skipped")
                sc_bus.drop(group_name, "图内文字重复")
                return True
    try:
        _sp = sc_shop.screen_many(_rc, images, _cfg) if images else {"hit": False}
    except Exception:  # noqa: BLE001
        _sp = {"hit": False}
    if _sp.get("hit") and _sp.get("all_shop"):
        log(f"[shop] {group_name} {_sp.get('why')} → 连发整条丢弃（0 token，拆分闸之前）")
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "商品页")
        return True
    return False


def _maybe_split_burst(evt: dict, images: list, segments: list, group: int,
                       group_name: str, body: str, fwd_seg) -> bool:
    """连发纯图多张、且逐张判出来是不同史 → 拆成多个独立子事件各自处理。返回 True=已拆。"""
    if not _burst_split_ready(evt, images, segments, body, fwd_seg):
        return False
    agg = evt.get("_agg") or {}
    _parts = int(agg.get("parts") or 0)
    img_segs = [s for s in (all_image_segs(segments) or []) if isinstance(s, dict)]
    # 2026-12-26 第九轮：单条消息（多图 / 图文混排）必须保持原子性——拆分只在源消息之间切。
    # 有 unit_counts 时先算每条消息的图片单元；不足 2 条消息（或只有 1 条带图消息）直接不拆。
    _has_units = isinstance(agg.get("unit_counts"), list) and bool(agg.get("unit_counts"))
    _img_units = _agg_img_units(evt) if _has_units else None
    if _has_units and len(_img_units or []) < 2:
        log(f"[split] {group_name} 连发 {len(images)} 张图都在单条消息里（或多图消息 + 无可拆单元）"
            f"→ 保持原子性，不拆；整条一起判")
        return False
    try:
        _pc = prompt_categories(has_images=True)
        _rules = cat_rules_map(_pc)
        _jmode = ("full" if str((_cfg.get("local_model") or {}).get("decide") or "local")
                  .strip().lower() == "local" else "lite")
    except Exception:  # noqa: BLE001
        return False
    judges, ocr_texts = [], []
    _ocr_on = bool((_cfg.get("ocr") or {}).get("enabled", True))
    for p in images:
        ocr_t = ""
        if _ocr_on:
            try:
                _r = sc_ocr.recon(p, _cfg) or {}
                ocr_t = str(_r.get("text") or "")
            except Exception:  # noqa: BLE001
                ocr_t = ""
        ocr_texts.append(ocr_t)
        try:
            jm = sc_local.joint_review(p, "", ocr_t, [], category_hint="", cfg=_cfg,
                                       rules=_rules, cats=_pc, prompt_mode=_jmode)
        except Exception as exc:  # noqa: BLE001
            jm = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:60]}"}
        if not jm.get("ok") or not isinstance(jm.get("judge"), dict) or not jm.get("judge"):
            log(f"[split] {group_name} 连发 {len(images)} 张图逐张判定不可用"
                f"（{str(jm.get('error') or jm.get('skipped') or '无结论')[:40]}）→ 不拆，按整包判")
            return False
        # 记下逐张复核结果：下面 7.5 本地安全预筛/第 8 节直接用，不再对同一张图重复调模型。
        _sj = evt.get("_split_joint")
        if not isinstance(_sj, dict):
            _sj = {}
            evt["_split_joint"] = _sj
        _sj[p] = jm
        judges.append(dict(jm["judge"]))
    groups = _burst_split_groups(judges, ocr_texts, _img_units)
    if not groups:
        return False
    total = len(groups)
    _desc = "；".join(
        f"第{gi}组 {len(g)} 张（{judges[g[0]].get('category') or '?'}"
        f"{'·有字' if '|text' in _burst_img_kind(judges[g[0]].get('category'), ocr_texts[g[0]]) else ''}"
        f"{'·多种史同属一条消息' if len({_burst_img_kind(judges[i].get('category'), ocr_texts[i]) for i in g}) > 1 else ''}）"
        for gi, g in enumerate(groups, 1))
    log(f"[split] {group_name} 连发 {_parts} 条 / {len(images)} 张图 → 不同史 {total} 组，"
        f"各自独立判定（不再整包连坐，单条消息保持原子）：{_desc}")
    _ctx = agg.get("context") or []
    for gi, idxs in enumerate(groups, 1):
        sub = dict(evt)
        sub.pop("_agg", None)
        sub["message"] = [img_segs[i] for i in idxs]
        # 拆出来的子事件只带自己这几张图的段（父事件 _bundle_segs 是整包的，不能沿用）
        sub["_bundle_segs"] = [list(sub["message"])]
        sub["_pre_images"] = [images[i] for i in idxs]
        sub["_agg"] = {"parts": 1, "images": len(idxs), "texts": 0, "has_text": False,
                       "span": agg.get("span") or 0, "why": agg.get("why") or "",
                       "forward": False, "context": list(_ctx),
                       "batch": {"of": gi, "total": total},
                       "split_from": {"parts": _parts, "images": len(images)}}
        try:
            process_source_event(sub)
        except Exception as exc:  # noqa: BLE001
            log(f"[split] {group_name} 第{gi}/{total} 组处理失败：{type(exc).__name__}: {str(exc)[:80]}")
    return True


def process_source_event(evt: dict) -> None:
    if evt.get("post_type") != "message":
        return
    mtype = evt.get("message_type")
    group = int(evt.get("group_id") or 0)
    sender = int(evt.get("user_id") or 0)
    if sender == int(evt.get("self_id") or 0):
        # 2026-12-23 第 20 条：自己发的消息也要留一句，不再无声 return。
        _drop_note("自身消息", "自己发的消息",
                   f"自己发的消息：发送者 {sender} 是本账号自己，跳过", every=3600)
        return

    if mtype == "group" and group in (_cfg.get("target_groups") or []):
        handle_feedback(evt)
        # 能不能采集只看群号清单：只在 targets 里的群只是投放地，直接跳过（去重指纹
        # 由 handle_event 实时收）；同时也在 source_groups 里的群（源群兼目标群）才继续判定。
        _cc_txt = seg_text(evt.get("message") or [])
        if ("/好活" in _cc_txt or "/烂活" in _cc_txt) or (
                group not in (_cfg.get("source_groups") or [])):
            _drop_note(str(group), "目标群不采集",
                       f"目标群不采集：{group} 只投放不采集（/好活 /烂活 已交给反馈处理）",
                       every=600)
            return
    if mtype == "private" and int(evt.get("user_id") or 0) in (_cfg.get("target_privates") or []):
        handle_feedback(evt)
        _drop_note("私聊", "目标私聊反馈",
                   f"目标私聊 {sender} 的消息只用于反馈指令，不采集", every=600)
        return
    _src_ok = group in (_cfg.get("source_groups") or [])
    if mtype != "group" or not _src_ok:
        _drop_note(str(group) if group else "非群消息", "非源群消息",
                   f"非源群消息：消息类型 {mtype or '?'}、群 {group or '无'} 不在源群清单 → 不采集",
                   every=600)
        return
    # 队列/补采兜底：黑名单可能是这条已经进队之后才加的，补采也不经过 handle_event。
    # 这里再挡一次，保证「不下载、不 OCR、不判分」不是只靠上一层。
    if _sender_ignored(sender):
        _drop_note(str(group), "发送者在黑名单",
                   f"发送者 {sender} 在黑名单，整条跳过（不下载、不 OCR、不判分）",
                   every=3600)
        return
    sc_bus.bump("seen")

    group_name = OB.get_group_name(group) if OB else str(group)

    segments = evt.get("message") or []
    nickname = (evt.get("sender") or {}).get("card") or (evt.get("sender") or {}).get("nickname") or "未知"
    _sent_at = _evt_sent_at(evt)
    raw_text = seg_text(segments)
    text = text_norm(raw_text)
    image_path, forward_text = "", ""
    # 模式每轮现读：面板切模式后下一轮就生效，不用重启。
    mo = mode_opts()

    # ---------------------------------------------------------------- 1. 0 token 前置过滤
    # 广告：直接丢，不留档。广告本身没有回顾价值，留了只会把候选池搞脏。
    _ad = sc_lex.ad_hit(text, _cfg)
    if _ad["hit"]:
        # 2026-12-26：词表规则（广告词/敏感词/政治类）也走统一「本地VLM复核（开/关）」。
        # 开着且本地 VLM 判误判可能 → 不按广告丢弃，放行到正常判定；关/不可用/确认 → 原样 0 token 丢弃。
        _rr_ad = _rule_vlm_review(text, [{"code": "广告词"}], group_name, "广告词规则")
        if _rr_ad.get("applied") and _rr_ad.get("downgrade"):
            log(f"[review] {group_name} 广告词命中「{_ad['why']}」→ 本地VLM复核判误判可能"
                f"（{_rr_ad.get('context') or _rr_ad.get('why') or '误伤语境'}）→ 不按广告丢弃，继续正常判定")
        else:
            log(f"[skip] {group_name} 命中广告（{_ad['why']}），0 token 丢弃")
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "广告")
            return
    # 拉人头 / 活动助力（2026-12-20 第 9 条）：网易云「邀请你为TA助力解锁…」这类
    # 不是广告词表里的加微/福利，链接又挂在白名单域名下会被链接审查豁免，本地
    # 小模型还给了 6 分「见闻」→ 本地定稿投放。拉人头/助力/砍价/投票/邀请码一律
    # 0 token 硬丢：不进判分、不进审核群、不投任何群。
    _bst = sc_lex.boost_hit(text)
    if _bst["hit"]:
        log(f"[skip] {group_name} 命中拉人头/活动助力（{_bst['why']}），0 token 丢弃")
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "拉人头/活动助力")
        _day_bump("ad")
        return
    # 敏感词：不丢，落库标 blocked。
    # 以前这里和广告一起 drop，结果是"内容凭空消失"——面板上看不到、日志翻不到、
    # 事后连它来过都说不清。现在留一条脱敏记录，理由码写明命中哪几个词。
    # 判定也是组合式的（和广告词同一套思路）：
    #   红线专名 / 黑产黑话        → 词本身就是结论，直接拦
    #   品类词 + 交易动作（加我/价格/货源）→ 在卖、在拉人，拦
    #   只有品类词（冰毒/洗钱/约炮） → 可能是影评科普，隔离留档，不删图
    sens = sc_lex.sensitive_hit(text)
    sens_hits = sens["words"]
    hard_detail = sc_safety.hard_hits_detail(text, _cfg)
    hard_codes = [d["code"] for d in hard_detail]
    if sens_hits or hard_codes:
        _rr_detail = list(hard_detail)
        if sens_hits:
            _rr_detail.append({"code": "敏感词"})
        _rr_txt = _rule_vlm_review(text, _rr_detail, group_name, "正文规则")
        if hard_codes or sens["level"] == "blocked":
            _rec_status = "blocked"
            _note = ("" if hard_codes else
                     ("红线专名配了危险动作" if sens["layer"] == "redline"
                      else "领导人/正面人物配了攻击动作" if sens["layer"] in ("leader", "figure")
                      else "国家象征配了攻击动作" if sens["layer"] == "symbol"
                      else "品类词配了交易动作" if sens["layer"] == "commodity" else ""))
            if _rr_txt.get("downgrade"):
                _rec_status = "quarantined"
                _note = ("本地VLM复核判误判语境（" + (_rr_txt.get("context") or _rr_txt.get("why")
                                                  or "玩梗/科普/正常讨论") + "）→ 不直接拦，降级隔离待人工")
            elif _rr_txt.get("applied"):
                _note = ((_note + "；") if _note else "") + (
                    "本地VLM复核确认语境（" + (_rr_txt.get("why") or _rr_txt.get("verdict") or "确认") + "）")
        else:
            _rec_status = "quarantined"
            if sens["layer"] == "redline":
                _note = "只提到红线专名、没有攻击/煽动/宣扬/传播动作，先留档"
            elif sens["layer"] in ("leader", "figure"):
                _note = ("只提到%s、没有攻击/侮辱/煽动动作，先留档"
                         % ("某国家领导人" if sens["layer"] == "leader" else "某位官方正面人物"))
            else:
                _note = ("只提到品类词、没有交易动作，像在讨论，先留档"
                         if sc_lex.looks_like_talk(text)
                         else "只提到品类词、没有交易动作，先留档")
        _record_blocked(group, group_name, sender, nickname, text,
                        sens_hits, codes=hard_codes,
                        code_words=(hard_detail[0].get("hits") if hard_detail else []),
                        status=_rec_status, note=_note,
                        # 这一步在解析消息之前，还不知道是不是合并记录；而且拦下来的是
                        # 纯文字记录，没有兄弟条目，用不着 story_key（2026-12-14）。
                        story_key="",
                        raw_words=(sens.get("raw_words") or []))
        sc_bus.bump(_rec_status)
        return

    # ---------------------------------------------------------------- 1.5 连发里有合并记录/嵌套记录
    # 2026-12-26 第九轮：连发聚合把同一个人一梭子消息拼成了一个 evt（message 是全部段的拼接）。
    # 只要其中一条是合并记录（含 XML 嵌套预览卡），整包一起进 compress_forward 会出两种事故：
    #   · 嵌套卡探测异常/解析失败 → 整个 worker 处理失败，连同梭子里其他消息的图全丢（实测 10 张图没了记录）；
    #   · 即使解析成功，嵌套卡默认转审 → 整梭子都跟着转审，其他普通图也不进正常判定。
    # 现在按「原始每条消息」边界拆开逐条处理：合并记录那条单独走自己的合并记录逻辑，其余消息照常。
    _agg_units_fwd = _agg_seg_units(evt)
    if len(_agg_units_fwd) > 1 and any(all_forward_segs(u) for u in _agg_units_fwd):
        _agf0 = evt.get("_agg") or {}
        _nu = len(_agg_units_fwd)
        _np = int(_agf0.get("parts") or _nu)
        log(f"[split] {group_name} 连发 {_np} 条里夹着合并记录/嵌套记录 → 按原消息逐条处理"
            f"（合并记录单独解析，不连坐整梭子）")
        for _ui, _usegs in enumerate(_agg_units_fwd, 1):
            _sub = dict(evt)
            _sub["message"] = list(_usegs)
            _sub["_bundle_segs"] = [list(_usegs)]
            _sub.pop("_pre_images", None)
            _ut = sum(1 for s in _usegs if isinstance(s, dict) and s.get("type") == "text")
            _sub["_agg"] = {
                "parts": 1, "images": len(all_image_segs(_usegs)), "texts": _ut,
                "has_text": _ut > 0, "span": _agf0.get("span") or 0,
                "why": _agf0.get("why") or "",
                "forward": bool(all_forward_segs(_usegs)),
                "context": list(_agf0.get("context") or []),
                "batch": {"of": _ui, "total": _nu},
                "split_from": {"parts": _np, "images": int(_agf0.get("images") or 0)},
            }
            try:
                process_source_event(_sub)
            except Exception as exc:  # noqa: BLE001
                log(f"[split] {group_name} 第{_ui}/{_nu} 条处理失败：{type(exc).__name__}: {str(exc)[:80]}")
        return

    # ---------------------------------------------------------------- 2. 解析图片和合并转发
    budget = int(_cfg.get("max_images_per_message", 9))
    # 第 4 条：优先用 QQ 协议端自带的图片元数据识别表情包（sub_type / summary / mface）。
    # 但协议标记只能「证明是表情包」，不能「证明不是表情包」：QQ 经常把表情包当普通图
    # 发（sub_type=0），所以没被协议标记认出的图仍要按尺寸判据兜底（见 meme_check）。
    if (_cfg.get("images") or {}).get("drop_meme", True):
        _tops = all_image_segs(segments)
        if _tops:
            _stickers = [s for s in _tops if _seg_sticker_meta(s)]
            # 2026-12-20 第 8 条：协议端没带表情标记的纯动图消息（文件/摘要看得出是 .gif，
            # 整条没有文字/其他媒体）同样按单发动态图表情包处理，不进动图判定流程。
            _pure_gif = (not _stickers) and _agg_image_only(evt) \
                and all(_seg_looks_anim(s) for s in _tops)
            if _stickers or _pure_gif:
                _sdesc = (_seg_sticker_meta(_stickers[0]) if _stickers
                          else "动图表情包（协议端未带表情标记）")
                _slist = _stickers or _tops
                # 2026-12-19 修正（第 1 条口径）：整条消息**只有**表情包/动态图
                # （没有文字、没有普通图/合并记录/其他媒体）→ 单发表情包，静态和动图
                # 都不进判定流程：不落盘、不 OCR、不判分、不推动图分流/审核群，0 token 丢。
                # 动图只做一次内存多帧核实，日志里说清（以前把动图留下来进动图判定，
                # 风格模型误判三次元就整条推审核群了）。图文混排/多图/合并记录里的
                # 表情包动图不走这里，照常按流程判。
                if _agg_sticker_only(evt):
                    _n_anim = 0
                    for _s in _slist:
                        try:
                            if _seg_could_be_anim(_s) and _seg_is_animated(_s):
                                _n_anim += 1
                        except Exception:  # noqa: BLE001
                            pass
                    log(f"[skip] {group_name} 单发表情包（{_sdesc}，"
                        f"共 {len(_slist)} 张"
                        + (f"，其中 {_n_anim} 张是动图" if _n_anim else "")
                        + "）→ 不进判定流程（不判分/不转审核群），0 token 丢弃")
                    sc_bus.bump("skipped")
                    sc_bus.drop(group_name, "单发表情包")
                    _day_bump("meme")
                    return
                # 2026-12-19 第 3 条：QQ 的动图不管怎么发，协议端都挂成表情包样式，
                # 不能一看到表情标记就整条丢掉——先核实哪些其实是多帧动图，
                # 真动图保留下来进后面的动图分流；只有静态表情包才 0 token 丢弃。
                _static_st, _anim_st = _split_anim_stickers(_stickers)
                if _anim_st:
                    log(f"[gif] {group_name} 协议标记的表情包里 {len(_anim_st)} 张是动图"
                        f" → 不当静态表情包丢，进动图判定流程")
                if _static_st:
                    _drop_ids = {id(s) for s in _static_st}
                    segments = [s for s in segments if id(s) not in _drop_ids]
                    if _anim_st:
                        log(f"[meme] {group_name} 摘掉 {len(_static_st)} 张静态表情包，"
                            f"保留 {len(_anim_st)} 张动图继续")
                    else:
                        log(f"[meme] {group_name} 摘掉 {len(_static_st)} 张协议标记的表情包，"
                            f"剩 {len(_tops) - len(_static_st)} 张普通图继续")
                _tops = all_image_segs(segments)
                if not _tops:
                    log(f"[skip] {group_name} 表情包（{_seg_sticker_meta(_stickers[0])}，"
                        f"共 {len(_stickers)} 张），0 token 丢弃")
                    sc_bus.bump("skipped")
                    sc_bus.drop(group_name, "单发表情包")
                    _day_bump("meme")
                    return
    _fwd_thr = int(((_cfg.get("forward") or {}).get("review_image_threshold", 10)) or 0)
    _has_fwd_seg = bool(first_forward(segments))
    _top_img_n = len(all_image_segs(segments))
    # 单条消息图片数超阈值：只下载前 N 张用于打包转审，不跑模型
    _single_over_imgs = ((not _has_fwd_seg) and _fwd_thr > 0 and _top_img_n > _fwd_thr)
    _pre = evt.get("_pre_images")
    if isinstance(_pre, list) and _pre:
        # 连发拆分出来的子事件：图已经下载过了，直接用，别重复下载/重复落盘
        images = [p for p in _pre if p]
    else:
        images = download_images(segments, _top_img_n if _single_over_imgs else budget)
    # 顶层图下载了几张（不含后面追加的合并记录图），用来校验图文顺序映射是否可靠
    top_imgs = len(images)
    videos = video_urls_of(segments)
    if any(_card_is_video(s) for s in (segments or []) if isinstance(s, dict)):
        log(f"[card] {group_name} 视频/内容分享卡片 → 按原分享卡片处理（不当作直发视频文件）")

    fwd_nodes = []
    fwd_stats = {"messages": 0, "images": 0, "depth": 0, "forwards": 0}
    fwd_seg = first_forward(segments)
    inner_videos = 0
    if fwd_seg:
        # 一条消息里可能挂着好几张合并记录（以前只认第一张，后面的整张丢掉）
        fwd_texts, fwd_img_segs, fwd_vid_segs, fwd_nodes = [], [], [], []
        _fo = _cfg.get("forward") or {}
        fwd_budget = [max(1, int(_fo.get("max_calls", 8) or 8))]
        for one in all_forward_segs(segments):
            t_, i_, v_, n_ = compress_forward(
                one, budget=fwd_budget, stats=fwd_stats,
                ctx={"group": group, "message_id": evt.get("message_id"),
                     "user_id": evt.get("user_id"), "group_name": group_name})
            if t_:
                fwd_texts.append(t_)
            fwd_img_segs.extend(i_)
            fwd_vid_segs.extend(v_)
            fwd_nodes.extend(n_)
        forward_text = "\n".join(x for x in fwd_texts if x)
        # 嵌套聊天记录是 XML 预览卡（协议端取不回内层）：默认整条转审人工处理，
        # 不能只发第一层还装作完整；配置 preview 时才带标题预览照常走。
        _xml_n = int(fwd_stats.get("xml_forwards") or 0)
        if _xml_n > 0:
            _xact = str(_fo.get("nested_xml_action") or "review")
            if _xact != "preview":
                _xmid = evt.get("message_id") or "未知"
                _xmsg = _review_text(
                    category="嵌套记录", score=None,
                    group_name=group_name, group=group, nickname=nickname,
                    title="🧩 合并记录里有无法展开的嵌套聊天记录",
                    sent_at=_evt_sent_at(evt),
                    layer="规则引擎（合并记录解析）",
                    rule="嵌套聊天记录无法展开 → 转人工",
                    evidence=_nested_evidence(_xmid, fwd_stats, forward_text, fwd_nodes, _xml_n),
                    disp="已跳过自动搬运（未发任何群）· 请前往源群手动转发完整卡片",
                )
                log(f"[人工介入] {group_name} 合并记录含 {_xml_n} 个无法展开的嵌套聊天记录 → 转审核群")
                if not notify_review(_xmsg):
                    notify_admin(_xmsg)
                sc_bus.bump("skipped")
                return
            log(f"[fwd] 嵌套聊天记录按 preview 策略继续（只发第一层 + 标题预览）")
        _fwd_over_imgs = (_fwd_thr > 0 and int(fwd_stats.get("images") or 0) > _fwd_thr)
        if fwd_img_segs:
            _room = max(0, budget - len(images))
            if _fwd_over_imgs:
                # 转入审核群不省略：合并记录超阈值时把整包的图全部下载打包
                _room = max(0, int(fwd_stats.get("images") or 0) - 0)
            images += download_images(fwd_img_segs, _room)
        _fv = video_urls_of(fwd_vid_segs)
        inner_videos = len(_fv)
        videos += _fv
        # 2026-12-27：整张合并记录都是搬史 Bot 自己发出去的内容（查真假引用回复、审核文案、
        # 已发过的卡被群友再转回来）→ 直接跳过，不判分、不入队。
        if _fwd_nodes_all_self(fwd_nodes):
            log(f"[skip] {group_name} 合并记录全是搬史 Bot 自己发出的内容（查真假/审核回复/已发卡回流）→ 跳过")
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "Bot 自己的消息")
            return

    # ---------------------------------------------------------------- 3. 视频 / 文件拦截
    # 合并聊天里夹着文件：文件搬不过去（协议端不转、体积不可控），但也不能悄悄丢。
    # 整条转审核群，人在手机上点一下就知道要不要手动发。
    if fwd_seg and "〔文件〕" in (forward_text or ""):
        _fnames = []
        for _ln in (forward_text or "").splitlines():
            if "〔文件〕" in _ln:
                _fnames.append(_ln.split("〔文件〕", 1)[-1].split("（")[0][:40])
        notify_text = _review_text(
            category="合并聊天·文件", score=None,
            group_name=group_name, group=group, nickname=nickname,
            title="📎 合并聊天里有文件",
            sent_at=_evt_sent_at(evt),
            layer="规则引擎（消息类型识别）",
            rule="合并聊天里含文件 → 跳过自动搬运",
            evidence=(f"文件：{'、'.join(_fnames[:5]) or '（未命名）'}；文件没法自动转，"
                      f"同一条里的图文要不要一起发也在这里定"),
            disp="已跳过自动搬运（未发任何群）· 请前往源群手动处理",
        )
        log(f"[人工介入] {group_name} 合并聊天含文件 {len(_fnames)} 个 → 转审核群")
        if not notify_review(notify_text):
            notify_admin(notify_text)
        sc_bus.bump("skipped")
        return

    if videos:
        _v_ev = (f"合并聊天记录里夹着 {inner_videos} 个视频" if inner_videos
                 else f"消息里含视频链接/文件 {len(videos)} 个")
        notify_text = _review_text(
            category="视频", score=None,
            group_name=group_name, group=group, nickname=nickname,
            title="🚨 发现视频内容",
            sent_at=_evt_sent_at(evt),
            layer="规则引擎（消息类型识别）",
            rule="视频内容 → 跳过自动搬运，转人工",
            evidence=_v_ev,
            disp="已跳过自动搬运（未发任何群）· 请前往源群审查",
        )
        log(f"[人工介入] {notify_text}")
        # 2026-12-21 第 20 条：开关真正管住「推不推」；关掉就只在日志留一行（不刷屏）。
        sens_v = _cfg.get("sensitive") or {}
        if _review_mode("视频") != "silent":
            _vthumb = []
            if bool(sens_v.get("video_notify_thumb", True)):
                try:
                    _vc = _video_cover_thumb(segments, videos)
                    if _vc:
                        _vthumb = [_vc]
                except Exception as exc:  # noqa: BLE001
                    log(f"[video] 取视频封面失败（不影响提醒）：{exc}")
            if not notify_review(notify_text, _vthumb):
                notify_admin(notify_text)
        sc_bus.bump("skipped")
        return

    # ---------------------------------------------------------------- 4. 基础文本/图片过滤
    image_path = images[0] if images else ""
    # 2026-12-25：普通单条消息保留原始换行/缩进/空行，不再被 text_norm 压成一行
    # （用户反馈「文字类消息转发后格式排布变样了」）；合并聊天记录仍走去重保行。
    body = _formalize_body(forward_text or raw_text, keep_layout=not bool(fwd_seg))

    # 2026-12-27：普通文字消息也可能是群友复制粘贴回来的 Bot 自己的查真假/审核回复 → 跳过。
    if not fwd_seg and not images and _is_self_output_text(body):
        log(f"[skip] {group_name} 文字是搬史 Bot 自己发出去过的内容（回流），跳过")
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "Bot 自己的消息")
        return

    # ---- 2026-12-20 第 8 条：协议端没带任何动图/表情字段的纯图消息，若全部图片实测
    #      都是多帧动图（整条只有动图、无文字无其他媒体）→ 单发动态图表情包，0 token 丢，
    #      不进去下面的动图风格判定/审核群。已经下载的图只用 PIL 数帧，不调任何模型。
    if images and _agg_image_only(evt):
        try:
            import sc_gif as _sc_gif0
            _anim_files = [p for p in images if _sc_gif0.is_animated(p)]
        except Exception:  # noqa: BLE001
            _anim_files = []
        if _anim_files and len(_anim_files) == len(images):
            log(f"[skip] {group_name} 单发动态图表情包（整条只有 {len(images)} 张动图，"
                f"无文字/其他内容，协议端未带表情标记）→ 不进判定流程，0 token 丢弃")
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "单发表情包")
            _day_bump("meme")
            return

    if not body and not image_path:
        # 这条以前是静默 return：用户只看到「发了消息，候选没有、日志也没有」。
        # 分两种，因为排查方向完全不同：
        #   · 有图片段却没落盘 → 下载失败/超时/超体积，是真问题，每次都要喊；
        #   · 压根没有可读内容（表情、语音、文件、匿名卡片）→ 正常，按群限流。
        img_segs = all_image_segs(segments)
        kinds = sorted({str(s.get("type")) for s in segments if isinstance(s, dict)})
        if img_segs:
            _drop_note(group_name, "图片没下载下来",
                       f"图片没下载下来（{len(img_segs)} 张），这条没有内容可判"
                       f"——检查协议端图片 URL 是否过期/需要鉴权")
        else:
            _drop_note(group_name, "空消息",
                       f"空消息（段：{','.join(kinds) or '无'}），没有可搬内容"
                       f"——表情/语音/文件/无标题卡片都会走这里，同类 10 分钟只报一次",
                       every=600)
        return

    # 2026-12-15 第 13 条：集中搬运型连发 → 不调云端，整包合成卡发审核群转人工
    _agg_fl = evt.get("_agg") or {}
    if _agg_fl.get("flood"):
        _handle_flood_bundle(evt, _agg_fl, group, group_name, sender, nickname,
                             body, images, segments, top_imgs)
        return

    # 2026-12-26（R1）：整包级 0-token 硬丢闸提前到拆分闸之前——表情包/图内广告/拉人头/
    # 图内文字重复/整条商品页，命中直接丢，不必先逐张跑一遍本地 VLM 联合复核才发现该丢。
    if _pre_split_hard_drop(evt, images, segments, group, group_name, body, fwd_seg):
        return

    # 2026-12-26：连发纯图但逐张不是同一类史（如一张擦边 + 一张二次元美图 + 一张公告截图）
    # → 拆成多个独立子事件，各自入库/路由/安全判定/查真假/攒批/审核，不再一张出事整包连坐。
    # 同型（多张美图、连拍、同一话题）仍留一组；不满足条件/判不出来时原样继续。
    if _maybe_split_burst(evt, images, segments, group, group_name, body, fwd_seg):
        return

    # 表情包兜底：协议端没标成表情包的普通图也要过「小方图 + 正文短」的尺寸判据
    # （见 meme_check）。2026-12-20 实测：QQ 会把表情包当普通图发（sub_type=0），
    # 以前协议一给元数据就跳过尺寸判据，300×300 的初音表情包配一句短文字照样进流程、
    # 过视觉/角色识别/梗图检索/云端，白花 token 还在候选池里冒出来一条。
    if image_path and (_cfg.get("images") or {}).get("drop_meme", True):
        meme_why = meme_check(images, body)
        if meme_why:
            log(f"[skip] {group_name} 表情包（尺寸判据·{meme_why}，正文 {len(body)} 字），0 token 丢弃")
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "表情包")
            _day_bump("meme")
            return

    # 只有「[表情]」「[图片]」这类占位文字：没有可搬内容。
    # 要放在纯文字门槛之前——否则它先被「不到 20 字」拦掉，
    # 日志里只会看到一条莫名其妙的「纯文字太短」。
    if re.fullmatch(r"[\[【].{0,8}[\]】]", body):
        _drop_note(group_name, "只有占位文字",
                   f"只有占位文字「{body[:12]}」，没有可搬内容", every=600)
        return

    # 第 2 条：没有图的时候，判据不是「够不够 20 字」，而是「这是完整一段，还是一句闲聊」。
    # 冷知识、热梗文案、段子原文往往不长，按字数一刀切正好把它们全漏掉；
    # 反过来「今天好热啊」凑够 20 字就进流程，白烧一次本地裁判。
    tflag: dict = {}
    # 关键词模式/兼容模式下不做「闲聊还是文本段子」的过滤：用户已经用词表表达了自己要什么，
    # 再按长度和标点砍一遍，会把「短但命中关键词」的消息正好砍掉。
    if not image_path and not mo["keyword_on"]:
        to_opts = sc_text.opts(_cfg)
        if not to_opts["enabled"]:
            if len(body) < 20:            # 老行为：功能关掉就退回原来的字数门槛
                _drop_note(group_name, "纯文字太短",
                           f"纯文字只有 {len(body)} 字（不到 20），判定为闲聊丢弃"
                           f"——关掉「文本段子识别」时走的就是这条老门槛",
                           every=600)
                return
        else:
            # 用未去重的原文判：dedupe_lines 会把句末的「。」吃掉，
            # 而「有没有句号」正是文本段子与闲聊的关键区别之一。
            tflag = sc_text.classify(forward_text or text, _cfg)
            drop, why = sc_text.should_drop(tflag, _cfg)
            if drop:
                log(f"[skip] {group_name} 纯文字判为闲聊（{why}），0 token 丢弃")
                sc_bus.bump("skipped")
                sc_bus.drop(group_name, "纯文字闲聊")
                return
            if tflag.get("kind") == "copypasta":
                log(f"[text] {group_name} 纯文字不像闲聊（{tflag['score']} 分 · "
                    f"{'、'.join(tflag.get('why') or [])[:40]}）→ 按正常内容处理")
            elif tflag.get("kind") == "uncertain":
                log(f"[text] {group_name} 纯文字判不准（{tflag['score']} 分）→ 只走本地，不送云端")

    # 历史正文要在入库「之前」取：否则会拿这条消息跟自己比相似度，新鲜度直接被打死
    recent_pool = recent_texts(60)

    # ---------------------------------------------------------------- 5. 去重与入库
    sig = "|".join(os.path.basename(x) for x in images)
    msg_hash = hashlib.sha1((body + "|" + sig).encode("utf-8")).hexdigest()

    with db() as conn:
        if conn.execute("SELECT 1 FROM seen_messages WHERE msg_hash=?", (msg_hash,)).fetchone():
            log(f"[skip] {group_name} 发现重复消息，跳过")
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "重复消息")
            return
        conn.execute("INSERT OR IGNORE INTO seen_messages (msg_hash,created_at) VALUES (?,?)",
                     (msg_hash, now_str()))
        # 顶层图下载了几张（不含后面追加的合并记录图），用来校验图文顺序映射是否可靠
        _cards_keep = []
        for _cs in (segments or []):
            if isinstance(_cs, dict) and (_cs.get("type") or "") == "json" and isinstance(_cs.get("data"), dict):
                _cards_keep.append(_cs.get("data"))
        cur = conn.execute(
            "INSERT INTO raw_messages (source_group,message_type,content_text,image_path,image_paths,"
            "video_urls,forward_nodes,source_msg_id,sender_uin,sender_name,forward_summary,msg_hash,"
            "status,created_at,seg_order,card_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (group, "forward" if forward_text else ("image" if image_path else "text"),
             anonymize(body, sender, nickname), image_path, json.dumps(images, ensure_ascii=False),
             json.dumps(videos, ensure_ascii=False),
             json.dumps(fwd_nodes if fwd_seg else [], ensure_ascii=False),
             int(evt.get("message_id") or 0) or None,
             sender or None, (nickname or "")[:40] or None,
             forward_text, msg_hash, "new", now_str(),
             _build_seg_order(segments, images, sender, nickname,
                              n_top_downloaded=top_imgs) if not fwd_seg else "",
             json.dumps(_cards_keep[:2], ensure_ascii=False) if _cards_keep and not fwd_seg else ""))
        raw_id = cur.lastrowid

    # ---------------------------------------------------------------- 6. 图片相似度去重
    # 同一条消息里可能挂着两张一模一样的图（QQ 允许）。以前是一张一张边查边插：
    # 第一张插进库，第二张立刻「和自己撞上」，整条内容被丢掉。
    # 现在先把本条这几张的指纹算完、去重，再统一查库、统一插入。
    # 2026-12-27：必须放在「多图超阈值转审」之前——之前超阈值直接 return 去审核群，
    # 跳过了这一步，同一组图 18:38 转审过一次、23:13 被群友重发又整组转审一次。
    mine: list = []
    for img in images:
        fp = image_fingerprints(img)
        if not (fp.get("dh16s") or fp.get("dh8")):
            continue
        _known, _otxt = _ocr_for_image(img)
        _dupsame = False
        for _pv in mine:
            _pf = _pv["fp"]
            if _img_dup_against(fp, _otxt, _known,
                                _pf.get("md5") or "", _pf.get("dh16") or "",
                                json.dumps(_pf.get("dh16s") or [], ensure_ascii=False),
                                _pf.get("dh8") or "", _pv["ocr"], _pv["known"]):
                _dupsame = True
                break
        if _dupsame:
            log(f"[img] {group_name} 同一条消息里有重复图，合并成一张")
            continue
        mine.append({"fp": fp, "known": _known, "ocr": _otxt})
    hit = None
    with db() as conn:
        rows_img = conn.execute(
            "SELECT dhash,dh16,dh16s,md5,ocr_text,created_at FROM image_hashes").fetchall()
        for it in mine:
            for row in rows_img:
                if _img_dup_against(it["fp"], it["ocr"], it["known"],
                                    row["md5"] or "", row["dh16"] or "", row["dh16s"],
                                    row["dhash"] or "", row["ocr_text"],
                                    row["ocr_text"] is not None):
                    hit = (row["dhash"], row["created_at"], 0, row["ocr_text"] is not None)
                    break
            if hit:
                break
        if hit:
            _drop_note(group_name, "图片相似重复",
                       f"图片相似重复（与 {hit[1]} 登记的那张 16x16 dHash 相近"
                       + ("，图内文字也相似" if hit[3] else "，无文字/文字未知")
                       + "）→ 整条跳过；确认是新内容的话，删掉 image_hashes 里那条再让它进来")
            # 这条在 raw_messages 里已经落了一行，标成「重复跳过」而不是留着 new：
            # 否则面板上看不到、库里却有一条永远不动的新记录，越积越多。
            with db() as conn:
                conn.execute("UPDATE raw_messages SET status='skipped_dup' WHERE id=?", (raw_id,))
            sc_bus.bump("skipped")
            return
        for it in mine:
            fp = it["fp"]
            dh16 = fp.get("dh16") or fp.get("dh8") or ""
            _k = dh16 + ":" + hashlib.sha1(
                (it["ocr"] if it["known"] else "u").encode("utf-8")).hexdigest()[:8]
            conn.execute(
                "INSERT OR IGNORE INTO image_hashes "
                "(dhash,created_at,dh16,dh16s,md5,ocr_text) VALUES (?,?,?,?,?,?)",
                (_k, now_str(), dh16,
                 json.dumps(fp.get("dh16s") or [], ensure_ascii=False),
                 fp.get("md5") or "", it["ocr"] if it["known"] else None))

    # ---- 2026-12-18 第 2 条：合并记录（含嵌套）/ 单条多图 图片数超阈值 → 直接转审核群（不调模型）
    # 放在图片去重之后：重复图片不会因为「超阈值免模型」而绕过查重。
    _over_gate = None
    if (fwd_seg and _fwd_thr > 0 and int(fwd_stats.get("images") or 0) > _fwd_thr):
        _over_gate = {"kind": "forward", "images": int(fwd_stats.get("images") or 0),
                      "messages": int(fwd_stats.get("messages") or 0),
                      "depth": int(fwd_stats.get("depth") or 1),
                      "shown": len(images), "incomplete": bool(fwd_stats.get("incomplete"))}
    elif ((not fwd_seg) and _fwd_thr > 0 and _top_img_n > _fwd_thr):
        _over_gate = {"kind": "single", "images": int(_top_img_n), "messages": 1,
                      "depth": 0, "shown": len(images)}
    if _over_gate:
        _handle_over_image_review(raw_id, evt, group, group_name, sender, nickname, _sent_at,
                                  _over_gate, segments, fwd_nodes, images, forward_text, body)
        return

    # 「同一条史」的身份证：群号 + 原消息 id。**只有合并聊天记录/转发卡才算**。
    # 一张聊天记录卡就是一条史，拆开就没有意义，所以它整组同进同退、没过的一起进隔离。
    # 2026-12-14 用户纠正：不是转发卡的连发（同一个人连甩几条互不相干的史）不是一条史——
    # 给它们共用一个 key 会把无关的那几张一起毙掉。那种情况各判各的、各发各的。
    # 拆过页的用 _origin_mid（这一页自己来自哪张卡）：一个人连发三张卡时，
    # 三张卡拆出来的页不能共用一个 message_id，否则会互相连坐。
    _mid = int(evt.get("_origin_mid") or evt.get("message_id") or 0)
    _agg0 = evt.get("_agg") or {}
    _related_story = bool(fwd_seg) or bool(_agg0.get("forward"))
    story_key = f"{group}:{_mid}" if (_mid and _related_story) else ""

    # ---- 2026-12-18 第 8 条：动图分流（必须在 OCR/鉴图/云端之前，省掉整条的三方开销）
    #   三次元（风格模型判 real 且有把握）动图 → 整条打包直接转审核群，不判分、不上云；
    #   二次元 / 3D 动图 → 取中段三帧（非连续，sc_gif 已统一改口径）继续走正常流程。
    #   风格模型没配/没把握时按「非三次元」处理，宁可多走一遍取样也不误转。
    _gif_anim: list = []
    _gif_real: list = []
    if images:
        try:
            import sc_gif as _sc_gif
        except Exception:  # noqa: BLE001
            _sc_gif = None
        if _sc_gif is not None:
            _style_conf = float(getattr(sc_vision, "STYLE_CONFIDENT", 0.6) or 0.6)
            for _gp in images:
                try:
                    _is_anim = _sc_gif.is_animated(_gp)
                except Exception:  # noqa: BLE001
                    _is_anim = False
                if not _is_anim:
                    continue
                _gif_anim.append(_gp)
                _pr = _gif_style_probe(_gp)
                if not _pr.get("ok"):
                    log(f"[gif] {group_name} 动图风格判不了（{_pr.get('error') or '模型不可用'}）"
                        f" → 按二次元/3D 取中段三帧继续")
                    continue
                _vt = _pr.get("votes") or {}
                if _pr.get("sheet") and _pr.get("label") != "real":
                    _sh = _pr["sheet"]
                    log(f"[gif] {group_name} 动图 {int(_vt.get('frames') or 0)} 帧里 "
                        f"{int(_vt.get('real') or 0)} 帧判 real，但 6 帧联系表复核判 {_pr.get('label')}"
                        f"（{float(_sh.get('conf') or 0):.0%}）→ 否决三次元判定，按二次元/3D 继续")
                if _pr.get("label") == "real" and float(_pr.get("conf") or 0.0) >= _style_conf:
                    _gif_real.append({"path": _gp, "conf": float(_pr.get("conf") or 0.0),
                                      "votes": _vt, "frames": len(_pr.get("frames") or [])})
            if _gif_anim and not _gif_real:
                log(f"[gif] {group_name} 动图 {len(_gif_anim)} 张，非三次元 → 取中段三帧继续判定")
    if _gif_real:
        _handle_real_gif_review(raw_id, evt, group, group_name, sender, nickname, _sent_at,
                                {"gifs": _gif_real}, segments, fwd_nodes, images,
                                forward_text, body, story_key=story_key)
        return

    # ================================================================ 7. 侦察兵（0 token）
    ocr_cfg = _cfg.get("ocr") or {}
    # safety_all：OCR 不只读前几张。九图连发里「加微信」「博彩代理」写在第 8 张，
    # 前 3 张干净就放行，等于把敏感内容原图发出去。多读几张 OCR 是 0.3 秒级，值。
    recon = (sc_ocr.recon_many(images, _cfg, safety_all=True)
             if (images and ocr_cfg.get("enabled", True)) else _empty_recon())
    if images and ocr_cfg.get("enabled", True):
        sc_bus.bump("ocr_ok" if recon.get("ok") else "ocr_fail")
    ocr_text = recon.get("text") or ""
    # 安全扫描用 text_all（全部图的字）；分类/关键词仍用 ocr_text（前几张，防串味）。
    ocr_all = recon.get("text_all") or ocr_text
    keywords = list(recon.get("keywords") or [])

    # 7.0 关键词模式：先匹配，再决定要不要继续往下走。
    # 放在 OCR 之后、各种「0 token 丢弃」之前——因为关键词既可能写在正文，也可能只写在图里。
    kw_hit: list = []
    if mo["keyword_on"] and mo["keywords"]:
        if not ocr_text and images and mo["ocr"]:
            # OCR 总闸关着但关键词需要读图：这里单独补一次，只读字不花 token
            recon = sc_ocr.recon_many(images, _cfg, safety_all=True)
            ocr_text = recon.get("text") or ""
            ocr_all = recon.get("text_all") or ocr_text
            keywords = list(recon.get("keywords") or keywords)
        kw_hit = keyword_hits(body + (("\n" + ocr_text) if mo["ocr"] else ""), mo)
        if kw_hit:
            log(f"[kw] {group_name} 命中关键词 {'、'.join(kw_hit[:3])}"
                f" → {'直通入队' if not mo['hybrid'] else '直通入队（其余仍走打分）'}")
        elif mo["engine"] == "关键词模式":
            # 2026-12-25：关键词模式下未命中的默认丢弃（keyword_skip_other 配置已删）
            log(f"[kw] {group_name} 未命中关键词，丢弃（关键词模式）")
            with db() as conn:
                conn.execute("UPDATE raw_messages SET status='skipped_kw' WHERE id=?", (raw_id,))
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "未命中关键词")
            return

    # 7.0b 已处理内容查重（0 token）：这条文字/图内文字之前已经「隔离/拦截」处理过，
    #   换个来源群再来 → 直接跳过，不再重复进审核群、不再花模型 token（2026-12-26）。
    if handled_hit(body, ocr_text or ocr_all):
        log(f"[skip] {group_name} 已处理过的内容重复进入（图内文字「{(ocr_text or ocr_all)[:24]}…」），0 token 跳过")
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status='skipped_handled' WHERE id=?", (raw_id,))
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "已处理重复")
        return

    # 7.0c 待投精确查重（0 token，2026-12-27 去重补丁）：待投/待中转里已经有完全相同的
    #   正文 / 图内文字 / 图片文件 → 直接跳过，不再花一次判分 token（以前只在发布时查，
    #   两条同款同时待投会各判一遍、各推一遍）。只看精确指纹、不碰模糊：模糊判定等
    #   分类出来后在 save_candidate 里按严格/宽松口径做（不误杀二次元图变体）。
    _pend_hit = pending_exact_hit(body, ocr_text or ocr_all, images)
    if _pend_hit:
        log(f"[skip] {group_name} 与待投/待中转 #{_pend_hit} 完全同款（正文/图内文字/图片一致），0 token 跳过")
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status='skipped_dup_pending' WHERE id=?", (raw_id,))
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "待投重复")
        return

    # 7.1 图里写广告 → 0 token 丢弃（这类图以前会白送一次视觉识别）
    if ocr_cfg.get("ad_filter", True) and sc_ocr.looks_like_ad(ocr_text, _cfg):
        _rr_ado = _rule_vlm_review(ocr_text or ocr_all, [{"code": "广告词"}], group_name, "图内广告词")
        if _rr_ado.get("applied") and _rr_ado.get("downgrade"):
            log(f"[review] {group_name} 图内文字命中广告词 → 本地VLM复核判误判可能"
                f"（{_rr_ado.get('context') or _rr_ado.get('why') or '误伤语境'}）→ 不按图内广告丢弃，继续正常判定")
        else:
            log(f"[skip] {group_name} 图内文字命中广告（{ocr_text[:24]}…），0 token 丢弃")
            with db() as conn:
                conn.execute("UPDATE raw_messages SET status='skipped_ad' WHERE id=?", (raw_id,))
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "图内广告")
            return
    # 7.1b 图里写着「邀请你为TA助力 / 帮我砍一刀 / 填我的邀请码」→ 同样是拉人头，
    #   不看 ad_filter 开关（硬闸）：0 token 丢弃。用 ocr_all 覆盖全部图。
    _bst_img = sc_lex.boost_hit(ocr_all or ocr_text)
    if _bst_img["hit"]:
        log(f"[skip] {group_name} 图内文字命中拉人头/活动助力（{_bst_img['why']}："
            f"{(ocr_all or ocr_text)[:24]}…），0 token 丢弃")
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status='skipped_ad' WHERE id=?", (raw_id,))
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "图内拉人头/活动助力")
        _day_bump("ad")
        return

    # 7.15 图内文字也过一遍敏感词/硬规则。
    #   正文里没有、但图里写着「加微信约炮」「博彩代理」的，以前会一路走到打分/云端，
    #   最后可能按「见闻」发出去——字在图上，模型未必当回事，词表不会漏。
    #   用 ocr_all：第 8 张图上的字也算数，不能只看前三张。
    sens = sc_lex.sensitive_hit(ocr_all) if ocr_all else {"words": [], "level": "",
                                                          "layer": "", "why": "",
                                                          "deal": [], "raw_words": []}
    sens_ocr = sens["words"]
    hard_detail = sc_safety.hard_hits_detail(ocr_all, _cfg) if ocr_all else []
    hard_ocr = [d["code"] for d in hard_detail]
    # 2026-12-26：图内文字命中必拦规则后可选「本地 VLM 复核」语境（逐条开关）；
    # 不可用/没开就退回纯规则，0 Token 兜底。
    _rr_ocr_detail = list(hard_detail)
    if sens_ocr:
        _rr_ocr_detail.append({"code": "敏感词"})
    _rr_ocr = (_rule_vlm_review(ocr_all, _rr_ocr_detail, group_name, "图内文字规则")
               if (hard_ocr or sens_ocr) else {"applied": False, "downgrade": False})
    # 2026-12-21 第 12 条：只命中「涉未成年」一条时不再在这里直接拦截删图——
    # 交给后面的画面证据 + 正常判分去分辨「二次元美图/新闻提到未成年」与真正的性化内容；
    # 拿不准的由 _verdict 放进隔离区推审核群（保留原图）。
    _minor_text_pass = (bool(hard_ocr) and set(hard_ocr) == {"minor"}
                        and bool((_cfg.get("sensitive") or {}).get("minor_soft_review", True)))
    # 2026-12-23 第 5 条：纯敏感词（没有硬规则码）命中的，本地 VLM 已载入时先问它
    # 「值不值得发」；值得发就放行，继续走正常打分/投放，不直接甩审核群。
    # 带 hard_ocr 硬规则码的（涉未成年/渠道/教程/红线等）处理方式本身就是直接拦/送审，不询。
    # 只对「品类词/交易词」这种软命中询本地裁判；政治红线/人物/符号类层（redline/leader/
    # figure/symbol）一律不询，按原规则拦。
    _txt_worth_ok = False
    if sens_ocr and not hard_ocr and str(sens.get("layer") or "") == "commodity":
        _w = _local_worth_gate(body, ocr_all or ocr_text, keywords, "",
                               where=f"{group_name} 图内文字规则")
        _txt_worth_ok = bool(_w.get("worth"))
    _archive_only = False
    if (sens_ocr or (hard_ocr and not _minor_text_pass)) and not _txt_worth_ok:
        code = hard_ocr[0] if hard_ocr else ""
        kind = (sc_safety.CODES.get(code, ("", "", ""))[1].split()[0]
                if code else "色情" if any(w in "".join(sens_ocr) for w in
                                           ("约", "嫖", "裸", "黄")) else "")
        # 必须把**哪个词**写进理由：只写「因【露骨性描述】被拦」，用户看到一条
        # 医学讨论被拦只会问「这啥？」——他看不到图，也看不到 OCR 出来的字。
        hit_words = (hard_detail[0].get("hits") if hard_detail else []) or []
        if code:
            reason = f"因【{sc_safety.code_label(code)}】被拦"
            if hit_words:
                reason += "：命中「" + "」「".join(hit_words[:3]) + "」"
            if sens_ocr:
                reason += "；另有敏感词 " + "、".join(sens_ocr[:3])
        else:
            reason = "图内文字命中敏感词：" + "、".join((sens_ocr or [])[:5])
            if sens["why"]:
                reason += f"（{sens['why']}）"
        # 医学语境（病例、症状、影像、体征……）里出现「性交」这类词，降级成隔离区：
        # 留图、不发群、你点一下就能放行。以前直接删图，等于把急诊讨论也烧了。
        med = sc_safety.looks_medical(ocr_all)
        d = sc_safety.decide(kind, "main" if code else "unknown", False, _cfg,
                             codes=hard_ocr, medical=med)
        st = d["status"] if code else "blocked"
        if _rr_ocr.get("downgrade"):
            # 本地 VLM 复核判是玩梗/科普/正常讨论等误伤语境 → 不直接拦死，降级隔离待人工
            st = "quarantined"
            reason += ("；本地VLM复核判误判语境（" + (_rr_ocr.get("context") or _rr_ocr.get("why")
                                                   or "误伤语境") + "）→ 降级隔离待人工")
        elif code and _rr_ocr.get("applied"):
            reason += ("；本地VLM复核确认语境（" + (_rr_ocr.get("why") or _rr_ocr.get("verdict") or "确认") + "）")
        if not code and sens_ocr and sens["level"] != "blocked":
            # 图里只提到专名/品类词、没有配套动作（禁毒宣传图、新闻截图）→ 隔离，
            # 别删图；真在卖东西或煽动的图通常带着二维码、口号，会被组合条件拦下来。
            # 2026-12-27：这种「只提到、先留档」只留隔离区/日志，不推审核群——
            # 之前它走审核通知模式（content=只发原内容）会把原图直接甩审核群，用户问
            # 「只是图里出现个词，为什么进审核群」。真要发/删在隔离区手势操作即可。
            st = "quarantined"
            _archive_only = True
            if sens["layer"] == "redline":
                reason += "（只提到红线专名、没有攻击/煽动动作，先留档）"
            elif sens["layer"] in ("leader", "figure"):
                # 人名已经在 words 里打码成「某国家领导人 / 某正面人物」，
                # 这里不能再把原文写回来，否则脱敏等于白做。
                reason += "（只提到%s、没有攻击/侮辱动作，先留档）" % (
                    "国家领导人" if sens["layer"] == "leader" else "官方正面人物")
            else:
                reason += ("（只提到品类词、没有交易动作"
                           + ("，像在讨论" if sc_lex.looks_like_talk(ocr_all) else "")
                           + "，先留档）")
        keep = st != "blocked"
        cid = save_candidate(raw_id, group, category="敏感", score=0, reason=reason, roast="",
                             local={}, keywords=[str(h) for h in (hit_words or sens_ocr)[:5]],
                             ocr_text="", route="blocked", engine="ocr_keyword",
                             status=st, defer_reason=reason, block_reason=code,
                             sensitive_kind=kind, safety_role=("main" if code else ""))
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status=? WHERE id=?", (st, raw_id))
        sc_bus.bump("blocked" if not keep else "quarantined")
        log(f"[{'quarantine' if keep else 'blocked'}] {group_name} #{cid} {reason}"
            f" → {'已隔离（保留原图，待人工）' if keep else '已拦截（原图删除）'}")
        _rv = _review_text(None, category="敏感", score=None, reason=reason,
                           group_name=group_name, group=group, nickname=nickname,
                           title=("图内文字拦截" if not keep else "图内文字隔离"),
                           cid=cid, sent_at=_sent_at,
                           layer=("本地词库规则（必拦规则）" if code else "本地词库规则（敏感词）"),
                           rule=((sc_safety.code_label(code) + f"（{code}）") if code else
                                 ("图内文字命中敏感词：" + "、".join((sens_ocr or [])[:5])))
                           if (code or sens_ocr) else "",
                           evidence=reason)
        # 带图推过去：这条的价值就在图上，只发文字人根本看不出该不该放。
        # 连发聚合里只要有一条被隔离 → 整包拼卡推审核群（不截断图片）。
        _is_agg_pkg = int((evt.get("_agg") or {}).get("parts") or 0) > 1 and not fwd_seg
        if _archive_only and keep:
            log(f"[隔离] {group_name} #{cid} 先留档（只提到关键词/无动作）→ 不推审核群，只在隔离区/面板记录")
        elif _is_agg_pkg and keep:
            _notify_agg_bundle(_rv, evt, images, cid=cid)
        else:
            notify_review(_rv, images, bundle=len(images) > 3,
                          fwd_text=(forward_text if fwd_seg else ""),
                          orig_text=(body if (not fwd_seg and images) else ""),
                          orig_segments=(segments if (not fwd_seg and images) else None),
                          cid=cid)
        if not keep:
            _purge_images(images)
            with db() as conn:
                conn.execute("UPDATE raw_messages SET image_path='', image_paths='[]' WHERE id=?",
                             (raw_id,))
        return

    if _minor_text_pass:
        _mw = "」「".join((hard_detail[0].get("hits") or [])[:3]) if hard_detail else ""
        log(f"[safety] {group_name} 图内文字只命中涉未成年关键词（「{_mw}」）→ 先不拦，"
            f"交给画面证据复核；确认无性化按常规判分，拿不准进隔离区推审核群")

    # 7.16 图里露出个人号码/资料卡 → 不自动发，整条转隔离区（人工决定发不发）。
    #   2026-12-20 #1440：一张 QQ 资料卡截图（QQ:100004 / ID:rkfake512）一路走完
    #   云端定稿，按「离谱 6 分」发进两个目标群——文字能脱敏，图里的号码没法抹，
    #   只能在自动投放前整条拦下；放不进隔离区就还会有人顺手放行。
    #   只在 privacy.strip_qq_number 开着时生效（关掉=你接受号码外露）。
    # 2026-12-23 第 3 条：分级拦截（文字 + 图片一起看，不再只看图内 OCR）。
    #   只拦「真实、非整活、能定位到具体个人」的隐私；整活段子/示例/公开/科普不拦；
    #   拿不准的（带新闻/公告语境）送审核群。打码脱敏的号码正则本来就不命中。
    _priv_src = "\n".join(x for x in (
        (body or ""),
        (forward_text if fwd_seg else ""),
        (ocr_all or ocr_text or "")) if x)
    _prv_eval = _privacy_eval(_priv_src, _cfg)
    if _prv_eval["level"] in ("joke",):
        log(f"[privacy] {group_name} 命中 {','.join(_prv_eval['kinds'])}，但{_prv_eval['why']} → 不拦，照常脱敏")
    if _prv_eval["level"] in ("real", "maybe") and _priv_on("strip_qq_number"):
        _kinds_txt = "、".join(_prv_eval["kinds"])
        # 2026-12-23 第 5 条：本地 VLM 已载入时先让本地裁判判「值不值得发」；
        # 够发布线且不属敏感分类 → 不隔离、不推审核群，继续正常打分（后面仍会脱敏）。
        _pw = _local_worth_gate(body, ocr_all or ocr_text, keywords, "",
                                where=f"{group_name} 隐私规则（{_kinds_txt}）")
        if _pw.get("worth"):
            log(f"[privacy] {group_name} 规则命中个人信息（{_kinds_txt}），但本地裁判 "
                f"{_pw['share']:.1f} 分（{_pw['category'] or '未分类'}）判值得发 → 不隔离，续走正常流程")
            _prv_eval = {"level": "joke", "kinds": _prv_eval["kinds"],
                         "why": f"本地裁判判值得发（{_pw['share']:.1f} 分），规则让路"}
        else:
            _pii_why = (f"含个人信息（{_kinds_txt}）：{_prv_eval['why']} → 不自动发，先隔离待人工确认"
                        if _prv_eval["level"] == "real" else
                        f"疑似含个人信息（{_kinds_txt}）：{_prv_eval['why']} → 拿不准，送审核群")
            cid = save_candidate(raw_id, group, category="隐私", score=0,
                                 reason=_pii_why, roast="", local={}, keywords=[],
                                 ocr_text=scrub_pii(ocr_text, sender, nickname),
                                 route="quarantined", engine="privacy", status="quarantined",
                                 defer_reason=("图内含个人号码/资料卡" if images else "含个人隐私信息"),
                                 story_key=story_key)
            with db() as conn:
                conn.execute("UPDATE raw_messages SET status='quarantined' WHERE id=?", (raw_id,))
            sc_bus.bump("quarantined")
            log(f"[隔离] {group_name} #{cid} {_pii_why}")
            _prv = _review_text(None, category="隐私", score=None, reason=_pii_why,
                                group_name=group_name, group=group, nickname=nickname,
                                title=("图内个人信息" if images else "个人信息"), cid=cid,
                                sent_at=_sent_at,
                                layer="本地规则引擎（PII 识别）",
                                rule=("真实/疑似可定位到个人的手机号/QQ/微信/身份证/住址/资料卡"
                                      if _prv_eval["level"] == "real" else
                                      "疑似隐私（语境不明，拿不准）"),
                                evidence=f"命中类型：{_kinds_txt}；{_prv_eval['why']}")
            if int((evt.get("_agg") or {}).get("parts") or 0) > 1 and not fwd_seg:
                _notify_agg_bundle(_prv, evt, images, cid=cid)
            else:
                notify_review(_prv, images, bundle=len(images) > 3,
                              fwd_text=(forward_text if fwd_seg else ""),
                              orig_text=(body if (not fwd_seg and images) else ""),
                              orig_segments=(segments if (not fwd_seg and images) else None),
                              cid=cid)
        return

    # 7.2 图内文字去重：同一张梗图被压缩重发，文字 hash 一样
    if recon.get("hash"):
        with db() as conn:
            if conn.execute("SELECT 1 FROM image_texts WHERE hash=?", (recon["hash"],)).fetchone():
                log(f"[skip] {group_name} 图内文字重复（同款梗图）")
                # 第 20 条：这条已经落过 raw_messages，以前直接 return 会让它永远停在
                # status='new'，面板上看不到结果。现在标成「重复跳过」并记一次丢弃。
                conn.execute("UPDATE raw_messages SET status='skipped_dup' WHERE id=?", (raw_id,))
                sc_bus.bump("skipped")
                sc_bus.drop(group_name, "图内文字重复")
                return
            conn.execute("INSERT OR REPLACE INTO image_texts (hash,preview,created_at) VALUES (?,?,?)",
                         (recon["hash"], ocr_text[:60], now_str()))

    # 7.3 美图拦截：只有「图里没字、也没梗」才丢；带剧情的擦边图放行
    if (_cfg.get("beauty_skip", True) and sc_lex.has("beauty", text, _cfg)
            and not sc_lex.has("fun", text, _cfg) and first_image(segments)
            and int(recon.get("chars") or 0) < 12 and not kw_hit):
        log(f"[skip] {group_name} 疑似纯网红/coser 图（图内无有效文字），0 token 丢弃")
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status='skipped_beauty' WHERE id=?", (raw_id,))
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "疑似网红/coser图")
        return

    # 7.34 影视截图（第 4 条，纯本地 0 token）
    # 剧照 + 字幕的图，OCR 只会捞到一两行字，纯靠文字判会当成「没内容的图」；
    # 但它其实是一整段内容的中间帧，单独搬出去没人看得懂。默认要求「台词有分享性」才放行。
    # 放在本地鉴图之前：整图色情分类器对影视画面误报率很高（实测一张动画片火焰空镜
    # 拿到 porn 0.954，那个分类器已于 2026-12-12 删除），而「是不是剧集画面」用
    # 黑边/弹幕/播放器/字幕四条本地判据就能判掉。
    # 先知道它是影视截图，后面器官检测报了也不能单独定罪。
    ss = {"hit": False, "score": 0, "hits": [], "action": "pass", "why": "",
          "punch": False, "punch_why": "", "metrics": {}}
    if images:
        ss = sc_screen.screen(images[0], recon, _cfg)
        if ss.get("hit"):
            sc_bus.bump("screenshot")
            log(f"[screen] {group_name} 像影视截图（命中 {ss['score']} 条：{'；'.join(ss['hits'])}）"
                f" → {ss['why']}")

    # 7.34b 电商商品页截图：群里聊装机、砍价、抢券时甩出来的商品页，转发出去没有任何价值。
    #   必须放在鉴图之前，原因是图片分类模型 23 类对它只会硬塞一个「趣图」（softmax 没有「都不是」），
    #   一旦过线就会被抬到 7 分、直接过 6.0 的搞笑门槛——2026-12-05 连发 4 条商品页就是这么来的。
    #   判据全在 OCR 文字里（控件词成片出现 + 带价格），0 token。
    sp = sc_shop.screen_many(recon, images, _cfg) if images else {"hit": False}
    if sp.get("hit"):
        if sp.get("all_shop"):
            with db() as conn:
                conn.execute("UPDATE raw_messages SET status='skipped_shop' WHERE id=?", (raw_id,))
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "商品页")
            log(f"[shop] {group_name} {sp['why']} → 整条丢弃（0 token）")
            return
        # 只摘掉商品页那几张：一条消息里「一张商品页 + 一张真正在聊的东西」很常见
        gone = set(sp.get("drop") or [])
        keep = [p for p in images if p not in gone]
        log(f"[shop] {group_name} {sp['why']} → 摘掉这些图，剩 {len(keep)} 张继续")
        images = keep
        with db() as conn:
            conn.execute("UPDATE raw_messages SET image_path=?, image_paths=? WHERE id=?",
                         (images[0] if images else "",
                          json.dumps(images, ensure_ascii=False), raw_id))
        if not images:
            # 第 20 条：摘完一张不剩 → 以前直接 return，raw_messages 永远停在 new。
            with db() as conn:
                conn.execute("UPDATE raw_messages SET status='skipped_shop' WHERE id=?", (raw_id,))
            sc_bus.bump("skipped")
            sc_bus.drop(group_name, "商品页")
            log(f"[shop] {group_name} 图片全是商品页，摘完不剩 → 整条丢弃（0 token）")
            return

    # 7.35 本地鉴图漏斗（0 token）：风格 → 图片分类模型 → 器官检测
    #   放在本地视觉兜底（7.4）之前：这三步都是毫秒~秒级、不花 token，而且
    #   「不符合审美 / 语录刷屏」这类图根本不该让 VLM 再描述一遍。
    #   任何一步缺模型都只是跳过，不影响后面的流程。
    vt = {"action": "none", "category": "", "drop": False, "block": False,
          "hits": [], "why": "", "ok": False}
    if images and (_cfg.get("vision_triage") or {}).get("enabled", True):
        try:
            vt = sc_vision.triage(images, _cfg, ocr_text, text=text)
        except Exception as exc:  # noqa: BLE001
            vt["error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
            log(f"[vt] {group_name} 本地图片分类出错，已跳过：{vt['error']}")
        if vt.get("action") not in ("none", "", None):
            log(f"[vt] {group_name} 本地图片分类 {vt['action']}"
                f"{('·' + vt['category']) if vt.get('category') else ''}"
                f"（{vt.get('why') or '无理由'}，{vt.get('ms') or 0}ms，0 token）")
        # 器官检测判「疑似」的图：本地不定罪，但这条必须交云端连图带文字看一眼。
        # 以前这一档直接进隔离区，实测三条里两条是误报（黑枣、红色果实），
        # 真正擦边的那条正文是性玩笑——分数分不开，看得到正文的云端能分开。
        if vt.get("action") == "block" and vt.get("organ_level"):
            _day_bump("organ")
        if vt.get("nude_hints"):
            log(f"[vt] {group_name} 器官检测疑似（{vt['nude_hints'][0]}）"
                f"→ 本地不定罪，交云端连图带文字判")
        # hints 是 i3 时代「翻转不复现」的留痕，现在没有来源了。
        # 这里保留判断只是兼容旧数据（面板还在读这个键），正常情况下恒为空。
        if vt.get("hints"):
            log(f"[vt] {group_name} 裸检留痕 {'、'.join(vt['hints'])}（未采信，0 token）")
    if vt.get("drop"):
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status='skipped_ugly' WHERE id=?", (raw_id,))
        sc_bus.bump("skipped")
        sc_bus.drop(group_name, "本地图片分类判死")
        log(f"[skip] {group_name} 本地图片分类判死（{vt.get('why') or vt.get('category') or '不符合审美/语录'}），"
            f"整条丢弃（0 token）")
        return

    # 7.36 「整批要不要」之外，还得管「这一张要不要」。
    #   以前只有「全部该丢才丢」，于是一条九图里第 5 张是语录刷屏/不符合审美，
    #   最后九张原样投出去 —— 那张就是误投。现在把判死的图从本条里摘掉：
    #   其余照发，但绝不带着一张已经判死的一起走。
    #   publishable 里同时排除了「没被模型看过」的图（publish_checked_only），
    #   防止「鉴图没看、投放照发」这种两头都不管的空档。
    #   block 的整条留给隔离区，不要在这里清图——隔离区和审核群要看到原图。
    if images and not vt.get("block") and vt.get("publishable") is not None:
        keep_set = set(vt.get("publishable") or [])
        keep = [p for p in images if p in keep_set]
        if len(keep) < len(images):
            gone = [p for p in images if p not in keep_set]
            n_dead = len([p for p in gone if p in set(vt.get("excluded") or [])])
            n_unseen = len([p for p in gone if p not in set(vt.get("checked") or [])])
            log(f"[vt] {group_name} 本批 {len(images)} 张，只发 {len(keep)} 张"
                f"（判死 {n_dead} 张，未鉴图 {n_unseen} 张不发）")
            images = keep
            with db() as conn:
                conn.execute("UPDATE raw_messages SET image_path=?, image_paths=? WHERE id=?",
                             (images[0] if images else "",
                              json.dumps(images, ensure_ascii=False), raw_id))

    # 7.37 真人图成批 / 资源包 → 只转审核群，不自动搬。
    #   两种典型情况：
    #     · 多张图**全是三次元且都拍到人**（自拍/写真/cos 连发）——这类内容
    #       自动搬出去最容易出事，人对一眼比模型判十次都准；
    #     · 多张图 + 磁力/网盘/番号/提取码（资源包）——内容不可控，可能是整部片子。
    #   张数门槛走 review.real_batch_min（出厂 3，可在面板「真人图成批 / 资源包」页改）。
    #   以前写死 2 张，群里互发两张真人截图就整条转人工，误拦太多。
    # 2026-12-25：分享卡片自带的平台链接不是外链、也不是资源包，判定前先摘掉
    _why = _real_batch_gate(images, vt, _cfg, _strip_card_text(body or "", segments), ocr_text=ocr_text)
    if _why:
        _rcat = "外链资源包" if "资源" in _why else "真人图成批"
        cid = save_candidate(raw_id, group, category=_rcat, score=0,
                             reason=_why, roast="", local={}, keywords=[], ocr_text=ocr_text,
                             route="quarantined", engine="vision", status="quarantined",
                             defer_reason=f"{_rcat}，只转审核群", story_key=story_key)
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status='quarantined' WHERE id=?", (raw_id,))
        sc_bus.bump("quarantined")
        log(f"[隔离] {group_name} #{cid} {_why} → 只转审核群，不自动发")
        _rv = _review_text(None, category=_rcat, score=None, reason=_why,
                           group_name=group_name, group=group, nickname=nickname,
                           title=("外链资源包" if _rcat == "外链资源包" else "真人图成批"), cid=cid,
                           sent_at=_sent_at,
                           layer="本地鉴图（人形检测/风格）",
                           rule=("图片/OCR 命中外链资源形态" if _rcat == "外链资源包"
                                 else f"真人图成批（≥{int(((_cfg.get('review') or {}).get('real_batch_min') or 3))} 张）"),
                           evidence=_why)
        if int((evt.get("_agg") or {}).get("parts") or 0) > 1 and not fwd_seg:
            _notify_agg_bundle(_rv, evt, images, cid=cid)
        else:
            notify_review(_rv, images, bundle=len(images) > 3,
                          fwd_text=(forward_text if fwd_seg else ""),
                          orig_text=(body if (not fwd_seg and images) else ""),
                          orig_segments=(segments if (not fwd_seg and images) else None),
                          cid=cid)
        return

    # 7.4 本地视觉兜底：OCR 读不出字时，先让本地 VL 看一眼（仍然 0 元）
    # 「读不出字」要按内容算：只捞到「THE END」「+86」这种水印/控件文字，
    # OCR 会说 ok，但图里的东西一个字都没读到。这时候不补一次视觉，
    # 本地裁判就只能拿这行水印去判分类——二次元插画被判成「见闻」就是这么来的。
    # 2026-12-20 图文结合按需看图：文字很薄（图内 OCR <60 字且配文 <80 字）的
    # 梗图/纯图/短配文图，本地裁判收到的只是文本提示词（图片不直接进裁判，多模态裁判也一样），
    # 只看 OCR 判不准画面值不值得转，也补一次描述；
    # 长文截图/新闻长图 OCR 已经够判，不花这次视觉开销（由 vision.vl_when_short_text 控制）。
    vl = {"ok": False, "text": "", "keywords": [], "ms": 0}
    anime_ref = ""
    recon_chars = len(str(recon.get("text") or "").strip())
    # 2026-12-24 第 4 条：图文兜底角色只在 OCR 读不出字时调用（不再因正文短就补描述）
    _want_vl = (not recon.get("ok") or recon_chars < 12)
    if (images and _want_vl
            and (_cfg.get("vision") or {}).get("use_local_vl", True)):
        vl = sc_local.describe_image(images[0], _cfg)
        _va = sc_vlmapi.opts(_cfg)
        if not vl.get("ok") and _va["enabled"] and _va["auto_fallback"]:
            # 本地 VLM 没连上：池里还有免费的视觉模型就补一次描述。
            # 为什么放在这里而不是更早：它花钱、又慢（3 秒级），只有「OCR 一个字
            # 都没读出来」这种本地真没辙的情况才值得动用。
            av = sc_vlmapi.describe_image(images[0], _cfg)
            if av.get("ok"):
                vl = {"ok": True, "text": av.get("text") or "", "keywords": [],
                      "ms": av.get("ms") or 0, "model": av.get("model") or "",
                      "via": av.get("api") or ""}
                log(f"[vision] {group_name} 本地 VLM 不可用 → API 池「{av.get('api')}」"
                    f"补了一次描述（{av.get('model')}，{av.get('ms')}ms）")
            elif av.get("error"):
                log(f"[vision] {group_name} API 池也没看成：{av['error'][:120]}")
        if vl.get("ok"):
            ocr_text = (ocr_text + "\n[本地视觉] " + vl["text"]).strip()
            merged = list(dict.fromkeys(keywords + list(vl.get("keywords") or [])))
            keywords = merged[:sc_ocr.kw_opts(_cfg)["top"]]
            tag = "API池" if vl.get("via") else "本地"
            log(f"[vision] {group_name} 视觉兜底命中（{tag}·{vl.get('model')}，"
                f"{vl.get('ms')}ms{'，花了 token' if vl.get('via') else '，0 token'}"
                f"｜prompt={vl.get('prompt_type') or 'vision_fallback'}）")

    # 7.4x 二次元角色识别（可选，0 token，纯 CPU）：本地 VLM 常把动漫角色认错
    # （或干脆略过画面角落/小图里的角色）。用 WD14 tagger 直接识角色/作品，结果并入
    # 画面证据（交给裁判）并给 7.5x 梗图检索当搜索词。
    # 先做「画面里有没有二次元人物」预检（sc_anime.presence：动漫脸 + 这图在 7.35 鉴图
    # 漏斗里拿到的风格线索；风格模型对融合梗图并不可靠，所以只当加分项不能单独否决）：
    #   · 有迹象 → 整图识别 + 文字很薄时深扫（裁局部小块 / 2×2 分块）；
    #   · 没迹象 → 不做深扫，整图也只用高阈值（0.55）认角色，三次元人物图/无人物图不乱认。
    # 模型没装 / 关了开关 → sc_anime 直接返回 skipped，不拖慢流程。
    if images and bool((_cfg.get("vision") or {}).get("anime_role_enabled", True)):
        try:
            import sc_anime
            _st_hint = None
            for _vi in (vt.get("images") or []):
                if _vi.get("path") == images[0]:
                    _st = _vi.get("style") or {}
                    if _st.get("ok"):
                        _st_hint = {"label": _st.get("label") or "",
                                    "conf": float(_st.get("conf") or 0)}
                    break
            _ar = sc_anime.identify(images[0], _cfg, deep=bool(_want_vl),
                                    style_hint=_st_hint)
            if _ar.get("ok") and _ar.get("text"):
                anime_ref = _ar["text"]
                ocr_text = (ocr_text + "\n" + anime_ref).strip()
                merged = list(dict.fromkeys(keywords + list(_ar.get("keywords") or [])))
                keywords = merged[:sc_ocr.kw_opts(_cfg)["top"]]
                _names = "、".join(c.get("name") or c.get("raw") or ""
                                   for c in (_ar.get("characters") or [])[:3])
                log(f"[anime] {group_name} 角色识别：{_names or anime_ref[:40]}"
                    f"（{_ar.get('ms')}ms，0 token）")
            elif _ar.get("error") and not _ar.get("skipped"):
                log(f"[anime] {group_name} 角色识别跳过：{str(_ar['error'])[:80]}")
            elif _want_vl and not (_ar.get("presence") or {}).get("hit"):
                log(f"[anime] {group_name} 无二次元人物迹象（动漫脸0/风格不像），"
                    f"跳过深扫、整图只认高置信角色（{_ar.get('ms')}ms，0 token）")
        except Exception as exc:  # noqa: BLE001
            log(f"[anime] {group_name} 角色识别失败（忽略）：{type(exc).__name__}: {str(exc)[:80]}")

    # 7.5 本地安全预筛（2026-12-24 第 4 条；2026-12-26 修复色情误判 + 联合双段）：
    #   人形检测(sc_person) + 器官检测(sc_organ，只作高召回疑似报警器、不单独定罪)
    #   + 本地 VLM 四项复核（closeup / suggestive / minor_suspect / gore →
    #     确认 / 疑似存疑 / 误判可能 / 无法判断 + 依据）。
    #   色情判定口径（2026-12-26 用户明确）：
    #     「人形命中 + VLM 人体特写命中 + 器官检测命中」三者同时成立才判色情；
    #     器官未命中时，VLM 的 closeup/suggestive 只作线索记录，不进 hits/suspect_hits，
    #     不再把普通截图/穿搭/人物特写一刀切判成色情隔离。
    #   首张图优先走一次本地 VLM「联合双段」调用（分类初分 + 安全复核），结果里的
    #   分类/打分留给第 8 节直接用，避免重复读图与两套结论打架；失败/不可用再退回逐图复核。
    joint_judge = None
    joint_judges: dict = {}
    _beauty_note = ""
    sf = {"risk": "none", "hits": [], "why": "", "model": "", "checked": 0, "skipped": True,
          "suspect_hits": [], "details": [], "layers": [], "force_review": False,
          "prompt_type": "safety_review_four"}
    sf_max = int((_cfg.get("sensitive") or {}).get("safety_vl_max_images", 2) or 0)
    if images and sf_max > 0:
        hits, suspect_hits, layers, details = [], [], [], []
        why_parts: list = []
        px_hits: list = []
        checked = 0
        vlm_checked = 0
        vlm_model = ""
        _joint_try = bool(((_cfg.get("local_model") or {}).get("enabled", True)))
        _joint_mode = ("full" if str((_cfg.get("local_model") or {}).get("decide") or "local")
                       .strip().lower() == "local" else "lite")
        _vt_by_path = {str(a.get("path") or ""): a
                       for a in (vt.get("images") or []) if isinstance(a, dict)}
        for _sfi, p in enumerate(images[:sf_max], 1):
            # ① 像素启发式：只留作「视觉完全不可用时」的兜底线索，不单独定罪
            px = sc_safety.pixel_screen(p)
            for h in sc_safety.pixel_to_hits(px):
                if h not in px_hits:
                    px_hits.append(h)
            vi = _vt_by_path.get(p) or {}
            # ② 人形检测结果（复用 7.35 鉴图里的；没有就现跑）
            pe = vi.get("person") if isinstance(vi.get("person"), dict) else {}
            if not pe or not pe.get("ok"):
                try:
                    import sc_person
                    pe = sc_person.detect(p, _cfg)
                except Exception as exc:  # noqa: BLE001
                    pe = {"ok": False, "has": False, "error": str(exc)[:60]}
            # ③ 器官检测原始结果（复用鉴图里的；没有就现跑，风格判不出走 real 轨）
            _nd = vi.get("nude") if isinstance(vi.get("nude"), dict) else {}
            og = _nd.get("organ") if isinstance(_nd.get("organ"), dict) else {}
            if not og or not og.get("ok"):
                try:
                    import sc_organ
                    _stl = str(((vi.get("style") or {}).get("label")) or "")
                    _track = "anime" if _stl in ("anime", "rendered") else "real"
                    og = sc_organ.detect(p, _cfg, _track)
                except Exception as exc:  # noqa: BLE001
                    og = {"ok": False, "error": str(exc)[:60]}
            person_hit = bool(pe.get("ok") and pe.get("has"))
            organ_level = str(og.get("level") or "")
            organ_hit = bool(og.get("ok") and organ_level in ("explicit", "suggestive", "hint"))
            og_parts = [{"cls": x.get("cls"), "score": round(float(x.get("score") or 0), 3),
                         "area": round(float(x.get("area") or 0), 3)}
                        for x in (og.get("parts") or [])[:3] if isinstance(x, dict)]
            # ④ 本地 VLM 复核：首张图优先「联合双段」一次调用（分类/打分 + 安全四项）
            rev: dict = {}
            _joint_used = False
            if _joint_try:
                _sj_pre = evt.get("_split_joint")
                _jm = _sj_pre.get(p) if isinstance(_sj_pre, dict) else None
                if not isinstance(_jm, dict) or not _jm:
                    try:
                        _pc = prompt_categories(has_images=True)
                        _jm = sc_local.joint_review(
                            p, body or "", ocr_all or ocr_text, keywords,
                            category_hint="", cfg=_cfg,
                            rules=cat_rules_map(_pc), cats=_pc,
                            prompt_mode=_joint_mode)
                    except Exception as exc:  # noqa: BLE001
                        _jm = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:80]}"}
                _s_jm = _jm.get("safety") if isinstance(_jm.get("safety"), dict) else {}
                if _jm.get("ok") and _s_jm.get("ok"):
                    rev = dict(_s_jm)
                    rev["ok"] = True
                    rev["model"] = _jm.get("model") or rev.get("model") or ""
                    rev["prompt_type"] = "joint_review"
                    _joint_used = True
                    if isinstance(_jm.get("judge"), dict) and _jm["judge"]:
                        # 2026-12-26：每张图都拿一份联合 judge（同样是一次本地 VLM 调用，
                        # 原来非首张也调 safety_review），供多图美图分张判质量用。
                        joint_judges[_sfi] = dict(_jm["judge"])
                        if joint_judge is None:
                            joint_judge = dict(_jm["judge"])
                            joint_judge["joint"] = True
                    log(f"[safety] {group_name} 第{_sfi}张 本地VLM 联合双段复核"
                        f"（分类打分+安全四项一次调用，{_jm.get('ms') or 0}ms）")
                elif _jm.get("ok"):
                    # 2026-12-26：联合双段只回了分类、缺安全段（输出被截断/模型漏写）→
                    # 不能当「四项无命中=误判可能」，退回单张安全复核。
                    log(f"[safety] {group_name} 第{_sfi}张 联合双段缺安全段"
                        f"（{str(_s_jm.get('error') or '未返回 verdict/四项')[:40]}）→ 退回单张安全复核")
                elif _jm.get("error"):
                    log(f"[safety] {group_name} 第{_sfi}张 联合复核不可用"
                        f"（{str(_jm.get('error'))[:60]}）→ 退回落单安全复核")
            if not rev:
                rev = sc_local.safety_review(p, _cfg)
            _vok = bool(rev.get("ok"))
            _v = str(rev.get("verdict") or "")
            _vwhy = str(rev.get("why") or "").strip()
            checked += 1
            if _vok:
                vlm_checked += 1
                vlm_model = str(rev.get("model") or vlm_model)
            _new_hits, _new_sus, _decision = _safety_img_decision(
                person_hit, organ_hit, rev, _vok)
            for h in _new_hits:
                if h not in hits:
                    hits.append(h)
            for h in _new_sus:
                if h not in suspect_hits and h not in hits:
                    suspect_hits.append(h)
            layers.append({
                "img": _sfi,
                "person": {"ok": bool(pe.get("ok")), "has": person_hit,
                           "count": int(pe.get("count") or 0),
                           "area": round(float(pe.get("area") or 0), 3),
                           "model": str(pe.get("model") or ""),
                           "error": str(pe.get("error") or "")},
                "organ": {"ok": bool(og.get("ok")), "level": organ_level,
                          "score": round(float(og.get("score") or 0), 3),
                          "model": str(og.get("model") or ""),
                          "kind": str(og.get("kind") or ""),
                          "parts": og_parts, "error": str(og.get("error") or "")},
                "vlm": {"ok": _vok, "verdict": _v,
                        "closeup": bool(rev.get("closeup")),
                        "suggestive": bool(rev.get("suggestive")),
                        "minor_suspect": bool(rev.get("minor_suspect")),
                        "gore": bool(rev.get("gore")),
                        "conf": round(float(rev.get("conf") or 0), 2),
                        "why": _vwhy, "model": str(rev.get("model") or ""),
                        "prompt_type": ("joint_review" if _joint_used else "safety_review_four"),
                        "error": str(rev.get("error") or "")},
                "decision": _decision})
            _scope_txt = "、".join(rev.get("scope") or []) or "全选"
            log(f"[safety] {group_name} 第{_sfi}张 人形="
                f"{'命中' if person_hit else ('未中' if pe.get('ok') else '未知')}"
                f"（{int(pe.get('count') or 0)}人/{float(pe.get('area') or 0):.0%}，{pe.get('model') or pe.get('error') or '—'}）"
                f"｜器官={'命中' + organ_level if organ_hit else ('未中' if og.get('ok') else '未知')}"
                f"（{og.get('model') or '—'} {float(og.get('score') or 0):.0%}"
                f"{(' ' + str(og_parts[:1])) if og_parts else ''}）"
                f"｜VLM复核[四项·{_scope_txt}{'·联合' if _joint_used else ''}] "
                f"{'ok ' + _v if _vok else '未复核'} {_vwhy} → {_decision}")
            why_parts.append(f"第{_sfi}张 {_decision}" + (f"（{_vwhy}）" if _vwhy else ""))
            details.append({"img": _sfi, "hits": list(dict.fromkeys(_new_hits)),
                            "conf": float(rev.get("conf") or og.get("score") or 0),
                            "why": _vwhy or _decision, "trusted": True,
                            "organ": organ_level, "person": person_hit, "vlm": _v})
        if px_hits and vlm_checked == 0 and not hits and not suspect_hits:
            # 视觉完全不可用时的像素兜底（只进疑似，不单独定罪）
            for h in px_hits:
                if h not in suspect_hits:
                    suspect_hits.append(h)
            why_parts.append("仅像素疑点，未过视觉复核")
        force_review = bool(suspect_hits)
        # 2026-12-26：「VLM 确认性暗示/确认命中 → 隔离待人工」虽然也走 suspect_hits
        # （区别于器官/像素硬命中），但 verdict 已经是「确认」，不是「拿不准」。
        # 标出来供路由区分：确认性 → 本地已定死隔离，不交云端；疑似存疑/无法判断
        # → 才交云端带图复核（9.-3b 的低置信疑似本意）。
        confirmed_suspect = any(
            ((_ly.get("vlm") or {}).get("verdict") == "确认"
             and bool((_ly.get("vlm") or {}).get("suggestive")))
            for _ly in layers if isinstance(_ly, dict)) and ("nude" in suspect_hits)
        sf = {"risk": sc_local._safety_risk(hits), "hits": hits,
              "why": "；".join(why_parts)[:300], "model": vlm_model,
              "checked": checked, "skipped": vlm_checked == 0,
              "suspect_hits": suspect_hits, "force_review": force_review,
              "confirmed_suspect": confirmed_suspect,
              "role": ("main" if ("nude" in hits or "minor" in hits or "gore" in hits
                                  or any(h in ("nude", "minor", "gore") for h in suspect_hits))
                       else ""),
              "fictional": False, "details": details, "layers": layers,
              "prompt_type": ("joint_review" if joint_judge else "safety_review_four")}
        if hits:
            sc_bus.bump("safety_hits")
            if sf["risk"] == "high":
                sc_bus.bump("safety_high")
            log(f"[safety] {group_name} 本地复核命中 {'、'.join(hits)}"
                f"（{sf['why'] or '无说明'}）→ 风险 {sf['risk']}")
        if suspect_hits:
            sc_bus.bump("safety_hits")
            log(f"[safety] {group_name} 本地复核疑似 {'、'.join(suspect_hits)}"
                f" → 送审核群人工确认（不单独定罪）")
        # 保留旧字段供后续路由/日志兼容
        if vlm_checked == 0:
            sf["skipped"] = True

    # 7.5x-pre 图内文字脱敏（0 token）：后面的梗图检索（会把字发给搜索接口）、
    #   本地裁判、云端战报、数据库、面板全是「往外走」的口子，从这里开始只留脱敏版。
    #   本地安全闸门（7.15 敏感词/硬规则、7.34 影视截图、7.34b 商品页、7.35 鉴图）
    #   已经在上面用原文跑完；视觉描述和角色识别是刚追加进来的，也在这里一起过一遍。
    _ocr_all_raw = ocr_all
    ocr_text = scrub_pii(ocr_text, sender, nickname)
    if ocr_all:
        ocr_all = scrub_pii(ocr_all, sender, nickname)
    if recon.get("text"):
        recon = dict(recon)
        recon["text"] = scrub_pii(str(recon.get("text") or ""), sender, nickname)
        if recon.get("text_all"):
            recon["text_all"] = scrub_pii(str(recon.get("text_all") or ""), sender, nickname)
    if keywords:
        _kw2 = []
        for _k in keywords:
            _ks = scrub_pii(str(_k), sender, nickname)
            # 整个号码/昵称被换成「某群友」的 token（如「昵称：TestUser」「QQ:xxx」）
            # 留着没意义，直接丢掉
            if _ks and "某群友" not in _ks:
                _kw2.append(_ks)
        keywords = _kw2

    # 7.5x 梗图识别（可选，0 元）：本地描述 → 免费搜索 → 交回裁判再判。
    #   只把「画面描述文字」拿去搜，不发图、不走付费 API、不花 token；搜不到/超时就当没发生。
    #   触发面收窄：已有本地视觉描述（OCR 读不出字那条路），或图里文字很短（典型梗图）才补描述去搜；
    #   长文截图不搜。本地裁判没启用时不搜（搜了也没人看）。
    meme_ref = ""
    _vcfg = _cfg.get("vision") or {}
    if (images and bool(_vcfg.get("meme_search", True))
            and bool((_cfg.get("local_model") or {}).get("enabled", True))):
        try:
            import sc_meme
            _ocr_short = (ocr_text or "").strip()
            _desc = str(vl.get("text") or "")
            if _desc or anime_ref or 6 <= len(_ocr_short) < 60:
                _sm = _search_mode()
                _apis = _search_apis() if _sm in ("api", "hybrid") else []
                _mk = sc_meme.lookup(_desc, caption=(body or ""), ocr_text=_ocr_short,
                                     max_results=int(_vcfg.get("meme_search_max_results", 3) or 3),
                                     apis=_apis, role_text=anime_ref, mode=_sm)
                if _mk.get("ok"):
                    meme_ref = _mk["text"]
                    log(f"[meme] {group_name} 梗图检索「{_mk['query'][:24]}」命中 {len(_mk['hits'])} 条")
                elif _mk.get("why"):
                    log(f"[meme] {group_name} 梗图检索跳过：{_mk['why']}")
        except Exception as exc:  # noqa: BLE001
            log(f"[meme] {group_name} 梗图检索失败（忽略）：{type(exc).__name__}: {str(exc)[:80]}")

    # ================================================================ 8. 本地打分裁判
    kw_judge = sc_ocr.kw_opts(_cfg)["to_judge"]
    hint = ""
    if keywords and kw_judge:
        guesses = sc_ocr.infer_categories(keywords, body)
        # 没图的时候别把「二次元图」当疑似分类塞进去：关键词表里有
        # 动漫/插画/写真，一段纯文字讨论立刻被锚成美图，模型顺着就判了。
        if not images:
            guesses = [g for g in guesses if g not in image_only_cats()]
        hint = guesses[0] if guesses else ""
    # 本地图片分类已经给出了确定分类（趣图/内容派/二次元图…），它比关键词猜的更可靠：
    # 关键词只看到字，鉴图看到的是画面本身。
    if vt.get("category"):
        hint = vt["category"]
    # 分类清单与规则表用同一份（按有无图掐掉只属于图的分类），
    # 否则会出现「规则里有一条，候选里没有」这种两边打架的情况。
    cats_now = prompt_categories(has_images=bool(images))
    # 2026-12-26 用户：二次元美图 / 三次元美图同批多张放同一 cid 可以，但不能一刀切——
    # 好看的（能过分类门槛）和一般的（过不了门槛）不能混在一起共用同一个分。
    # 7.5 每张图的联合 judge 已经在手上：按张看分数，过线的留下、没过线的不跟车；
    # 代表分取留下里面最高那张（而不是永远拿第 1 张的评分代表整批）。
    if joint_judge and len(images) > 1 and len(joint_judges) >= 2:
        try:
            _bcat0 = sc_config.canonical_cat(str(joint_judge.get("category") or ""))
        except Exception:  # noqa: BLE001
            _bcat0 = str(joint_judge.get("category") or "")
        if _bcat0 in ("二次元美图", "三次元美图"):
            try:
                _bfloor = float(effective_floor(_bcat0))
            except Exception:  # noqa: BLE001
                _bfloor = 6.0
            _kept, _dropped, _scores = [], [], []
            for _bi, _bp in enumerate(images, 1):
                _bj = joint_judges.get(_bi) if isinstance(joint_judges.get(_bi), dict) else {}
                _bs = None
                if _bj:
                    try:
                        _bs = float(_bj.get("score"))
                    except Exception:  # noqa: BLE001
                        _bs = None
                _scores.append(f"第{_bi}张 {(_bs if _bs is not None else '—')}"
                               + (f"（{_bj.get('category') or ''}）" if _bj else ""))
                if _bs is not None and _bs + 1e-9 < _bfloor:
                    _dropped.append((_bi, _bs))
                    continue
                _kept.append((_bi, _bp, _bs, _bj))
            if _kept and _dropped:
                # 过线的排前面（最高分在前），云端默认只看前几张时也能看到最好那张
                _kept_sorted = sorted(_kept, key=lambda x: (-(x[2] if x[2] is not None else -1), x[0]))
                _newimgs = [x[1] for x in _kept_sorted]
                _keep_idx = [x[0] for x in _kept_sorted]
                _drop_idx = [x[0] for x in _dropped]
                images = _newimgs
                with db() as conn:
                    conn.execute("UPDATE raw_messages SET image_path=?, image_paths=? WHERE id=?",
                                 (images[0] if images else "", json.dumps(images, ensure_ascii=False), raw_id))
                _bestj = next((x[3] for x in _kept_sorted if isinstance(x[3], dict) and x[3]), None)
                if _bestj:
                    joint_judge = dict(_bestj)
                    joint_judge["joint"] = True
                _beauty_note = (f"同批美图分张判定（门槛 {_bfloor:g}）：保留第"
                                + "/".join(str(x) for x in _keep_idx) + "张过线，不跟车第"
                                + "/".join(str(x) for x in _drop_idx) + "张（分数：" + "，".join(_scores) + "）")
                log(f"[beauty] {group_name} {_beauty_note} → 保留 {len(images)} 张"
                    f"（最高分代表整条），未过线的不再混在同一 cid 里跟着判")
    if joint_judge:
        # 2026-12-26：7.5 联合双段复核已经拿到分类/打分（同一次本地 VLM 调用），
        # 这里直接复用——云端定稿时本地只做这一次联合预筛，不重复读图/调模型，
        # 也不会出现「安全预筛一套结论、裁判另一套结论」打架。
        local = dict(joint_judge)
        if not local.get("keywords"):
            local["keywords"] = list(keywords or [])[:5]
        if _beauty_note:
            local["comment"] = _beauty_note + ("｜" + str(local.get("comment") or "") if local.get("comment") else "")
        log(f"[judge] {group_name} 复用联合双段复核的分类/打分"
            f"（{local.get('category') or '未分类'} {float(local.get('share') or 0):.1f} 分"
            f"{('，把握 ' + format(float(local.get('conf')), '.2f')) if local.get('conf') is not None else ''}"
            f"{('，理由：' + str(local.get('why'))[:40]) if local.get('why') else ''}，"
            f"不重复调用本地模型）")
    else:
        local = sc_local.judge(body, ocr_text, keywords if kw_judge else [], hint, _cfg, recent_pool,
                               rules=cat_rules_map(cats_now), cats=cats_now, meme_ref=meme_ref)
    if local.get("prompt_type"):
        log(f"[judge] {group_name} 本地裁判提示词类型={local.get('prompt_type')}"
            f"（本地定稿=judge_full 完整口径 / 云端定稿=judge_lite 初分口径）")
    if not keywords:
        keywords = list(local.get("keywords") or [])[:sc_ocr.kw_opts(_cfg)["top"]]

    # 8.05 23 类图片分类模型已删除（2026-12-21）：不再有栏目抬分/免审直通，本地鉴图只留
    #   风格 / 人形 / 器官检测结论。vt_cloud 仍保留（器官检测「疑似」等会用到）。
    vt_cloud = False
    # 器官检测「疑似」也要上云（2026-12-13）：本地只留痕不定罪，云端看图和文字一起判。
    # 这一条不抬分、不给分类，只是把「谁来判」改成云端；没配 key 时
    # _vt_cloud_promote 会挂 _vt_no_key，证据里要写明「没人复核过」。
    if vt.get("cloud"):
        vt_cloud = True

    # 8.0 本地模型离线时，启发式只有配文可读，压根看不见画面。
    # 它给出的分类只是 guess_category 的兜底值（「见闻」），不是判断结果。
    # 这话必须写进理由：否则面板上一张二次元插画挂着「见闻」，看起来像模型判错了，
    # 实际是这一步根本没判——两条排查路径天差地别。
    # 鉴图已经给出分类时不清空：那是有画面依据的结论，比规则猜的强。
    if str(local.get("engine") or "").startswith("heuristic") and images and not vt.get("category"):
        tag = "规则初筛·分类未判（" + _local_fail_why(local, True, brief=True) + "）"
        local["comment"] = tag + (f"｜{local['comment']}" if local.get("comment") else "")
        local["category"] = ""

    # 8.1 连发聚合不再给「图文成套」加分（2026-12-14 用户要求）。
    # 以前的 pair_boost（+0.8）等于「凑齐图和文就抬分」，正是他说的
    # 「不能因为 1+1>2 就硬往这上面凑」。成套只决定「合不合成一条」，
    # 合完照样按同一把尺子判：够门槛才发，不因为凑成一套就放水。
    agg = evt.get("_agg") or {}
    if agg.get("same_series"):
        log(f"[agg] {group_name} 同条/同种/同类史 {int(agg.get('parts') or 0)} 条 → "
            f"整串只判一次（整簇共用代表分）")

    # 8.2 影视截图没有分享性 → 本地直接压到死亡线以下，连云端都不必去。
    # 放在加成之后，是因为这是个**否决**：这一帧本来就没什么可转述的，凑成一梭子也不成立，
    # 不能让聚合的分把一张过场字幕重新救回来。
    # 只有 action=low 才压分。action=ask 表示台词判不准，绝不压——宁可让模型判错一次，
    # 也不能把「其实人活着就是争口气」这种金句当成过场砍掉。
    if ss.get("hit") and ss.get("action") == "low":
        cap = float((_cfg.get("screenshot") or {}).get("low_cap", 2.5) or 2.5)
        old = float(local.get("share") or 0)
        if old > cap:
            # score 与 share 必须一起改：share 决定峰谷路由，score 才是最终分。
            # 只改一个的话，压分要么不生效，要么两条路看到不同的数。
            local["share"] = cap
            local["score"] = cap
            log(f"[screen] {group_name} 分数 {old:.1f} → {cap:.1f}（{ss['why']}）")
        local["comment"] = (ss.get("why") or "影视截图") + (
            f"｜{local['comment']}" if local.get("comment") else "")
    elif ss.get("hit") and ss.get("action") == "ask":
        # 判不准：不压分，但把这个事实记进理由。面板上能看出「这条是剧照字幕，
        # 台词拿不准所以没压」——否则以后有人看到一张剧照拿了 7 分会以为判定失守。
        local["comment"] = (ss.get("why") or "影视截图台词判不准") + (
            f"｜{local['comment']}" if local.get("comment") else "")

    # 8.3 搞笑只收「好笑的」：乐分不够就压到线以下。
    #   heuristic 的「增（信息量）」对满屏文字的图天然高：商品页 增 6.8、乐 1.7，
    #   _blend 仍给 5.9，再叠「图文成套 +0.8」就过 6.0——图片分类模型那条路只贡献了 3 条，
    #   这才是 17 条误发里的大头。2026-12-02~05 已发「搞笑」20 条里，乐 < 2 的 6 条
    #   （#403/#404/#405/#419/#420/#424）全部是商品页/购物车，0 条真梗图。
    #   只在 heuristic 给了乐分时生效：模型分支没有这个分项，不能拿 0 当「不好笑」。
    #   放在「关键词直通」之前：用户点名要的，仍然可以覆盖这一刀。
    if str(local.get("category") or "") == "搞笑":
        _funny_delight_cap(local, _cfg, group_name)

    # 关键词直通：命中就进队列（2026-12-25：keyword_score 配置已删），不再让本地裁判把它拉回去。
    # 放在聚合加成和影视压分之后，是因为这两条都是「内容形态」的判断，
    # 而关键词是「用户明确要它」——用户意图优先。
    if kw_hit:
        local = dict(local)
        local["share"] = 10.0
        local["score"] = 10.0
        local["comment"] = "关键词：" + "、".join(kw_hit[:3])

    # ================================================================ 9. 峰谷路由
    _lm = _cfg.get("local_model") or {}
    _local_decide = str(_lm.get("decide") or "local") == "local"
    _offline = str(local.get("engine") or "").startswith("heuristic")
    _has_key = bool(sc_vlmapi.primary(_cfg))
    # 「本地没判出来 + 只在谷时上云」：这时分是规则猜的，不能拿它判死——
    # 用户要的是「没本地模型就把判定全攒到谷时交云端」，不是「规则分低就直接扔」。
    # 跳过 decide() 的三档划分，只按当前时段决定「送」还是「等」。
    # 图片分类模型认出内容派/其余二次元的那几条除外：见 _all_to_cloud_mode。
    _all_to_cloud = _all_to_cloud_mode(_cfg, local, vt)
    _prov = sc_vlmapi.provider_key(_cfg)
    if _all_to_cloud:
        if sc_pricing.cloud_timing(_cfg, provider=_prov) == "defer":
            route = {"route": "defer",
                     "reason": "本地模型没答上来（分是规则猜的）：峰时只存着，谷时统一送云端"}
        else:
            route = {"route": "api",
                     "reason": "本地模型没答上来（分是规则猜的）：现在不排队，直接交云端判"}
    else:
        route = sc_pricing.decide(local.get("share", 0), _cfg, provider=_prov)
    if kw_hit:
        route = {"route": "local",
                 "reason": f"关键词命中（{'、'.join(kw_hit[:2])}），不精算、不调云端"}

    # 9.-1 纯文字的额外约束（第 2 条）
    #   uncertain：自己都判不准，就别猜着花云端的钱，让本地裁判定；
    #   copypasta：门槛比全局 api_floor 更高一档——文字没有图那种「先看一眼再说」的余地，
    #              送上去大概率只是让云端把本地结论重说一遍。
    if tflag and route["route"] == "api":
        to_opts = sc_text.opts(_cfg)
        hint_kind = sc_text.route_hint(tflag, _cfg)
        if hint_kind == "local_only":
            # 第 5 条：超过字数的长文本不一定是段子，也可能是时事资讯/小短文。
            # 判不准但「够长」或「新闻体」的，仍允许交云端分类定分（否则时事类会被
            # 只走本地悄悄埋掉）；只有短而判不准的碎片才省这次云端调用。
            _long_text = len((body or "").strip()) >= max(80, int(to_opts.get("min_chars") or 50) * 1.5)
            _news_like = False
            try:
                _news_like = sc_safety.looks_like_news((body or "") + "\n" + (ocr_text or ""))
            except Exception:  # noqa: BLE001
                pass
            _floor = float(to_opts.get("cloud_min_share") or 0)
            if (_long_text or _news_like) and float(local.get("share") or 0) >= _floor:
                route = dict(route, route="api",
                             reason=f"纯文字偏长/资讯体（{len((body or '').strip())} 字，"
                                    f"本地 {float(local.get('share') or 0):.1f} 分）→ 交云端分类定分")
            else:
                route = dict(route, route="local",
                             reason=f"纯文字判不准（{tflag['score']} 分），只走本地不花云端")
        elif tflag.get("kind") == "copypasta":
            floor = float(to_opts.get("cloud_min_share") or 0)
            if floor and float(local.get("share") or 0) < floor:
                route = dict(route, route="local",
                             reason=f"纯文字判 {float(local.get('share') or 0):.1f} "
                                    f"< 纯文字云端门槛 {floor:.1f}，只走本地")

    # 9.-2 本地模型不可用：分是启发式猜的，不该拿它决定投放。
    #   本地挂了就借云端的那把尺子（云端本来就会给分类分）；
    #   云端也没配 key 时不动，让内容带着粗分进队列，等人工或 resweep。
    #   放在 tflag 之后，是因为「纯文字判不准就省钱」是用户明确意图，优先级更高。
    force_vision = False
    if should_escalate_to_cloud(route["route"], local, kw_hit, has_images=bool(images)):
        if route["route"] != "api":
            route = dict(route, route="api",
                         reason=_local_fail_why(local, bool(images)))
        # 有图且本地视觉语言模型离线：这一次云端调用就是为了「看图」，不能被 OCR 的一行
        # 水印文字挡回去（_cloud_images 的 auto 策略本来是「OCR 有字就不传图」）。
        force_vision = bool(images)
        _n_img = int((evt.get("_agg") or {}).get("images") or 0)
        if _n_img >= 2:
            # 多图包 + 本地没秤：一个瞎猜分统一定稿就是「一刀切」，
            # 云端能按「最值得发的那一张」判，也能挑图，但得先让人知道为什么送去。
            log(f"[route] {group_name} 连发 {_n_img} 张图 + 本地 VLM 没连（分是规则猜的）"
                f" → 整包交云端按最值得发的一张判")

    # 9.-2b 图片分类模型确实认得出的那两类（内容派/其余二次元），且本地分**不是猜的**
    #   → 不必再花云端。本地 VLM 在线（score_kind=model）时，分类和分数都是当地判的，
    #   云端再看一遍只是重复；本地 VLM 没连时分数是启发式拿配文猜的，
    #   这种分不能定稿——上面 9.-2 刚把它升级成 api，这里就是不许再翻回来。
    if _vt_can_finalize(vt, local) and route["route"] == "api":
        route = {"route": "local",
                 "reason": f"图片分类模型已认定「{vt.get('category') or '二次元图'}」"
                           f"（{vt.get('why') or vt.get('action')}），本地分可信，不花云端"}
        force_vision = False

    # 9.-2c 图片分类模型判「趣图 / 短篇_单图 / 思维视野」→ 这三类本地说了不算，交云端。
    #   它们不做本地定论（8.05 里已经不给下限），所以不管峰谷怎么算，
    #   只要配了 key 就送一次；没配 key 就退回本地分，至少还能发出去。
    #   关键词命中的不在此列：上面刚把它的路由钉成 local（用户点名要的），
    #   9.-5 也让过它，这里再翻成 api 就等于自己打自己。
    _was_api = route["route"] == "api"
    route = _vt_cloud_promote(route, vt_cloud, bool(kw_hit), _cfg)
    _vt_no_key = bool(route.pop("_vt_no_key", False))
    if not _was_api and route["route"] == "api":
        force_vision = bool(images)
    if _vt_no_key:
        if vt.get("nude_hints"):
            log(f"[route] {group_name} 器官检测疑似（{vt['nude_hints'][0]}），"
                f"本该交云端连图带文字判；没配 key → 本地不定罪、也没人复核")
        else:
            log(f"[route] {group_name} 图片分类模型判「{vt.get('category') or '趣图'}」，这一类本地判不准，"
                f"本该交云端复核；没配 key → 这个分是本地单方面结论，没人推翻它")
    if vt.get("nude_hints") and kw_hit:
        # 关键词是用户点名要的，9.-5 也让过它；这里只把「没送云端」这件事留痕，
        # 免得事后看日志以为器官检测没跑。
        log(f"[route] {group_name} 器官检测疑似（{vt['nude_hints'][0]}），"
            f"但关键词命中 → 按关键词走，不送云端")

    # 9.-3 本地视觉预筛已经判死的，不要再花一次云端。
    #   裸露（nude）会把角色强制提成「主体」，而主体·色情默认进隔离区——那条路
    #   一个群都发不出去，云端判它 9 分还是 3 分，结局都是「等你看一眼」。
    #   这类图一天几十张，每张都多付一次视觉 token，纯烧钱；
    #   面板上还会显示成「云端定稿」，让用户以为本地模型没干活。
    #   放在升级云端之后：连「启发式分要不要上云」的补丁也被这条盖掉。
    #   判据不是「预筛报了 nude」而是「拿本地证据先跑一遍判定，结论已经是
    #   拦截/隔离」——省一次调用不能把「本来该隔离的」换成「本地分直接发出去」。
    if route["route"] == "api" and images:
        vd0 = _pre_verdict(local, sf, _pick_category(local.get("category") or hint),
                           body, ocr_text, len(images))
        if vd0:
            log(f"[route] {group_name} 本地证据已判「{vd0['badge']}」（{vd0['status']}），"
                f"结局不会因为云端再看一眼而改变 → 本地定稿，这次不调云端")
            route = dict(route, route="local",
                         reason=f"本地证据已判「{vd0['badge']}」，必进"
                                f"{'拦截' if vd0['status'] == 'blocked' else '隔离区'}，不花云端")

    # 9.-3b 本地 VLM 安全预筛只报了低置信疑似（2026-12-23 第 16 条）：
    #   不直接隔离；有云端就交云端带图复核，云端说没问题就走正常打分。
    #   例外（2026-12-26）：VLM 已「确认」性暗示（confirmed_suspect）时结论已定死
    #   是隔离待人工，交云端只是把隔离压成低分、白花一次 token → 不交，本地定稿。
    if sf.get("suspect_hits") and not sf.get("force_review") and route["route"] in ("local", "reject_low") and images \
            and not sf.get("confirmed_suspect"):
        try:
            _has_cloud = bool(sc_vlmapi.primary(_cfg))
        except Exception:  # noqa: BLE001
            _has_cloud = False
        if _has_cloud:
            route = dict(route, route="api",
                         reason=f"本地VLM安全预筛低置信疑似（{'、'.join(sf['suspect_hits'][:2])}）"
                                f" → 交云端带图复核，确认没问题照常判分")
            force_vision = True
            log(f"[safety] {group_name} 本地预筛低置信疑似 → 改走云端复核（不直接隔离）")
        else:
            log(f"[safety] {group_name} 本地预筛低置信疑似，但没配云端 → 只能隔离待人工")

    # 9.-4 本地已经确认是影视截图 → 按开关不送云端。
    #   「是不是剧照」是纯画面问题，本地的黑边/字幕/弹幕/播放器四条判据比云端
    #   更便宜也更稳；再送一次只是让云端把同一件事重说一遍，还多花一次视觉 token。
    #   只在「强证据够数」时生效：斜着的横图凑巧有黑边不算。
    if (route["route"] in ("api", "defer") and not vt.get("nude_hints")
            and sc_screen.no_cloud(ss, _cfg)):
        route = dict(route, route="local",
                     reason=f"本地判是影视截图（{int(ss.get('score') or 0)} 条强证据："
                            f"{'；'.join((ss.get('hits') or [])[:3])}），按开关不送云端")
        force_vision = False
        log(f"[screen] {group_name} 本地判是影视截图，按开关跳过云端精修"
            f"（{'；'.join((ss.get('hits') or [])[:3])}）")

    # 9.-5 谁来定稿（纯逻辑见 _local_decide_route，方便单测）
    route, _to_cloud = _local_decide_route(route, local, _cfg, vt_cloud=vt_cloud,
                                           kw_hit=bool(kw_hit), ss=ss)
    if _to_cloud:
        force_vision = bool(images)

    # 9.-6 只在谷时花云端：走到这里还挂着 api 的，峰时就改成「先存着」。
    #   不看分数、不看分类——该不该上云前面已经定了，这里只决定「什么时候」。
    #   覆盖 9.-2c（图片分类模型三类）、9.-5（本地拿不准）、以及本地离线那几条。
    route, _held = _only_offpeak_gate(route, _cfg)
    if _held:
        force_vision = False
        log(f"[offpeak] {group_name} 该上云，但现在是峰时 → 先存着（{route['reason'][:60]}）")

    # 9.-7 一张合并聊天记录拆成几条候选时，整组同进同退：峰时不单发其中几张。
    #   一张卡就是一条史（缺一页就不成内容），所以峰时整组都等谷时、判完有一条没过
    #   就整组进隔离（_story_sweep 收口，推审核群留人工）。
    #   搬运型连发不在这条路上：那几条互不相干，story_key 是空的，各发各的（2026-12-14）。
    _p_now = sc_pricing.info(_cfg)
    if (route["route"] in ("local", "api") and _p_now["enabled"]
            and _p_now["phase"] == "peak" and _story_multi(story_key, agg)):
        route = dict(route, route="defer",
                     reason="同一张合并记录拆成了几组：整组一起等谷时判，不先发其中几页")
        force_vision = False
        log(f"[story] {group_name} 合并记录拆组（story={story_key}）→ 整组等谷时，不发单页")

    # 9.-8 指定分类以本地 VLM 分数/理由为准（2026-12-26 用户要求：本机「二次元美图」
    #   主要参考本地 VLM 的判定与理由，因为本机 VLM 判二次元美图比云端准）。
    #   配置：local_model.trust_cats: ["二次元美图"]（默认空 = 全部照旧上云）。
    #   只在本地 VLM 真判了分（score_kind=model，有图）时生效，直接本地定稿、不送云端。
    _trust_cats = [str(x).strip() for x in ((_cfg.get("local_model") or {}).get("trust_cats") or [])
                   if str(x).strip()]
    if (_trust_cats and images and route["route"] in ("api", "defer")
            and str(local.get("score_kind") or "") == "model"):
        _lcat = str(local.get("category") or "")
        try:
            _lcat_c = sc_config.canonical_cat(_lcat)
        except Exception:  # noqa: BLE001
            _lcat_c = _lcat
        if _lcat in _trust_cats or _lcat_c in _trust_cats:
            route = dict(route, route="local",
                         reason=f"分类「{_lcat_c}」按配置以本地 VLM 判定为准"
                                f"（本地 {_score_of(local):.1f} 分，理由：{str(local.get('why') or '')[:30]}）→ 不送云端")
            log(f"[route] {group_name} #{raw_id} {route['reason']}")

    path_label = {"api": "云端精修", "local": "本地定稿", "defer": "存到谷时"}.get(route["route"], route["route"])
    # 2026-12-21 第 4 条：节省量按「这次真的没发生」算，纯估算、不冒充精确账单：
    #   · 只有不走云端（local / reject / 拦截隔离 / 链接审查拦下）才省；
    #     defer 只是延后到谷时，后面照样要调云端，不算省；
    #   · 图片省 = 本来会传给云端的张数 × 单图估算 token（传了图就不算省）；
    #   · 文本省 = 一次云端对话估算 420 token，没调云端时计入。
    saved, saved_note = estimate_token_saved(
        route=route["route"], n_images=len(images or []),
        text_called=(route["route"] in ("api", "defer")))

    # 链接审查（2026-12-21 第 6 条重构）：不再在这里提前跑。
    # 先让内容走完打分/分类/敏感判定，确认它真的过了转发门槛，再查链接；
    # 低分/分类关闭/敏感已处理的内容不会因为陌生链接被拉进审核群。
    # 黑名单/高风险仍然直接拦截；只有低风险/抓不到/没结论才转审核群。
    # 9.0 判死 / 判低分：仍落库，改门槛后 resweep 才能把它们捞回来
    if route["route"] in ("reject_low", "reject_dead"):
        rej_status = "rejected_low" if route["route"] == "reject_low" else "rejected_dead"
        cid = save_candidate(raw_id, group, category=_pick_category(local.get("category") or hint),
                             score=_score_of(local), reason=_local_reason(local),
                             roast="", local=local, keywords=keywords, ocr_text=ocr_text,
                             route=rej_status, engine=local.get("engine", ""), token_saved=saved,
                             status=rej_status, defer_reason=route["reason"])
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status=? WHERE id=?", (rej_status, raw_id))
        sc_bus.bump("rejected")
        log(f"[reject] {group_name} #{cid} {_share_brief(local)} | {route['reason']}")
        # 第 3 条：搬运型连发里没达到门槛的那一条，单独发到审核群——
        # 以前这种低分条只落库，用户只看到「一串史里好几条没转」，无从知道是漏判还是低分。
        # 合并聊天记录卡（同进同退）不走这里；只针对连发的普通消息。
        if _under_threshold_push(_cfg, agg, fwd_seg):
            try:
                _rv = _review_text(None, category=_pick_category(local.get("category") or hint),
                                   score=_score_of(local),
                                   reason=f"连发里这一条没过门槛：{route.get('reason') or ''}",
                                   group_name=group_name, group=group, nickname=nickname,
                                   title="连发·未达门槛", cid=cid, sent_at=_sent_at,
                                   layer="本地模型（初分）", rule="未达发布门槛",
                                   evidence=str(route.get("reason") or ""))
                notify_review(_rv, images, bundle=len(images) > 3, cid=cid)
            except Exception as _exc:  # noqa: BLE001
                log(f"[review] #{cid} 连发未达门槛推送失败（不影响主流程）：{_exc}")
        sc_bus.emit("score", {"id": cid, "group_name": group_name, "source_group": group,
                              "category": _pick_category(local.get("category") or hint),
                              "score": _score_of(local),
                              "share": float(local.get("share") or _score_of(local)),
                              "images": [{"rid": raw_id, "i": i}
                                         for i in range(min(len(images or []), 9))],
                              "local": local,
                              "why": local.get("why"), "keywords": _kw_list(keywords),
                              "reason": route["reason"], "status": rej_status,
                              "engine": local.get("engine"), "route": rej_status,
                              "safety": sf.get("risk") if sf.get("hits") else "",
                              "safety_hits": sf.get("hits") or [],
                              "disposition": disposition_of(rej_status, local.get("share", 0),
                                                            _pick_category(local.get("category") or hint)),
                              **_score_evt_meta(sender, nickname, _mid, body)})
        return

    # 9.1 攒到谷时
    if route["route"] == "defer":
        # 敏感内容不该排队等云端：攒下去只会多花一次 token，判完还是进隔离区。
        # 这里用手上已有的证据先判一道，能定的现在就定。
        vd_d = _verdict(_pick_category(local.get("category") or hint), local, sf, body, ocr_text,
                        n_images=len(images), engine="local")
        if vd_d["status"] in ("blocked", "quarantined") and vd_d["kind"]:
            cid = save_candidate(raw_id, group, category=_pick_category(local.get("category") or hint),
                                 score=_score_of(local),
                                 reason=vd_d["badge"], roast="", local=local, keywords=keywords,
                                 ocr_text=ocr_text, route=vd_d["status"], engine=local.get("engine", ""),
                                 token_saved=saved, status=vd_d["status"],
                                 defer_reason=_sens_reason_text(vd_d["status"], vd_d["code"], vd_d["kind"]),
                                 sensitive_kind=vd_d["kind"], safety_role=vd_d["role"],
                                 fictional=vd_d["fictional"], block_reason=vd_d["code"],
                                 story_key=story_key)
            with db() as conn:
                conn.execute("UPDATE raw_messages SET status=? WHERE id=?", (vd_d["status"], raw_id))
            sc_bus.bump("blocked" if vd_d["status"] == "blocked" else "quarantined")
            log(f"[safety] {group_name} #{cid} {vd_d['badge']}（谷时前就判了，不进云端队列）")
            # 隔离区/拦截也要进审核群：这条根本没进云端队列，不发过去就只剩本机一条记录。
            _rv = _review_text(vd_d, category=_pick_category(local.get("category") or hint),
                               score=_score_of(local), reason=_sens_reason_text(
                                   vd_d["status"], vd_d["code"], vd_d["kind"]),
                               group_name=group_name, group=group, nickname=nickname,
                               cid=cid, sent_at=_sent_at)
            _keep_imgs = images if vd_d.get("keep_image", True) else []
            if int(agg.get("parts") or 0) > 1 and not fwd_seg and _keep_imgs:
                if _notify_agg_bundle(_rv, evt, _keep_imgs, cid=cid):
                    log(f"[review] {group_name} #{cid} 连发该条（独立 cid）已推送审核群")
            elif notify_review(_rv, _keep_imgs, bundle=len(_keep_imgs) > 3,
                               fwd_text=(forward_text if fwd_seg else ""),
                               orig_text=(body if (not fwd_seg and _keep_imgs) else ""),
                               orig_segments=(segments if (not fwd_seg and _keep_imgs) else None),
                               cid=cid):
                log(f"[review] {group_name} #{cid} 已推送到审核群")
            # 拦截的条目一律连图一起删（含云端高置信纯血腥、三次元性化涉未成年）；
            # 隔离区条目（报道体/二次元/拿不准）原图留着——不然「手动发中转 / 发目标群」没内容可发。
            if not vd_d.get("keep_image", True):
                _purge_images(images)
                with db() as conn:
                    conn.execute("UPDATE raw_messages SET image_path='', image_paths='[]' WHERE id=?",
                                 (raw_id,))
                log(f"[safety] {group_name} #{cid} 已拦截 → 已删除原图"
                    + ("（涉未成年）" if vd_d["minor"] else ""))
            elif vd_d["minor"]:
                log(f"[safety] {group_name} 涉未成年 → 隔离区待人工确认（原图保留，不自动投放）")
            return
        # 先看内容能否过门槛，能过才做链接审查；低分内容直接按 defer 存着，不占审核群。
        if _cfg.get("image_link_gate", {}).get("mode", "risky") != "off":
            _dok, _dwhy = _content_passes_publish_floor(_pick_category(local.get("category") or hint),
                                                       _score_of(local))
            _gate_txt = _strip_card_text(body or "", segments)
            if _card_links_of(segments):
                log(f"[link] {group_name} 分享卡片链接按卡片处理，不走外链审查")
            _dlinks = _urls_in_text(_gate_txt + "\n" + (_ocr_all_raw or ocr_text)) if _dok else []
            if _dlinks:
                _dres = _link_gate_apply(_dlinks, body=body, ocr_text=ocr_text,
                                         ocr_all_raw=_ocr_all_raw, raw_id=raw_id, group=group,
                                         group_name=group_name, nickname=nickname,
                                         category=_pick_category(local.get("category") or hint),
                                         score=_score_of(local), local=local, keywords=keywords,
                                         saved=saved, story_key=story_key, images=images,
                                         sent_at=_sent_at)
                if _dres:
                    return
        cid = save_candidate(raw_id, group, category=_pick_category(local.get("category") or hint),
                             score=_score_of(local), reason=_local_reason(local),
                             roast="", local=local, keywords=keywords, ocr_text=ocr_text,
                             route="defer", engine=local.get("engine", ""), token_saved=saved,
                             status="deferred",
                             defer_reason=(route.get("reason") or "等谷时")[:60],
                             story_key=story_key)
        with db() as conn:
            conn.execute("UPDATE raw_messages SET status='deferred' WHERE id=?", (raw_id,))
        sc_bus.bump("deferred")
        log(f"[defer] {group_name} #{cid} {_share_brief(local)} {_kw_text(keywords)} | {route['reason']}")
        sc_bus.emit("score", {"id": cid, "group_name": group_name, "source_group": group,
                              "category": _pick_category(local.get("category") or hint),
                              "score": _score_of(local),
                              "share": float(local.get("share") or _score_of(local)),
                              "images": [{"rid": raw_id, "i": i}
                                         for i in range(min(len(images or []), 9))],
                              "local": local,
                              "why": local.get("why"), "keywords": _kw_list(keywords),
                              "reason": route["reason"], "status": "deferred",
                              "engine": local.get("engine"), "route": "defer",
                              "safety": sf.get("risk") if sf.get("hits") else "",
                              "safety_hits": sf.get("hits") or [],
                              "disposition": "等谷时精修",
                              **_score_evt_meta(sender, nickname, _mid, body)})
        return

    # 9.2 云端精修 / 本地定稿
    # 同一张图以前云端判过分类 → 这次不传图，把历史分类写进战报。
    # 重复图在群里占比很高，这一步省下来的是实打实的视觉 token。
    # 但本地已经判成截图时不复用：记忆里存的可能是上一版逻辑留下的 见闻，
    # 照它判会把错的那一档一直传下去（错一次就错到底）。
    mem = "" if ss.get("hit") else (_image_memory(images[0]) if images else "")
    if mem:
        force_vision = False
        log(f"[vision] {group_name} 同图复用历史分类「{mem}」，这次不传图")
        sc_bus.bump("vision_skipped")
    extra_brief = _extra_brief(recon, keywords, vl, agg, ss, role_text=anime_ref)
    # 2026-12-26（R3）：把正文/图内文字里的外链抽出来当提示交给云端打分——
    # 以前云端打分完全不知道内容带了链接，后面的链接审查又要为同一批链接再调一次云端复核。
    # 现在打分上下文里写明「带了哪些外链 + 该怎么看」，云端在 reason 里就会点出引流/资源包/风险；
    # 链接审查那层仍按配置兜底（本地预筛 + 可选云端复核且结果有 30 分钟缓存，同链接不重复花钱）。
    _cloud_links: list = []
    try:
        _lgt_txt = _strip_card_text(body or "", segments)
        _cloud_links = list(_urls_in_text(_lgt_txt + "\n" + (ocr_all or ocr_text)) or [])[:3]
        if not _cloud_links and _card_links_of(segments):
            _cloud_links = []      # 分享卡片自带的平台链接按卡片处理，不算外链
    except Exception:  # noqa: BLE001
        _cloud_links = []
    if _cloud_links:
        extra_brief = ("外链提示：正文/图内文字里有 " + str(len(_cloud_links)) + " 个外链（"
                       + "；".join(u[:90] for u in _cloud_links)
                       + "）。普通分享/资讯/科普链接不要因为带链接就压低分数；"
                         "若明显是引流、色情、赌博、网盘资源包类，请在 reason 里点明。\n" + extra_brief)
        log(f"[link] {group_name} 抽到 {len(_cloud_links)} 个外链 → 已作为提示写进云端打分上下文（不另加一次调用）")
    if mem:
        extra_brief += (f"\n同一张图以前云端判过：{mem}。除非这次配文明显改变了看点，"
                        f"否则按这个分类判。")
    images_for_cloud = _cloud_images(images, recon, vl.get("ok", False), bool(body), agg,
                                     force=force_vision, known=bool(mem),
                                     need_image=local.get("need_image"))
    if images and not images_for_cloud and local.get("need_image") is False:
        log(f"[vision] {group_name} 本地裁判判「文字已够、不用看图」→ 不传图，省视觉 token")
        sc_bus.bump("vision_skipped")
    elif images_for_cloud and local.get("need_image") is True:
        log(f"[vision] {group_name} 本地裁判判「看点藏在画面里」→ 传图给云端兜底")
    punch: dict = {}
    # 查真假只在云端判（本地模型没有联网能力，让它编依据比不判更坏），
    # 所以这里和 panic 一样先给一个空值，非 api 分支自然就是「没查」。
    fact: dict = {}
    if route["route"] == "api":
        result = llm_score(body, images_for_cloud,
                           extra=extra_brief,
                           group_name=group_name, has_images=bool(images))
        fact = result.get("fact") or {}
        score = int(result["score"])
        category = result["category"]
        reason = result["reason"]
        if _beauty_note:
            reason = _beauty_note + "｜" + reason
        roast = result["roast"]
        # 笑点核对：模型抄的那句要在「配文 + 图内文字」里真能找到。
        # 只记日志、只落库，不改分数和分类——第一版让它先说话。
        punch = _punch_attach(result.get("punch"), body, ocr_text)
        if punch:
            log(f"[punch] {group_name} {punch.get('type') or '未分类'} "
                f"引用{'✓' if punch.get('ok') else '✗原文里没有'}"
                f"（{punch.get('source') or '找不到'}）：{(punch.get('quote') or '无')[:40]}"
                + (f"｜{punch['why']}" if punch.get("why") else ""))
        # 9.21 云端挑图：多图时只留它点名的几张。
        #   裁的是「发出去带几张图」，不改分数；但必须赶在 _verdict / 落库之前
        #   写回 raw_messages，否则投放端读到的还是原来那一整包。
        if images_for_cloud and len(images) > 1:
            # 只裁「云端真看过的那几张」：llm_score 内部可能按 vision.max_images
            # 截过图，没上传的图不能因为不在 keep 里就丢掉（2026-12-15 6 张图只剩 2 张）。
            images = _apply_keep_images(images, result.get("seen_images") or images_for_cloud,
                                        result.get("keep"),
                                        group_name=group_name, raw_id=raw_id,
                                        agg=(agg or None), text=body)
        engine = "cloud"
        sc_bus.bump("scored_api")
        if images_for_cloud:
            sc_bus.bump("vision_calls")
        elif images:
            sc_bus.bump("vision_skipped")
        route_tag = "cloud"
    else:
        # 单尺之后本地分与云端分同义（都是「这个分类里值几分」），不再乘折扣：
        # 折扣会让本地 7 分不等于云端 7 分，两者就没法在同一个门槛下排队了。
        score = _score_of(local)
        score = max(0, min(10, score))
        category = "关键词" if kw_hit else _pick_category(local.get("category") or hint)
        reason = _local_reason(local) + ("｜" + "、".join(keywords[:3]) if keywords else "")
        # 2026-12-27：本地 VLM 的 judge 也产 roast（AI 嘴替，0 Token）；开关仍看 llm.roast_enabled
        roast = ""
        if isinstance(local, dict) and bool((_cfg.get("llm") or {}).get("roast_enabled", True)):
            roast = str(local.get("roast") or "")[:40]
        engine = "keyword" if kw_hit else local.get("engine", "")
        sc_bus.bump("scored_local")
        route_tag = "keyword" if kw_hit else "local"

    # 第 1 条（2026-12-19）：低质判定——模型 worth=false 且没有实质分享理由（新鲜不算理由）
    # → 判低质：分数压到线以下并标 rejected_low，不转发（仍落库可查；关键词直通不受影响）。
    # 2026-12-26：本地 VLM 也输出 worth / why_share——本地定稿同样吃这一刀，
    # 不再出现「本地 6 分看着能发、其实没笑点没信息量」还落成待投的情况。
    low_quality = False
    _lq_src = result if route["route"] == "api" else local
    if not kw_hit and is_low_quality(_lq_src):
        low_quality = True
        _lq_old = score
        score = min(int(score), 4)
        reason = f"低质（worth=false，无实质分享理由）{_lq_old}→{score} 分｜{reason}"
        fact = {}          # 低质不查真假：不是值得核实的见闻/知识，不留「无法判断」噪音
        log(f"[low] {group_name} worth=false 且无实质分享理由 → 低质，{_lq_old}→{score} 分"
            + ("（本地裁判判出，未花云端）" if route["route"] != "api" else ""))

    # 9.24 画面糊成一片的：先量一下清晰度（0 token）。只记着，等最终分定了再压——
    #   本地分压了没用，云端一给高分照样过线。
    blur_note = ""
    if images and not kw_hit:
        _sharp = _sharpness_of(images)
        _bmin = float((_cfg.get("vision") or {}).get("blur_min", 0.18) or 0)
        if _sharp is not None and _bmin and _sharp < _bmin:
            blur_note = f"画面模糊（清晰度 {_sharp:.2f} / 阈值 {_bmin:.2f}）"

    # 9.25 影视截图：名义钉死，过场帧分数压死。
    # 分两条路：分类错了（精致的国漫截图会被模型说成二次元图），
    # 分数漏了（本地 2.5 的压分只管住了路由，云端给 5 分照样过 见闻 的门槛）。
    # 关键词直通不掺和：用户点名要的东西，分类和分数都归他。
    cat_before = category
    ss_locked = False
    if not kw_hit:
        category, ss_locked, ss_why = _screenshot_lock(category, reason, ss)
        if category != cat_before:
            log(f"[cat] {group_name} 分类「{cat_before}」→ {category}（{ss_why}）")
            reason = f"{category}（{ss_why}）｜{reason}" if reason else f"{category}（{ss_why}）"
        old_score = score
        score, ss_capped = _screenshot_cap(ss, score)
        if ss_capped:
            # 云端分也要压：这是「这一帧没有可转述的东西」的否决，不是本地估分偏低。
            log(f"[screen] {group_name} 精修 {old_score} 分 → {score:g}（{ss.get('why')}）")
        score = int(score)
    # 9.26 美图截图壳（2026-12-26）：不搞「见 UI 就排除」——聊天/AI 对话/网页截图
    #   （输入框/气泡/状态栏/分享按钮/改图前后对比/上下拼屏）里的插画不是纯美图 → 压分 ≤4；
    #   游戏 UI/全息屏/弹幕/车窗反射/光影屏幕等作为画面构图/风格组成的一部分照常按美图评。
    #   提示词已写口径，这里兜确定性底线；本地/云端两条路都过这一刀。
    if not kw_hit and category in ("二次元美图", "三次元美图"):
        _sht = "\n".join(x for x in (body, ocr_text, _ocr_all_raw) if x)
        if score > 4 and sc_local.beauty_shell_hit(_sht):
            _sh_old = score
            score = 4
            reason = f"美图截图壳（聊天/UI 界面截图，非纯美图）{_sh_old}→{score} 分｜{reason}"
            if isinstance(local, dict):
                local["beauty_shell"] = True
            log(f"[beauty-shell] {group_name} {_sh_old}→{score}"
                f"（聊天/UI 截图壳，非纯美图；分类「{category}」）")
    if route["route"] == "api" and images_for_cloud and images:
        # 记的是「改完之后」的分类：以前记的是模型原话，一张判错的图会把
        # 见闻 写进记忆，下次同图直接按记忆判。
        _remember_image(images[0], category)

    # 9.3 名义归属：主分类够得着就用它，够不着才换副标签。
    # 这不是「哪个分类分高用哪个」——分数只有一个，是整条内容的质量；
    # 分类只提供名头和门槛。一条内容同时像两类时，它应该以那个够得着的名义发出去，
    # 而不是因为主分类门槛高一点就被整条判死。
    # 关键词命中不改名：那是用户明确指定的，优先级最高。
    tags = []
    if not kw_hit:
        tags = _clean_tags(result.get("tags") if route["route"] == "api" else local.get("tags"), category)
        # 两个「内容形态」扣分，必须放在**选名义之前**：
        # 放在后面的话，分数扣到 5.5 之后 resolve_category 会拿这个分去找
        # 门槛更低的分类（见闻 5 分线），一条宣发海报换个名字又发出去了——
        # 等于前面那一刀白砍。
        #   a) 副标签挂着「影视截图」：实测是动画开播海报/宣发物料，画面确实是
        #      作品一帧，但没有可转述的台词、也没有梗。
        #   b) 糊图：清晰度低于阈值的压到 blur_cap 以下。
        # 2026-12-23 第 18 条：用户明确「影视标签不该是扣分项」。
        # 副标签挂「影视截图」不再从分数里机械扣分——值不值得发只看内容本身
        # （有没有梗/信息量/剧情），纯过场帧的判低由提示词和截图门槛处理。
        # 原 screenshot.side_penalty 配置保留仅为兼容旧配置，已不参与计分。
        if blur_note:
            _cap = float((_cfg.get("vision") or {}).get("blur_cap", 4.5) or 0)
            if _cap and float(score) > _cap:
                _old = score
                score = int(_cap)
                reason = f"{blur_note} → 封顶 {_cap:g} 分｜{reason}"
                log(f"[blur] {group_name} {_old} → {score}（{blur_note}）")
            else:
                reason = f"{blur_note}｜{reason}"
        picked = resolve_category(category, tags, score, locked=ss_locked)
        if picked and picked != category:
            reason = (reason + f"｜以{picked}名义发").strip("｜")
            log(f"[cat] {group_name} 主分类「{category}」没过线，改以「{picked}」名义"
                f"（{score} 分，副标签 {'、'.join(tags)}）")
            category = picked

    # 性别对立硬闸：模型常因为「好笑」给 8 分，这类内容恰恰是好笑才危险——
    # 搬到群里不是整活，是引战。所以不看模型给多少，只看话术。
    # 判据在 sc_lex.pitch（强贬称/议题+攻击词/议题密集），纯本地 0 token。
    # 2026-12-26 收尾：命中后先交本地 VLM 复核语境（复用 sensitive.rule_vlm_review 总开关），
    # 判「误判可能」（转述社会新闻 / 两边观点都摆出 / 玩梗反讽 / 正常讨论）→ 不封顶；
    # 确认 / 无法判断 / 开关没开或本地 VLM 不在 → 维持词表封顶（0 token 兜底）。
    _pt = sc_lex.pitch((body or "") + "\n" + (ocr_text or ""), _cfg)
    if _pt["level"]:
        _cap = 3.0 if _pt["level"] >= 2 else 4.5
        _pitch_passthrough = False
        if score > _cap:
            _rr_pitch = _rule_vlm_review((body or "") + "\n" + (ocr_text or ""),
                                         [{"code": "性别对立"}], group_name, "性别对立")
            if _rr_pitch.get("applied") and _rr_pitch.get("downgrade"):
                # VLM 判误判可能：这是转述/讨论/玩梗，不是真在挑起对立 → 不封顶
                _pitch_passthrough = True
                log(f"[pitch] {group_name} 词表命中「性别对立」，本地 VLM 判误判可能"
                    f"（{_rr_pitch.get('context') or _rr_pitch.get('why')}）→ 不封顶")
        if not _pitch_passthrough and score > _cap:
            reason = f"{_pt['why']} → 封顶 {_cap:g} 分｜{reason}"
            score = _cap
            log(f"[pitch] {group_name} 性别对立封顶 {_cap:g} 分（{_pt['why']}）")
        keywords = list(dict.fromkeys(list(keywords or []) + list(_pt["hits"][:3])))[:8]

    # 2026-12-23 第 2 条：图片/漫画/截图单纯丑化某一性别、挑起性别对立 → 不发。
    # 文字侧 sc_lex.pitch 已经管了；这里补「模型看着画面自己说出来的」那一路：
    # 云端/本地在 reason / tags 里写明性别对立、丑化男女、地图炮 → 不管它给多少分都压到 3 分。
    _gj = result if route["route"] == "api" else local
    _gtxt = " ".join([str((_gj or {}).get("reason") or ""),
                      " ".join(str(x) for x in ((_gj or {}).get("tags") or [])),
                      str(category or "")])
    if re.search(r"性别对立|挑起性别|丑化(?:男|女|男性|女性|男女)|贬低(?:男|女|男性|女性)|性别歧视|地图炮|打拳|小仙女|龟男|普信男|捞女", _gtxt):
        if score > 3.0:
            reason = f"性别对立/丑化某一性别 → 封顶 3 分｜{reason}"
            score = 3.0
            log(f"[pitch] {group_name} 画面/理由判为性别对立（丑化性别、挑起对立）→ 封顶 3 分")
        elif score > 0:
            score = min(score, 3.0)

    # 2026-12-27：知识类「纯科普/攻略/出装配队」不转——通用做法，不靠维护关键词。
    # 判据用判定自己输出的 why_share（云端/本地模型都会给）：只有 笑点/荒诞/争议/共鸣/猎奇
    # 才算「想转给群友看」的理由，只有「信息量」是来上课不是来分享。
    # 但**不搞一刀切**（用户 03:26 指出）：分两档，给真干货留出口——
    #   · 判定自己 worth=false → 纯工具内容（攻略/教程/参数参考），硬封顶 knowledge_no_fun_cap
    #     （默认 4）。注意不能封 5：全局及格线就是 5，封 5 等于没封。
    #   · 判定自己 worth=true（它认为有真东西）→ 只扣 knowledge_no_fun_delta（默认 2.0）分、
    #     软封顶 6：9 分真干货（救命提醒/反直觉数据）→ 7→6 仍能过线；6 分普通科普 → 4 被拦。
    # 离线规则初筛没给 why_share 时不启用，避免误杀。
    _ksh = _cfg.get("share") or {}
    if (not kw_hit and category == "知识"
            and bool(_ksh.get("knowledge_need_fun", True))):
        _ws_src = result if route["route"] == "api" else local
        if isinstance(_ws_src, dict) and isinstance(_ws_src.get("why_share"), list):
            _fun_reasons = [x for x in _clean_why_share(_ws_src.get("why_share"))
                            if x in ("笑点", "荒诞", "争议", "共鸣", "猎奇")]
            _k_old = float(score)
            if not _fun_reasons:
                if _worth_false(_ws_src.get("worth")):
                    _kb_cap = float(_ksh.get("knowledge_no_fun_cap", 4) or 4)
                    if _k_old > _kb_cap:
                        score = _kb_cap
                        reason = (f"知识类没有笑点/反转/猎奇/争议且判定 worth=false"
                                  f"（纯科普/攻略/参数参考，不值得转）{_k_old:g}→{score:g} 分｜{reason}")
                        log(f"[knowledge] {group_name} 知识类无娱乐向理由且 worth=false → 封顶 {_kb_cap:g} 分"
                            f"（{_k_old:g}→{_kb_cap:g}）")
                else:
                    _kb_delta = float(_ksh.get("knowledge_no_fun_delta", 2.0) or 0)
                    _kb_new = min(_k_old - _kb_delta, 6.0)
                    if _kb_new < _k_old:
                        score = _kb_new
                        reason = (f"知识类没有笑点/反转/猎奇/争议（只有信息量）→ 扣 {_kb_delta:g} 分、封顶 6："
                                  f"{_k_old:g}→{score:g} 分｜{reason}")
                        log(f"[knowledge] {group_name} 知识类无娱乐向理由（worth=true）→ 扣 {_kb_delta:g}"
                            f"、封顶 6：{_k_old:g}→{score:g}")

    # 敏感分流：两个轴（哪一类 × 什么地位）一起看，再由 sensitive.enforcement 决定去向。
    # 一维的「色情就拒」会把大量附带内容型乐子误杀，而真正的硬货反而被埋掉。
    vd = _verdict(category, result if route["route"] == "api" else local, sf, body, ocr_text,
                  n_images=len(images),
                  engine=("cloud" if route["route"] == "api" else "local"))
    sens_status, block_code = vd["status"], vd["code"]
    if low_quality and sens_status not in ("blocked", "quarantined"):
        sens_status = "rejected_low"
    if sens_status in ("blocked", "quarantined") and vd["kind"]:
        if "器官检测" not in str(sf.get("why") or ""):
            _day_bump("sens")
    if vd["kind"]:
        badge = vd["badge"]
        _raw_rsn = str(reason or "").strip()
        reason = f"{badge}｜{reason}" if reason else badge
        # 2026-12-17 第 2 条：隔离/拦截理由要能定位触发原因。
        # 本地器官检测的具体部位提示写进理由；云端只说类别/太简略时，用本地已有证据补一句人话
        # （纯本地拼装，不要求云端多输出一个字，省 token）。
        _extra_ev = []
        _nh = vt.get("nude_hints") or []
        if _nh:
            _extra_ev.append(f"本地器官检测：{_nh[0]}")
        _sfw = str(sf.get("why") or "").strip()
        if _sfw and ("器官" in _sfw or "裸露" in _sfw) and _sfw not in reason:
            _extra_ev.append(f"本地检测：{_sfw[:90]}")
        if vd["status"] in ("blocked", "quarantined"):
            _thin = (len(_raw_rsn) <= 8 or _raw_rsn in (vd["kind"], vd.get("code", ""), ""))
            if _thin:
                _role_txt = sc_safety.ROLE_LABEL.get(vd.get("role") or "", "")
                _extra_ev.append(
                    f"本地判定{'·'.join(x for x in (_role_txt, vd['kind']) if x)}"
                    f" → {'已拦截' if vd['status'] == 'blocked' else '已隔离'}，转发需谨慎")
        for _e in _extra_ev:
            if _e and _e not in reason:
                reason = (reason + "；" + _e) if reason else _e
    elif sf.get("hits"):
        # 图里命中但文字判不出类别：把证据写进 reason，面板/隔离区/导出记录都带着，
        # 不用回头翻日志才知道它为什么被关起来
        tag = "本地预筛：" + "、".join(sf["hits"])
        reason = f"{tag}｜{reason}" if reason else tag
    if vd["status"] in ("blocked", "quarantined") and vd["kind"]:
        log(f"[safety] {group_name} {vd['badge']}"
            + (f"（{vd['why']}）" if vd.get("why") else "") + f" → {vd['status']}")
    # 查真假只对事实类内容（见闻/知识/带事实属性的政治，2026-12-23 第 4 条）：
    # 后来被改判成别的分类（如以搞笑名义发）又不再带事实属性，就把旁证丢掉，
    # 不然审核群/面板会看到「搞笑·假」，以为在说这条是谣言。
    if fact and not _fact_scope_ok(category, tags, body or "",
                                   _cfg.get("fact_check") or {})[0]:
        fact = {}
    _ev = _evidence(agg, ss, tflag, local=local,
                    route_why=_route_why(route, local, score),
                    punch=punch, fact=fact,
                    vt_no_review=(
                        (f"器官检测疑似（{vt['nude_hints'][0]}），本地按口径不定罪、"
                         f"本该交云端连图带文字复核；没配 DeepSeek key，"
                         f"所以这个 {score} 分和「疑似」都没人复核过"
                         if vt.get("nude_hints") else
                         f"图片分类模型判「{vt.get('category') or '趣图'}」，"
                         f"这一类本地判不准、本该交云端复核；没配 DeepSeek key，"
                         f"所以这个 {score} 分是本地单方面结论，没有任何一方推翻过它")
                        if _vt_no_key else ""))
    if saved_note:
        _ev["saved"] = saved_note
    # 2026-12-21 第 6 条：链接审查放在最终分数/分类/敏感判定之后。
    # 只有「不是敏感拦截/隔离/低质」且「分类开着 + 分数达到有效门槛」的内容才做链接审查；
    # 未过门槛的内容照常落库（低分/待定），不会因为陌生链接被推审核群。
    if sens_status not in ("blocked", "quarantined", "rejected_low"):
        _lg_mode = str((_cfg.get("image_link_gate") or {}).get("mode") or "risky").lower()
        if _lg_mode != "off":
            _lg_ok, _lg_why = _content_passes_publish_floor(category, score)
            _lg_txt = _strip_card_text(body or "", segments)
            _lg_links = _urls_in_text(_lg_txt + "\n" + (_ocr_all_raw or ocr_text)) if _lg_ok else []
            if _lg_ok and not _lg_links and _card_links_of(segments):
                log(f"[link] {group_name} 分享卡片链接按卡片处理，不走外链审查")
            if _lg_links:
                _lg_res = _link_gate_apply(
                    _lg_links, body=body, ocr_text=ocr_text, ocr_all_raw=_ocr_all_raw,
                    raw_id=raw_id, group=group, group_name=group_name, nickname=nickname,
                    category=category, score=score, local=local, keywords=keywords,
                    saved=saved, story_key=story_key, images=images, sent_at=_sent_at,
                    forward_text=(forward_text if fwd_seg else ""), fwd_seg=fwd_seg,
                    segments=segments)
                if _lg_res:
                    return
            elif _urls_in_text((body or "") + "\n" + (_ocr_all_raw or ocr_text)) and not _lg_ok:
                log(f"[link] {group_name} 内容未过转发门槛（{_lg_why}），跳过链接审查，不推审核群")
    # 2026-12-23 第 7 条（分发版口径）：外链资源包先照常走到判分阶段，只有「过了所属分类门槛」
    # 才不自动投放、统一转审核群做来源与合规复核（人工 /发 /丢 /看）；没过门槛则无事发生
    # （不转审核群、不提示），也不在这一步预判内容性质。
    if sens_status not in ("blocked", "quarantined", "rejected_low"):
        # 2026-12-25：pack_gate_mode 已删，统一「先过分类门槛才转审」。
        _pk_txt = ((_strip_card_text(body or "", segments) or "") + "\n"
                   + (_ocr_all_raw or ocr_text or "")).strip()
        _pk_hit = sc_lex.pack_hit(_pk_txt) if _pk_txt else {"hit": False}
        if _pk_hit.get("hit"):
            _pk_ok, _pk_why = _content_passes_publish_floor(category, score)
            if _pk_ok:
                _pk_reason = ("外链资源包（" + "、".join((_pk_hit.get("hits") or [])[:3])
                              + f"）· {category} {score} 分已过门槛 → 不自动投放，"
                                "转审核群做来源与合规复核")
                sens_status = "quarantined"
                reason = _pk_reason + "｜" + reason
                _ev["pack"] = {"hits": (_pk_hit.get("hits") or [])[:5], "why": _pk_reason}
                log(f"[pack] {group_name} {_pk_reason}")
    cid = save_candidate(raw_id, group, category=category, score=score, reason=reason, roast=roast,
                         local=local, keywords=keywords, ocr_text=ocr_text, route=route_tag,
                         engine=engine, token_saved=saved, status=sens_status, tags=tags,
                         defer_reason=_sens_reason_text(sens_status, block_code, vd["kind"]),
                         sensitive_kind=vd["kind"], safety_role=vd["role"],
                         fictional=vd["fictional"], block_reason=block_code,
                         extra=_ev, story_key=story_key)
    with db() as conn:
        conn.execute("UPDATE raw_messages SET status=? WHERE id=?", (sens_status, raw_id))
    # 拦截 / 隔离的内容同时发一份到审核群：留本机的记录人眼看不到，
    # 想让别人一起复核就只能开电脑翻面板。在这里推过去，人直接决定要不要捞。
    if sens_status in ("blocked", "quarantined"):
        _rv = _review_text(vd, category=category, score=score, reason=reason,
                           group_name=group_name, group=group, nickname=nickname,
                           title=("外链资源包 · " + category if _ev.get("pack") else ""),
                           cid=cid, sent_at=_sent_at)
        # 已拦截的条目（含云端高置信纯血腥、三次元性化涉未成年）：原图不外发、不保存，
        # 审核群只收「审核消息」通知；隔离区的条目保留原图，供人工确认。
        _keep_imgs = images if vd.get("keep_image", True) else []
        # 连发聚合里只要有一条被隔离/拦截 → 整包拼卡（全部文字+全部图）推审核群（第 2 条）。
        if int(agg.get("parts") or 0) > 1 and not fwd_seg and _keep_imgs:
            if _notify_agg_bundle(_rv, evt, _keep_imgs, cid=cid):
                log(f"[review] {group_name} #{cid} 连发该条（独立 cid）已推送审核群")
        elif notify_review(_rv, _keep_imgs, bundle=len(_keep_imgs) > 3,
                           fwd_text=(forward_text if fwd_seg else ""),
                           orig_text=(body if (not fwd_seg and _keep_imgs) else ""),
                           orig_segments=(segments if (not fwd_seg and _keep_imgs) else None),
                           cid=cid):
            log(f"[review] {group_name} #{cid} 已推送到审核群")
    # 拦截的条目一律不留原图（涉未成年确认性化 / 云端高置信纯血腥 / 硬规则……）：
    # 只留一条脱敏记录；隔离区条目（报道体/二次元涉未成年/拿不准/非性化幼态）保留原图，
    # 否则隔离区里那两个「发到中转群 / 发到目标群」按钮点下去没东西可发。
    purged = 0
    if not vd.get("keep_image", True) and images:
        purged = _purge_images(images)
        with db() as conn:
            conn.execute("UPDATE raw_messages SET image_path='', image_paths='[]' WHERE id=?",
                         (raw_id,))
        if vd["minor"]:
            log(f"[safety] {group_name} 涉未成年 → 已删除原图 {purged} 个，只留一条脱敏记录")
        else:
            log(f"[safety] {group_name} #{cid} 已拦截 → 已删除原图 {purged} 个，只留一条脱敏记录")
    if sens_status == "quarantined":
        sc_bus.bump("quarantined")
        if vd["minor"] and vd.get("keep_image", True):
            log(f"[隔离] {group_name} #{cid} {category} {score}分 → 涉未成年·待人工确认，"
                f"原图已留，不自动投放，等你在隔离区手动确认（中转/目标群）")
        else:
            log(f"[隔离] {group_name} #{cid} {category} {score}分 → 只留本机，不发任何群")
    else:
        sc_bus.bump("tokens_saved", saved)

    # 这行就是以前黑窗口里那句「6分 三次元图 coser颜值高，配文小故事有趣」的替代品：
    # 云端理由只在真调云端时才有，图内关键词则永远免费。
    detail = _kw_text(keywords) or reason[:24]
    agg_tag = ("｜" + sc_aggregate.agg_brief(agg)) if agg.get("parts", 0) > 1 else ""
    # 本地裁判那一票也要写进来：只写「云端精修·cloud」，出了「为什么上云」的问题
    # 就只能靠猜——本地是 5.0 踩门槛、还是压根没答上来（heuristic），差别很大。
    # 2026-12-27：原来这里一律回退成「无文字」，纯文字消息（本来就没图、OCR/读图都没跑）
    # 会被读成「没有文字」，很误导。按真实情况说清楚：有 OCR 数字数、有读图说本地视觉、
    # 没图但正文有字 = 纯文字、有图却没读出字 = 图内无字/未读出。
    if recon.get("ok"):
        _media_tag = 'OCR ' + str(recon.get('chars')) + '字 ' + str(recon.get('ms')) + 'ms'
    elif vl.get('ok'):
        _media_tag = '本地视觉'
    elif not images and str(body or '').strip():
        _media_tag = '纯文字（无图，未跑 OCR / 读图）'
    elif images:
        _media_tag = '图内无字/未读出'
    else:
        _media_tag = '无文字'
    log(f"[score] {group_name} {score}分 {category} {detail} | {_share_brief(local)} | "
        f"{path_label}·{engine} {_media_tag}"
        f"{agg_tag}｜{_route_why(route, local, score)}")
    sc_bus.emit("score", {"id": cid, "group_name": group_name, "source_group": group,
                          # share 必须跟 score 同值：以前这里填的是本地分，
                          # 云端条目在仪表盘上显示的分和候选卡上的分是两个数。
                          "category": category, "score": score,
                          # share 是本地初筛分（卡片上「初筛 X→Y」用）；以前这里误写 score，
                          # 导致云端改分后卡片显示成「初筛 4.0→4」、gauge/share 全乱。
                          "share": float(local.get("share") or score),
                          "images": [{"rid": raw_id, "i": i}
                                     for i in range(min(len(images or []), 9))],
                          "local": local,
                          "route_why": _route_why(route, local, score),
                          # 副标签：这条内容同时还像哪些分类。只是旁证，不影响分。
                          "tags": tags,
                          "why": (result.get("reason") if route["route"] == "api"
                                  else local.get("why")), "keywords": _kw_list(keywords),
                          # 笑点：面板上直接显示「它认为笑在哪」，不用点开原图猜
                          "punch": punch,
                          "reason": reason or roast, "roast": roast, "status": sens_status,
                          "engine": engine, "route": route_tag,
                          "safety": sf.get("risk") if sf.get("hits") else "",
                          "safety_hits": sf.get("hits") or [],
                          "sensitive_kind": vd["kind"], "safety_role": vd["role"],
                          "fictional": vd["fictional"], "block_reason": block_code,
                          "badge": vd["badge"],
                          "agg": ({"parts": agg.get("parts"), "images": agg.get("images"),
                                   "texts": agg.get("texts"), "has_text": agg.get("has_text"),
                                   "span": agg.get("span"), "why": agg.get("why"),
                                   "split": agg.get("split"), "batch": agg.get("batch")}
                                  if (agg.get("parts", 0) > 1 or agg.get("split")
                                      or agg.get("batch")) else {}),
                          "screenshot": ({"hit": ss.get("hit"), "score": ss.get("score"),
                                          "action": ss.get("action"), "why": ss.get("why"),
                                          "hits": ss.get("hits")} if ss.get("hit") else {}),
                          "text_only": ({"kind": tflag.get("kind"), "score": tflag.get("score")}
                                        if tflag else {}),
                          "disposition": disposition_of(sens_status, score, category, route_tag,
                                                        engine=engine, extra=_ev),
                          **_score_evt_meta(sender, nickname, _mid, body)})


def rescore_deferred(row) -> bool:
    """谷时补处理：把峰时攒下来的候选请云端精修一遍。"""
    try:
        text = row["content_text"] or ""
        ocr_text = row["ocr_text"] or ""
        keywords = [k for k in (row["keywords"] or "").split(",") if k]
        try:
            images = [x for x in json.loads(row["image_paths"] or "[]") if x and os.path.exists(x)]
        except Exception:  # noqa: BLE001
            images = []
        recon = {"ok": bool(ocr_text), "text": ocr_text}
        # 传图口径与实时链路共用一份：以前这里写死「有 OCR 文本就不传图」，
        # 于是只读到一行水印的图，云端也是对着文字判分类——和实时链路同样的坑。
        imgs = _cloud_images(images, recon, False, bool(text))
        result = llm_score(text, imgs, extra=_extra_brief(recon, keywords, {}),
                           has_images=bool(images))
        _lq = is_low_quality(result)
        if _lq:
            _lq_old = int(result.get("score") or 0)
            result["score"] = min(_lq_old, 4)
            log(f"[low] 谷时 #{row['id']} worth=false 且无实质分享理由 → 低质，{_lq_old}→{result['score']} 分")
        # 谷时补判同样按云端挑图裁一遍：不然同一条内容白天裁、夜里不裁，
        # 面板上「几张图」前后对不上。
        try:
            _rid = int(row["raw_message_id"] or 0) or None
        except Exception:  # noqa: BLE001
            _rid = None
        images = _apply_keep_images(images, result.get("seen_images") or imgs,
                                    result.get("keep"),
                                    group_name=str(row["source_group"] or ""), raw_id=_rid,
                                    text=text)
        # 谷时同一条链路：笑点也要核对、也要落库，否则白天判的和夜里判的
        # 在面板上长成两个样子，对不上。
        ol_punch = _punch_attach(result.get("punch"), text, ocr_text)
        if ol_punch:
            log(f"[punch] 谷时 #{row['id']} {ol_punch.get('type') or '未分类'} "
                f"引用{'✓' if ol_punch.get('ok') else '✗原文里没有'}："
                f"{(ol_punch.get('quote') or '无')[:40]}")
        saved = (min(len(images), 3) * int((_cfg.get("vision") or {}).get("token_estimate", 600) or 600)
                 if not imgs else 0)
        # 谷时补处理后同样要过一遍二维判定，否则攒着的内容会绕过隔离。
        # 名义归属也走同一套规则：主分类够不着就用副标签，跟实时链路保持一致，
        # 不然同一条内容白天被拒、谷时补处理又发得出去，面板上会对不上。
        # 影视截图这一档没有本地侦察结果（峰时只存了分，没存构图），
        # 只能按模型自己的话锁：它写了「影视截图/剧照」，就不许再改成别的名义。
        tags = _clean_tags(result.get("tags"), result["category"])
        final_cat, ss_locked, ss_why = _screenshot_lock(result["category"], result.get("reason", ""))
        if final_cat != result["category"]:
            log(f"[cat] 谷时 #{row['id']} 分类「{result['category']}」→ {final_cat}（{ss_why}）")
        final_cat = resolve_category(final_cat, tags, result["score"], locked=ss_locked)
        vd = _verdict(final_cat, result, {}, text, ocr_text, n_images=len(images),
                      engine="cloud")
        sens_status = vd["status"]
        if _lq and sens_status not in ("blocked", "quarantined"):
            sens_status = "rejected_low"
        reason = f"{vd['badge']}｜{result['reason']}" if vd["kind"] else result["reason"]
        if _lq:
            reason = f"低质（worth=false，无实质分享理由）｜{reason}"
        with db() as conn:
            # 笑点塞进已有的 extra JSON：谷时这条的 extra 是峰时写的（local/route_why），
            # 直接覆盖会把「本地说了几分」一起抹掉。
            try:
                _ev = json.loads(row["extra"] or "{}")
            except Exception:  # noqa: BLE001
                _ev = {}
            if ol_punch:
                _ev["punch"] = {"quote": ol_punch.get("quote") or "",
                                "type": ol_punch.get("type") or "",
                                "why": ol_punch.get("why") or "",
                                "ok": bool(ol_punch.get("ok")),
                                "source": ol_punch.get("source") or ""}
            # 谷时补处理的分类可能从「趣图」变成「见闻」——fact 跟着这次的结果走，
            # 不沿用峰时那份（峰时可能压根没查）。
            if (result.get("fact") or {}):
                _ev["fact"] = dict(result["fact"])
            conn.execute("UPDATE candidate_pool SET category=?,score=?,reason=?,roast=?,status=?,"
                         "route='cloud',engine='cloud',defer_reason=?,token_saved=token_saved+?,"
                         "sensitive_kind=?,safety_role=?,fictional=?,block_reason=?,tags=?,extra=? "
                         "WHERE id=?",
                         (final_cat, int(result["score"]), reason, result["roast"],
                          sens_status,
                          _sens_reason_text(sens_status, vd["code"], vd["kind"]),
                          saved, vd["kind"], vd["role"], 1 if vd["fictional"] else 0,
                          vd["code"], ",".join(tags),
                          json.dumps(_ev, ensure_ascii=False) if _ev else "", row["id"]))
            conn.execute("UPDATE raw_messages SET status=? WHERE id=?",
                         (sens_status, row["raw_message_id"]))
        if sens_status == "quarantined":
            sc_bus.bump("quarantined")
        else:
            sc_bus.bump("tokens_saved", saved)
        if sens_status in ("blocked", "quarantined"):
            # 谷时补处理出来的隔离条目同样要进审核群：这条峰时没发，谷时也没人看着，
            # 不推过去就真的没人知道了。
            gid = int(row["source_group"] or 0)
            gname = (OB.get_group_name(gid) if OB and gid else str(gid))
            _rv = _review_text(vd, category=final_cat, score=result["score"],
                               reason=reason, group_name=gname, group=gid,
                               nickname="（谷时补处理）", cid=int(row["id"]))
            if notify_review(_rv, images, cid=int(row["id"])):
                log(f"[review] 谷时 #{row['id']} 已推送到审核群")
        log(f"[谷时补处理] #{row['id']} → {result['score']}分 {final_cat} "
            f"{_kw_text(keywords) or result['reason'][:20]}"
            + (f" | {vd['badge']}" if vd["kind"] else ""))
        sc_bus.emit("score", {"id": row["id"], "category": final_cat, "tags": tags,
                              "score": result["score"], "share": result["score"],
                              "keywords": _kw_list(keywords), "reason": reason, "roast": result["roast"],
                              "punch": ol_punch,
                              "status": sens_status, "engine": "cloud+谷时", "route": "cloud",
                              "sensitive_kind": vd["kind"], "safety_role": vd["role"],
                              "block_reason": vd["code"],
                              "disposition": disposition_of(sens_status, result["score"], final_cat),
                              **_score_evt_meta(row["raw_sender_uin"], row["raw_sender_name"],
                                                row["source_msg_id"], row["content_text"])})
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"[谷时补处理] #{row['id']} 失败：{exc}")
        return False


MINOR_NEWS_DEFER = "涉未成年·待人工复核"
# 画面主体就是裸露的条目：不是「判不准」，是判准了、只是留着给你复核尺度。
# 和 MINOR_NEWS_DEFER 一样，这个字符串要能被 disposition_of 认出来。
PORN_MAIN_DEFER = "色情主体·待人工"


def _sens_reason_text(status: str, code: str = "", kind: str = "") -> str:
    """敏感条目落库时带的那句话。staged 的「待发中转」是调度器认的标记，别随手改。

    code=minor 且状态是隔离：这不是「判不准」，是涉未成年（报道体/科普打码/拿不准/非性化幼态）
    按最高优先级规则进了隔离区、不自动投放；面板上要写清「待人工确认」，否则用户只会看到一条不动的隔离条目。

    kind=色情 且状态是隔离：也不是「判不准」，是画面主体就是裸露。
    这种条目最怕混在一堆「本地隔离待处理」里被当成普通待办——
    它和「模型没判出来」是两件事，处理方式也不同（这条基本只有销毁一个选项）。
    """
    if status == "quarantined" and code == "minor":
        return MINOR_NEWS_DEFER
    if status == "quarantined" and kind == "色情":
        return PORN_MAIN_DEFER
    return {"quarantined": "本地隔离待处理", "staged": "待发中转",
            "blocked": "敏感已拦截"}.get(status, "")


def _staging_target() -> tuple:
    """
    敏感内容该发到哪：私聊自己，还是中转小群。返回 (action, params, error)。

    这里有一道硬校验：中转群人数超过 staging_group_max_members 就不发。
    中转群里多一个人，法律上就等同于对外发布 —— 这条不是"建议"，是必须。
    """
    sens = _cfg.get("sensitive") or {}
    if str(sens.get("staging_channel") or "private") == "private":
        qq = int(sens.get("self_qq") or 0)
        if not qq:
            return "", {}, "没填「私聊自己的 QQ 号」，敏感内容只能留在本机"
        return "send_private_msg", {"user_id": qq}, ""
    gid = int(_cfg.get("staging_group") or 0)
    if not gid:
        return "", {}, "没配中转群"
    if OB is None:
        return "", {}, "协议端未连接"
    try:
        d = OB.call("get_group_member_list", {"group_id": gid}, timeout=20)
        # OB.call 内部已经 return resp.get("data") 了，这里拿到的就是成员数组本身，
        # 再 .get("data") 会报「'list' object has no attribute 'get'」。
        # 少数协议端会多包一层 {"data": [...]}，两种都认。
        members = (d.get("data") if isinstance(d, dict) else d) or []
        if not isinstance(members, list):
            members = []
    except Exception as exc:  # noqa: BLE001
        return "", {}, f"查中转群成员失败：{exc}"
    limit = int(sens.get("staging_group_max_members", 2) or 2)
    if len(members) > limit:
        return "", {}, f"中转群有 {len(members)} 人，超过上限 {limit} 人，不发"
    return "send_group_msg", {"group_id": gid}, ""


def deliver_staged_sensitive(limit: int = 3) -> int:
    """
    把「敏感 + 判成附带内容/提到」的条目发到中转（私聊或小群），等你看过再决定放不放。

    以前这里只在 enforcement=staging 时才工作。但 allow 档下被判为「仅中转」的条目
    也会躺在库里永远没人投递，
    72 小时后被 staged_tick 按 drop 删掉——面板还写着「仅中转待你确认」，
    人以为在中转群等着，其实什么都没发出去。所以这里改成看「条目在不在」，
    不看档位：只要判成 staged 且有「待发中转」标记，就该送出去。
    发不出去就降级为本地隔离 —— 宁可留在本机，也不能让内容凭空消失。
    """
    enf = str((_cfg.get("sensitive") or {}).get("enforcement"))
    if enf in ("off", "quarantine"):
        # off = 用户明确要裸奔，quarantine = 一个群都不发，这两种都不该走中转
        return 0
    if OB is None:
        return 0
    with db() as conn:
        rows = conn.execute(
            "SELECT p.id, p.reason, p.sensitive_kind, p.safety_role, r.image_paths AS ips "
            "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.status='staged' AND p.defer_reason='待发中转' ORDER BY p.id ASC LIMIT ?",
            (int(limit),)).fetchall()
    if not rows:
        return 0
    action, params, err = _staging_target()
    if err:
        with db() as conn:
            ids = [int(x["id"]) for x in conn.execute(
                "SELECT id FROM candidate_pool WHERE status='staged' "
                "AND defer_reason='待发中转'").fetchall()]
            conn.execute("UPDATE candidate_pool SET status='quarantined', defer_reason=? "
                         "WHERE status='staged' AND defer_reason='待发中转'", (err[:60],))
        log(f"[staging] 中转发不出去（{err}）→ {len(ids)} 条降级为本地隔离")
        # 降级也是进隔离区，同样得让人在手机上看到（见 _notify_quarantined 注释）
        for _qid in ids:
            _notify_quarantined(_qid, note=f"中转发不出去：{err[:40]}")
        return 0
    sent = 0
    for r in rows:
        badge = sc_safety.badge(r["sensitive_kind"] or "", r["safety_role"] or "unknown", "staged")
        lines = [f"【敏感·待你确认】#{r['id']}",
                 badge or "敏感内容",
                 (r["reason"] or "")[:200],
                 "回复/面板放行后才会进目标群；不处理就一直在本机。"]
        # 图也得给：这类内容大半是纯图，只发文字你根本没法判断。
        # 能用是因为上面已经校验过「只有你（或≤2 人的中转群）」。
        pics = [p for p in _split_json_list(r["ips"]) if p and os.path.exists(p)][:2]
        msg = [{"type": "text", "text": "\n".join(lines)}]
        for p in pics:
            try:
                with open(p, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
                msg.append({"type": "image", "data": {"file": f"base64://{b64}"}})
            except Exception:  # noqa: BLE001
                continue
        try:
            OB.call(action, {**params, "message": msg}, timeout=60)
            with db() as conn:
                conn.execute("UPDATE candidate_pool SET defer_reason='已发中转·待确认' WHERE id=?",
                             (r["id"],))
            sent += 1
            time.sleep(0.4)
        except Exception as exc:  # noqa: BLE001
            with db() as conn:
                conn.execute("UPDATE candidate_pool SET status='quarantined', defer_reason=? WHERE id=?",
                             (f"发中转失败：{str(exc)[:40]}", r["id"]))
            log(f"[staging] #{r['id']} 发中转失败 → 降级隔离：{exc}")
            _notify_quarantined(r["id"], note=f"发中转失败：{str(exc)[:40]}")
    if sent:
        log(f"[staging] {sent} 条敏感内容已发到中转等你确认（{action}）")
    return sent


# 谷时补处理单轮的时间预算（秒）。云端一次请求最长 60 秒（见 llm_score 里的 timeout=60），
# 一轮 4 条最坏能把调度循环整整卡住 4 分钟——这期间新消息不收、投放不跑、中转超时不查，
# 看着就像「进了谷时反而更卡」。给单轮封个顶，超了就留到下一轮；宁可清得慢一点，
# 也不让调度停摆。正常情况下 4 条只要 6 秒左右，碰不到这个上限。
DEFER_TICK_BUDGET = 45.0


def flush_deferred(limit: int | None = None) -> int:
    """谷时（或挂太久）批量补处理挂起项。

    只补云端那一步：OCR 文本、本地分、关键词、图片路径都是峰时就算好存进去的，
    这里不重跑本地流程（图库分类一次 3–20 秒，谷时要是重跑一遍才是真的资源猛增）。
    """
    ov = _cfg.get("offpeak") or {}
    if not ov.get("enabled", True):
        return 0
    p = sc_pricing.info(_cfg)
    limit = int(limit or ov.get("defer_batch_per_tick", 4) or 4)
    with db() as conn:
        rows = conn.execute(
            "SELECT p.*, r.content_text AS content_text, r.image_paths AS image_paths, "
            "r.sender_name AS raw_sender_name, r.sender_uin AS raw_sender_uin, "
            "r.source_msg_id AS source_msg_id "
            "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.status='deferred' ORDER BY p.share DESC, p.id ASC LIMIT 60").fetchall()
    done = 0
    t0 = time.time()
    only_offpeak = sc_pricing.cloud_policy(_cfg) == "offpeak_only"
    for i, row in enumerate(rows):
        if done >= limit:
            break
        if time.time() - t0 >= DEFER_TICK_BUDGET:
            log(f"[峰谷] 本轮补处理到 {DEFER_TICK_BUDGET:.0f}s 上限，剩 {len(rows) - i} 条下一轮继续")
            break
        if p["phase"] != "offpeak":
            # offpeak_only：峰时不补处理，也不看「挂太久」那条兜底——
            # 宁可等到夜里，也不为了清仓在峰时花钱。谷时一到就全部放行。
            if only_offpeak:
                continue
            if not sc_pricing.defer_expired(row["created_at"], _cfg):
                continue
        if rescore_deferred(row):
            done += 1
    return done




# ---------------------------------------------------------------- 投放
def published_today(conn) -> int:
    """今天已经「出去」几条。staged 也算：stage_first 默认开着，
    内容进了中转群就已经占用了一次投放，只数 published 等于把上限作废。
    """
    row = conn.execute("SELECT COUNT(*) c FROM candidate_pool "
                       "WHERE status IN ('published','staged') "
                       "AND date(published_at)=date('now','localtime')").fetchone()
    return int(row["c"] if row else 0)


def source_published_today(conn, group: int) -> int:
    row = conn.execute("SELECT COUNT(*) c FROM candidate_pool "
                       "WHERE status IN ('published','staged') AND source_group=? "
                       "AND date(published_at)=date('now','localtime')",
                       (group,)).fetchone()
    return int(row["c"] if row else 0)


def credit_of(conn, group: int) -> int:
    row = conn.execute("SELECT credit_score FROM source_credit WHERE group_id=?", (group,)).fetchone()
    return int(row["credit_score"] or 0) if row else 0


# ---------------------------------------------------------------- 目标群去重
def norm_hash(text: str) -> str:
    """归一化后取 hash：忽略空白、标点、全半角差异。"""
    if not text:
        return ""
    t = text.lower()
    t = re.sub(r"[\s\u3000]+", "", t)
    t = re.sub(r"[，。！？、,.!?~～\-—_…·:：;；\"'“”‘’()（）\[\]【】]", "", t)
    return hashlib.sha1(t.encode("utf-8")).hexdigest() if t else ""



@lru_cache(maxsize=16384)
def _shingles_frozen(text: str) -> frozenset:
    """字符 3-gram 集合（缓存版：索引里同一条 preview 每轮都拿来比，别重复切）。"""
    t = re.sub(r"[\s\u3000，。！？、,.!?~～\-—_…·:：;；\"'“”‘’()（）\[\]【】]", "", str(text or ""))
    if len(t) < 3:
        return frozenset((t,)) if t else frozenset()
    return frozenset(t[i:i + 3] for i in range(len(t) - 2))


def _shingles(text: str, n: int = 3) -> set:
    """字符 n-gram 集合。用于「同一段话改了标点/加了个字」的近似查重。"""
    if n == 3:
        return set(_shingles_frozen(str(text or "")))
    t = re.sub(r"[\s\u3000，。！？、,.!?~～\-—_…·:：;；\"'“”‘’()（）\[\]【】]", "", str(text or ""))
    if len(t) < n:
        return {t} if t else set()
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def _jaccard(a, b) -> float:
    la, lb = len(a or ()), len(b or ())
    if not la or not lb:
        return 0.0
    inter = len(set(a) & set(b)) if not isinstance(a, (set, frozenset)) else len(a & b)
    return inter / (la + lb - inter)


def _jaccard_hit(a: set, b: frozenset, thr: float = 0.8) -> bool:
    """Jaccard ≥ thr 的快速判：先按长度比淘汰（≥0.8 要求两个集合大小相差不到 20%），
    避免对大部分不相关行做集合求交。"""
    la, lb = len(a), len(b)
    if not la or not lb:
        return False
    if min(la, lb) < thr * max(la, lb):
        return False
    inter = len(a & b)
    return inter / (la + lb - inter) >= thr


def _dedupe_any_settings() -> tuple:
    """非严格分类的宽松去重口径：严格分类列表 + 宽松文字相似的最小字数。
    严格分类沿用老口径（图片相似且文字相似才去重，保护漫画分镜换台词这类）；
    其他分类是「图片相似 或 文字相似」任一命中即去重。"""
    try:
        sc = _cfg.get("dedupe_strict_categories", ["二次元图"])
        if isinstance(sc, str):
            sc = [x.strip() for x in re.split(r"[,，;；\s]+", sc) if x.strip()]
        strict = {str(x).strip() for x in (sc or []) if str(x).strip()}
        tmin = max(4, int(_cfg.get("dedupe_any_text_min", 20) or 20))
    except Exception:  # noqa: BLE001
        strict, tmin = {"二次元图"}, 20
    return strict, tmin


def _dedupe_strict_mode(category="", stored_category="") -> bool:
    """这次比对走严格口径吗？新条目或历史条目任意一边属于严格分类就算严格。
    历史分类未知（旧数据 / 别人发的）按非严格处理，避免把宽松模式废掉。"""
    strict, _ = _dedupe_any_settings()
    return (str(category or "") in strict) or (str(stored_category or "") in strict)


def _text_similar_loose(a, b, min_chars=None) -> bool:
    """宽松文字相似（非严格分类 OR 用）：规范化后相等 / 3-gram Jaccard≥0.8 /
    包含度≥0.7（短文本大部分内容出现在长文本里，比如长截图里嵌着同一段推文）/
    序列相似≥0.85。两边都至少 min_chars 个有效字，短配文不参与，避免「哈哈哈」误杀。"""
    if min_chars is None:
        min_chars = _dedupe_any_settings()[1]
    na, nb = _ocr_norm_text(a), _ocr_norm_text(b)
    la, lb = len(na), len(nb)
    if la < min_chars or lb < min_chars:
        return False
    if na == nb:
        return True
    lo, hi = (la, lb) if la <= lb else (lb, la)
    if hi and lo / hi < 0.45:
        return False
    sa, sb = _shingles(na), _shingles(nb)
    if not sa or not sb:
        return False
    inter = len(sa & sb)
    if inter / (len(sa) + len(sb) - inter) >= 0.8:
        return True
    if inter / min(len(sa), len(sb)) >= 0.7:
        return True
    try:
        import difflib
        return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.85
    except Exception:  # noqa: BLE001
        return False


def target_has_dup(*a, **kw):
    """查重入口计时包装：记录最近一次索引查询耗时，供慢查询触发索引维护与面板显示。"""
    _t0 = time.time()
    try:
        return _target_has_dup_raw(*a, **kw)
    finally:
        try:
            _ms = (time.time() - _t0) * 1000.0
            with _TI_STATS_LOCK:
                _TI_STATS["last_ms"] = round(_ms, 1)
                _TI_STATS["last_at"] = time.time()
        except Exception:  # noqa: BLE001
            pass


def _target_has_dup_raw(conn, text: str, image_path: str = "", target: str = "", dh: str = "",
                   ocr: str = "", ocr_known: bool | None = None,
                   category: str = "") -> bool:
    """某个具体目标里是否已有同样内容（归一化 hash + 近似 n-gram + 图片指纹）。

    2026-12-20 分类口径（dedupe_strict_categories，默认 ["二次元图"]）：
      · 严格分类（二次元图）：图片相似（md5 相同或 16x16 dHash 汉明 ≤14）且
        图内文字相似才去重；图里没字只看图片。图不像但字像 / 图像但字不像都不去重，
        保护漫画分镜画面没变、台词变了这类。
      · 其他分类：图片相似 或 文字相似（正文 / 图内文字，宽松包含也算）任一命中即去重。
      · 纯文字消息仍按文本相似度去重，另可命中历史图内文字（同一段话被截图发过）。
    老数据（只有 8x8 dhash、没有 ocr_text）命中时退回旧的 8x8 口径。
    """
    if not _cfg.get("dedupe_target", True):
        return False
    if ocr_known is None:
        ocr_known = _ocr_enabled()
    strict_cats, tmin = _dedupe_any_settings()
    strict_new = _dedupe_strict_mode(category, "")
    fp = image_fingerprints(image_path) if (image_path and os.path.exists(image_path)) else {}
    if dh and not fp.get("dh8"):
        fp["dh8"] = dh
    if fp.get("dh16s") or fp.get("dh8"):
        q = ("SELECT dhash,dh16,dh16s,md5,ocr_text,category FROM target_index "
             "WHERE ((dhash IS NOT NULL AND dhash!='') OR (dh16 IS NOT NULL AND dh16!='') "
             "OR (dh16s IS NOT NULL AND dh16s!=''))")
        args = []
        if target:
            q += " AND target=?"
            args.append(target)
        rows = conn.execute(q, args).fetchall()
        # 严格口径（所有分类都先按老口径查一遍）：图片相似且文字相似
        if _ImgIndex(rows).hit(fp, ocr, ocr_known):
            return True
        if strict_new:
            return False
        # 非严格分类：图片相似就够（历史行本身是二次元图的不算）
        for r in rows:
            if _dedupe_strict_mode(category, _row_val(r, "category") or ""):
                continue
            if _img_fp_similar(fp, str(_row_val(r, "md5") or ""),
                               str(_row_val(r, "dh16") or ""), _row_val(r, "dh16s"),
                               str(_row_val(r, "dhash") or _row_val(r, "dh") or "")):
                return True
        # 非严格分类：文字相似也够（图片完全不同也行；正文/图内文字都参与）
        cand_texts = [t for t in (text, ocr) if len(_ocr_norm_text(t)) >= tmin]
        if cand_texts:
            lim = max(50, int(_cfg.get("dedupe_fuzzy_scan", 3000) or 3000))
            if target:
                rs2 = conn.execute(
                    "SELECT category, body_text, ocr_text, preview FROM target_index "
                    "WHERE target=? ORDER BY created_at DESC LIMIT ?", (target, lim)).fetchall()
            else:
                rs2 = conn.execute(
                    "SELECT category, body_text, ocr_text, preview FROM target_index "
                    "ORDER BY created_at DESC LIMIT ?", (lim,)).fetchall()
            for r in rs2:
                if _dedupe_strict_mode(category, _row_val(r, "category") or ""):
                    continue
                for st in (_row_val(r, "body_text"), _row_val(r, "ocr_text"),
                           _row_val(r, "preview")):
                    if not st:
                        continue
                    for ct in cand_texts:
                        if _text_similar_loose(ct, st, tmin):
                            return True
        return False
    th = norm_hash(text)
    if th:
        q, args = "SELECT 1 FROM target_index WHERE hash=?", [th]
        if target:
            q += " AND target=?"
            args.append(target)
        if conn.execute(q, args).fetchone():
            return True
        # 近似匹配：只取最近 N 条有预览的，别把整个索引扫一遍。
        # shingle 缓存 + 长度预筛（长度差超 20% 不可能 ≥0.8），1500~3000 条也很快。
        if _cfg.get("dedupe_fuzzy", True) and len(text or "") >= 12:
            base = _shingles(text)
            lim = max(50, int(_cfg.get("dedupe_fuzzy_scan", 3000) or 3000))
            q2 = ("SELECT preview FROM target_index WHERE length(preview)>=12 "
                  "ORDER BY created_at DESC LIMIT ?")
            args2 = [lim]
            if target:
                q2 = ("SELECT preview FROM target_index WHERE target=? AND length(preview)>=12 "
                      "ORDER BY created_at DESC LIMIT ?")
                args2 = [target, lim]
            for row in conn.execute(q2, args2):
                pv = row["preview"]
                if pv and _jaccard_hit(base, _shingles_frozen(pv)):
                    return True
        # 非严格分类的纯文字：也跟历史图片的图内文字比一比（同一段话被截图发过）
        if not strict_new and len(_ocr_norm_text(text)) >= tmin:
            lim = max(50, int(_cfg.get("dedupe_fuzzy_scan", 3000) or 3000))
            if target:
                rs = conn.execute(
                    "SELECT category, ocr_text FROM target_index "
                    "WHERE target=? AND ocr_text IS NOT NULL AND ocr_text!='' "
                    "ORDER BY created_at DESC LIMIT ?", (target, lim)).fetchall()
            else:
                rs = conn.execute(
                    "SELECT category, ocr_text FROM target_index "
                    "WHERE ocr_text IS NOT NULL AND ocr_text!='' "
                    "ORDER BY created_at DESC LIMIT ?", (lim,)).fetchall()
            for r in rs:
                if _dedupe_strict_mode(category, _row_val(r, "category") or ""):
                    continue
                if _text_similar_loose(text, _row_val(r, "ocr_text") or "", tmin):
                    return True
    return False

def _row_ocr_text(row) -> str | None:
    """从行里取图内 OCR 文字；None=不知道（没跑过 OCR，存 NULL，不冒充「无字」）。"""
    try:
        if hasattr(row, "keys"):
            keys = row.keys()
            if "ocr_text" in keys:
                v = row["ocr_text"]
                return None if v is None else str(v)
    except Exception:  # noqa: BLE001
        pass
    return None


def index_one(conn, text: str, image_path: str = "", msg_id: int | None = None,
              kind: str = "sent", target: str = "", ocr_text: str | None = None,
              category: str = "") -> None:
    th = norm_hash(text) or f"img:{uuid.uuid4().hex}"
    fp = image_fingerprints(image_path) if (image_path and os.path.exists(image_path)) else {}
    dh8 = fp.get("dh8", "")
    dh16 = fp.get("dh16", "")
    dh16s = json.dumps(fp.get("dh16s") or [], ensure_ascii=False) if fp.get("dh16s") else ""
    md5 = fp.get("md5", "")
    ocr_val = None
    if ocr_text is not None and _ocr_enabled():
        ocr_val = _ocr_norm_text(ocr_text)
    conn.execute("INSERT OR REPLACE INTO target_index "
                 "(hash,target,kind,preview,msg_id,dhash,created_at,dh16,dh16s,md5,ocr_text,"
                 "category,body_text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (th, target, kind, (text or "")[:60], msg_id, dh8, now_str(),
                  dh16, dh16s, md5, ocr_val, str(category or ""),
                  str(text or "").strip()[:2000] or None))


# ---------------------------------------------------------------- 去重哈希仓（第 8 条）
# 目标群发过的图片（含图内 OCR 文字）和长文字（≥ dedupe_store_text_min，默认 50 字）
# 的哈希存 dedupe_store，保留 dedupe_store_days 天（默认 7），发目标群之前先查。
# 性能：文字哈希是主键等值查；图片先查同一 dHash（主键），再走 4 段 16bit 分桶索引
# 找汉明距离 ≤5 的近似图（鸽子洞：5 位差异分布在 4 段里，至少有一段完全相同）。
# 「表情包」在采集入口就按协议元数据/尺寸被 drop_meme 过滤过，进不到这里的图都是非表情包。
def _ds_opts() -> tuple:
    try:
        enabled = bool(_cfg.get("dedupe_store_enabled", True))
        raw = _cfg.get("dedupe_store_days", 0)
        days = 0 if raw is None else max(0, int(raw))      # 0 = 永久保留（不清理、不设时间窗）
        tmin = max(1, int(_cfg.get("dedupe_store_text_min", 50) or 50))
        # 2026-12-27 去重补丁：文字去重门槛统一取「去重仓文字门槛」和「宽松去重最小字数」
        # 里更小的那个（默认 min(50, 20) = 20）。以前存仓用 50、判重却用 20 两套口径，
        # 20–49 字的整段文字根本进不了仓 → 发过一遍再换来源群发一遍照样重发；
        # 而 dedupe_any_text_min 的文案写明「正文与图内 OCR 都按它算」。
        try:
            any_min = max(4, int(_cfg.get("dedupe_any_text_min", 20) or 20))
        except Exception:  # noqa: BLE001
            any_min = 20
        tmin = max(4, min(tmin, any_min))
    except Exception:  # noqa: BLE001
        enabled, days, tmin = True, 0, 20
    return enabled, days, tmin


def _ds_bands(dh: str) -> tuple:
    return (dh[0:4], dh[4:8], dh[8:12], dh[12:16]) if len(dh or "") == 16 else ("", "", "", "")


# ---- 16x16 dHash 分桶表：永久去重仓的图片候选检索（2026-12-20）----
# 16x16 dHash = 64 个 hex（256 bit），每 4 个 hex（16 bit）一段共 16 段。
# 两张图汉明距离 ≤14 时，最多 14 段不同 → 至少 2 段完全相同；所以拿候选图的 16 段
# 去 dedupe_b16 查 band IN (...) 一定拿全所有可能命中的行，再逐行走完整判定。
def _dedupe_b16_add(conn, key: str, target: str, dh16s) -> int:
    bands = set()
    for h in (dh16s or []):
        for b in _dh16_bands(str(h)):
            bands.add(b)
    n = 0
    for b in bands:
        cur = conn.execute("INSERT OR IGNORE INTO dedupe_b16 (band, key, target) VALUES (?,?,?)",
                           (b, str(key), str(target or "")))
        n += int(cur.rowcount or 0)
    return n


def _dedupe_b16_backfill(conn) -> int:
    """把老库里没有进 dedupe_b16 的 img 行补上（只补缺口，重复启动不会重复插）。"""
    rows = conn.execute(
        "SELECT hash,target,dh16,dh16s FROM dedupe_store s WHERE kind='img' "
        "AND (COALESCE(dh16,'')!='' OR COALESCE(dh16s,'')!='') "
        "AND NOT EXISTS (SELECT 1 FROM dedupe_b16 b WHERE b.key=s.hash AND b.target=s.target)"
    ).fetchall()
    n = 0
    for r in rows:
        hs = _parse_dh16s(r["dh16s"], r["dh16"] or "")
        n += _dedupe_b16_add(conn, r["hash"], r["target"] or "", hs)
    return n


def _ds_text_hash(text: str, tmin: int) -> str:
    t = str(text or "").strip()
    return norm_hash(t) if len(t) >= tmin else ""


def _ds_ocr_hash(ocr: str) -> str:
    t = re.sub(r"\s+", "", str(ocr or ""))
    return norm_hash(t) if len(t) >= 8 else ""


def _dedupe_mix_hash(text: str, ocr_norm: str, fps: list) -> str:
    """组合内容 key：正文 hash + 图片指纹 + 图内文字一起算一个 sha1。
    主判重先用它做精确快路径；单键（图片/文字）再按下面规则细分兜底。"""
    parts = [norm_hash(text) or "", ocr_norm or ""]
    for fp in fps or []:
        parts.append(str(fp.get("dh16") or fp.get("md5") or fp.get("dh8") or ""))
    return hashlib.sha1("|".join(sorted(parts)).encode("utf-8")).hexdigest()


def dedupe_store_hit(conn, text: str = "", image_paths=None, ocr_texts=None,
                     target: str = "", ocr_known: bool | None = None,
                     category: str = "") -> str:
    """命中目标群去重仓（N 天内发过同款）→ 返回人话原因；没命中返回空串。

    2026-12-20 分类口径（dedupe_strict_categories，默认 ["二次元图"]）：
      · 严格分类（二次元图）：图里没字时图片相似 → 去重；图里有字时图片相似
        **且** 图内文字相似才去重（图不像字像 / 图像字不像都不去重）；
      · 其他分类：图片相似 或 文字相似（正文 / 图内文字，宽松包含也算）任一命中即去重；
      · 纯文字消息按文本相似度去重，另可与去重仓里的正文/图内文字宽松比对；
      · target 给了就只查这个目标群。
    """
    enabled, days, tmin = _ds_opts()
    if not enabled:
        return ""
    if ocr_known is None:
        ocr_known = _ocr_enabled()
    strict_cats, any_min = _dedupe_any_settings()
    strict_new = _dedupe_strict_mode(category, "")
    # days = 0 表示永久保留：不加 created_at 时间窗，reason 里也不说「N 天内」
    win = "此前" if days <= 0 else f" {days} 天内"
    since = "" if days <= 0 else (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    _paths = [p for p in (image_paths or []) if p]
    if _paths:
        cand_ocr = "\n".join(str(x or "") for x in (ocr_texts or []))
        fps = [image_fingerprints(p) for p in _paths if os.path.exists(p)]
        fps = [fp for fp in fps if fp.get("dh16s") or fp.get("dh8") or fp.get("md5")]
        if not fps:
            return ""
        # ① 组合内容 key 精确快路径（正文 + 图片 + 图内文字全一致）
        mh = _dedupe_mix_hash(text, _ocr_norm_text(cand_ocr) if ocr_known else "", fps)
        qm, am = "SELECT 1 FROM dedupe_store WHERE hash=?", ["m:" + mh]
        if days > 0:
            qm += " AND created_at>=?"
            am.append(since)
        if target:
            qm += " AND target=?"
            am.append(target)
        if conn.execute(qm, am).fetchone():
            return f"同款图文{win}发过"
        # ② 图片/图文细分判定
        # 2026-12-20 永久去重仓性能：不再 `WHERE kind='img' ... LIMIT 5000` 把整表捞进
        # 内存建 _ImgIndex（历史一长就 O(全表) 且只比到最旧/最新的 5000 条，老的反而漏）。
        # 改成用 dedupe_b16 桶表（16x16 dHash 每 16bit 一段、共 16 段，汉明 ≤14 必有两段
        # 相同）查候选 + md5 精确 + 老行兜底；候选数是「同桶的极少数」，与历史总量无关。
        cand_map = {}

        def _add_cand(r) -> None:
            k = (str(_row_val(r, "hash") or ""), str(_row_val(r, "target") or ""))
            if k not in cand_map:
                cand_map[k] = r

        _sel = ("SELECT hash,kind,dh,dh16,dh16s,md5,ocr_text,category,body_text,target "
                "FROM dedupe_store ")
        _bands = []
        for fp in fps:
            for h in fp.get("dh16s") or []:
                for b in _dh16_bands(str(h)):
                    if b not in _bands:
                        _bands.append(b)
        if _bands:
            qb = (_sel + "WHERE kind='img' AND hash IN (SELECT key FROM dedupe_b16 "
                  "WHERE band IN (%s)%s)"
                  % (",".join("?" * len(_bands)), " AND target=?" if target else ""))
            ab = list(_bands) + ([target] if target else [])
            if days > 0:
                qb += " AND created_at>=?"
                ab.append(since)
            if target:
                qb += " AND target=?"
                ab.append(target)
            qb += " LIMIT 3000"
            for r in conn.execute(qb, ab).fetchall():
                _add_cand(r)
        _md5s = list(dict.fromkeys(str(fp.get("md5") or "") for fp in fps if fp.get("md5")))
        if _md5s:
            qm2 = _sel + "WHERE kind='img' AND md5 IN (%s)" % ",".join("?" * len(_md5s))
            am2 = list(_md5s)
            if days > 0:
                qm2 += " AND created_at>=?"
                am2.append(since)
            if target:
                qm2 += " AND target=?"
                am2.append(target)
            qm2 += " LIMIT 500"
            for r in conn.execute(qm2, am2).fetchall():
                _add_cand(r)
        # 只有旧 8x8 dHash 的老行（没有 16x16）：数量通常很少，限额兜底即可
        ql = (_sel + "WHERE kind='img' AND (dh16 IS NULL OR dh16='') "
              "AND (dh16s IS NULL OR dh16s='')")
        al = []
        if days > 0:
            ql += " AND created_at>=?"
            al.append(since)
        if target:
            ql += " AND target=?"
            al.append(target)
        ql += " LIMIT 1000"
        for r in conn.execute(ql, al).fetchall():
            _add_cand(r)
        for rr in list(cand_map.values())[:3000]:
            for fp in fps:
                stored_known = rr["ocr_text"] is not None
                stored_cat = _row_val(rr, "category") or ""
                if _dedupe_strict_mode(category, stored_cat):
                    if _img_dup_against(fp, cand_ocr, ocr_known,
                                        rr["md5"] or "", rr["dh16"] or "", rr["dh16s"],
                                        rr["dh"] or "", rr["ocr_text"], stored_known):
                        if stored_known and _ocr_has_text(cand_ocr or "") and _ocr_has_text(rr["ocr_text"] or ""):
                            return f"图文相似（图片+图内文字）{win}发过"
                        return f"同款图片{win}发过"
                else:
                    # 非严格分类：图片相似就够，不再要求图内文字也像
                    if _img_fp_similar(fp, rr["md5"] or "", rr["dh16"] or "",
                                       rr["dh16s"], rr["dh"] or ""):
                        return f"同款图片{win}发过"
        if not strict_new:
            # ③ 非严格分类：文字相似也够（图片完全不同也行）
            cand_texts = [t for t in (text, cand_ocr) if len(_ocr_norm_text(t)) >= any_min]
            if cand_texts:
                # 精确文字 / 图内文字 hash 快路径（2026-12-27 去重补丁：t:<hash> 在
                # kind='txt' 与 kind='imgtxt' 之间是同一套归一化 hash，跨类型要互通——
                # 同一段话以前是文字直接发、这次被截成图发，或反过来，都能靠它精确命中）
                th = _ds_text_hash(text, tmin)
                oh = _ds_ocr_hash(cand_ocr) if (cand_ocr and len(_ocr_norm_text(cand_ocr)) >= any_min) else ""
                for h in dict.fromkeys(x for x in (("t:" + th) if th else "",
                                                   ("t:" + oh) if oh else "") if x):
                    qq, aa = ("SELECT kind, category, preview FROM dedupe_store WHERE hash=? "
                              "AND kind IN ('txt','imgtxt')"), [h]
                    if days > 0:
                        qq += " AND created_at>=?"
                        aa.append(since)
                    if target:
                        qq += " AND target=?"
                        aa.append(target)
                    hitr = conn.execute(qq + " LIMIT 1", aa).fetchone()
                    if hitr and not _dedupe_strict_mode(category, _row_val(hitr, "category") or ""):
                        _lbl_t = ("同款图内文字" if str(_row_val(hitr, "kind") or "") == "imgtxt"
                                  else "同款文字")
                        return (f"{_lbl_t}{win}发过（{str(_row_val(hitr, 'preview') or '')[:18]}…）")
                # 宽松模糊比对：候选正文/图内文字 vs 去重仓里的图内文字、完整正文。
                # 永久仓不能全表捞进 Python 比：按 created_at 倒序只比最近 3000 条
                # （走 (target, created_at) 索引），耗时恒定；精确相同的走上面的 hash 快路径。
                q2 = ("SELECT category, ocr_text, body_text FROM dedupe_store "
                      "WHERE (kind='img' OR body_text IS NOT NULL)")
                a2 = []
                if days > 0:
                    q2 += " AND created_at>=?"
                    a2.append(since)
                if target:
                    q2 += " AND target=?"
                    a2.append(target)
                q2 += " ORDER BY created_at DESC LIMIT 3000"
                for rr in conn.execute(q2, a2).fetchall():
                    if _dedupe_strict_mode(category, _row_val(rr, "category") or ""):
                        continue
                    for st in (_row_val(rr, "ocr_text"), _row_val(rr, "body_text")):
                        if not st:
                            continue
                        for ct in cand_texts:
                            if _text_similar_loose(ct, st, any_min):
                                return f"图文任一相似（正文/图内文字相近）{win}发过"
        return ""
    # 纯文字消息：按文本相似度正常去重
    th = _ds_text_hash(text, tmin)
    if th:
        q, args = "SELECT preview FROM dedupe_store WHERE hash=?", ["t:" + th]
        if days > 0:
            q += " AND created_at>=?"
            args.append(since)
        if target:
            q += " AND target=?"
            args.append(target)
        r = conn.execute(q, args).fetchone()
        if r:
            return f"同款文字{win}发过（{str(r['preview'] or '')[:18]}…）"
    if not strict_new and len(_ocr_norm_text(text)) >= any_min:
        q2 = ("SELECT category, ocr_text, body_text FROM dedupe_store "
              "WHERE kind IN ('img','mix','txt')")
        a2 = []
        if days > 0:
            q2 += " AND created_at>=?"
            a2.append(since)
        if target:
            q2 += " AND target=?"
            a2.append(target)
        q2 += " ORDER BY created_at DESC LIMIT 3000"
        for rr in conn.execute(q2, a2).fetchall():
            if _dedupe_strict_mode(category, _row_val(rr, "category") or ""):
                continue
            for st in (_row_val(rr, "ocr_text"), _row_val(rr, "body_text")):
                if st and _text_similar_loose(text, st, any_min):
                    return f"同款文字（相近）{win}发过"
    return ""

def _dedupe_targets_for_row(conn, row, targets: list) -> tuple:
    """按目标逐个查重（target_index 实时/历史索引 + 去重仓）。

    2026-12-19 第 2 条：交叉采集后所有投放出口（自动投放、中转放行、审核群 /发、
    panel 直发、本地拼卡兜底）都必须走同一个查重口径，否则会出现「自动投放会去重、
    手动放行却把修仙群的图又搬回修仙群」的时灵时不灵。
    返回 (还能发的目标列表, 跳过原因列表)。
    """
    keys = row.keys() if hasattr(row, "keys") else []
    text = (row["content_text"] if "content_text" in keys else "") or ""
    first = (row["image_path"] if "image_path" in keys else "") or ""
    try:
        paths = [x for x in json.loads((row["image_paths"] if "image_paths" in keys else "") or "[]") if x]
    except Exception:  # noqa: BLE001
        paths = []
    if not paths and first:
        paths = [first]
    if not first and paths:
        first = paths[0]
    dh = dhash(first) if (first and os.path.exists(first)) else ""
    try:
        ocr = (row["ocr_text"] if "ocr_text" in keys else "") or ""
    except Exception:  # noqa: BLE001
        ocr = ""
    okd = _ocr_enabled()
    try:
        cat = (row["category"] if "category" in keys else "") or ""
    except Exception:  # noqa: BLE001
        cat = ""
    todo, why = [], []
    for t in targets:
        lbl = f"{t.get('kind') or 'group'}:{t.get('id')}"
        if target_has_dup(conn, text, first, lbl, dh, ocr=ocr, ocr_known=okd, category=cat):
            why.append(f"{lbl} 历史里已有同款")
            continue
        ds = dedupe_store_hit(conn, text, paths, [ocr], target=lbl, ocr_known=okd, category=cat)
        if ds:
            why.append(f"{lbl} 去重仓：{ds}")
            continue
        todo.append(t)
    return todo, why


def dedupe_store_add(conn, text: str = "", image_paths=None, ocr_texts=None,
                     target: str = "", ocr_known: bool | None = None,
                     category: str = "") -> int:
    """Append hashes of one published item into dedupe_store. Returns row count.

    2026-12-20: image rows store md5 + 16x16 dHash (white/black bg for alpha) +
    OCR text; a kind='mix' combined key is stored too. ocr_text NULL = unknown.
    """
    enabled, days, tmin = _ds_opts()
    if not enabled:
        return 0
    if ocr_known is None:
        ocr_known = _ocr_enabled()
    now = now_str()
    cat = str(category or "")
    body = str(text or "").strip()[:2000] or None
    rows = []
    th = _ds_text_hash(text, tmin)
    if th:
        rows.append(("t:" + th, "txt", "", "", "", "", "", "", "", "", None,
                     target, str(text).strip()[:60], now, cat, body))
    for ocr in (ocr_texts or []):
        oh = _ds_ocr_hash(ocr)
        if oh:
            rows.append(("t:" + oh, "imgtxt", "", "", "", "", "", "", "", "", None,
                         target, str(ocr).strip()[:60], now, cat, None))
    stored_ocr = _ocr_norm_text(" ".join(str(x or "") for x in (ocr_texts or []))) if ocr_known else None
    fp_list = []
    for p in (image_paths or []):
        if not p or not os.path.exists(p):
            continue
        fp = image_fingerprints(p)
        if not (fp.get("dh16s") or fp.get("dh8")):
            continue
        fp_list.append(fp)
        dh = fp.get("dh8") or ""
        b = _ds_bands(dh)
        key = "i:" + (fp.get("dh16") or dh)
        rows.append((key, "img", dh, b[0], b[1], b[2], b[3],
                     fp.get("md5") or "", fp.get("dh16") or "",
                     json.dumps(fp.get("dh16s") or [], ensure_ascii=False) if fp.get("dh16s") else "",
                     stored_ocr, target, os.path.basename(p)[:60], now, cat, body))
        # 同步写 16x16 分桶表（永久去重仓靠它做 O(候选数) 的图片查重）
        try:
            _hs = _parse_dh16s(fp.get("dh16s"), fp.get("dh16") or "")
            if _hs:
                _dedupe_b16_add(conn, key, target, _hs)
        except Exception as exc:  # noqa: BLE001
            log(f"[dedupe] 写 16x16 分桶失败（不影响写入去重仓）：{exc}")
    if fp_list:
        mix = _dedupe_mix_hash(text, stored_ocr or "", fp_list)
        rows.append(("m:" + mix, "mix", "", "", "", "", "", "", "", "", stored_ocr,
                     target, str(text).strip()[:60], now, cat, body))
    for r in rows:
        conn.execute("INSERT OR REPLACE INTO dedupe_store "
                     "(hash,kind,dh,b0,b1,b2,b3,md5,dh16,dh16s,ocr_text,target,preview,created_at,"
                     "category,body_text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", r)
    return len(rows)


def dedupe_store_remember_cid(conn, cid, target: str = "") -> None:
    """Record a candidate by id into dedupe_store before local images are removed."""
    try:
        r = conn.execute(
            "SELECT p.ocr_text AS ocr, p.category AS cat, r.content_text AS ct, r.image_paths AS ip, "
            "r.image_path AS i1 FROM candidate_pool p "
            "LEFT JOIN raw_messages r ON r.id = p.raw_message_id WHERE p.id=?",
            (int(cid),)).fetchone()
        if not r:
            return
        paths = _split_json_list(r["ip"])
        if not paths and r["i1"]:
            paths = [r["i1"]]
        dedupe_store_add(conn, r["ct"] or "", paths, [r["ocr"] or ""],
                         target=target, ocr_known=_ocr_enabled(),
                         category=(r["cat"] or ""))
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] dedupe_store record failed #{cid}: {exc}")


_HANDLED_TARGET = "__handled__"   # 「已处理内容」仓的特殊 target，与目标群去重语义隔离


def _remember_handled(cid: int) -> None:
    """把一条「已隔离/拦截/销毁」的内容写进 dedupe_store（target=__handled__，跨群）。

    目的：同一条段子/图从不同来源群先后进来时，第一次已隔离处理，第二次 OCR 后
    就能 0 token 识别「这条处理过了」，不再重复进审核群、不再花一次模型 token。
    只记文字（正文 + 图内文字）指纹，不记图片 dHash——文字截图换配图也算同一条段子。
    完整规范化文字存 body_text（供 handled_hit 宽松比对），hash 存 t:<norm_hash>。
    失败只记日志，绝不影响主流程。
    """
    try:
        with db() as conn:
            r = conn.execute(
                "SELECT p.ocr_text AS ocr, r.content_text AS ct FROM candidate_pool p "
                "LEFT JOIN raw_messages r ON r.id = p.raw_message_id WHERE p.id=?",
                (int(cid),)).fetchone()
            if not r:
                return
            now = now_str()
            for src in (r["ct"] or "", r["ocr"] or ""):
                norm = _ocr_norm_text(src)
                if len(norm) < 8:
                    continue
                h = norm_hash(norm)
                conn.execute(
                    "INSERT OR REPLACE INTO dedupe_store "
                    "(hash,kind,dh,b0,b1,b2,b3,md5,dh16,dh16s,ocr_text,target,preview,created_at,"
                    "category,body_text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("t:" + h, "txt", "", "", "", "", "", "", "", "", None,
                     _HANDLED_TARGET, norm[:60], now, "", norm))
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 写已处理内容仓失败 #{cid}（忽略）：{exc}")


def handled_hit(text: str = "", ocr_text: str = "") -> bool:
    """OCR 后 0 token 查「这条内容是不是已经隔离/拦截处理过」。命中返回 True。

    与 dedupe_store_hit 不同：它面向「发布去重」（依赖图片/正文），这里是「已处理
    内容」记忆，直接对 __handled__ 仓里的图内文字/正文做宽松文字相似比对，
    文字截图换配图、OCR 带无关前缀（VPN/时间戳等）也能命中。纯本地 DB，0 token。
    2026-12-27：先走精确 hash 快路径（8 字以上完全相同直接命中——以前模糊比对要求
    两边都 ≥ max(8, any_text_min=20) 字，8–19 字的已处理短内容写得进仓却永远查不到）。
    """
    try:
        cand = [t for t in (text or "", ocr_text or "") if _ocr_norm_text(t)]
        if not cand:
            return False
        any_min = _dedupe_any_settings()[1]
        hs = []
        for t in cand:
            ts = str(t or "").strip()
            if len(_ocr_norm_text(ts)) >= 8:
                h = norm_hash(ts)
                if h:
                    hs.append("t:" + h)
        with db() as conn:
            for h in dict.fromkeys(hs):
                if conn.execute("SELECT 1 FROM dedupe_store WHERE target=? AND hash=? LIMIT 1",
                                (_HANDLED_TARGET, h)).fetchone():
                    return True
            rows = conn.execute(
                "SELECT ocr_text, body_text FROM dedupe_store WHERE target=? "
                "ORDER BY created_at DESC LIMIT 2000", (_HANDLED_TARGET,)).fetchall()
        for r in rows:
            for st in (r["ocr_text"], r["body_text"]):
                if not st:
                    continue
                for ct in cand:
                    if _text_similar_loose(ct, st, min_chars=max(8, any_min)):
                        return True
        return False
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 查已处理内容仓失败（忽略）：{exc}")
        return False


def dedupe_store_cleanup(conn) -> int:
    """清掉超过 dedupe_store_days 天的哈希。days=0（永久保留）时什么都不删。"""
    enabled, days, _t = _ds_opts()
    if not enabled or days <= 0:
        return 0
    try:
        since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        # 顺手清掉过期图片行在 dedupe_b16 的分桶记录，别让桶表留孤儿
        try:
            for r in conn.execute(
                    "SELECT hash,target FROM dedupe_store WHERE kind='img' AND created_at<?",
                    (since,)).fetchall():
                conn.execute("DELETE FROM dedupe_b16 WHERE key=? AND target=?",
                             (r["hash"], r["target"] or ""))
        except Exception as exc:  # noqa: BLE001
            log(f"[dedupe] 清理 16x16 分桶失败（不影响清理去重仓）：{exc}")
        cur = conn.execute("DELETE FROM dedupe_store WHERE created_at<?", (since,))
        return int(cur.rowcount or 0)
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 清理去重仓失败: {exc}")
        return 0


# ---------------------------------------------------------------- 待投去重（2026-12-27 去重补丁）
# 以前的漏洞：dedupe_store 只在「发布时」写，两条几乎一样的文字同时待在待投池里时
# 彼此不认识（用户实测 #2168/#2169 同时待投、都是 8 分）；seen_messages 又只认正文
# hash 完全相等，改个词就放行。现在：候选一落库（pending/deferred）就写 pending_fp
# 指纹；新候选落库时跟仍在「待投 / 等谷时 / 待发中转」的候选互查一遍，命中就标
# dup_pending（不再推审核 / 不再重发）。状态判定靠 JOIN candidate_pool，发布/隔离/
# 撤回后旧行自动失效，每日清理顺带删掉。
#   · 严格分类（dedupe_strict_categories，默认二次元图）：图片相似且图内文字闸门通过才算；
#     图不像字像 / 图像字不像（漫画分镜换台词）都不算重复，保护创作变体；
#   · 非严格分类：图片相似 或 文字相似（正文 / 图内文字互通）任一命中即算；
#   · 相似度落在灰区（Jaccard/序列相似 0.62~判定线之间）：不拦，只记 extra.dup_gray + 日志。
_PENDING_STATUSES = ("pending", "deferred", "staged")


def _pending_rows(conn, days: int = 0, limit: int = 800, exclude_cid: int = 0) -> list:
    q = ("SELECT id AS cid, status, category, created_at FROM candidate_pool "
         "WHERE status IN ('pending','deferred','staged')")
    args = []
    if days and int(days) > 0:
        q += " AND created_at>=?"
        args.append((datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S"))
    if exclude_cid:
        q += " AND id<>?"
        args.append(int(exclude_cid))
    q += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    try:
        return conn.execute(q, args).fetchall()
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 查待投列表失败（忽略）：{exc}")
        return []


def _text_sim_score(a, b, min_chars: int = 0) -> float:
    """两段文字的相似度打分（只用来记灰区，不参与拦截判定）：
    归一化后相等 = 1.0；否则取 3-gram Jaccard 与序列相似里更大的那个；太短 / 长度差
    过大直接 0。真正「算不算重复」仍走 _text_similar_loose（同一套阈值）。"""
    na, nb = _ocr_norm_text(a), _ocr_norm_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    lo, hi = (len(na), len(nb)) if len(na) <= len(nb) else (len(nb), len(na))
    if min_chars and lo < int(min_chars):
        return 0.0
    if hi and lo / hi < 0.45:
        return 0.0
    sa, sb = _shingles(na), _shingles(nb)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    jac = inter / (len(sa) + len(sb) - inter)
    seq = 0.0
    try:
        import difflib
        seq = difflib.SequenceMatcher(None, na, nb).ratio()
    except Exception:  # noqa: BLE001
        pass
    return max(jac, seq)


def _pending_fp_write(conn, cid: int, text: str = "", ocr_texts=None, image_paths=None,
                      category: str = "", ocr_known: bool | None = None) -> int:
    """候选落库即写指纹（正文 / 图内文字 hash + 图片指纹），供待投互查与入库快筛用。
    先删该 cid 旧行再写，重复调用不会堆垃圾。失败只记日志，不影响落库。"""
    try:
        if not cid:
            return 0
        cid = int(cid)
        conn.execute("DELETE FROM pending_fp WHERE cid=?", (cid,))
        if ocr_known is None:
            ocr_known = _ocr_enabled()
        now = now_str()
        cat = str(category or "")
        n = 0
        seen = set()
        for src in [text] + list(ocr_texts or []):
            raw = str(src or "").strip()
            if not raw:
                continue
            h = norm_hash(raw)
            if not h or h in seen:
                continue
            seen.add(h)
            cur = conn.execute(
                "INSERT OR REPLACE INTO pending_fp (cid,kind,h,text,created_at,category) "
                "VALUES (?,?,?,?,?,?)", (cid, "txt", h, raw[:2000], now, cat))
            n += int(cur.rowcount or 0)
        _ocr_all = " ".join(str(x or "") for x in (ocr_texts or []))
        ocr_norm = _ocr_norm_text(_ocr_all) if ocr_known else None
        seen_img = set()
        for p in (image_paths or []):
            if not p or not os.path.exists(p):
                continue
            fp = image_fingerprints(p)
            if not (fp.get("dh16s") or fp.get("dh8") or fp.get("md5")):
                continue
            h = str(fp.get("md5") or fp.get("dh16") or fp.get("dh8") or "")
            if not h or h in seen_img:
                continue
            seen_img.add(h)
            cur = conn.execute(
                "INSERT OR REPLACE INTO pending_fp (cid,kind,h,md5,dh16,dh16s,dh8,ocr_norm,"
                "created_at,category) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (cid, "img", h, fp.get("md5") or "", fp.get("dh16") or "",
                 json.dumps(fp.get("dh16s") or [], ensure_ascii=False) if fp.get("dh16s") else "",
                 fp.get("dh8") or "", ocr_norm, now, cat))
            n += int(cur.rowcount or 0)
        return n
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 写待投指纹失败 #{cid}（忽略）：{exc}")
        return 0


def pending_dup_hit(conn, text: str = "", ocr_text: str = "", image_paths=None,
                    category: str = "", ocr_known: bool | None = None,
                    exclude_cid: int = 0) -> dict:
    """在库「待投 / 等谷时 / 待发中转」候选之间互查同款（2026-12-27 去重补丁）。

    返回 {}（没命中）；命中返回 {"cid": 旧候选 id, "why": 原因, "sim": 分数}；
    只落在灰区返回 {"gray": True, "cid", "why", "sim"}（调用方只记标记，不拦）。
    口径沿用 dedupe_strict_categories：严格分类看「同图（含图内文字闸门）」；非严格分类
    图片相似 或 文字相似（正文 / 图内文字互通）任一命中。沿用 dedupe_target 总开关。
    """
    try:
        if not _cfg.get("dedupe_target", True):
            return {}
        if ocr_known is None:
            ocr_known = _ocr_enabled()
        _strict_cats, any_min = _dedupe_any_settings()
        _en, days, _tmin = _ds_opts()
        rows = _pending_rows(conn, days, 800, exclude_cid=exclude_cid)
        if not rows:
            return {}
        cand_norms = [n for n in (_ocr_norm_text(text), _ocr_norm_text(ocr_text)) if n]
        cand_hs = {norm_hash(str(t).strip()) for t in (text, ocr_text)
                   if t and len(str(t).strip()) >= 4}
        cand_hs.discard("")
        cand_fps = []
        for p in (image_paths or []):
            if p and os.path.exists(p):
                fp = image_fingerprints(p)
                if fp.get("dh16s") or fp.get("dh8") or fp.get("md5"):
                    cand_fps.append(fp)
        if not cand_norms and not cand_hs and not cand_fps:
            return {}
        cand_ocr_known = bool(ocr_known)
        cand_ocr_norm = _ocr_norm_text(ocr_text)
        cids = [int(r["cid"]) for r in rows]
        cat_of = {}
        for r in rows:
            try:
                cat_of[int(r["cid"])] = r["category"] or ""
            except Exception:  # noqa: BLE001
                cat_of[int(r["cid"])] = ""
        by_cid: dict = {}
        qmarks = ",".join("?" * len(cids))
        for fr in conn.execute(
                "SELECT cid,kind,h,text,md5,dh16,dh16s,dh8,ocr_norm FROM pending_fp "
                "WHERE cid IN (%s)" % qmarks, cids).fetchall():
            by_cid.setdefault(int(fr["cid"]), []).append(fr)
        gray = None
        for cid in cids:              # 新 → 旧：先跟最近的那条比
            prs = by_cid.get(cid)
            if not prs:
                continue
            strict = _dedupe_strict_mode(category, cat_of.get(cid) or "")
            img_sim = False
            img_dup = False
            if cand_fps:
                for fr in prs:
                    if fr["kind"] != "img":
                        continue
                    _known = fr["ocr_norm"] is not None
                    for fp in cand_fps:
                        if not img_sim and _img_fp_similar(
                                fp, fr["md5"] or "", fr["dh16"] or "", fr["dh16s"], fr["dh8"] or ""):
                            img_sim = True
                        if _img_dup_against(fp, cand_ocr_norm, cand_ocr_known,
                                            fr["md5"] or "", fr["dh16"] or "", fr["dh16s"],
                                            fr["dh8"] or "", fr["ocr_norm"], _known):
                            img_dup = True
                            break
                    if img_dup:
                        break
            if strict:
                # 严格分类：只认同图（_img_dup_against 已含「图内文字闸门」：
                # 图里有字时必须图像且字也像，换台词漫画不会被误杀）
                if img_dup:
                    return {"cid": cid, "why": "同款图片（严格分类·图+字都像）", "sim": 1.0}
                continue
            txt_hit, txt_sim = False, 0.0
            for fr in prs:
                if fr["kind"] != "txt":
                    continue
                if fr["h"] and fr["h"] in cand_hs:
                    txt_hit, txt_sim = True, 1.0
                    break
                pn = _ocr_norm_text(fr["text"] or "")
                if not pn:
                    continue
                for cn in cand_norms:
                    if _text_similar_loose(cn, pn, any_min):
                        txt_hit, txt_sim = True, 1.0
                        break
                    s = _text_sim_score(cn, pn, any_min)
                    if s > txt_sim:
                        txt_sim = s
                if txt_hit:
                    break
            if img_sim or txt_hit:
                return {"cid": cid,
                        "why": "同款图片" if (img_sim and not txt_hit) else "文字相似",
                        "sim": round(float(txt_sim if txt_hit else 1.0), 3)}
            if txt_sim >= 0.62 and (gray is None or txt_sim > gray["sim"]):
                gray = {"gray": True, "cid": cid, "why": "文字疑似重复（灰区，不拦只记）",
                        "sim": round(float(txt_sim), 3)}
        return gray or {}
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 待投互查失败（忽略）：{exc}")
        return {}


def pending_exact_hit(text: str = "", ocr_text: str = "", image_paths=None) -> int:
    """入库前 0 误杀快筛：待投/待中转里已有**完全相同**的正文 / 图内文字 / 图片文件？
    命中返回旧候选 id，否则 0（纯本地 DB，0 token）。只认精确指纹（norm_hash / md5 /
    dh16），不做模糊——模糊判定要等分类出来以后再在 save_candidate 里做
    （pending_dup_hit），免得在分类未知时误杀二次元图之类的变体。"""
    try:
        if not _cfg.get("dedupe_target", True):
            return 0
        hs = set()
        for t in (text, ocr_text):
            ts = str(t or "").strip()
            if len(_ocr_norm_text(ts)) >= 8:
                h = norm_hash(ts)
                if h:
                    hs.add(h)
        fps = []
        for p in (image_paths or []):
            if p and os.path.exists(p):
                fp = image_fingerprints(p)
                if fp.get("md5") or fp.get("dh16") or fp.get("dh8"):
                    fps.append(fp)
        if not hs and not fps:
            return 0
        with db() as conn:
            rows = _pending_rows(conn, 0, 800)
            if not rows:
                return 0
            cids = [int(r["cid"]) for r in rows]
            qmarks = ",".join("?" * len(cids))
            for fr in conn.execute(
                    "SELECT cid,kind,h,md5,dh16 FROM pending_fp WHERE cid IN (%s)" % qmarks,
                    cids).fetchall():
                if fr["kind"] == "txt" and fr["h"] in hs:
                    return int(fr["cid"])
                if fr["kind"] == "img" and fps:
                    for fp in fps:
                        if fr["md5"] and fp.get("md5") and fr["md5"] == fp["md5"]:
                            return int(fr["cid"])
                        if fr["dh16"] and fp.get("dh16") and fr["dh16"] == fp["dh16"]:
                            return int(fr["cid"])
        return 0
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 待投精确查重失败（忽略）：{exc}")
        return 0


def _pending_fp_cleanup(conn) -> int:
    """删掉已经不在「待投 / 等谷时 / 待发中转」的候选留下的指纹行（每日清理调用）。"""
    try:
        cur = conn.execute(
            "DELETE FROM pending_fp WHERE cid NOT IN ("
            "SELECT id FROM candidate_pool WHERE status IN ('pending','deferred','staged'))")
        return int(cur.rowcount or 0)
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 清理待投指纹失败（忽略）：{exc}")
        return 0


# ---------------------------------------------------------------- 索引/记录维护（第 13 条）
_TI_STATS = {"last_ms": 0.0, "last_at": 0.0, "last_rows": 0}


def _db_size_mb() -> float:
    try:
        return round(os.path.getsize(_cfg.get("db_path") or "data/shicurator.db") / 1048576.0, 2)
    except OSError:
        return 0.0


def _maint_note(conn, kind: str, reason: str, detail: str = "", threshold: str = "",
                removed: int = 0, rows_after: int = 0, rf: str = "", rt: str = "",
                ms: int = 0) -> None:
    """每次优化/压缩/清理都落一条 maintenance_log（原因、阈值、条数、时间范围、耗时）。"""
    try:
        conn.execute(
            "INSERT INTO maintenance_log (ts,kind,reason,detail,threshold,removed,"
            "rows_after,range_from,range_to,ms) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (now_str(), kind, reason[:200], detail[:300], threshold[:120], int(removed or 0),
             int(rows_after or 0), rf or "", rt or "", int(ms or 0)))
    except Exception as exc:  # noqa: BLE001
        log(f"[maint] 写维护记录失败（不影响清理）：{exc}")


def maintain_target_index(conn=None, force: bool = False, reason: str = "定时检查") -> dict | None:
    """去重索引仓库维护（2026-12-23 第 13 条）。

    正常只做体检；满足任一条件才动手：
      · 最近一次索引查询耗时 ≥ target_index.slow_ms（很慢）；
      · 条数超过 target_index.max_rows；
      · force / 每日清理时。
    动手 = PRAGMA optimize（优化/压缩），条数仍超限或很慢时清理最早的索引
    （按 created_at 删最旧的一部分）。每次写 maintenance_log + 日志，
    记录原因、阈值、耗时、清理条数与被清索引的时间范围。
    """
    own = conn is None
    ctx = db() if own else None
    if own:
        conn = ctx.__enter__()
    try:
        tcfg = _cfg.get("target_index") or {}
        try:
            max_rows = int(tcfg.get("max_rows", 30000) or 0)
        except (TypeError, ValueError):
            max_rows = 30000
        try:
            slow_ms = float(tcfg.get("slow_ms", 400) or 400)
        except (TypeError, ValueError):
            slow_ms = 400.0
        t0 = time.time()
        row = conn.execute("SELECT COUNT(*) c FROM target_index").fetchone()
        cnt = int(row["c"] or 0) if row else 0
        with _TI_STATS_LOCK:
            last_ms = float(_TI_STATS.get("last_ms") or 0.0)
        over = bool(max_rows > 0 and cnt > max_rows)
        slow = bool(last_ms >= slow_ms)
        if not (force or over or slow):
            return None
        why = []
        if over:
            why.append(f"索引 {cnt} 条 > 上限 {max_rows}")
        if slow:
            why.append(f"上次查询 {last_ms:.0f}ms ≥ {slow_ms:.0f}ms")
        if not why:
            why.append(reason)
        rng = conn.execute(
            "SELECT MIN(created_at) a, MAX(created_at) b FROM target_index").fetchone()
        rf, rt = (str(rng["a"] or ""), str(rng["b"] or "")) if rng else ("", "")
        removed = 0
        # 只在「超上限」或「查询确实慢」时裁最旧的索引；单纯 force 不删数据。
        if over or slow:
            if max_rows > 0:
                need = max(cnt - max_rows, int(cnt * 0.2) if over else 0)
            else:
                need = int(cnt * 0.15)
            if slow and not over:
                need = max(need, int(cnt * 0.15))
            need = min(max(need, 100 if cnt > 200 else 0), cnt)
            if need > 0:
                conn.execute(
                    "DELETE FROM target_index WHERE rowid IN ("
                    "SELECT rowid FROM target_index ORDER BY created_at ASC, rowid ASC LIMIT ?)",
                    (int(need),))
                removed = int(need)
        # 优化/压缩
        opt_ok = True
        try:
            conn.execute("PRAGMA optimize")
        except Exception:  # noqa: BLE001
            opt_ok = False
        try:
            conn.commit()
            conn.execute("VACUUM")
        except Exception:  # noqa: BLE001
            opt_ok = opt_ok and False
        after = max(0, cnt - removed)
        el = int((time.time() - t0) * 1000)
        th = f"max_rows={max_rows or '不限'} slow_ms={slow_ms:g} last_ms={last_ms:.0f}"
        detail = ("理由：" + "；".join(why) + f"；优化/压缩{'成功' if opt_ok else '部分跳过'}"
                  + (f"；清理最早索引 {removed} 条（{rf or '?'} ~ {rt or '?'}）" if removed else ""))
        _maint_note(conn, "index", "；".join(why), detail=detail, threshold=th,
                    removed=removed, rows_after=after, rf=rf, rt=rt, ms=el)
        log(f"[maint] 索引维护：{'；'.join(why)}；阈值 {th}；清理 {removed} 条"
            + (f"（{rf} ~ {rt}）" if removed else "") + f"，剩余 {after} 条，耗时 {el}ms")
        return {"kind": "index", "reason": "；".join(why), "detail": detail,
                "threshold": th, "removed": removed, "rows_after": after,
                "range_from": rf, "range_to": rt, "ms": el}
    except Exception as exc:  # noqa: BLE001
        log(f"[maint] 索引维护失败：{exc}")
        return None
    finally:
        if own and ctx is not None:
            ctx.__exit__(None, None, None)


_TI_STATS_LOCK = threading.Lock()


def index_health() -> dict:
    """面板用：去重索引条数、库体积、最近查询耗时与状态。"""
    try:
        with db() as conn:
            cnt = int(conn.execute("SELECT COUNT(*) c FROM target_index").fetchone()["c"] or 0)
            lastm = conn.execute(
                "SELECT ts,kind,reason,detail,threshold,removed,rows_after,range_from,range_to,ms "
                "FROM maintenance_log ORDER BY id DESC LIMIT 5").fetchall()
        tcfg = _cfg.get("target_index") or {}
        slow_ms = float(tcfg.get("slow_ms", 400) or 400)
    except Exception as exc:  # noqa: BLE001
        return {"rows": 0, "size_mb": 0.0, "last_query_ms": 0.0, "status": f"读取失败：{exc}",
                "last_maintenance": []}
    with _TI_STATS_LOCK:
        lms = float(_TI_STATS.get("last_ms") or 0.0)
    if lms >= slow_ms:
        status = f"偏慢（最近查询 {lms:.0f}ms ≥ 阈值 {slow_ms:.0f}ms）"
    else:
        status = "正常"
    return {"rows": cnt, "size_mb": _db_size_mb(), "last_query_ms": round(lms, 1),
            "slow_ms": slow_ms, "status": status,
            "last_maintenance": [dict(r) for r in lastm]}


def purge_published_assets(cid: int) -> bool:
    """已投放记录瘦身（2026-12-23 第 13 条）：删本地原图与正文等大字段，
    只留轻量元数据（cid / 分类 / 分数 / 来源群 / 投放时间 / sent_ids / 原因摘要）。
    去重靠 target_index，不受影响。返回是否做了瘦身。"""
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT p.id AS id, p.raw_message_id AS rid, p.extra AS extra, "
                "p.reason AS reason, r.image_path AS ip, r.image_paths AS ips, "
                "r.content_text AS ct, r.sender_name AS sname, r.created_at AS raw_at, "
                "r.source_msg_id AS src_mid FROM candidate_pool p LEFT JOIN raw_messages r "
                "ON r.id=p.raw_message_id WHERE p.id=?", (int(cid),)).fetchone()
            if not row:
                return False
            try:
                ex = json.loads(row["extra"] or "{}")
            except Exception:  # noqa: BLE001
                ex = {}
            if not isinstance(ex, dict):
                ex = {}
            if ex.get("_light") and not row["rid"]:
                return False
            paths = _split_json_list(row["ips"]) or ([row["ip"]] if row["ip"] else [])
            for pth in paths:
                try:
                    if pth and os.path.exists(pth):
                        _rm_file(pth)
                except OSError:
                    pass
            light = {"_light": True}
            if isinstance(ex.get("fact"), dict):
                light["fact"] = ex["fact"]
            # 2026-12-24：瘦身会删 raw_messages，但中转群里那几条气泡还在——
            # 引用它们查来源要用的 staging_msg_ids 与发送者/时间/原消息号必须留着，
            # 否则引用回复永远「查不到」。以前这里把 staging_msg_ids 清空了，用户
            # 12-24 反馈「中转群引用回复不发了」，根因就是这一行。
            if row["rid"]:
                light["src"] = {"sender_name": row["sname"] or "",
                                "raw_at": row["raw_at"] or "",
                                "source_msg_id": row["src_mid"]}
            conn.execute(
                "UPDATE candidate_pool SET extra=?, ocr_text='', keywords='', roast='', "
                "defer_reason='', raw_message_id=NULL, reason=? WHERE id=?",
                (json.dumps(light, ensure_ascii=False), str(row["reason"] or "")[:160], int(cid)))
            rid = row["rid"]
            if rid:
                refs = conn.execute(
                    "SELECT COUNT(*) c FROM candidate_pool WHERE raw_message_id=? AND id<>?",
                    (rid, int(cid))).fetchone()
                if not refs or not int(refs["c"] or 0):
                    conn.execute("DELETE FROM raw_messages WHERE id=?", (rid,))
            return True
    except Exception as exc:  # noqa: BLE001
        log(f"[maint] 已投放记录瘦身失败 #{cid}：{exc}")
        return False


def purge_published_batch(grace_s: int = 15, limit: int = 100) -> int:
    """把投放成功超过 grace_s 秒、还没瘦身的已投放记录批量瘦身。"""
    try:
        cut = (datetime.now() - timedelta(seconds=max(0, int(grace_s)))).strftime("%Y-%m-%d %H:%M:%S")
        with db() as conn:
            rows = conn.execute(
                "SELECT id FROM candidate_pool WHERE status='published' AND raw_message_id IS NOT NULL "
                "AND COALESCE(published_at,'') <> '' AND published_at <= ? ORDER BY id ASC LIMIT ?",
                (cut, int(limit))).fetchall()
        ones = 0
        for r in rows:
            if purge_published_assets(int(r["id"])):
                ones += 1
        return ones
    except Exception as exc:  # noqa: BLE001
        log(f"[maint] 批量瘦身已投放记录失败：{exc}")
        return 0



_HISTORY_ACTION_OK = True


# ---------------------------------------------------------------- 启动补采
# 程序只处理「它在线时收到的 WS 事件」。关机、断网、重启的那段时间，群里发的东西
# 它压根没收到——不是「判成低分扔了」，是连日志都不会有一行。用户看到的现象就是
# 「昨晚睡前发的史，今天开机一条都没进来，翻日志也没有」。
#
# 这里在连上协议端之后回头翻一遍源群历史，把漏掉的补进流程，跟在线收到的一样处理。
# 两个关键点：
#   1) 用**原始发送时间**喂聚合器。否则几十条不同人的旧消息会在同一毫秒被当成
#      「一个人连发」，并成一条莫名其妙的候选（详情见 sc_aggregate.feed 的 ts 参数）。
#   2) 用**水位线**记「上次翻到哪一秒」。程序重启很频繁（面板点一下就是一个进程），
#      没有水位线的话每次重启都要重翻 12 小时历史，重启一次就是几十次无谓下载。


def _backfill_mark(group_id: int) -> float:
    try:
        with db() as conn:
            row = conn.execute("SELECT last_ts FROM backfill_state WHERE group_id=?",
                               (int(group_id),)).fetchone()
        return float(row["last_ts"] or 0) if row else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def _save_backfill_mark(group_id: int, ts: float) -> None:
    if not ts:
        return
    try:
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO backfill_state (group_id,last_ts,updated_at) "
                         "VALUES (?,?,?)", (int(group_id), float(ts), now_str()))
    except Exception:  # noqa: BLE001
        pass


def _hist_to_event(msg: dict, group_id: int, self_id: int = 0) -> dict:
    """把 get_group_msg_history 的一条消息，包装成跟 WS 推送同形的事件。

    历史接口给的字段和实时推送基本一致（message 段数组 / sender / time / message_id），
    少数协议端把 message 给成 CQ 字符串，这里一并兜住。
    """
    segs = msg.get("message")
    if isinstance(segs, str):
        segs = [{"type": "text", "data": {"text": segs}}]
    if not isinstance(segs, list):
        segs = []
    sender = msg.get("sender") or {}
    return {
        "post_type": "message",
        "message_type": msg.get("message_type") or "group",
        "sub_type": msg.get("sub_type") or "normal",
        "group_id": int(msg.get("group_id") or group_id),
        "user_id": int(msg.get("user_id") or sender.get("user_id") or 0),
        "self_id": int(self_id or 0),
        "message_id": msg.get("message_id"),
        "message": segs,
        "raw_message": msg.get("raw_message") or "",
        "sender": sender,
        "time": int(msg.get("time") or 0),
        "_backfill": True,
    }


def _source_ids(group_id: int) -> set:
    """这个群已经落过库的源消息 id。

    为什么不能只靠 seen_messages 的正文 hash：图片落盘的文件名带随机后缀，
    同一条消息重下一遍，basename 就变了、hash 也就变了——图片消息的 hash 去重
    在跨进程时是失灵的。source_msg_id 是协议端给的稳定 id，用它兜住。
    """
    try:
        with db() as conn:
            rows = conn.execute(
                "SELECT source_msg_id FROM raw_messages WHERE source_group=? "
                "AND source_msg_id IS NOT NULL", (int(group_id),)).fetchall()
        return {int(r["source_msg_id"]) for r in rows}
    except Exception:  # noqa: BLE001
        return set()


def backfill_sources(force: bool = False, reason: str = "启动") -> dict:
    """回头翻源群历史，把离线期间漏掉的消息补进流程。纯拉取，不花 token。"""
    bf = _cfg.get("backfill") or {}
    res = {"groups": 0, "fetched": 0, "taken": 0, "queued": 0, "error": ""}
    if not bf.get("enabled", True) and not force:
        log("[补采] 已关闭（补采 → 启动时补采源群历史）：关机期间的消息不会补")
        return res
    srcs = [int(g) for g in (_cfg.get("source_groups") or []) if g]
    if not srcs:
        return res
    if OB is None:
        log("[补采] 协议端还没建好，跳过")
        return res
    hours = max(1, int(bf.get("hours", 12) or 12))
    per_group = max(20, min(200, int(bf.get("count", 100) or 100)))
    _budget = bf.get("max_items", 30)
    # 0 是合法值（不限量），不能用 `or 30` 兜底，否则「0 = 不限」会被悄悄改成 30
    budget = 30 if _budget is None else max(0, int(_budget))
    rounds = max(1, min(6, int(bf.get("rounds", 2) or 2)))
    gap_s = max(0.0, min(10.0, float(bf.get("gap_seconds", 1.5) or 0)))
    self_id = 0
    try:
        self_id = int((OB.call("get_login_info", {}, timeout=8) or {}).get("user_id") or 0)
    except Exception:  # noqa: BLE001
        pass
    log(f"[补采] {reason}补采：{len(srcs)} 个源群 / 往前 {hours} 小时 / "
        f"每群最多 {per_group} 条 × {rounds} 轮（间隔 {gap_s:g}s）"
        + (f" / 本轮上限 {budget} 条" if budget else " / 不限量"))
    total_groups = len(srcs)
    for idx, gid in enumerate(srcs):
        # 配额要按群「均分」。以前是一个全局计数按源群顺序吃：只要第一个群够活跃，
        # 它一口气就能把 30 条全吃掉，排在后面的群一条也补不到——而用户关心的
        # 往往正是后面那个群（实测：new夜店ZQ* 吃满 30，次元中转站 0 条）。
        if budget:
            left_budget = budget - res["taken"]
            left_groups = total_groups - idx
            if left_budget <= 0:
                log(f"[补采] 本轮上限 {budget} 条已用完，剩下 {left_groups} 个源群下次启动接着补")
                break
            cap = max(1, (left_budget + left_groups - 1) // left_groups)
        else:
            cap = 0
        try:
            name = OB.get_group_name(gid) if OB else str(gid)
        except Exception:  # noqa: BLE001
            name = str(gid)
        floor = time.time() - hours * 3600
        mark = 0.0 if force else _backfill_mark(gid)
        start = max(floor, mark)
        # ---- 多轮拉取：协议端单次只肯给 per_group 条，那就分几轮要 ----
        # 每轮用上一页最旧那条的 message_seq 当游标（OneBot 标准翻页参数），
        # 轮间停一下再问——一串突发请求比分开来更容易被风控盯上。
        # 两种情况立刻收手，不做无谓的重复请求：
        #   · 已经翻到时间窗边界（更早的不要了）
        #   · 协议端忽略游标、返回的还是同一页（SnowLuma 就是这种）
        msgs: list = []
        seen_mids: set = set()
        seq = None
        cursor_ignored = False
        last_exc = None
        for r in range(rounds):
            params = {"group_id": gid, "count": per_group}
            if seq is not None:
                params["message_seq"] = seq
            data = None
            # 跟 refresh_target_index 一样兼容两种接口名：不同协议端/版本叫法不一致
            for act in ("get_group_msg_history", "get_group_history"):
                try:
                    data = OB.call(act, params, timeout=30) or {}
                    last_exc = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
            if data is None:
                log(f"[补采] {name} 历史拉不到（{last_exc}），这个群跳过")
                res["error"] = str(last_exc)
                break
            page = data.get("messages") or []
            if not page:
                break
            fresh = []
            for m in page:
                mid = m.get("message_id")
                if mid is not None:
                    try:
                        mid = int(mid)
                    except (TypeError, ValueError):
                        mid = None
                if mid is not None:
                    if mid in seen_mids:
                        continue
                    seen_mids.add(mid)
                fresh.append(m)
            if not fresh:
                if r > 0:
                    cursor_ignored = True
                break
            msgs.extend(fresh)
            oldest = min(page, key=lambda x: float(x.get("time") or 0))
            if float(oldest.get("time") or 0) <= start:
                break                                    # 已经翻过时间窗边界
            seq = (oldest.get("message_seq") or oldest.get("real_seq")
                   or oldest.get("message_id"))
            if seq is None:
                break
            if r + 1 < rounds:
                time.sleep(gap_s)
        if not msgs:
            if str(name).isdigit():
                # get_group_name 查不到名字就退回显示群号；群号对、机器人在群里的话
                # 名字是能查到的。查不到 + 历史 0 条，八成是群号写错了。
                log(f"[补采] {name}：这个群一条历史都拉不到，而且查不到群名——"
                    f"群号可能写错，或者机器人不在那个群里（面板「连接与群号 → 源群」核对一下）")
            else:
                log(f"[补采] {name} 拉不到历史（{last_exc or '协议端没返回消息'}），这个群跳过")
            continue
        if cursor_ignored:
            log(f"[补采] {name}：协议端忽略翻页游标，只能拿到最近 {per_group} 条")
        res["groups"] += 1
        res["fetched"] += len(msgs)
        known_ids = _source_ids(gid)
        # 先挑出「该补的」，再按配额截断——顺序很重要。
        picks = []
        last_ts = 0.0
        in_window = 0
        # 协议端一般按时间倒序返回，翻成从旧到新——聚合器必须按真实先后开窗，
        # 否则「先发图后配文」会被倒过来，配文反而另起一包。
        for m in sorted(msgs, key=lambda x: float(x.get("time") or 0)):
            evt = _hist_to_event(m, gid, self_id)
            ts = float(evt.get("time") or 0)
            if ts and ts <= start:
                continue
            in_window += 1
            if ts > last_ts:
                # 看过就算翻过了：自己发的、空消息、已经落库的也不必下次再翻一遍
                last_ts = ts
            if not evt["message"]:
                continue
            if self_id and evt["user_id"] == self_id:
                continue
            if _sender_ignored(evt.get("user_id")):
                continue
            mid = evt.get("message_id")
            if mid is not None and int(mid) in known_ids:
                continue
            picks.append((ts, evt))
        # 配额内挑「最新的」：时间窗已经挡掉太旧的，这里再砍一刀时，
        # 砍掉的应该是更早的那些——用户刚发现漏掉的那几条，通常在窗口末尾。
        dropped = 0
        if cap and len(picks) > cap:
            dropped = len(picks) - cap
            picks = picks[-cap:]
        taken = 0
        for ts, evt in picks:
            if _event_known(evt):
                continue
            for out in AGG.feed(evt, ts=ts or None):
                _enqueue(out)
                res["queued"] += 1
            taken += 1
            res["taken"] += 1
        _save_backfill_mark(gid, last_ts)
        # 每个群都留一行：用户抱怨过「日志里连一行都没有」，那就让「翻了、没有」
        # 也变成一行可查的事实，而不是沉默。
        line = (f"[补采] {name}：翻回 {len(msgs)} 条，时间窗内 {in_window} 条，"
                f"补进流程 {taken} 条（{datetime.fromtimestamp(start):%m-%d %H:%M} 之后）")
        if dropped:
            line += f"；本轮分到 {cap} 条额度，跳过更旧的 {dropped} 条"
        if not taken and picks:
            line += "；都已在库里，不重复处理"
        log(line)
    if res["taken"]:
        log(f"[补采] 完成：{res['taken']} 条已进打分队列（先在中转群等你放行）")
    else:
        log("[补采] 完成：离线期间没有漏下的内容")
    return res


def _recover_stuck_new() -> dict:
    """启动时把「下载+入库后、打分前」被进程重启打断的僵尸记录重新投回打分。

    背景：process_source_event 在「图片下载 → raw_messages 入库（status='new'）」
    之后才跑 OCR/打分/入 candidate_pool。服务若在这一小段窗口里重启，这条消息就
    永远停在 status='new'——不自动重试，补采也会因 source_msg_id 已入库而去重跳过，
    变成库里一条没人再碰的僵尸记录（用户看到的就是「日志里连一行都没有」）。

    这里只捞**图片文件还在**的：图片已删/URL 过期的捞不回来（信息真没了），
    捞得回的重构最小事件、复用 _pre_images 跳过下载，重新走一遍完整判定。
    纯文本记录 content_text 还在，一并重投。0 token（重投本身不花 token，
    只有重判内容才会按正常流程走本地/云端）。

    只重投最近 `hours` 内的记录：更早的僵尸内容早过时了，重发出去没有意义，
    直接标记 rejected_dead 清掉，避免越积越多。
    """
    hours = max(1, int((_cfg.get("recover") or {}).get("max_age_hours", 72) or 72))
    cutoff = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    res = {"found": 0, "recovered": 0, "lost": 0, "expired": 0}
    try:
        rows = []
        with db() as conn:
            rows = conn.execute(
                "SELECT id, source_group, message_type, content_text, image_path, "
                "image_paths, source_msg_id, sender_uin, sender_name, msg_hash, "
                "forward_summary, created_at FROM raw_messages WHERE status='new' "
                "ORDER BY id").fetchall()
    except Exception as exc:  # noqa: BLE001
        log(f"[恢复] 扫描 status=new 记录失败：{exc}")
        return res
    if not rows:
        return res
    res["found"] = len(rows)
    for r in rows:
        try:
            gid = int(r["source_group"] or 0)
            if gid not in (_cfg.get("source_groups") or []):
                continue
            # 太久以前的僵尸内容：不重投，直接标记过期清理。
            if str(r["created_at"] or "") < cutoff:
                with db() as conn:
                    conn.execute("UPDATE raw_messages SET status='rejected_dead' WHERE id=?",
                                 (r["id"],))
                res["expired"] += 1
                continue
            img_paths = []
            try:
                img_paths = [p for p in (json.loads(r["image_paths"] or "[]") or [])
                             if p and os.path.exists(p)]
            except Exception:  # noqa: BLE001
                img_paths = []
            has_text = bool((r["content_text"] or "").strip())
            # 图片文件已经没了的：信息真丢了，标出来但捞不回来。
            if not img_paths and not has_text:
                with db() as conn:
                    conn.execute("UPDATE raw_messages SET status='rejected_dead' WHERE id=?",
                                 (r["id"],))
                res["lost"] += 1
                continue
            # 构造最小事件：图片用 _pre_images 传本地路径（跳过重新下载），
            # 正文用 content_text 还原成 text 段；segments 里放一个 image 占位段
            # 让 downstream 的图文顺序/分类口径与正常图片消息一致。
            segs = []
            if img_paths:
                segs.append({"type": "image", "data": {"file": os.path.basename(img_paths[0])}})
            if has_text:
                segs.append({"type": "text", "data": {"text": r["content_text"]}})
            evt = {
                "post_type": "message",
                "message_type": "group",
                "sub_type": "normal",
                "group_id": gid,
                "user_id": int(r["sender_uin"] or 0),
                "self_id": 0,
                "message_id": int(r["source_msg_id"] or 0) or None,
                "message": segs,
                "raw_message": r["content_text"] or "",
                "sender": {"nickname": r["sender_name"] or "未知"},
                "time": int(time.time()),
                "_pre_images": img_paths,
                "_recover": True,
            }
            # 旧指纹要先摘掉，否则重投会被 seen_messages 的 msg_hash 去重当场拦下；
            # 旧记录一并删掉，避免重投成功后库里躺着两条同源记录。
            with db() as conn:
                if r["msg_hash"]:
                    conn.execute("DELETE FROM seen_messages WHERE msg_hash=?", (r["msg_hash"],))
                conn.execute("DELETE FROM raw_messages WHERE id=?", (r["id"],))
            _enqueue(evt)
            res["recovered"] += 1
        except Exception as exc:  # noqa: BLE001
            log(f"[恢复] 重投记录 id={r['id']} 失败：{type(exc).__name__}: {str(exc)[:80]}")
    if res["found"]:
        log(f"[恢复] status=new 僵尸记录 {res['found']} 条：重投 {res['recovered']} 条，"
            f"过期清理 {res['expired']} 条，图片已丢失无法捞回 {res['lost']} 条（均标记 rejected_dead）")
    return res


# 每个目标群上次成功刷索引（或实时收录到新消息）的时间。发送前用它判断「索引还新不新」。
# 阈值内置 300 秒（原来做成配置项、0=不检查，等于给去重留了个静默失灵的开关，已删）。
_INDEX_SEEN: dict = {}
_INDEX_FRESH_S = 300.0


def _target_index_stale(label: str) -> bool:
    at, ok = _INDEX_SEEN.get(label, (0.0, False))
    age = time.time() - at
    return age > (_INDEX_FRESH_S if ok else 60.0)


def ensure_target_index(label: str = "") -> bool:
    """发之前发现索引太旧就先补一次。启动那一下没刷成（协议端还没连上），
    靠这里兜住——否则第一条就可能撞上别人几小时前发过的同款。"""
    if not label or not _target_index_stale(label):
        return False
    gid = 0
    if label.startswith("group:"):
        try:
            gid = int(label.split(":", 1)[1])
        except ValueError:
            gid = 0
    try:
        refresh_target_index(group_id=gid or None)
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 发送前补刷失败（{label}）：{type(exc).__name__}: {exc}")
        return False


def _refresh_target_index(count: int | None = None, max_pages: int | None = None,
                          group_id: int | None = None) -> int:
    """按目标群增量建索引（文本 hash + 图片 dHash）。纯本地计算，不花 token。"""
    if group_id is None:
        total = 0
        for gid in (_cfg.get("target_groups") or []):
            total += _refresh_target_index(count, max_pages, gid)
        return total
    if not _HISTORY_ACTION_OK:
        return 0
    label = f"group:{group_id}"
    page = int(count or _cfg.get("target_history_count", 200))
    pages = max(1, int(max_pages or 1))
    with db() as conn:
        known = {r["msg_id"] for r in conn.execute(
            "SELECT msg_id FROM target_index WHERE msg_id IS NOT NULL AND target=?", (label,))}
    added = scanned = 0
    seq = None
    used_pages = 0
    # ⚠️ SnowLuma 忽略 message_seq 游标、单次上限 200 条，真分页拿不到，
    # 所以默认翻 1 页 × 200 条，靠实时收录 + 定时兜底刷新覆盖未读。
    # 2026-12-20：取消「每轮最多解析几张历史图」上限——以前超额的消息只按文本入索引，
    # 之后 msg_id 已在 known 里，它的图片指纹永远补不上（去重静默漏图）；历史新消息
    # 的图一律解析，旧消息（已在 known）不会重复下载。
    for p in range(pages):
        used_pages = p + 1
        params = {"group_id": group_id, "count": page}
        if seq is not None:
            params["message_seq"] = seq
        data, last = None, None
        for action in ("get_group_msg_history", "get_group_history"):
            try:
                data = OB.call(action, params, timeout=30)
                break
            except Exception as exc:  # noqa: BLE001
                last = exc
        if data is None:
            log(f"[dedupe] {label} 历史拉不到（{last}），跳过这个目标")
            return added
        msgs = data.get("messages") or data.get("message") or []
        if not msgs:
            break
        scanned += len(msgs)
        new_here, oldest = 0, None
        # 图片索引行整批载入内存并建分桶索引（只读一次）；查重在下面的短事务里做。
        with db() as conn:
            _img_rows = [dict(r) for r in conn.execute(
                "SELECT dhash,dh16,dh16s,md5,ocr_text FROM target_index "
                "WHERE (dhash!='' OR dh16!='' OR dh16s!='') AND target=?", (label,))]
        _img_idx = _ImgIndex(_img_rows)
        # —— 无事务段：逐条做重活（下载图 / 指纹 / OCR）。
        #    以前这些网络+OCR 秒级操作全在写事务里做，一条 200 条的页能把库锁住
        #    一分多钟，worker 和投放补刷全部报 database is locked（2026-12-20 修复）。
        heavy = []
        for m in msgs:
            mid = m.get("message_id")
            sv = m.get("message_seq") or m.get("real_seq") or mid
            if sv is not None:
                oldest = sv
            if mid in known:
                continue
            segs = m.get("message") or []
            if isinstance(segs, str):
                text, img = CQ_RE.sub("", segs), ""
            else:
                text = seg_text(segs)
                img = ""
                img_seg = first_image(segs)
                if img_seg:
                    img = _fetch_tmp_image(img_seg)
            try:
                th = norm_hash(text)
                if not th and not img:
                    if mid is not None:
                        known.add(mid)
                    continue
                fp = image_fingerprints(img) if img else {}
                _known, _otxt = _ocr_for_image(img) if img else (False, "")
                heavy.append({
                    "mid": mid, "th": th, "preview": text[:60],
                    "fp": fp, "known": _known, "ocr": _otxt,
                })
            finally:
                if img:
                    try:
                        _rm_file(img)
                    except OSError:
                        pass
        # —— 短事务段：查重 + 写入，毫秒级。
        with db() as conn:
            for it in heavy:
                mid, th = it["mid"], it["th"]
                fp, _known, _otxt = it["fp"], it["known"], it["ocr"]
                dh = fp.get("dh8") or ""
                dh16 = fp.get("dh16") or ""
                dh16s = json.dumps(fp.get("dh16s") or [], ensure_ascii=False) if fp.get("dh16s") else ""
                md5 = fp.get("md5") or ""
                ocr_val = _otxt if _known else None
                dup = bool(th) and conn.execute(
                    "SELECT 1 FROM target_index WHERE hash=? AND target=?", (th, label)).fetchone()
                if not dup and (dh16 or dh or md5):
                    dup = _img_idx.hit(fp or {"dh8": ""}, _otxt, _known)
                if not dup:
                    conn.execute(
                        "INSERT OR REPLACE INTO target_index "
                        "(hash,target,kind,preview,msg_id,dhash,created_at,dh16,dh16s,md5,ocr_text) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (th or f"img:{uuid.uuid4().hex}", label, "history", it["preview"], mid, dh,
                         now_str(), dh16, dh16s, md5, ocr_val))
                    # 新写入的行也进内存索引：同一批里后处理的同图消息才能互相命中
                    _img_idx.add({"md5": md5, "dh16": dh16, "dh16s": dh16s,
                                  "dhash": dh, "ocr_text": ocr_val})
                    added += 1
                    new_here += 1
                if mid is not None:
                    known.add(mid)
        if new_here == 0 and p > 0:
            break
        if oldest is None or oldest == seq:
            break
        seq = oldest
        # 修改后：
        group_name = OB.get_group_name(group_id) if OB else str(group_id)
        log(f"[dedupe] {group_name} 增量刷新：翻 {used_pages} 页 / 扫 {scanned} 条 / 新增 {added} 条（不花 token）")
    return added


def refresh_target_index(count: int | None = None, max_pages: int | None = None,
                         group_id: int | None = None) -> int:
    """public 包装：刷新完记下时间，发送前就能判断「这份索引还新不新」。

    不记时间的话只有两条路：每次发送都刷（太慢）或者永远不刷（第一条就撞车）。
    """
    n = _refresh_target_index(count, max_pages, group_id)
    now = time.time()
    groups = ([group_id] if group_id is not None
              else list(_cfg.get("target_groups") or []))
    for g in groups:
        _INDEX_SEEN[f"group:{g}"] = (now, bool(_HISTORY_ACTION_OK))
    return n


def _fetch_tmp_image(seg: dict) -> str:
    """只为算 dHash 临时下载，算完删掉，不落进 image_dir。"""
    import tempfile
    data = seg.get("data") or {}
    url = data.get("url")
    if not url and data.get("file"):
        try:
            url = (OB.call("get_image", {"file": data["file"]}) or {}).get("url")
        except Exception:  # noqa: BLE001
            return ""
    if not url:
        return ""
    try:
        resp = requests.get(url, timeout=15, stream=True)
        resp.raise_for_status()
        fd, path = tempfile.mkstemp(suffix=".img")
        with os.fdopen(fd, "wb") as f:
            total = 0
            for chunk in resp.iter_content(65536):
                total += len(chunk)
                if total > _cfg["image_max_bytes"]:
                    os.close(fd) if not f.closed else None
                    return ""
                f.write(chunk)
        return path
    except Exception:  # noqa: BLE001
        return ""


def cat_rule(cat: str) -> dict:
    cat = sc_config.canonical_cat(cat)
    # 关键词直通的虚拟分类：它不在 categories 配置里（否则会出现在面板分类表中），
    # 但必须能过 pick_candidate 的分类开关与门槛。
    if cat == "关键词":
        return {"enabled": str((_cfg.get("mode") or {}).get("engine") or "搬史模式") != "搬史模式",
                "weight": 1.0, "min_score": 0}
    rules = _cfg.get("categories") or {}
    if cat == _SCREEN_CAT and cat not in rules:
        # 老配置里没有这一档（这个分类是后加的），别让它落进 _default 直接关死：
        # 模型按硬规则答了「影视截图」，pool 里却挂一个投不出去的名字，
        # 面板上只会看到一堆「分类已关」的截图。
        return {"enabled": True, "weight": 0.6, "min_score": 7}
    r = rules.get(cat) or rules.get("_default") or {}
    return {
        "enabled": bool(r.get("enabled", True)),
        "weight": float(r.get("weight") or 0),
        "min_score": r.get("min_score"),
    }


def cat_exists(cat: str) -> bool:
    """这个分类现在还在配置里吗。

    删掉或改名分类之后，旧候选还挂在老名字上；cat_rule 会回落到 _default
    （enabled=True、门槛 0），于是它看起来完全正常、却连个合法的投放名义都没有——
    会被投出去，卡上用一个人早就删掉的名字。投放、待投计数、面板文案三处
    都得先问这一句。
    """
    if not cat:
        return False
    cat = sc_config.canonical_cat(cat)
    if cat == "关键词":
        return True          # 关键词直通是虚拟分类，本来就不在 categories 里
    if cat == _SCREEN_CAT:
        # 影视截图是内置档位：老配置没有它也算「还在」，否则面板会把它标成
        # 「分类已删」，而实际投放照样按 cat_rule 的默认 7 分线在走。
        return True
    return cat in (_cfg.get("categories") or {})


def effective_floor(cat: str) -> float:
    """实际投放门槛 = max(全局 score_threshold, 分类 min_score)。

    分类只能收紧、不能放宽：把某个分类填成 3 分不会让它更容易发出去。
    投放、面板待投计数、候选卡的「差几分」提示三处都调这个函数，
    以前三处各写一遍，改一处另外两处不同步，就会出现「面板说达标、实际不发」。
    """
    if sc_config.canonical_cat(cat) == "关键词":
        return 0.0   # 关键词命中直接进队列，不再被全局及格线卡住
    base = float(_cfg.get("score_threshold", 5) or 5)
    ms = cat_rule(cat).get("min_score")
    return base if ms is None else max(base, float(ms))


def border_band() -> float:
    """擦线带有多宽（分）。0 = 关掉这条规则，恢复「够线就发」。"""
    try:
        band = float((_cfg.get("share") or {}).get("border_band", 0.5) or 0)
    except (TypeError, ValueError):
        band = 0.5
    return max(0.0, min(2.0, band))


def borderline_block(score, category, engine: str = "", extra: dict | None = None) -> str:
    """擦线（刚够线、分不出是「值得发」还是「就那样」）不自动发。返回理由，空串=可以发。

    用户 2026-12-13 18:54 指出的场景：本地分擦着门槛线，内容其实就那样，
    本地或云端又给了一点「就那样」的分，刚好踩线，于是被当成达标自动待投。
    门槛是用来分「值得发 / 不值得发」的，踩线等于让四舍五入替人做决定。

    两种擦线放行，因为它们手里有真证据：
      · 云端定稿，且抄出了能转的原句（punch.quote 非空且不是「无」）；
      · 分数由本地 VLM 真判（score_kind=model）——不是规则猜的，也不是下限抬的。
    其余（规则分、下限抬分、云端自己都说不出梗在哪）一律停在待投里等人看一眼。
    band=0 时整条规则关闭。
    """
    band = border_band()
    if band <= 0:
        return ""
    floor = effective_floor(category)
    d = float(score or 0) - floor
    # 只处理「刚够线」：差一点没过的不算擦线，面板照旧显示差几分。
    if d < -1e-9 or d >= band - 1e-9:
        return ""
    kind = ""
    punch = {}
    if isinstance(extra, dict):
        kind = str((extra.get("local") or {}).get("kind") or "")
        punch = extra.get("punch") or {}
    eng = str(engine or "")
    if eng == "cloud" or eng.startswith("cloud+"):
        quote = str(punch.get("quote") or "").strip()
        if quote and quote not in ("无", "无。") and punch.get("ok") is not False:
            return ""
        return (f"擦线 {float(score or 0):g} 分（门槛 {floor:g}），"
                f"云端没抄出能转的梗")
    if kind == "model":
        return ""
    if kind == "floor":
        return (f"擦线 {float(score or 0):g} 分（门槛 {floor:g}），"
                f"分是分类下限顶上来的，不是判的")
    return (f"擦线 {float(score or 0):g} 分（门槛 {floor:g}），"
            f"分不是云端判的（{'规则初筛' if kind in ('', 'heuristic') else kind}）")


# 敏感类分类：命中这些就走二维判定（sc_safety）。类别清单以 sc_safety.KINDS 为准。
SENSITIVE_KINDS = sc_safety.KINDS

# 涉未成年一律连原图都不留。不放进配置、不给面板入口，是有意的。
MINOR_NEVER_STORE = True

# 状态严不严。安全预筛只能往上提，不能往下放（越靠右越严）。
_SEVERITY = sc_safety.SEVERITY


def _purge_images(paths) -> int:
    """删本地图片文件，返回删掉几个。失败不抛，删不掉也不能卡住流程。"""
    n = 0
    for p in paths or []:
        try:
            if p and os.path.exists(p):
                if _rm_file(p):
                    n += 1
        except OSError:
            pass
    return n


def _split_json_list(raw) -> list:
    """把 '["a","b"]' 这种字段安全拆成 list；坏数据返回空列表，不抛异常。"""
    try:
        val = json.loads(raw or "[]")
        return [str(x) for x in val if x] if isinstance(val, list) else []
    except Exception:  # noqa: BLE001
        return []


def _text_looks_anime(text: str) -> bool:
    """画面证据里有没有二次元/动漫迹象（角色识别标签或本地视觉描述）。"""
    t = str(text or "")
    return any(w in t for w in ("二次元角色", "动漫插画", "动漫风格", "二次元", "动画风格",
                                "anime", "manga", "CG插画", "立绘", "漫画风格"))


def _verdict(category: str, judged: dict, sf: dict, text: str, ocr_text: str,
             n_images: int = 0, engine: str = "") -> dict:
    """
    把三路证据合成一个判定：文字分类（云端或本地）、本地视觉预筛、窄硬规则。

    合并不是投票，是「取更严的那个」——安全这件事上，任何一路说危险就按危险算；
    任何一路说不清就走 unknown（隔离），绝不给自动出口。

    n_images 是这条内容实际带了几张图。纯图条目（无正文、无 OCR 文字）里
    「附带内容」这个概念不成立：图就是全部内容，主体只能是图本身。
    """
    judged = judged or {}
    sf = sf or {}
    kind = sc_safety.norm_kind(judged.get("sensitive_kind"))
    if not kind and category in sc_safety.KINDS:
        kind = sc_safety.norm_kind(category)

    # 文字侧：窄硬规则只看行为信号，命中就是命中，和类别无关。
    # 这里故意不按 kind 过滤 —— 模型把「毒品教程」判成色情是常事，
    # 按类过滤等于给错判开了个后门。规则本身足够窄，误伤面比漏判小得多。
    _blob = (text or "") + "\n" + (ocr_text or "")
    text_detail = sc_safety.hard_hits_detail(_blob, _cfg)
    text_codes = [d["code"] for d in text_detail]
    codes = list(text_codes)
    # 视觉侧：命中的键映射到类别；minor 单独拎出来，因为它没有从宽余地
    vl_kind = ""
    minor_from_image = False
    hits = [str(h) for h in (sf.get("hits") or [])]
    if hits:
        vl_kind = sc_local.SAFETY_TO_KIND.get(hits[0], "")
        if "minor" in hits:
            # 2026-12-24：本地 VLM 报 minor 只是高召回线索，不等于「确认画面性化」。
            # 只有同时有明确裸露证据（视觉 nude / 器官检测判出暴露）才算画面性化 →
            # 拦截不存原图；仅报 minor（非裸露的二次元幼态/拿不准/非性化）按
            # 「拿不准/非性化幼态」进隔离区送审核群、保留原图待人工
            # （sensitive.minor_soft_review 开着时）。以前一报 minor 就置
            # minor_from_image=True → decide() 直接 blocked 删原图，这个开关形同虚设。
            if "nude" in hits:
                minor_from_image = True
            elif bool((_cfg.get("sensitive") or {}).get("minor_soft_review", True)):
                log("[safety] 本地VLM只报涉未成年/幼态、无明确裸露证据 → 按拿不准/非性化幼态"
                    "进隔离区送审核群（保留原图，不自动投放）")
            if "minor" not in codes:
                codes.append("minor")
        if "gore" in hits and "gore" not in codes:
            codes.append("gore")
    if not kind:
        kind = vl_kind
    # 2026-12-23 第 16 条：本地 VLM 低置信（< sensitive.safety_min_conf）的命中
    # 不进硬证据，只作为「疑似」记下——有云端会交云端带图复核，没人复核才隔离待人工。
    suspect_hits = [str(h) for h in (sf.get("suspect_hits") or []) if str(h) not in hits]

    # 身份：主体/附带内容/提到。两路都给了就取更严的（main > side > mention）
    order = {"main": 3, "side": 2, "mention": 1, "unknown": 0}
    roles = [sc_safety.norm_role(judged.get("role")), sc_safety.norm_role(sf.get("role"))]
    role = "unknown"
    for r in roles:
        if order.get(r, 0) > order.get(role, 0):
            role = r

    fictional = sc_safety.norm_bool(judged.get("fictional")) or sc_safety.norm_bool(sf.get("fictional"))

    # 色情这一类的「附带内容」不可信 —— 2026-11-29 两张二次元裸露插画被判成
    # 「附带内容·虚构·色情」直接放进了目标群，就是这一条漏的。两种情况一律提到主体：
    #   · 视觉侧报了 nude：画面里确实有裸露。VL 对二次元图的 role 判得极不准
    #     （觉得「露的是配角」就填 side），而 side 正好是「附带内容可直投」的口子。
    #   · 纯图条目（没有正文、没有 OCR 文字）：压根没有「附带内容」可言，图就是全部内容。
    # 提成 main 之后色情会进隔离区（默认），不会自动流向任何群。
    if kind == "色情" and (("nude" in hits)
                           or (n_images and not (text or "").strip()
                               and not (ocr_text or "").strip())):
        if order.get(role, 0) < order["main"]:
            role = "main"
    minor = "minor" in codes
    news = sc_safety.looks_like_news((text or "") + "\n" + (ocr_text or ""))
    med = sc_safety.looks_medical(_blob)
    dom_pol = sc_safety.is_domestic_political(_blob, _cfg) if kind == "政治" else False
    # 第 12 条：区分「画面性化」与「文字只是提到/报道」——
    # 二次元/美图有动漫迹象（视觉判虚构、角色识别追加了二次元标签）且没有 nude 命中才放宽；
    # 文字里出现明确针对性的性化词才拦（新闻/报道体裁不算针对性）。
    # 2026-12-27：分类本身就是「二次元/动漫」时也算二次元画风（不再只靠 OCR 里出现
    # 「二次元」字样——之前 OCR 没那几个字就把二次元图按三次元直接拦了）。
    _cat_s = str(category or "")
    _anime_like = (bool(sf.get("fictional")) or _text_looks_anime(ocr_text or "")
                   or "二次元" in _cat_s or "动漫" in _cat_s)
    _visual_sexual = "nude" in hits
    # 第 16 条：文字/OCR 明确涉未成年带性化、交易、引诱、招募 —— 这些词才算「文字明确性化」；
    # 报道体（news）里的性相关词属于转述案件/科普，不算针对性描述。
    _targeted = (not news) and any(w in _blob for w in (
        "做爱", "性交", "口交", "约炮", "裸照", "裸体", "全裸", "半裸", "色情", "涩图",
        "性暗示", "性化", "调教", "迷奸", "猥亵", "强奸", "轮奸", "卖淫", "援交", "自慰",
        "露点", "脱衣", "脱光", "看片", "啪啪", "性侵", "乱伦", "性感", "裸聊",
        "包养", "招嫖", "福利姬"))
    # 云端高置信纯血腥（非虚构、主体即卖点）→ 直接拦截只做消息通知。
    # 云端判定来自云模型自己的 sensitive_kind/role/fictional；本地 VLM 的 gore 不走这条。
    _cloud_gore_block = bool(engine == "cloud" and kind == "血腥" and role == "main"
                             and not fictional and not _anime_like
                             and not any(h in ("gore",) for h in (sf.get("suspect_hits") or [])))
    d = sc_safety.decide(kind, role, fictional, _cfg, codes=codes, minor=minor,
                         cult_news=news, news=news,
                         minor_from_image=minor_from_image, medical=med,
                         political_domestic=dom_pol, anime=_anime_like,
                         visual_sexual=_visual_sexual, text_targeted=_targeted,
                         cloud_gore_block=_cloud_gore_block)
    # 拦截理由里带上命中的词：只写「因【露骨性描述】被拦」，
    # 用户看到一条病例讨论被拦会一头雾水——他需要知道是哪个字踩的线。
    if d.get("code") and text_detail:
        _w = (text_detail[0].get("hits") or [])[:2]
        if _w:
            d["why"] = f"{d['why']}（命中「{'」「'.join(_w)}」）"
    # 只有低置信疑似、且其余证据都判「放行」时：不静默放走，也不直接扣色情帽子，
    # 退回隔离区并写明「低置信疑似、待人工确认」。有云端时路由会先交云端复核，
    # 云端确认没问题就走上面的正常放行分支，不会进到这里。
    suspect_only = False
    if (suspect_hits or sf.get("force_review")) and d.get("status") == "pending":
        suspect_only = True
        _sk = sc_local.SAFETY_TO_KIND.get(suspect_hits[0], "") if suspect_hits else ""
        if not kind and _sk:
            kind = _sk
        if not kind and "suggestive" in suspect_hits:
            kind = "色情"
        d = {"status": "quarantined", "code": d.get("code") or "",
             "why": "本地安全复核疑似（" + ("、".join(suspect_hits) or "需人工确认")
                    + "）→ 隔离区送审核群人工确认（不单独定罪、不自动投放）",
             "badge": f"安全复核疑似·{_sk or kind or '敏感'} → 待人工"}

    # 2026-12-23 第 12 条：审核群要能说清「哪一层、按什么规则、具体依据是什么」。
    # 全部复用已有字段（云端 reason/sensitive_kind/role、本地 sf.details、器官 why、
    # 文本命中词），不额外让云端多写一个字。
    ev_parts, src_parts = [], []
    _jr = str(judged.get("reason") or "").strip()
    if engine == "cloud":
        src_parts.append("云端模型（定稿）")
    elif engine == "local":
        # 本地定稿：明确写「未调云端」（第 5 条要求判定来源写具体角色/是否调用）
        src_parts.append("本地VLM裁判（本地定稿·未调云端）")
    if _jr:
        ev_parts.append(f"模型理由：{_jr[:90]}")
    if judged.get("sensitive_kind"):
        _jrole = sc_safety.ROLE_LABEL.get(sc_safety.norm_role(judged.get("role")), "")
        ev_parts.append("模型判定：" + "·".join(x for x in (_jrole, str(judged.get("sensitive_kind"))) if x))
    for _dt in (sf.get("details") or []):
        if isinstance(_dt, dict):
            _dw = f"（{_dt.get('why')}）" if _dt.get("why") else ""
            ev_parts.append(f"第{_dt.get('img')}张 本地VLM命中 {'、'.join(_dt.get('hits') or [])}"
                            f" 置信 {float(_dt.get('conf') or 0):.2f}{_dw}")
            if "本地VLM安全预筛" not in src_parts:
                src_parts.append("本地VLM安全预筛")
    _sfw = str(sf.get("why") or "").strip()
    if _sfw:
        ev_parts.append(_sfw[:140])
    _layers = sf.get("layers") or []
    if _layers:
        for _ly in _layers[:9]:
            _lp = _ly.get("person") or {}
            _lo = _ly.get("organ") or {}
            _lv = _ly.get("vlm") or {}
            _oh = ("命中" + str(_lo.get("level") or "")) if _lo.get("ok") and str(_lo.get("level") or "") in ("explicit", "suggestive", "hint") else ("未中" if _lo.get("ok") else "未知")
            _ph = ("命中" if _lp.get("has") else ("未中" if _lp.get("ok") else "未知"))
            _vv = str(_lv.get("verdict") or ("未复核" if not _lv.get("ok") else "—"))
            ev_parts.append(
                f"第{_ly.get('img')}张 人形{_ph}/器官{_oh}"
                f"（{_lo.get('model') or '—'} {float(_lo.get('score') or 0):.0%}）"
                f"/VLM复核[四项]{_vv} {_lv.get('why') or ''}→{_ly.get('decision') or ''}")
        for _lbl in ("人形检测", "器官检测", "本地VLM预筛（四重复核）"):
            if _lbl not in src_parts:
                src_parts.append(_lbl)
    elif "器官检测" in _sfw:
        if "本地器官检测" not in src_parts:
            src_parts.append("本地器官检测")
    if text_detail:
        for _td in text_detail[:2]:
            _hw = "、".join(str(x) for x in (_td.get("hits") or [])[:3])
            _cl = sc_safety.CODES.get(_td.get("code"), (_td.get("code"), "", ""))[0]
            ev_parts.append(f"文本命中 {_cl}" + (f"「{_hw}」" if _hw else ""))
        if "本地规则引擎" not in src_parts:
            src_parts.append("本地规则引擎")
    if suspect_hits:
        ev_parts.append("本地VLM低置信疑似：" + "、".join(suspect_hits))
        if "本地VLM安全预筛（低置信疑似）" not in src_parts:
            src_parts.append("本地VLM安全预筛（低置信疑似）")
    if not src_parts:
        src_parts.append("分类规则")
    _code = d.get("code") or ""
    if _code:
        _rule = f"{sc_safety.code_label(_code)}（{_code}）"
    elif suspect_only:
        # 2026-12-26：隔离依据是「本地安全复核疑似」（VLM 确认性暗示/器官疑似等），
        # 不是角色给了 main + 云端标了色情——别再写成「主体·色情」让人以为云端判的。
        _rule = f"本地安全复核疑似·{kind or '敏感'}"
    elif kind:
        _rule = f"{sc_safety.ROLE_LABEL.get(role, role)}·{kind}"
    else:
        _rule = ""
    # 2026-12-24 追加：卡片「依据」用总结式一句话（模型结论 + 命中图要点 + 文本命中），
    # 逐张逐层的日志（devices/layers/置信度/模型名）只进「/依据」详细版，不再铺在
    # 审核消息里像日志。完整明细仍保留在 evidence / evidence_detail。
    bp: list = []
    _jk = sc_safety.norm_kind(judged.get("sensitive_kind"))
    # 2026-12-26：云端/本地模型没标敏感属性（sensitive_kind 空）时，只写「模型理由：…」，
    # 不再把 role=unknown 渲染成「模型判定：没判出来」——那句会让审核员以为模型判失败了；
    # 实际 没标敏感项 ≠ 没判，隔离可能是本地安全复核疑似触发的（见下一条「本地安全复核疑似」）。
    _jraw = sc_safety.norm_role(judged.get("role"))
    _jrole2 = "" if _jraw == "unknown" else sc_safety.ROLE_LABEL.get(_jraw, "")
    _jr_s = re.sub(r"\s+", " ", _jr).strip()[:44]
    _jt = "·".join(x for x in ((_jrole2 or "身份没判出来") if _jk else "", _jk) if x)
    if _jt and _jr_s:
        bp.append(f"模型判定：{_jt}（{_jr_s}）")
    elif _jt:
        bp.append(f"模型判定：{_jt}")
    elif _jr_s:
        bp.append(f"模型理由：{_jr_s}"
                  + ("（云端没标敏感属性）" if any("云端" in str(x) for x in src_parts) else ""))
    if _layers:
        _hit_bits, _n_ok = [], 0
        for _ly in _layers[:9]:
            _lv = _ly.get("vlm") or {}
            _vv = str(_lv.get("verdict") or "")
            _dec = str(_ly.get("decision") or "")
            _flags = [lbl for k, lbl in (("closeup", "人体特写"), ("suggestive", "性暗示"),
                                         ("minor_suspect", "幼态/涉未成年"), ("gore", "血腥"))
                      if _lv.get(k)]
            _bad_dec = any(k in _dec for k in ("隔离", "拦截", "送审", "敏感", "待审", "复核", "人工"))
            # 「误判可能」且判了放行 → 不算命中（图上即使有 closeup 标记也只是复核结论为误判）
            if _vv == "误判可能" and not _bad_dec:
                _n_ok += 1
                continue
            _key = (_vv in ("确认", "疑似存疑", "无法判断") or bool(_flags) or _bad_dec)
            if not _key:
                _n_ok += 1
                continue
            _s = f"第{_ly.get('img')}张"
            if _flags:
                _s += " " + "、".join(_flags)
            if _vv:
                _s += f"（VLM{_vv}）"
            if _dec:
                _s += f"→{_dec}"
            _hit_bits.append(_s)
        if _hit_bits:
            bp.extend(_hit_bits[:2])
            if len(_hit_bits) > 2:
                bp.append(f"另{len(_hit_bits) - 2}张命中")
            if _n_ok:
                bp.append(f"其余{_n_ok}张未命中")
        elif _n_ok:
            bp.append(f"{_n_ok}张图均未命中")
    elif sf.get("details"):
        _dts = [x for x in (sf.get("details") or []) if isinstance(x, dict)]
        for _dt in _dts[:2]:
            _dw = f"（{str(_dt.get('why') or '').strip()[:20]}）" if _dt.get("why") else ""
            bp.append(f"第{_dt.get('img')}张 VLM命中{'、'.join(_dt.get('hits') or [])}"
                      f" 置信{float(_dt.get('conf') or 0):.2f}{_dw}")
        if len(_dts) > 2:
            bp.append(f"另{len(_dts) - 2}张命中")
    elif _sfw:
        bp.append(re.sub(r"\s+", " ", _sfw)[:60])
    if text_detail:
        for _td in text_detail[:2]:
            _hw = "、".join(str(x) for x in (_td.get("hits") or [])[:3])
            _cl = sc_safety.CODES.get(_td.get("code"), (_td.get("code"), "", ""))[0]
            bp.append(f"文本命中{_cl}" + (f"「{_hw}」" if _hw else ""))
    if suspect_hits:
        bp.append("本地安全复核疑似：" + "、".join(suspect_hits))
    _ev_brief = "；".join(bp)
    if len(_ev_brief) > 150:
        _ev_brief = _ev_brief[:149].rstrip("；，,。") + "…"
    if not _ev_brief:
        _ev_brief = re.sub(r"\s+", " ", str(d.get("why") or ""))[:120]
    return {"kind": kind, "role": role, "fictional": fictional, "minor": minor,
            "codes": codes, "status": d["status"], "code": d["code"],
            "why": d["why"], "badge": d["badge"],
            # 拦截是「连图都不留」，隔离是「留着原图等你看」——
            # 涉未成年新闻放宽成隔离区之后，图必须留着，否则手动转发无内容可发
            "keep_image": d["status"] != "blocked",
            "layer": " + ".join(src_parts),
            "rule": _rule,
            "evidence": "；".join(ev_parts)[:800],
            "evidence_brief": _ev_brief,
            "evidence_detail": "；".join(ev_parts)[:2400],
            "suspect_only": suspect_only,
            "suspect_hits": suspect_hits}


def sensitive_status(category: str, cfg: dict | None = None) -> str:
    """只有类别、没有身份信息时的粗判。真流程请用 _verdict()，那个才看得到 role。"""
    cfg = cfg or _cfg
    if category not in sc_safety.KINDS:
        return "pending"
    return sc_safety.decide(category, "unknown", False, cfg)["status"]


def disposition_of(status: str, score: float = 0, category: str = "",
                   route: str = "", cfg: dict | None = None, defer: str = "",
                   engine: str = "", extra: dict | None = None) -> str:
    """把库里的粗状态翻成面板上的一句人话。

    status 是机器状态（pending/staged/...），disposition 是给人看的解释。
    以前前端直接拿 status 当文案，于是所有 pending 都显示"待投"，
    但其中一大半是因为分类关着、分数不够、或者根本没投过——数字对不上就是这么来的。

    defer 是库里的 defer_reason。staged 有两种：真发到中转群的，和
    「判成仅中转但还没投递」的（defer=待发中转）。两者都说「待你确认」是假的，
    后者在中转群里根本看不到，得先发出去。
    """
    cfg = cfg or _cfg
    # 兜底值和 schema 默认保持一致（5），别在这里另写一个 6——缺键时两处说法不同，
    # 面板显示「差 1 分」、引擎按另一条线判，就是这种小分歧攒出来的。
    thr = float(cfg.get("score_threshold", 5) or 5)
    st = (status or "").strip()
    # 分类被删掉/改名后，旧候选还挂在老名字上。cat_rule 会回落到 _default
    # （enabled=True），于是它看起来一切正常、却永远轮不到投放。面板上直接说破，
    # 比让人对着一条不动的条目猜要好。
    gone = bool(category) and not cat_exists(category)
    if st == "expired":
        if "内容时效" in str(defer or ""):
            return str(defer or "超过内容时效，不再自动补发")
        return "中转待审超时，本地副本已丢弃"
    if st == "staged":
        # 已经在群里了，状态不该被门槛改写；但门槛一改，人需要知道
        # 「现在这条还配不配放行」。以前这里恒返回一句「仅中转待你确认」，
        # 于是调完门槛再看列表，一个字的差别都没有，像配置没生效。
        if defer == "待发中转":
            # 这条还没送到中转群。说「待你确认」会让人去中转群找，找不到。
            return "等发中转（还没进中转群）"
        if gone:
            return "已中转 · 分类已删"
        if not category:
            # 没带分类就无从算门槛（score 的默认 0 也不能当真的分数），
            # 硬算会得出「差 5.0 分」这种看着像事实、实际是默认值的假话。
            return "仅中转待你确认"
        floor = effective_floor(category)
        gap = floor - float(score or 0)
        return f"已中转 · 差 {gap:.1f} 分" if gap > 1e-9 else "仅中转待你确认"
    if st == "quarantined":
        if defer == MINOR_NEWS_DEFER:
            # 涉未成年（报道/科普打码/拿不准/非性化幼态）：不直接拦死，也绝不自动投放，等你亲手确认
            return "涉未成年 · 待人工确认 · 不自动发"
        if defer == PORN_MAIN_DEFER:
            # 判准了，留着是为了让你复核尺度。不点就永远不出去。
            return "色情主体 · 不会自动发 · 待你处理"
        return "本地隔离待处理"
    if st == "blocked":
        return "敏感已拦截"
    if st == "published":
        return "已投"
    if st == "dup_target":
        return "目标已有同款"
    if st == "dup_pending":
        return "待投重复（与已有待投相同）"
    if st in ("dup_store", "dup_text"):
        return "重复跳过"
    if st == "withdrawn":
        return "原消息已撤回"
    if st == "no_image":
        return "图片丢失"
    if st == "deferred":
        return "等谷时精修"
    if st == "rejected_low":
        # 以前拿全局 score_threshold 算，但这条是路由阶段按 share.api_floor 判掉的，
        # 两个数不是一回事，面板会显示「差 3 分」而实际只差 1 分。
        # 现在按「它所属分类的投放门槛」算，面板说差几分就是真差几分。
        floor = effective_floor(category) if category else thr
        d = floor - float(score or 0)
        if not cat_rule(category)["enabled"]:
            # 分类关着的时候，差几分不是主要矛盾——先让人知道开关没开
            return "分类已关 · 分数够" if d <= 1e-9 else "分类已关"
        if d <= 1e-9:
            # 只可能是「重判还没跑」——让人知道这条其实已经够线了，
            # 别再当成永久废件。
            return "分数够线·待重判"
        return f"差 {d:.1f} 分"
    if st == "rejected_dead":
        return "低分丢弃"
    if st == "pending":
        if gone:
            return "分类已删"
        rule = cat_rule(category)
        if not rule["enabled"]:
            return "分类已关"
        floor = effective_floor(category)
        if float(score or 0) < floor:
            return f"差 {floor - float(score or 0):.1f} 分"
        if borderline_block(score, category, engine, extra):
            # 擦线：分数刚够，但没有任何一方给出「值得发」的证据。
            # 面板必须说清它为什么停在这，否则看起来像发不出去的 bug。
            return f"擦线 {float(score or 0):g} 分 · 待你确认"
        return "达标待投"
    return st


def _gate_signature(cfg: dict | None = None) -> tuple:
    """门槛指纹：这三样一变，池子里每条「够不够线」的结论就都该重算。

    分数是判分那一刻定死的，门槛却是随时会改的配置。把门槛状态单独抽成
    一个可比较的元组，热更新时比一下就知道要不要重判，不用去 diff 整份配置。
    """
    c = cfg or _cfg
    cats = c.get("categories") or {}
    cat_sig = tuple(sorted(
        (k, bool((v or {}).get("enabled", True)),
         None if (v or {}).get("min_score") is None else round(float((v or {}).get("min_score")), 2))
        for k, v in cats.items() if not str(k).startswith("_")))
    return (round(float(c.get("score_threshold", 5) or 5), 2), cat_sig,
            str((c.get("mode") or {}).get("engine") or ""))


def regate_pool(*, dry_run: bool = False) -> dict:
    """按当前门槛把池子里的旧条目重判一遍，够线的从 rejected_low 捞回 pending。

    为什么需要这个：门槛（score_threshold / 分类 min_score）是「什么时候发」
    的判据，不是「这条值几分」的判据。分数在判分那一刻就定死了，门槛却随时会改。
    以前只有新消息走新门槛，老条目卡在 rejected_low 里永远出不来——把分类门槛
    从 6 降到 5，面板上一条都不动，用户只能以为「改了没用」。

    只动 rejected_low：
      · 现在够门槛、分类也开着 → 改回 pending（复活）
      · 分类关着 → 原样留着，等分类打开再捞
      · 够全局及格线、但被自己分类更高的 min_score 压住 → 不动，单独报出来
    不碰 staged / published / quarantined / blocked / deferred / dup_target：
    这些是「已经做过动作」的状态，重判等于抹掉事实。

    第三种要单独报，是因为它是「改了没反应」的另一半答案：把及格线从 5 调到 4，
    但「搞笑」的 min_score 还是 6，有效门槛 max(4,6)=6 根本没动。用户看不到任何
    变化，会以为重判没跑。stuck 就是告诉他「不是没跑，是被 XX 的分类门槛压着」。

    返回计数给日志和面板用；dry_run 只算不改，测试拿它当断言。
    """
    revive, still_closed, checked = [], 0, 0
    stuck: dict = {}          # 分类 → 被自己门槛压住的条数
    demote: list = []         # 门槛提高后不再够线的待投
    base = float(_cfg.get("score_threshold", 5) or 5)
    rw = _cfg.get("resweep") or {}
    cap = int(rw.get("max_promote_per_day", 10) or 0)
    budget = cap
    today = datetime.now().strftime("%Y-%m-%d")
    with db() as conn:
        rows = conn.execute(
            "SELECT id, category, score FROM candidate_pool WHERE status='rejected_low'").fetchall()
        for r in rows:
            checked += 1
            cat = r["category"] or ""
            if not cat_exists(cat) or not cat_rule(cat)["enabled"]:
                still_closed += 1
                continue
            score = float(r["score"] or 0)
            floor = effective_floor(cat)
            if score + 1e-9 >= floor:
                revive.append(int(r["id"]))
            elif score + 1e-9 >= base:
                # 过了及格线，却过不了这个分类自己那条更严的线
                stuck[cat] = stuck.get(cat, 0) + 1

        # 反向：门槛**提高**时，原来够线的待投要退回低分档。
        # 不删、不静默丢——状态改成 rejected_low 并写清原因，下次门槛降回来还能捞。
        for r in conn.execute("SELECT id, category, score FROM candidate_pool "
                              "WHERE status='pending'").fetchall():
            cat = r["category"] or ""
            if not cat_exists(cat) or not cat_rule(cat)["enabled"]:
                demote.append((int(r["id"]), "分类已关闭"))
                continue
            if float(r["score"] or 0) + 1e-9 < effective_floor(cat):
                demote.append((int(r["id"]),
                               f"{float(r['score'] or 0):g} 分低于门槛 {effective_floor(cat):g}"))

        # 每日补发上限：一次放开刷屏比「漏发几条」糟糕得多
        if cap > 0 and revive:
            try:
                row = conn.execute("SELECT promoted FROM resweep_day WHERE day=?", (today,)).fetchone()
                used = int(row["promoted"] if row else 0)
            except Exception:  # noqa: BLE001
                used = 0
            budget = max(0, cap - used)
            skipped = max(0, len(revive) - budget)
            revive = revive[:budget]
        else:
            skipped = 0

        if revive and not dry_run:
            for i in range(0, len(revive), 400):
                chunk = revive[i:i + 400]
                conn.execute("UPDATE candidate_pool SET status='pending', defer_reason='' "
                             "WHERE id IN (%s)" % ",".join("?" * len(chunk)), tuple(chunk))
            conn.execute("INSERT INTO resweep_day (day, promoted) VALUES (?,?) "
                         "ON CONFLICT(day) DO UPDATE SET promoted=promoted+?",
                         (today, len(revive), len(revive)))
        if demote and not dry_run:
            for cid, why in demote[:2000]:
                conn.execute("UPDATE candidate_pool SET status='rejected_low', defer_reason=? "
                             "WHERE id=?", (f"门槛重算：{why}", cid))
    return {"checked": checked, "revived": len(revive), "closed": still_closed,
            "stuck": stuck, "base": base, "ids": revive[:50],
            "demoted": len(demote), "budget": budget, "skipped": skipped}


def _pre_verdict(local: dict, sf: dict, category: str, body: str, ocr_text: str,
                 n_images: int) -> dict | None:
    """本地证据是否已经把结局定死了（拦截 / 隔离）。

    定死了就别再花一次云端：主体·色情走隔离区、涉未成年直接拦，这两条路
    一个群都发不出去，云端判它 9 分还是 3 分，结局都是「等你看一眼」。
    这类图一天几十张，每张多付一次视觉 token，除了让面板显示成「云端定稿」、
    让人以为本地模型没干活之外，没有任何收益。

    判据不是「预筛报了 nude」，而是先拿本地证据跑一遍判定：
    省一次调用不能把「本来该隔离的」换成「本地分直接发出去」。
    """
    if not ((sf or {}).get("hits") or (sf or {}).get("role")):
        return None
    vd = _verdict(category, local, sf, body, ocr_text, n_images=n_images)
    if vd.get("suspect_only"):
        # 只有低置信疑似：不算本地定死，留给路由——有云端就交云端带图复核。
        # 例外：VLM 已经「确认」性暗示（confirmed_suspect），结论就是隔离待人工，
        # 云端再看一眼也改不了结局 → 本地定死，省一次视觉 token。
        if not (sf or {}).get("confirmed_suspect"):
            return None
    if vd["status"] in ("blocked", "quarantined") and (vd["minor"] or vd["kind"]):
        return vd
    return None


def should_escalate_to_cloud(route: str, local: dict, kw_hit: bool,
                             has_images: bool = False) -> bool:
    """本地模型不可用时，这一条该不该改走云端。

    只有三种同时成立才升级：
      · 分是启发式猜的（score_kind=heuristic），不是模型真判的
      · 云端有 key 可用
      · 关键词没命中（那是用户明确要的，分由配置给定，不需要模型再判一遍）
    第三条件之外还有一条分岔，是这里最容易写错的一处：
      · 纯文字：启发式至少读得到正文，只有「本来就走本地」时才值得再花一次云端的钱；
      · 有图：启发式**看不见画面**，它给的分和分类都是拿配文瞎猜的。
        这种分不能用来判死，也不能用来定名义——必须让云端看一眼图。
        以前这里一刀切要求 route=="local"，而 3.7 分早就被判成 reject_low 了，
        于是所有「本地模型离线时的图片消息」都带着「见闻 3.7」进了死档。
    """
    if kw_hit:
        return False
    if str((local or {}).get("score_kind") or "") != "heuristic":
        return False
    if not sc_vlmapi.primary(_cfg):
        return False
    if has_images:
        return True
    return route == "local"


# 类间轮转的两个常数。分数只在分类内比，跨分类比的是「这个分类等了多久」。
_DEBT_FULL_SEC = 6 * 3600      # 等待满额：没发过的分类按这个算，不是无限（否则新分类永远霸屏）
_CAT_ROWS_PER_CAT = 40         # 每个分类只取自己前面的几条，避免全表扫


def _seconds_since(ts: str, now: datetime | None = None) -> float:
    """'YYYY-mm-dd HH:MM:SS' → 距今秒数。解析失败返回 0，坏数据不能把调度卡住。"""
    if not ts:
        return 0.0
    try:
        t = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return 0.0
    return max(0.0, ((now or datetime.now()) - t).total_seconds())


def category_idle(conn, now: datetime | None = None) -> dict:
    """每个分类「上次发出距今多久」（秒）。

    这是「类间不比分」的落点：同一条内容在搞笑里 7 分、在见闻里 7 分，
    两把尺子不一样，直接比分数没有意义；但「见闻已经 3 小时没轮到」是
    客观的、同量纲的，用它决定先发谁既公平又不会饿死低分上限的分类。

    staged 一起算：stage_first 默认开着，内容进了中转群就已经占掉一次节奏，
    不把那一次算进去，开了中转就等于轮转失效。
    """
    now = now or datetime.now()
    out = {}
    for r in conn.execute(
            "SELECT category, MAX(published_at) AS ts FROM candidate_pool "
            "WHERE status IN ('published','staged') "
            "AND published_at IS NOT NULL AND published_at<>'' GROUP BY category"):
        out[str(r["category"] or "")] = _seconds_since(r["ts"], now)
    return out


def _published_today_map(conn) -> dict:
    """今天各来源群已发几条。一次查完，别在循环里逐条打 DB。"""
    return {int(r["source_group"] or 0): int(r["c"] or 0) for r in conn.execute(
        "SELECT source_group, COUNT(*) c FROM candidate_pool WHERE status='published' "
        "AND date(published_at)=date('now','localtime') GROUP BY source_group")}


def _border_skip(conn, r) -> str:
    """擦线的条目从自动发送里摘出来。返回理由（空串=可以发）。

    只写一次 defer_reason 和日志：pick_candidate 每 10 秒跑一轮，
    同一条擦线内容会反复被扫到，不能每轮刷一行。
    """
    try:
        extra = (json.loads(r["extra"] or "{}")
                 if ("extra" in r.keys() and r["extra"]) else {})
    except (ValueError, TypeError):
        extra = {}
    defer = r["defer_reason"] if "defer_reason" in r.keys() else ""
    why = borderline_block(r["score"], r["category"], str(r["engine"] or ""), extra)
    if not why:
        return ""
    if "擦线" not in str(defer or ""):
        conn.execute("UPDATE candidate_pool SET defer_reason=? WHERE id=?", (why, r["id"]))
        log(f"[border] 跳过 #{r['id']}（{r['category']} {float(r['score']):g} 分）：{why}")
    return why


_STORY_BAD = ("rejected_low", "rejected_dead", "blocked", "quarantined", "held_story")


def _story_multi(story_key: str, agg: dict | None = None) -> bool:
    """这条候选是不是「一张合并记录里的几份之一」。

    story_key 只在合并聊天记录/转发卡上才会被写（见 process_source_event）：
    一张卡就是一条史，拆成几组也得同进同退。搬运型连发根本拿不到 key，
    这里直接 False —— 各判各的、各发各的（2026-12-14 用户纠正）。

    两个来源都算：
      · 这张卡被拆组、兄弟还没入库：靠 agg.split + agg.forward；
      · 库里已经有同 story_key 的候选。
    """
    if agg and agg.get("split") and agg.get("forward"):
        return True
    if not story_key:
        return False
    try:
        with db() as conn:
            row = conn.execute("SELECT COUNT(*) n FROM candidate_pool WHERE story_key=?",
                               (story_key,)).fetchone()
        return int((row["n"] if row is not None else 0)) > 0
    except Exception:  # noqa: BLE001
        return False


def _story_sweep() -> int:
    """整组收口：一张合并记录里有任何一份没过，剩下的也不发，改判「隔离」等人看。

    用户 2026-12-14 定下的口径：
      · 合并聊天记录这种「一张卡就是一条史」的，一刀切可以（缺一份就不成内容）；
      · 但**必须进隔离**，留人工判断的余地——不能静默压在池子里谁也不知道。
      · 搬运型连发不适用：那不是一条史，各发各的（story_key 本来就是空的）。

    只动 pending；已发/已隔离的不重复推审核群。
    """
    n = 0
    try:
        with db() as conn:
            rows = conn.execute(
                "SELECT p.id, p.source_group, p.score, p.category, p.story_key "
                "FROM candidate_pool p "
                "WHERE p.status='pending' AND p.story_key<>'' AND EXISTS ("
                "  SELECT 1 FROM candidate_pool s WHERE s.story_key=p.story_key "
                "  AND s.id<>p.id AND s.status IN ('rejected_low','rejected_dead','blocked','quarantined')"
                ")").fetchall()
            rows = [dict(r) for r in rows]
        for r in rows:
            with db() as conn:
                conn.execute(
                    "UPDATE candidate_pool SET status='quarantined', route='quarantined', "
                    "defer_reason='同一张合并记录里有一份没过（拦截/低分），整组进隔离等人看' "
                    "WHERE id=?", (r["id"],))
            n += 1
        if n:
            log(f"[story] 整组收口：{n} 条因为同一张合并记录里另有内容没过，改判隔离（推审核群）")
            _story_notify(rows)
    except Exception as exc:  # noqa: BLE001
        log(f"[story] 收口失败（不影响投放）：{exc}")
    return n


def _story_notify(rows: list) -> None:
    """收口进隔离的那几条推到审核群——不然「整组隔离」只留在本机面板里。"""
    if not rows:
        return
    gid = int(_cfg.get("review_group") or 0)
    if not gid:
        return
    try:
        group_name = OB.get_group_name(int(rows[0].get("source_group") or 0)) if OB else ""
    except Exception:  # noqa: BLE001
        group_name = ""
    for r in rows[:3]:
        try:
            with db() as conn:
                raw = conn.execute(
                    "SELECT r.image_path, r.image_paths, r.created_at AS ra FROM candidate_pool p "
                    "JOIN raw_messages r ON r.id=p.raw_message_id WHERE p.id=?",
                    (r["id"],)).fetchone()
            imgs = []
            if raw is not None:
                try:
                    imgs = [p for p in json.loads(raw["image_paths"] or "[]") if p]
                except Exception:  # noqa: BLE001
                    imgs = [raw["image_path"]] if raw["image_path"] else []
            txt = _review_text(
                {"status": "quarantined"},
                category=str(r.get("category") or ""),
                score=r.get("score"),
                reason="同一张合并记录里另一份没过（拦截/低分）→ 整组隔离",
                group_name=group_name, group=str(r.get("source_group") or ""),
                title="整组隔离",
                cid=int(r["id"]),
                sent_at=str((raw["ra"] if raw is not None else "") or "")[:19],
                layer="安全判定（隔离记录）",
                rule="同一张合并记录另一份没过 → 整组隔离",
                evidence="同一 story 组里有一份被拦截/低分，整组按设置不发；要发就点这一条",
            )
            notify_review(txt, imgs, bundle=len(imgs) > 3, cid=int(r["id"]))
        except Exception as exc:  # noqa: BLE001
            log(f"[story] 推审核群失败（不影响投放）：{exc}")


def pick_candidate(conn):
    """从达标候选里挑一条发。

    排序故意分成两层，不跨分类比分数：
      · 类内：同一分类内按分数降序（同分看来源信用，再按先来后到）
      · 类间：比「这个分类等了多久」，等最久的先轮上（weight 是轮转频率）

    以前是全局 ORDER BY score DESC LIMIT 300 + weight 直接加在分数上：
    9 分的搞笑会把 7 分的见闻永远压在候选集尾巴，而这两把尺子根本不可比。
    更糟的是 LIMIT 300 先按分截断，低分上限的分类（日常最多 6）连进循环的
    机会都没有——那不是排序，是饿死。
    """
    _expire_stale(conn)
    cutoff = _stale_cutoff()
    cats = [r["category"] for r in conn.execute(
        "SELECT DISTINCT category FROM candidate_pool WHERE status='pending' AND category<>''")]
    if not cats:
        return None

    idle = category_idle(conn)
    quota = _published_today_map(conn)
    cap = int(_cfg["max_per_source_per_day"])
    # 打开中转时，攒批分类走批处理，不参与单条轮转
    batch_cats = set(_cfg.get("batch_categories") or []) if _cfg.get("staging_group") else set()

    best, best_key = None, None
    # 两轮：先在所有 weight>0 的分类里轮；都没有达标时，才让 weight=0 的分类上。
    # weight=0 的语义是「不占常规名额」，不是「永远不发」——所以放第二轮兜底。
    for pass_no in (0, 1):
        for cat in cats:
            if cat in batch_cats:
                continue
            if not cat_exists(cat):
                # 分类被删了/改名了：这条候选没有合法名义，别投出去
                continue
            rule = cat_rule(cat)
            if not rule["enabled"]:
                continue
            w = float(rule["weight"] or 0)
            if (pass_no == 0) == (w <= 0):
                continue
            floor = effective_floor(cat)
            rows = conn.execute(
                "SELECT p.*, r.content_text AS content_text, r.image_path AS image_path, "
                "r.image_paths AS image_paths, r.video_urls AS video_urls, "
                "r.card_json AS card_json, r.seg_order AS seg_order, "
                "r.source_msg_id AS source_msg_id, r.forward_nodes AS forward_nodes, "
                "r.forward_summary AS forward_summary, r.seg_order AS seg_order, "
                "COALESCE(s.credit_score,0) AS credit "
                "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                "LEFT JOIN source_credit s ON s.group_id = p.source_group "
                "WHERE p.status='pending' AND p.category=? AND p.score >= ? "
                "AND COALESCE(r.created_at, p.created_at, '9999') >= ? "
                # 整组同进同退：同一条史还有没判完的（new/deferred），这条先压着。
                # 判完就放行；整组里有人没过，由 _story_sweep 统一改判，轮不到这里发。
                "AND NOT EXISTS (SELECT 1 FROM candidate_pool s "
                "  WHERE s.story_key<>'' AND s.story_key=p.story_key AND s.id<>p.id "
                "  AND s.status IN ('new','deferred')) "
                "ORDER BY p.score DESC, credit DESC, p.id ASC LIMIT ?",
                (cat, floor, cutoff, _CAT_ROWS_PER_CAT)).fetchall()
            rows = [r for r in rows if quota.get(int(r["source_group"] or 0), 0) < cap]
            # 擦线（刚够线、没人给出「值得发」的证据）不自动发，留在待投里等人看。
            rows = [r for r in rows if not _border_skip(conn, r)]
            if not rows:
                continue
            # 等多久：发过的看「距上次发出」（发完归零，自然让位给下一个分类）；
            # 从没发过的先给一个满额再加它最老那条的积压时间——首批里谁压得久谁先，
            # 否则新库里所有分类 idle 都是 0，轮转等于按分类名字典序，等于没轮转。
            if cat in idle:
                wait = min(idle[cat], _DEBT_FULL_SEC)
            else:
                wait = _DEBT_FULL_SEC + _seconds_since(min((r["created_at"] or "") for r in rows))
            key = (w * wait) if pass_no == 0 else wait
            if best_key is None or key > best_key:
                best, best_key = rows[0], key
        if best is not None:
            return best
    return None



def _disclaimer_ok() -> bool:
    return bool((_cfg.get("legal") or {}).get("accepted"))


def _row_card_payloads(row) -> list:
    """候选行里保存的原始分享卡片（B站/小黑盒/贴吧小程序 json 段）。没有返回 []。"""
    try:
        if not (hasattr(row, "keys") and "card_json" in row.keys()):
            return []
        raw = row["card_json"] or ""
    except Exception:  # noqa: BLE001
        return []
    if not raw:
        return []
    try:
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    if isinstance(d, dict):
        d = [d]
    return [x for x in d if isinstance(x, dict) and x]


def _send_share_card_to(row, targets, tag: str = "card") -> tuple:
    """把原始分享卡片原样发给目标（send_group_msg/private_msg 的 json 段）。
    返回 (成功标签列表, 失败原因列表, 标签→发出消息 id)。失败不抛异常。"""
    cards = _row_card_payloads(row)
    ok, errs, mids = [], [], {}
    if not cards or OB is None:
        return ok, errs, mids
    for t in targets or []:
        label = f"{t.get('kind')}:{t.get('id')}"
        if str(t.get("kind") or "group") == "group":
            _okh, _hwhy = _hot_gate(t["id"], label)
            if not _okh:
                errs.append(f"{label}：{_hwhy}")
                continue
        is_group = t.get("kind") == "group"
        act = "send_group_msg" if is_group else "send_private_msg"
        base = {"group_id": t["id"]} if is_group else {"user_id": t["id"]}
        got = 0
        for data in cards[:2]:
            try:
                d = OB.call(act, {**base, "message": [{"type": "json", "data": data}]}, timeout=90) or {}
                if isinstance(d, dict) and d.get("message_id") is not None:
                    mids.setdefault(label, []).append(d.get("message_id"))
                got += 1
                time.sleep(0.5)
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{label}：分享卡片发送失败：{str(exc)[:120]}")
                log(f"[{tag}] #{row['id']} 分享卡片发往 {label} 失败：{str(exc)[:120]}")
                break
        if got:
            ok.append(label)
    return ok, errs, mids


def _direct_forward_all(message_id, targets, out_ids: dict | None = None, errs: list | None = None) -> list:
    """把「原合并聊天记录卡片」原样转到目标。返回成功的目标标签。

    OneBot 标准没有这个动作，NapCat / SnowLuma 这类实现提供
    forward_group_single_msg / forward_friend_single_msg。
    调用失败不抛：调用方会回退到「重建一张卡」或「文字+图片」。
    out_ids 传了就填 label → 目标群那张卡的 message_id，引用回复靠它反查来源。
    """
    ok = []
    if not message_id or not OB:
        if OB is None:
            log("[fwd] 直转原卡片做不了：协议端没连上")
        return ok
    for t in targets or []:
        label = f"{t['kind']}:{t['id']}"
        try:
            if t["kind"] == "group":
                d = OB.call("forward_group_single_msg",
                            {"group_id": t["id"], "message_id": int(message_id)},
                            timeout=120) or {}
            else:
                d = OB.call("forward_friend_single_msg",
                            {"user_id": t["id"], "message_id": int(message_id)},
                            timeout=120) or {}
            if out_ids is not None and isinstance(d, dict) and d.get("message_id"):
                out_ids.setdefault(label, []).append(d["message_id"])
            ok.append(label)
            time.sleep(0.6)
        except Exception as exc:  # noqa: BLE001
            log(f"[fwd] 直转原卡片到 {label} 失败: {str(exc)[:80]}")
            if errs is not None:
                errs.append(f"{label}：直转原卡片失败：{str(exc)[:120]}")
    return ok


def _text_sig(text: str) -> str:
    """文字指纹：去掉空白/标点/大小写差异，用来识别「同一条文字被转了两次」。"""
    t = re.sub(r"[\s\u3000]+", "", str(text or ""))
    t = re.sub(r"[，。！？!?,.;；:：、“”\"'（）()【】\[\]<>《》…~～·\-—_]+", "", t)
    return t.lower()


def _text_already_published(conn, text: str) -> int:
    """同样的纯文字内容已经发过（7 天内）→ 返回旧候选 id；否则 0。"""
    sig = _text_sig(text)
    if len(sig) < 8:
        return 0
    try:
        rows = conn.execute(
            "SELECT id, content_text FROM candidate_pool WHERE status='published' "
            "AND content_text IS NOT NULL AND content_text<>'' AND published_at>=? "
            "ORDER BY id DESC LIMIT 300",
            ((datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S"),)).fetchall()
    except Exception:  # noqa: BLE001
        return 0
    for r in rows:
        if _text_sig(r["content_text"]) == sig:
            return int(r["id"])
    return 0


# ---------------------------------------------------------------- 热聊避让（目标群延迟投放）
# 2026-12-20：目标群正聊得热火朝天时插一张卡容易被当刷屏。复用现有调度轮，
# 不另起检测循环：协议端事件流里按目标群维护滑动窗口消息计数，「准备投放」时查一眼；
# 热聊中就留在原队列（等待计时继续累积，类间轮转公平性不受影响），
# 超过 max_delay_seconds 强制放行，避免永远发不出去。按 target_id 分桶统计，私聊不适用。
_HOT_CHAT_WIN: dict = {}          # 群 id -> [(ts, sender, msg_id), ...]
_HOT_SELF_IDS: dict = {}          # 我们发出去的 message_id -> ts（exclude_self 用）
_HOT_BLOCKED_SINCE: dict = {}     # 群 id -> 首次因热聊被压的时间
_HOT_BLOCKED_N: dict = {}         # 群 id -> 热聊期间累计被压条数
_HOT_MERGE_CARD: dict = {}        # 群 id -> 因预计刷屏而要求合并转发卡的时间戳
_HOT_LOCK = threading.Lock()


def _hot_cfg() -> dict:
    hc = _cfg.get("hot_chat_deferral") or {}

    def _i(k, d):
        try:
            return int(float(hc.get(k, d)))
        except (TypeError, ValueError):
            return d

    def _f(k, d):
        try:
            return float(hc.get(k, d))
        except (TypeError, ValueError):
            return d
    return {"enabled": bool(hc.get("enabled", False)),
            "window": max(10, _i("window_seconds", 120)),
            "min_msgs": max(1, _i("min_messages", 8)),
            "max_delay": max(30, _i("max_delay_seconds", 600)),
            # 统计排除机器人自己已删除配置项：恒开（否则刚发一条就自我触发避让，形成抖动）
            "exclude_self": True,
            # 2026-12-23 第 12 条：到窗口上限仍在热聊 → 刷屏判断
            "screen_guard": bool(hc.get("screen_guard", True)),
            "chars_per_line": max(8, _i("text_chars_per_line", 24)),
            "image_lines": max(0.0, _f("image_lines", 6.0)),
            "card_lines": max(0.0, _f("card_lines", 4.0)),
            "lines_per_page": max(5, _i("lines_per_page", 18)),
            # 2026-12-26：「正常发上限」「会刷屏阈值」二合一，只留 flood_threshold_screens
            #（< 阈值正常发，≥ 阈值按 overflow_action 处理）
            "flood": max(0.5, _f("flood_threshold_screens", 3.0)),
            "overflow_action": str(hc.get("overflow_action") or "card").lower()}


def _screen_occupancy(text: str, n_images: int = 0, has_card: bool = False,
                      cfg: dict | None = None) -> dict:
    """估算一条内容发出去会占目标群多少屏（2026-12-23 第 12 条）。

    预计屏幕占用长度 = 文本行数 + 图片/卡片占位行数；
    屏数 = 占用行数 ÷ 每屏基准行数（默认 18 行/屏）。
    < 刷屏阈值（默认 3 屏）正常发；≥ 阈值视为会刷屏 → 按配置合并转发卡/延后/送审。
    """
    c = cfg or _hot_cfg()
    cpl = max(8, int(c.get("chars_per_line") or 24))
    lines = 0
    for ln in str(text or "").splitlines() or [""]:
        lines += max(1, int((len(ln) + cpl - 1) / cpl)) if ln else 1
    lines += int(n_images or 0) * float(c.get("image_lines") or 6.0)
    if has_card:
        lines += float(c.get("card_lines") or 4.0)
    lpp = max(5, int(c.get("lines_per_page") or 18))
    return {"lines": round(float(lines), 1), "screens": round(float(lines) / lpp, 2),
            "lines_per_page": lpp}


def _hot_msg_info(row) -> dict:
    """从候选/消息行里取刷屏判断需要的信息（文本、图片数、是否卡片）。"""
    txt, n, card = "", 0, False
    try:
        txt = str(row["content_text"] or "")
    except Exception:  # noqa: BLE001
        txt = ""
    try:
        n = len(json.loads(row["image_paths"] or "[]"))
    except Exception:  # noqa: BLE001
        n = 0
    try:
        if not n and row["image_path"] and os.path.exists(str(row["image_path"])):
            n = 1
    except Exception:  # noqa: BLE001
        pass
    try:
        fn = str(row["forward_nodes"] or "").strip()
        card = bool(fn and fn not in ("[]", "null", "None"))
    except Exception:  # noqa: BLE001
        pass
    return {"text": txt, "images": n, "card": card}


def _hot_take_merge(gid) -> bool:
    """消费「因预计刷屏需要合并转发卡」的提示（一次性，60 秒内有效）。"""
    try:
        g = int(gid)
    except (TypeError, ValueError):
        return False
    with _HOT_LOCK:
        t = _HOT_MERGE_CARD.pop(g, 0)
    return bool(t and time.time() - t <= 60)


def _hot_note_event(group_id: int, sender: int, msg_id) -> None:
    """协议端每条群消息都记一笔（3 秒调度轮之外零成本，只在内存里滑窗）。"""
    hc = _hot_cfg()
    now = time.time()
    with _HOT_LOCK:
        if hc["exclude_self"] and msg_id is not None:
            try:
                if int(msg_id) in _HOT_SELF_IDS:
                    return
            except (TypeError, ValueError):
                pass
        dq = _HOT_CHAT_WIN.setdefault(int(group_id or 0), [])
        dq.append((now, int(sender or 0), msg_id))
        cutoff = now - max(hc["window"], 60) * 4
        while dq and dq[0][0] < cutoff:
            dq.pop(0)


def _hot_note_self(msg_id) -> None:
    if msg_id is None:
        return
    with _HOT_LOCK:
        try:
            _HOT_SELF_IDS[int(msg_id)] = time.time()
        except (TypeError, ValueError):
            return
        if len(_HOT_SELF_IDS) > 4000:
            cutoff = time.time() - 1800
            for k in [k for k, v in _HOT_SELF_IDS.items() if v < cutoff]:
                _HOT_SELF_IDS.pop(k, None)


def _hot_count(group_id: int) -> int:
    hc = _hot_cfg()
    now = time.time()
    with _HOT_LOCK:
        dq = _HOT_CHAT_WIN.get(int(group_id or 0)) or []
        return sum(1 for ts, _s, _m in dq if now - ts <= hc["window"])


def _hot_gate(target_id, label: str = "", msg: dict | None = None) -> tuple:
    """(allow, why)。allow=False = 这个目标群正在热聊，这条先别发。

    max_delay 兜底（2026-12-23 第 12 条）：同一群连续被压超过上限后不直接硬发——
    进入刷屏判断：按「文本行数 + 图片/卡片占位行数 ÷ 每屏基准行数」估算屏幕占用。
      · < 刷屏阈值（flood，默认 3 屏）→ 不算刷屏，正常发；
      · ≥ 刷屏阈值 → 视为会刷屏：
          overflow_action=card（默认）→ 返回 allow 并记下「合并转发卡」提示，由发送端合并成一张卡；
          overflow_action=defer → 继续延后避让（不丢，等热聊过去）；
          overflow_action=review → 返回 False 且 why 以 "screen_review:" 开头，由调用方送审核群。"""
    hc = _hot_cfg()
    if not hc["enabled"]:
        return True, ""
    gid = int(target_id or 0)
    if not gid:
        return True, ""
    n = _hot_count(gid)
    if n < hc["min_msgs"]:
        with _HOT_LOCK:
            _HOT_BLOCKED_SINCE.pop(gid, None)
            _HOT_BLOCKED_N.pop(gid, None)
        return True, ""
    now = time.time()
    with _HOT_LOCK:
        since = _HOT_BLOCKED_SINCE.setdefault(gid, now)
        waited = now - since
        if waited >= hc["max_delay"]:
            _HOT_BLOCKED_SINCE.pop(gid, None)
            _HOT_BLOCKED_N.pop(gid, None)
        else:
            _HOT_BLOCKED_N[gid] = int(_HOT_BLOCKED_N.get(gid, 0)) + 1
    if waited < hc["max_delay"]:
        return False, (f"{label or gid} 热聊避让：{hc['window']}s 内 {n} 条（≥{hc['min_msgs']}），"
                       f"已等 {int(waited)}/{hc['max_delay']}s")
    # 到窗口上限仍在热聊 → 刷屏判断
    if hc["screen_guard"] and isinstance(msg, dict):
        occ = _screen_occupancy(msg.get("text") or "", int(msg.get("images") or 0),
                                bool(msg.get("card")), hc)
        _scr, _lines, _lpp = occ["screens"], occ["lines"], occ["lines_per_page"]
        if _scr >= hc["flood"]:
            act = hc["overflow_action"]
            if act == "defer":
                log(f"[hot-chat] {label or gid} 已等满 {hc['max_delay']}s 仍热聊，"
                    f"预计占 {_scr:g} 屏（{_lines:g} 行/{_lpp} 行每屏）≥ {hc['flood']:g} 屏 → 继续延后避让")
                return False, (f"{label or gid} 热聊且会刷屏（预计 {_scr:g} 屏 ≥ {hc['flood']:g}）→ 延后避让")
            if act == "review":
                log(f"[hot-chat] {label or gid} 已等满 {hc['max_delay']}s 仍热聊，"
                    f"预计占 {_scr:g} 屏 ≥ {hc['flood']:g} 屏 → 转审核群")
                return False, (f"screen_review:{label or gid} | 热聊会刷屏"
                               f"（预计 {_scr:g} 屏 ≥ {hc['flood']:g} 屏，{_lines:g} 行/{_lpp} 行每屏）")
            # 默认 card：记下提示，调用方合并成合并转发卡再发
            with _HOT_LOCK:
                _HOT_MERGE_CARD[gid] = time.time()
            log(f"[hot-chat] {label or gid} 已等满 {hc['max_delay']}s 仍热聊，"
                f"预计占 {_scr:g} 屏 ≥ {hc['flood']:g} 屏 → 合并成合并转发卡再发")
            return True, ""
        log(f"[hot-chat] {label or gid} 已压满 {hc['max_delay']}s，预计占 {_scr:g} 屏"
            f"（< {hc['flood']:g} 屏，不算刷屏）→ 正常发")
        return True, ""
    log(f"[hot-chat] {label or gid} 已压 {int(waited)}s ≥ 上限 {hc['max_delay']}s → 强制放行")
    return True, ""


def _hot_status_text() -> str:
    hc = _hot_cfg()
    if not hc["enabled"]:
        return ""
    with _HOT_LOCK:
        items = list(_HOT_BLOCKED_SINCE.items())
    if not items:
        return ""
    now = time.time()
    parts = []
    for gid, since in items[:3]:
        parts.append(f"{gid}：{hc['window']}s 内 {_hot_count(gid)} 条，已压 {int(now - since)}s")
    return "热聊避让中 · " + "；".join(parts)


def _under_threshold_push(cfg=None, agg=None, fwd_seg=None) -> bool:
    """连发聚合里未达门槛的单条要不要推审核群。默认关：只落库不刷屏；开关打开才推。"""
    c = cfg if isinstance(cfg, dict) else _cfg
    return (bool((c or {}).get("review_under_threshold", False))
            and int((agg or {}).get("parts") or 0) > 1 and not fwd_seg)


_TP_DOC_CACHE: dict = {}          # target_policy 原文 → 解析后的 dict
_TP_SHOWN: set = set()


def _target_policy_raw() -> str:
    return str(_cfg.get("target_policy") or "").strip()


def _as_word_list(v) -> list:
    return sc_config._policy_word_list(v)


def _target_policy_doc() -> dict:
    raw = _target_policy_raw()
    if not raw:
        return {}
    if raw in _TP_DOC_CACHE:
        return _TP_DOC_CACHE[raw]
    doc, errs = sc_config.parse_target_policy(raw)
    if errs and raw not in _TP_SHOWN:
        _TP_SHOWN.add(raw)
        log("[policy] target_policy 校验失败（本次按未配置处理）：" + "；".join(errs[:4]))
    if len(_TP_DOC_CACHE) > 8:
        _TP_DOC_CACHE.clear()
    _TP_DOC_CACHE[raw] = doc
    return doc


def _target_policy_for(label: str) -> dict:
    """取某个目标标签（group:ID / private:QQ）的定制策略，没配返回 {}。"""
    doc = _target_policy_doc()
    if not doc:
        return {}
    keys = [str(label)]
    if str(label).startswith("group:"):
        keys.append(str(label).split(":", 1)[1])
    v = None
    for k in keys:
        if k in doc and isinstance(doc.get(k), dict):
            v = doc[k]
            break
    if not v:
        for k, vv in doc.items():
            if str(k) in keys and isinstance(vv, dict):
                v = vv
                break
    if not v:
        return {}
    try:
        ms = float(v.get("min_score")) if v.get("min_score") not in (None, "") else None
    except (TypeError, ValueError):
        ms = None
    return {
        "categories": set(_as_word_list(v.get("categories"))),
        "deny_categories": set(_as_word_list(v.get("deny_categories"))),
        "min_score": ms,
        "block_words": _as_word_list(v.get("block_words")),
        "avoid_strict_words": _as_word_list(v.get("avoid_strict_words")),
        # 旧字段 allow_words 统一并入偏好词：只在全局安全放行后加分，不作为白名单绕过任何拦截。
        "prefer_words": _as_word_list(v.get("prefer_words")) + _as_word_list(v.get("allow_words")),
        "soft_allow_words": _as_word_list(v.get("soft_allow_words")),
        "avoid_words": _as_word_list(v.get("avoid_words")),
        "semantic_rules": [dict(r) for r in (v.get("semantic_rules") or []) if isinstance(r, dict)],
    }


def _policy_text_of(obj) -> str:
    keys = set(obj.keys()) if hasattr(obj, "keys") else set()

    def g(k):
        try:
            v = obj[k] if k in keys else ""
        except Exception:  # noqa: BLE001
            v = ""
        if isinstance(v, (list, tuple, set)):
            return " ".join(str(x) for x in v)
        return "" if v is None else str(v)

    return " ".join(g(k) for k in (
        "content_text", "ocr_text", "reason", "roast", "keywords", "tags",
        "defer_reason", "title", "body"))


def _policy_rule_hit(rule_text: str, text: str) -> bool:
    """语义规则命中：整句包含，或空格分开的多个词都出现（全中文短语按整句包含）。"""
    t = str(rule_text or "").strip().lower()
    if not t:
        return False
    low = (text or "").lower()
    parts = [x for x in re.split(r"\s+", t) if x]
    if len(parts) > 1:
        return all(p in low for p in parts)
    return t in low


def _policy_has_independent(obj, score: float = 0.0) -> bool:
    """这条内容去掉该策略命中的话题后，是否仍有独立看点（高分 / 明确标记）。"""
    keys = set(obj.keys()) if hasattr(obj, "keys") else set()
    if "independent" in keys and bool(obj.get("independent")):
        return True
    try:
        sc = float(obj.get("score", score) or 0) if hasattr(obj, "get") else float(score or 0)
    except Exception:  # noqa: BLE001
        sc = 0.0
    cat = str(obj.get("category", "") if hasattr(obj, "get") else "") or ""
    try:
        floor = float(effective_floor(cat)) if cat else 5.0
    except Exception:  # noqa: BLE001
        floor = 5.0
    return sc >= max(6.0, floor)


# ---------------------------------------------------------------- 语义规则 AI 判定（2026-12-23 第 0 条）
# 目标群策略里的 semantic_rules 不再只做字面包含：本地 VLM 已载入就用本地裁判模型，
# 否则用「视觉语言 API 池」里的轻量文本模型，按目标群、按内容接一次很短的判定请求
# （一次判完该目标下所有规则，结果带缓存，避免重复花 token）。模型不可用/失败时退回字面匹配。
_POLICY_LLM_CACHE: dict = {}
_POLICY_LLM_TTL = 1800.0
# R5（2026-12-26）：失败也缓存一小会儿（负缓存）——模型/云端挂了时，同一条内容对每个目标群、
# 每轮重试都会再打一次（白等超时）；120 秒内直接复认「这次没结论」，调用方照旧回退字面匹配。
_POLICY_LLM_FAIL_TTL = 120.0


def _policy_cache_get(key: str, now: float):
    """返回 (命中?, 值)。值为 set 表示模型判定结果；None 表示上次失败（负缓存）。"""
    hit = _POLICY_LLM_CACHE.get(key)
    if not hit:
        return False, None
    try:
        ts = float(hit[0])
        val = hit[1]
        ttl = float(hit[2]) if len(hit) > 2 else _POLICY_LLM_TTL
    except Exception:  # noqa: BLE001
        return False, None
    if now - ts >= ttl:
        return False, None
    return True, (None if val is None else set(val))


def _policy_cache_put(key: str, now: float, value, ttl: float) -> None:
    if len(_POLICY_LLM_CACHE) > 256:
        dead = [k for k, v in _POLICY_LLM_CACHE.items()
                if now - float(v[0]) >= float(v[2] if len(v) > 2 else _POLICY_LLM_TTL)]
        for k in dead:
            _POLICY_LLM_CACHE.pop(k, None)
        if len(_POLICY_LLM_CACHE) > 256:
            _POLICY_LLM_CACHE.clear()
    _POLICY_LLM_CACHE[key] = (now, None if value is None else set(value), float(ttl))


_POLICY_LLM_SYS = (
    "你是群聊投放策略的语义规则判定器。给你一条群消息内容，以及若干条规则描述。"
    "判断哪些规则在语义上命中了这条内容：看主题、意图、指涉、圈内梗，不是字面包含；"
    "同义改写、简称、反讽、阴阳怪气都算命中。拿不准就不要算命中（宁可漏判，避免误伤正常内容）。\n"
    '只返回 JSON：{"hits":[命中的规则序号数字]}；没有命中返回 {"hits":[]}。'
)


def _policy_llm_hits(label: str, rules: list, text: str):
    """让轻量 LLM 判定规则命中情况。返回 {规则下标} 集合；模型不可用/失败返回 None（调用方回退字面匹配）。"""
    items = [(i, str(r.get("text") or "").strip()) for i, r in enumerate(rules or [])
             if str(r.get("text") or "").strip()]
    if not items:
        return set()
    blob = (text or "").strip()[:900]
    if not blob:
        return set()
    cache_key = hashlib.sha1(json.dumps(
        {"label": label, "rules": items, "text": blob}, ensure_ascii=False).encode("utf-8")).hexdigest()
    now = time.time()
    hit_ok, hit_val = _policy_cache_get(cache_key, now)
    if hit_ok:
        return hit_val            # set（模型判定）或 None（上次失败的负缓存）
    prompt = ("【规则】\n" + "\n".join(f"{n}. {txt}" for n, (_, txt) in enumerate(items, 1))
              + "\n\n【内容】\n" + blob)
    raw, via = "", ""
    # 1) 本地 VLM 已载入：优先本地（0 token）
    try:
        lm = _cfg.get("local_model") or {}
        st = sc_local.status_cached(cfg=_cfg, auto=False)
        roles = st.get("roles") or {}
        model = str(roles.get("judge") or st.get("text_model") or "").strip()
        if lm.get("enabled", True) and st.get("ok") and model:
            lm_d = {"base": st.get("base") or lm.get("base") or "http://127.0.0.1:11434",
                    "model": model, "backend": st.get("backend") or lm.get("backend") or "auto",
                    "timeout": min(20.0, float(lm.get("timeout", 25) or 25))}
            raw = sc_local._chat_raw(prompt, lm_d, system=_POLICY_LLM_SYS,
                                     json_mode=True, max_tokens=120)
            via = "local"
    except Exception as exc:  # noqa: BLE001
        raw = ""
        log(f"[policy] 语义规则本地判定失败（尝试云端）：{type(exc).__name__}: {str(exc)[:60]}")
    # 2) 本地不可用：走云端 API 池（轻量、短超时）
    if not str(raw or "").strip():
        try:
            import sc_vlmapi
            if sc_vlmapi.opts(_cfg).get("enabled") and sc_vlmapi.call_order(_cfg):
                raw = _link_cloud_chat(prompt, _POLICY_LLM_SYS, timeout=10.0)
                via = "cloud"
        except Exception as exc:  # noqa: BLE001
            raw = ""
            log(f"[policy] 语义规则云端判定失败（回退字面匹配）：{type(exc).__name__}: {str(exc)[:60]}")
    if not str(raw or "").strip():
        _policy_cache_put(cache_key, now, None, _POLICY_LLM_FAIL_TTL)
        return None
    hits = set()
    parsed = False
    try:
        txt = _strip_think(str(raw)).strip()
        m = re.search(r"\{[\s\S]*\}", txt)
        js = json.loads(m.group(0) if m else txt)
        arr = js.get("hits") if isinstance(js, dict) else js
        if isinstance(arr, (list, tuple, set)):
            for x in arr:
                try:
                    n = int(x)
                except (TypeError, ValueError):
                    continue
                if 1 <= n <= len(items):
                    hits.add(items[n - 1][0])
            parsed = True
    except Exception as exc:  # noqa: BLE001
        log(f"[policy] 语义规则判定结果解析失败（回退字面匹配）：{type(exc).__name__}: {str(raw)[:60]}")
    if not parsed:
        _policy_cache_put(cache_key, now, None, _POLICY_LLM_FAIL_TTL)
        return None
    if len(_POLICY_LLM_CACHE) > 256:
        _POLICY_LLM_CACHE.clear()
    _policy_cache_put(cache_key, now, hits, _POLICY_LLM_TTL)
    log(f"[policy] {label} 语义规则 AI 判定（{via}）：命中 {len(hits)}/{len(items)} 条")
    return hits


def target_policy_eval(label: str, obj) -> dict:
    """按目标群策略判断，返回 {decision: allow|deny|review, why, score_delta, notes}。

    · prefer_words / 旧 allow_words / semantic boost：只在全局安全放行后给目标群偏好加分；
    · soft_allow_words：只对目标群自己的软限制（低分、avoid_words）软放行，不越全局安全；
    · avoid_words：软扣分；avoid_strict_words / block_words：直接不投；
    · semantic_rules：deny / review / deprioritize / boost，勾了 allow_if_independent
      且内容有独立看点时，deny/review 降为仍可发（并留说明）。
    全局安全（敏感/违法/器官/NSFW/审核强审）在这之前已经由判定链拦下，本函数无权放行。
    """
    pol = _target_policy_for(label)
    if not pol:
        return {"decision": "allow", "why": "", "score_delta": 0.0, "notes": []}
    obj = obj if hasattr(obj, "get") else {}
    try:
        raw_score = float(obj.get("score", 0) or 0)
    except (TypeError, ValueError):
        raw_score = 0.0
    score = raw_score
    cat = str(obj.get("category", "") or "").strip()
    text = _policy_text_of(obj)
    notes: list = []

    if pol["categories"] and cat not in pol["categories"]:
        return {"decision": "deny", "score_delta": 0.0, "notes": notes,
                "why": f"{label} 只收分类 {'/'.join(sorted(pol['categories']))}（这条是 {cat or '未知'}）"}
    if pol["deny_categories"] and cat in pol["deny_categories"]:
        return {"decision": "deny", "score_delta": 0.0, "notes": notes,
                "why": f"{label} 屏蔽分类 {cat}"}
    for w in list(pol["block_words"]) + list(pol["avoid_strict_words"]):
        if w and w in text:
            return {"decision": "deny", "score_delta": 0.0, "notes": notes,
                    "why": f"{label} 屏蔽词「{w}」"}

    soft_hit = [w for w in pol["soft_allow_words"] if w and w in text]
    prefer_hit = [w for w in pol["prefer_words"] if w and w in text]
    avoid_hit = [w for w in pol["avoid_words"] if w and w in text]
    delta = 0.0
    if prefer_hit:
        delta += 0.5
        notes.append(f"偏好词命中：{'/'.join(prefer_hit[:3])} +0.5")
    if avoid_hit:
        if soft_hit:
            notes.append(f"软放行词 {'/'.join(soft_hit[:2])} 抵消规避词 {'/'.join(avoid_hit[:2])}")
        else:
            delta -= 0.5
            notes.append(f"规避词命中：{'/'.join(avoid_hit[:3])} -0.5")
    if soft_hit:
        delta += 0.3
        notes.append(f"软放行词：{'/'.join(soft_hit[:3])} +0.3")
    independent = _policy_has_independent(obj, score)
    # 语义规则：默认（mode=llm）交给轻量 LLM 按语义判；mode=literal 或模型不可用时走字面包含。
    _srules = pol["semantic_rules"]
    _need_llm = any(str(r.get("mode") or "llm").lower() != "literal"
                    and str(r.get("text") or "").strip() for r in _srules)
    _llm_hits = None
    if _need_llm:
        _masked = [r if str(r.get("mode") or "llm").lower() != "literal" else {"text": ""}
                   for r in _srules]
        try:
            _llm_hits = _policy_llm_hits(label, _masked, text)
        except Exception as exc:  # noqa: BLE001
            _llm_hits = None
            log(f"[policy] {label} 语义规则判定异常（回退字面匹配）：{type(exc).__name__}: {str(exc)[:60]}")
    for _ri, rr in enumerate(_srules):
        txt = str(rr.get("text") or "").strip()
        act = str(rr.get("action") or "review").lower()
        if not txt:
            continue
        if str(rr.get("mode") or "llm").lower() == "literal" or _llm_hits is None:
            _hit = _policy_rule_hit(txt, text)
        else:
            _hit = _ri in _llm_hits
        if not _hit:
            continue
        if act == "deny":
            if rr.get("allow_if_independent") and independent:
                notes.append(f"语义规则「{txt}」命中，但有独立看点 → 仍可发")
                continue
            return {"decision": "deny", "score_delta": delta, "notes": notes,
                    "why": f"{label} 语义规则命中：{txt}（deny）"}
        if act == "review":
            if rr.get("allow_if_independent") and independent:
                notes.append(f"语义规则「{txt}」命中，但有独立看点 → 仍可发")
                continue
            return {"decision": "review", "score_delta": delta, "notes": notes,
                    "why": f"{label} 语义规则命中：{txt}（需人工审核）"}
        if act == "boost":
            delta += 1.0
            notes.append(f"语义规则「{txt}」boost +1.0")
        elif act == "deprioritize":
            delta -= 1.0
            notes.append(f"语义规则「{txt}」deprioritize -1.0")
    adjusted = score + delta
    ms = pol["min_score"]
    if ms is not None and adjusted + 1e-9 < ms:
        # 软放行只补很小的缺口（≤0.5 分），且只在目标群内部；不改变全局安全结论。
        if soft_hit and adjusted + 0.5 + 1e-9 >= ms:
            notes.append(f"软放行词补足目标群最低分（{adjusted:g}→{ms:g}）")
        else:
            return {"decision": "deny", "score_delta": delta, "notes": notes,
                    "why": f"{label} 最低分 {ms:g}（这条 {adjusted:g}）"}
    return {"decision": "allow", "why": ("；".join(notes) if notes else ""),
            "score_delta": delta, "notes": notes}


def target_policy_allows(label: str, obj) -> tuple:
    """按目标群策略判这条内容能不能发到这个目标。返回 (是否允许, 原因)。

    兼容旧调用：decision=review 视为「不自动投」（false，原因前缀「需人工审核」）。
    """
    ev = target_policy_eval(label, obj)
    if ev["decision"] == "allow":
        return True, ev.get("why") or ""
    return False, ev.get("why") or "目标群策略不允许"


def _target_policy_note(obj) -> str:
    """审核群消息里的目标群提示：只列策略实际命中的目标与未投原因（不暴露群名）。"""
    try:
        ts = _review_targets()
    except Exception:  # noqa: BLE001
        ts = []
    if not ts:
        return ""
    # 2026-12-23 第 1 条：审核群里的目标群一律显示群名（拿不到名字才回退群号）；
    # 私聊目标的 name 本来就是对方 QQ/备注，照原样显示。
    def _tname(t):
        nm = str(t.get("name") or "").strip()
        if nm and nm != str(t.get("id")):
            return nm
        return str(t.get("id"))
    if _target_policy_raw():
        ok, bad = [], []
        for t in ts:
            ev = target_policy_eval(t["label"], obj)
            if ev["decision"] == "allow":
                ok.append(f"{t['idx']}.{_tname(t)}（策略命中）")
            else:
                wh = str(ev.get("why") or "策略不允许")
                wh = re.sub(r"^[^\s]*\s*", "", wh, count=1) if wh.startswith("group:") or wh.startswith("private:") else wh
                bad.append(f"{t['idx']}.{_tname(t)}（未投：{wh}）")
        line = "目标群：" + ("、".join(ok) if ok else "无（全部策略未命中）")
        if bad:
            line += "\n" + "未投：" + "；".join(bad)
        return line
    return "目标群：" + "、".join(f"{t['idx']}.{_tname(t)}" for t in ts)


def publish_one(force: bool = False, dry: bool = False, quiet: bool = False) -> bool:
    # 保险丝：没在面板里确认过免责声明之前，绝不自动往外发。
    # 这条是给「刚 clone 下来、配置还没看就双击」的场景兜底的。
    if not _disclaimer_ok() and not force and not dry:
        log("[pub] 免责声明尚未确认，暂停自动投放（打开面板确认后自动恢复）")
        return False
    # 2026-12-21 第 2 条：禁发时段 / 可发时段以前只在定时攒批路径检查，
    # 攒批关着时这里直接发，凌晨照样吐消息。自动投放统一先过时段闸门；
    # 手动放行（force=True）不受限。
    if not force:
        _pg = publish_gate()
        if not _pg.get("allowed"):
            _now = time.time()
            if _now - float(_PUB_GATE_NOTE.get("at") or 0) > 300:
                _PUB_GATE_NOTE["at"] = _now
                log(f"[pub] 当前不在可投时段（{_pg.get('why')}），自动投放暂停，候选留在待投")
            return False
    targets = _cfg.get("targets") or []
    # stage_first = 所有达标内容先落中转群，等人工点「发到目标群」。
    # 它比 staging_only 更强：就算用户把 staging_only 关了，也不会自动投出去。
    stage_first = bool(_cfg.get("stage_first", True))
    staging_only = bool(_cfg.get("staging_only", False)) or stage_first
    # 2026-12-15 用户硬要求：只要配了中转群，所有达标内容都必须**先经过中转群**再投目标群
    # （可以在中转群引用回复查来源）。以前 single_as_card 关着时，单图/单条会 skip_card
    # 直接发给目标群，多图还会被逐张拆开发——这正是「没走中转群 / 被拆开单独发」的原因。
    must_stage = bool(_cfg.get("staging_group"))
    # 只发中转模式下，targets 为空是正常的：内容进中转群等人确认，不是"没地方发"
    if not targets and not (staging_only and _cfg.get("staging_group")):
        log("[pub] 没配 targets，跳过")
        return False
    # 开了「先发中转」却没填中转群：宁可停下来，也不能悄悄直投目标群
    if staging_only and not _cfg.get("staging_group"):
        log("[pub] 开了「先发中转」但没填中转群，暂停投放（请先填中转群或关掉这个开关）")
        return False
        
    # 发之前先确认目标群的「已发索引」是新的。启动那一下如果协议端还没连上，
    # 索引是空的，第一条就可能把别人几小时前发过的同款再发一遍（用户 12-02 反馈）。
    # 这里同步补刷，代价是一次历史请求；比在群里被人指出「你发过了」便宜。
    if targets and bool(_cfg.get("dedupe_target", True)):
        for _t in targets:
            ensure_target_index(f"{_t['kind']}:{_t['id']}")

    _hot_deferred = False
    _policy_review = None
    with db() as conn:
        if not force and published_today(conn) >= _cfg["max_publish_per_day"]:
            log("[pub] 今日总额度已满")
            return False
        row, pending_targets = None, []
        for _ in range(20):
            cand = pick_candidate(conn)
            if not cand:
                break
            # 纯文字去重：文字截图/段子没有图片 dHash，以前只靠源消息 hash，
            # 换了来源群就会把同一段文字再发一次。这里按「发过的文字指纹」再拦一道。
            _cand_imgs = []
            try:
                _cand_imgs = [x for x in json.loads(cand["image_paths"] or "[]") if x]
            except Exception:  # noqa: BLE001
                _cand_imgs = []
            try:
                _cand_ocr = cand["ocr_text"] or ""
            except Exception:  # noqa: BLE001
                _cand_ocr = ""
            _cand_paths = list(_cand_imgs) or ([cand["image_path"]] if cand["image_path"] else [])
            if not targets and bool(_cfg.get("dedupe_store_enabled", True)):
                # 没配目标（dry 统计等）时沿用旧的全仓检查
                _ds_hit = dedupe_store_hit(conn, cand["content_text"] or "", _cand_paths, [_cand_ocr],
                                           category=cand["category"] or "")
                if _ds_hit:
                    conn.execute("UPDATE candidate_pool SET status='dup_store', defer_reason=? WHERE id=?",
                                 (f"去重仓：{_ds_hit}", cand["id"]))
                    log(f"[pub] #{cand['id']} 去重仓命中：{_ds_hit}，跳过")
                    sc_bus.bump("skipped")
                    continue
            if not _cand_imgs and not cand["image_path"] and (cand["content_text"] or "").strip():
                _dup_id = _text_already_published(conn, cand["content_text"])
                if _dup_id:
                    conn.execute("UPDATE candidate_pool SET status='dup_text', "
                                 "defer_reason=? WHERE id=?",
                                 (f"与已发布的 #{_dup_id} 文字相同，跳过", cand["id"]))
                    log(f"[pub] #{cand['id']} 与已发布的 #{_dup_id} 文字相同，跳过")
                    sc_bus.bump("skipped")
                    continue
            if not targets:
                row, pending_targets = cand, []
                break
            dh = dhash(cand["image_path"]) if (cand["image_path"] and os.path.exists(cand["image_path"])) else ""
            # 第 13 条（交叉群）：按目标逐个判，A 群已有/发过不影响 B 群要不要发
            todo, _why_dup = [], ""
            for t in targets:
                _lbl = f"{t['kind']}:{t['id']}"
                if target_has_dup(conn, cand["content_text"] or "", cand["image_path"] or "", _lbl, dh, ocr=_cand_ocr, ocr_known=_ocr_enabled(), category=cand["category"] or ""):
                    _why_dup = _why_dup or f"{_lbl} 群历史里已有同款"
                    continue
                _dsh = dedupe_store_hit(conn, cand["content_text"] or "", _cand_paths, [_cand_ocr], target=_lbl, ocr_known=_ocr_enabled(), category=cand["category"] or "")
                if _dsh:
                    _why_dup = _why_dup or f"{_lbl} 去重仓：{_dsh}"
                    continue
                todo.append(t)
            if not todo:
                conn.execute("UPDATE candidate_pool SET status='dup_target', defer_reason=? WHERE id=?",
                             ((_why_dup or "所有目标都已有同款")[:120], cand["id"]))
                log(f"[pub] #{cand['id']} 所有目标都已有同款（{_why_dup}），跳过")
                sc_bus.bump("skipped")
                continue
            # 按目标群定制策略（target_policy）：每个目标可以只收某些分类 / 最低分 / 屏蔽词 / 偏好词 /
            # 语义规则。review = 该目标需人工审核（不自动投）；只有全部目标都 review 才整条进隔离区并推审核群。
            # 注意：这里位于敏感判定之后，策略的 prefer/soft-allow/boost 无权绕过任何全局安全拦截。
            if todo and _target_policy_raw():
                _ptodo, _pwhy, _prev = [], [], []
                for _t in todo:
                    _evp = target_policy_eval(f"{_t['kind']}:{_t['id']}", cand)
                    if _evp["decision"] == "allow":
                        _ptodo.append(_t)
                        if _evp.get("notes"):
                            log(f"[policy] #{cand['id']} → {_t['kind']}:{_t['id']}："
                                + "；".join(_evp["notes"]))
                    elif _evp["decision"] == "review":
                        _prev.append((_t, _evp.get("why") or "需人工审核"))
                    else:
                        _pwhy.append(_evp.get("why") or "目标群策略不匹配")
                if not _ptodo:
                    if _prev:
                        _preason = ("目标群策略要求人工审核：" + "；".join(w for _, w in _prev))[:220]
                        conn.execute("UPDATE candidate_pool SET status='quarantined', defer_reason=? WHERE id=?",
                                     (_preason, cand["id"]))
                        conn.execute("UPDATE raw_messages SET status='quarantined' WHERE id=?",
                                     (cand["raw_message_id"],))
                        log(f"[policy] #{cand['id']} {_preason} → 转审核群人工复核")
                        _policy_review = (cand, _preason, _prev)
                        break
                    _preason = ("目标群策略不匹配：" + "；".join(_pwhy))[:220]
                    conn.execute("UPDATE candidate_pool SET status='policy_skip', defer_reason=? WHERE id=?",
                                 (_preason, cand["id"]))
                    log(f"[pub] #{cand['id']} {_preason}，跳过")
                    sc_bus.bump("skipped")
                    continue
                if _pwhy or _prev:
                    _skipbits = list(_pwhy) + [w for _, w in _prev]
                    log(f"[pub] #{cand['id']} 按目标策略只发部分目标（跳过：{'；'.join(_skipbits)[:120]}）")
                todo = _ptodo
            # 热聊避让：任一目标群正在热聊 → 整条留在待投（不丢目标、等待计时继续累积）
            # 2026-12-23 第 12 条：到窗口上限仍在热聊 → 按屏幕占用做刷屏判断
            # （≤2 屏正常发 / ≥3 屏合并转发卡 / 配置为 review 时送审核群）。
            _cool, _hotwhy, _rev_hot = [], "", ""
            _hmsg = _hot_msg_info(cand)
            for _t in todo:
                _okh, _hwhy = _hot_gate(_t["id"], f"{_t['kind']}:{_t['id']}", msg=_hmsg)
                if _okh:
                    _cool.append(_t)
                else:
                    _hotwhy = _hwhy
                    if _hwhy.startswith("screen_review:"):
                        _rev_hot = _hwhy.split("screen_review:", 1)[1]
            if _rev_hot and not _cool:
                try:
                    with db() as conn:
                        conn.execute("UPDATE candidate_pool SET status='quarantined', "
                                     "defer_reason=? WHERE id=?",
                                     (("热聊会刷屏 → 转审核群：" + _rev_hot)[:200], cand["id"]))
                    _rg = int(cand["source_group"] or 0)
                    _rgname = (OB.get_group_name(_rg) if OB and _rg else str(_rg))
                    _rv = _review_text(None, category=str(cand["category"] or ""),
                                       score=cand["score"] or 0,
                                       reason="热聊会刷屏 → 转审核群：" + _rev_hot,
                                       group_name=_rgname, group=_rg,
                                       nickname=str(cand["sender_name"] or ""),
                                       cid=int(cand["id"]),
                                       layer="热聊避让·刷屏判断",
                                       rule="窗口上限仍在热聊且预计屏幕占用 ≥ 阈值",
                                       evidence=_rev_hot)
                    notify_review(_rv, [], cid=int(cand["id"]))
                    log(f"[hot-chat] #{cand['id']} 热聊会刷屏 → 已转审核群（{_rev_hot[:80]}）")
                except Exception as _exc:  # noqa: BLE001
                    log(f"[hot-chat] #{cand['id']} 转审核群失败：{_exc}")
                return False
            if _cool and len(_cool) == len(todo):
                row, pending_targets = cand, todo
                break
            _hot_deferred = True
            log(f"[hot-chat] #{cand['id']} 目标群正热聊，整条先留在待投（{_hotwhy}）")
            break
        if _hot_deferred:
            return False
        if _policy_review:
            _pc, _pwhy2, _prev2 = _policy_review
            sc_bus.bump("quarantined")
            try:
                _pgid = int(_pc["source_group"] or 0)
                _pgname = (OB.get_group_name(_pgid) if OB and _pgid else str(_pgid))
                _prv = _review_text(None, category=str(_pc["category"] or ""),
                                    score=_pc["score"] or 0, reason=_pwhy2,
                                    group_name=_pgname, group=_pgid,
                                    nickname=str(_pc.get("sender_name") or ""),
                                    cid=int(_pc["id"]),
                                    obj={"category": _pc["category"] or "",
                                         "score": _pc["score"] or 0,
                                         "content_text": _pc["content_text"] or "",
                                         "reason": _pc["reason"] or ""},
                                    targets_note=("目标群：" + "、".join(t["label"] for t, _ in _prev2)
                                                  + "（需人工审核）"),
                                    layer="目标群投放策略", rule="策略 review → 人工复核",
                                    evidence=str(_pwhy2 or _pc["reason"] or ""))
                if notify_review(_prv, [], cid=int(_pc["id"])):
                    log(f"[review] #{_pc['id']} 目标群策略要求人工审核 → 已推审核群")
            except Exception as _exc:  # noqa: BLE001
                log(f"[review] #{_pc['id']} 策略转审推送失败：{_exc}")
            return False
        if not row:
            if not quiet:
                log("[pub] 没有达标候选")
            return False

    # 2026-12-21 第 8 条：原消息是分享卡片（B站/小黑盒/贴吧小程序等）→ 原样以卡片发出，
    # 不再退化成「标题 + 链接」纯文字。卡片发送失败才回退到后面的文字/图片流程。
    if _row_card_payloads(row) and pending_targets:
        if dry:
            log(f"[dry] 会以原分享卡片直发 #{row['id']} → {len(pending_targets)} 个目标")
            return True
        _sc_ok, _sc_errs, _sc_mids = _send_share_card_to(row, pending_targets, tag="card")
        if _sc_ok:
            _sc_flat = [m for v in _sc_mids.values() for m in (v or [])]
            with db() as conn:
                conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                             "defer_reason='', sent_message_id=?, sent_ids=? WHERE id=?",
                             (now_str(), (_sc_flat[0] if _sc_flat else None),
                              json.dumps(_sc_flat, ensure_ascii=False), row["id"]))
                conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,1,?) "
                             "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+1, "
                             "updated_at=excluded.updated_at", (row["source_group"], now_str()))
                for _lbl in _sc_ok:
                    index_one(conn, row["content_text"] or "", row["image_path"] or "", None, "sent", _lbl,
                              ocr_text=_row_ocr_text(row), category=row["category"] or "")
                    dedupe_store_remember_cid(conn, row["id"], target=_lbl)
            log(f"[pub] #{row['id']} 以原分享卡片直接投放 → {', '.join(_sc_ok)}"
                + (f"；未发出：{'；'.join(_sc_errs)[:160]}" if _sc_errs else ""))
            return True
        if _sc_errs:
            log(f"[pub] #{row['id']} 原分享卡片直发失败（回退文字+链接）：{'；'.join(_sc_errs)[:200]}")

    # 文字部分。原文是空的时候，吐槽必须自报家门，不能伪装成原群配文。
    text_segs = []
    _body = str(row["content_text"] or "").strip()
    if row["roast"]:
        text_segs.append({"type": "text", "data": {
            "text": (str(row["roast"]).strip() if _body else ROAST_ONLY_PREFIX + str(row["roast"]).strip())}})
    if _body:
        text_segs.append({"type": "text", "data": {"text": _body[:1200]}})

    # 图片部分
    imgs = []
    try:
        imgs = json.loads(row["image_paths"] or "[]")
    except Exception:  # noqa: BLE001
        imgs = []
    if not imgs and row["image_path"]:
        imgs = [row["image_path"]]
    imgs = [x for x in imgs if x and os.path.exists(x)][:int(_cfg.get("max_images_publish", 9))]

    # 视频部分
    vids = []
    try:
        vids = json.loads(row["video_urls"] or "[]")
    except Exception:  # noqa: BLE001
        vids = []
    vmode = str(_cfg.get("video_mode", "off"))
    if vids and vmode == "link":
        text_segs.append({"type": "text", "data": {"text": chr(10).join(f"[视频] {u}" for u in vids[:3])}})

    # 「按顺序一条一条发」的气泡序列：吐槽 / 群友N：原文 / 每张图 / 视频链接。
    # 走中转群时按它发，不再把整条内容并成一个气泡。
    pieces = _pieces(row["roast"], _body, imgs, layout=_layout_of(row))
    if vids and vmode == "link":
        pieces.append({"kind": "text", "text": chr(10).join(f"[视频] {u}" for u in vids[:3])})

    preview = (row["roast"] or "") + " | " + (row["content_text"] or "")[:60]
    if imgs:
        preview += f" [图x{len(imgs)}]"
    try:
        kw = [k for k in (row["keywords"] or "").split(",") if k]
    except Exception:  # noqa: BLE001
        kw = []
    if kw:
        preview = _kw_text(kw, 4) + " " + preview
    if row["share"]:
        preview = f"{_share_brief({'share': row['share'], 'freshness': row['freshness'] or 0, 'info': row['info_gain'] or 0, 'delight': row['delight'] or 0})} " + preview
    names = ", ".join(f"{t['kind']}:{t['id']}" for t in pending_targets)
    
    group_name = OB.get_group_name(row["source_group"]) if OB else str(row["source_group"])

    if dry:
        log(f"[dry] 会投 #{row['id']}（源 {group_name}，{row['score']}分）→ {names} {preview}")
        return True

    # 查真假（2026-12-20 加，2026-12-23 第 5 条改口径）：见闻/知识发布前联网补证据。
    # 它只是旁证/辟谣插件，不扣分、不拦发布——分过了就发；判定（真/假/存疑/未核验）连同辅证链接
    # 由 _quote_fact_to_target 在目标群引用回复里附出。
    # 分过了就发；判定（真/假/存疑/未核验）连同辅证链接由 _quote_fact_to_target
    # 在目标群引用回复里附出，提醒群友别盲信。联网查证结果只用来补/改旁证。
    # 2026-12-26 修复：图片新闻（正文空、文字在 ocr_text/reason 里）直接调
    # _fact_gate_run 会因 text 为空被 skip，漏查真假。改走统一入口 _fact_prepare_row
    # （与人工放行路径 _fact_gate_for_release 一致），先拼出 _fact_text 再查。
    row = _fact_prepare_row(row, tag="发布前")

    # 重建合并聊天记录卡片
    fwd_nodes = []
    try:
        fwd_nodes = json.loads(row["forward_nodes"] or "[]")
    except Exception:  # noqa: BLE001
        fwd_nodes = []
        
    # 直转原合并聊天记录卡片：最省事、最不容易露破绽（卡片和原群一模一样）。
    # 只有原消息是「合并转发」（fwd_nodes 非空）且有 source_msg_id 时才试——
    # 普通消息直转会把原发送者昵称一起带过去，和匿名设置冲突。
    forward_mode = str(_cfg.get("forward_mode") or "auto")
    if (not must_stage and not staging_only and fwd_nodes and pending_targets
            and forward_mode in ("auto", "direct")):
        # 直转做不了必须留原因：消息号缺失在这里说明，协议端动作失败的
        # 逐目标原因由 _direct_forward_all 逐条打出来，回退日志只做汇总。
        if not row["source_msg_id"]:
            log("[fwd] 直转原卡片做不了：这条没记下原消息号（source_msg_id 为空）→ 走回退链")
        else:
            if dry:
                log(f"[dry] 会直转原卡片 #{row['source_msg_id']} → {len(pending_targets)} 个目标")
                return True
            _fids: dict = {}
            done = _direct_forward_all(row["source_msg_id"], pending_targets, _fids)
            if done:
                _flat = [m for v in _fids.values() for m in (v or [])]
                with db() as conn:
                    conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                                 "sent_message_id=?, sent_ids=? WHERE id=?",
                                 (now_str(), (_flat[0] if _flat else None),
                                  json.dumps(_flat, ensure_ascii=False), row["id"]))
                    conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,1,?) "
                                 "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+1, "
                                 "updated_at=excluded.updated_at", (row["source_group"], now_str()))
                    # 2026-12-19 第 2 条：直转成功同样要记账（以前这里不写索引/去重仓，
                    # 下一条同款就查不到，表现为「一会去重一会不能」）。
                    _img0 = imgs[0] if imgs else ""
                    for _lbl in done:
                        index_one(conn, row["content_text"] or "", _img0, None, "sent", _lbl, ocr_text=_row_ocr_text(row), category=row["category"] or "")
                        dedupe_store_remember_cid(conn, row["id"], target=_lbl)
                log(f"[pub] 已投 #{row['id']}（直转原卡片）→ {', '.join(done)}")
                for _lbl in done:
                    _mids = _fids.get(_lbl) or []
                    if _mids:
                        _quote_fact_to_target(row, _lbl, _mids[0])
                return True
            log(f"[fwd] 直转原卡片失败：{len(pending_targets)} 个目标全没成功（逐目标原因见上面）"
                f"，按 forward_mode={forward_mode} 回退")

    if not must_stage and not staging_only and fwd_nodes and forward_mode in ("auto", "rebuild"):
        batch = max(1, int(_cfg.get("forward_batch_nodes", 30)))
        batches = [fwd_nodes[k:k + batch] for k in range(0, len(fwd_nodes), batch)]
        if dry:
            log(f"[dry] 重建合并转发：{len(fwd_nodes)} 节点 / {len(batches)} 张卡 → "
                f"{len(pending_targets)} 个目标")
            return True
        ok = []
        _rids: dict = {}
        for t in pending_targets:
            label = f"{t['kind']}:{t['id']}"
            base = {"group_id": t["id"]} if t["kind"] == "group" else {"user_id": t["id"]}
            got = 0
            for bi, nb in enumerate(batches, 1):
                try:
                    if bi == 1 and text_segs:
                        act = "send_group_msg" if t["kind"] == "group" else "send_private_msg"
                        OB.call(act, {**base, "message": text_segs}, timeout=90)
                        time.sleep(0.6)
                    d = OB.call("send_forward_msg", {**base, "messages": nb}, timeout=180) or {}
                    if isinstance(d, dict) and d.get("message_id"):
                        _rids.setdefault(label, []).append(d["message_id"])
                    got += 1
                    time.sleep(0.8)
                except Exception as exc:  # noqa: BLE001
                    log(f"[fwd] {label} 第 {bi}/{len(batches)} 张卡失败: {exc}")
            if got:
                ok.append(label)
                log(f"[fwd] {label} 重建转发 {got}/{len(batches)} 张卡")
        if ok:
            _flat = [m for v in _rids.values() for m in (v or [])]
            with db() as conn:
                conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                             "sent_message_id=?, sent_ids=? WHERE id=?",
                             (now_str(), (_flat[0] if _flat else None),
                              json.dumps(_flat, ensure_ascii=False), row["id"]))
                conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,1,?) "
                             "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+1, "
                             "updated_at=excluded.updated_at", (row["source_group"], now_str()))
                _img0 = imgs[0] if imgs else ""
                for _lbl in ok:
                    index_one(conn, row["content_text"] or "", _img0, None, "sent", _lbl, ocr_text=_row_ocr_text(row), category=row["category"] or "")
                    dedupe_store_remember_cid(conn, row["id"], target=_lbl)
            log(f"[pub] 已投 #{row['id']}（重建合并转发，{len(fwd_nodes)} 节点）→ {', '.join(ok)}")
            for _lbl in ok:
                _mids = _rids.get(_lbl) or []
                if _mids:
                    _quote_fact_to_target(row, _lbl, _mids[0])
            return True
        log("[pub] 重建转发失败，改走普通发送")

    # 首选：中转群 + 合并转发（只要配了中转群就走）。
    # 2026-12-15 起所有达标内容都必须过中转群；原本不是聊天记录卡的史放行时
    # 由 forward_staged / _plain_send_rows 按「单气泡照原样、多气泡合成卡」处理。
    if must_stage and (imgs or text_segs or pieces):
        if dry:
            log(f"[dry] 走中转群 {_cfg['staging_group']} 合并转发，图 x{len(imgs)}")
            return True
            
        # 核心修复：如果有节点，传空文本，避免卡片内文字和单独文字重复发送
        if fwd_nodes and forward_mode in ("auto", "rebuild"):
            pub_res = publish_via_staging([], imgs, pending_targets, nodes=fwd_nodes,
                                          staged_only=staging_only)
        else:
            pub_res = publish_via_staging(text_segs, imgs, pending_targets, nodes=None,
                                          staged_only=staging_only, pieces=pieces,
                                          single_msg=_single_plain_row(row))

        # 只发中转：内容留在中转群等你过目，状态落 staged，图片保留（要能手动转发）
        # published_at 一起写：它是「这条已经离池、占掉一次发布节奏」的时间戳，
        # 类间轮转靠它算欠账。不写的话 stage_first 一开，所有分类的欠账都是满额，
        # 轮转等于失效，又退回到谁分高谁霸屏。
        if pub_res.get("result") == "staged":
            batch = new_staging_batch()
            ids = pub_res.get("ids") or []
            with db() as conn:
                conn.execute("UPDATE candidate_pool SET status='staged', published_at=?, "
                             "defer_reason='仅中转待人工', staging_msg_ids=?, staging_batch=?, "
                             "staged_until=? WHERE id=?",
                             (now_str(), json.dumps(ids), batch,
                              _staged_until(), row["id"]))
            sc_bus.bump("staged")
            log(f"[staging] #{row['id']} 已进中转群待你确认（源 {group_name}，{row['score']}分）"
                f" 记下 {len(ids)} 条消息 · 批次 {batch}")
            return True

        if pub_res.get("result") == "published":
            _cards = [m for v in (pub_res.get("cards") or {}).values() for m in (v or [])]
            _bubbles = pub_res.get("ids") or []
            with db() as conn:
                # 目标群那张卡的 message_id 一定要落库：群里引用回复这张卡，
                # 才能反查到来源（以前只写 published，引用等于石沉大海）。
                # staging_msg_ids 也必须写：这几个是**中转群里的气泡 id**，一条史常常
                # 拆成「吐槽/原文/每张图」好几个气泡。以前这条分支只写 sent_* 就返回，
                # 于是中转群里引用任何一个气泡都查不到来源（用户 2026-12-13 22:38 实测）。
                conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                             "sent_message_id=?, sent_ids=?, staging_msg_ids=? WHERE id=?",
                             (now_str(), (_cards[0] if _cards else None),
                              json.dumps(_cards, ensure_ascii=False),
                              json.dumps(_bubbles, ensure_ascii=False), row["id"]))
                conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,1,?) "
                             "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+1, "
                             "updated_at=excluded.updated_at", (row["source_group"], now_str()))
                # 2026-12-19 第 2 条：经中转自动发出也要记账（索引 + 去重仓，按目标分开）
                _img0 = imgs[0] if imgs else ""
                for _t in pending_targets:
                    _lbl = f"{_t.get('kind') or 'group'}:{_t['id']}"
                    index_one(conn, row["content_text"] or "", _img0, None, "sent", _lbl, ocr_text=_row_ocr_text(row), category=row["category"] or "")
                    dedupe_store_remember_cid(conn, row["id"], target=_lbl)
            if _cfg.get("delete_images_after_send", True):
                for pth in imgs:
                    try:
                        _rm_file(pth)
                    except OSError:
                        pass
            # 带查真假旁证的候选：在各目标群引用刚发出的卡片，追一条判定+依据
            for _lbl, _mids in (pub_res.get("cards") or {}).items():
                if _mids:
                    _quote_fact_to_target(row, _lbl, _mids[0])
            log(f"[pub] 已投 #{row['id']}（中转群合并转发，图 x{len(imgs)}）源: {group_name}")
            
            # 【最关键的一步】：
            # 只要中转群发送成功（已经打包成卡片发过去了），
            # 无论 staging_only 是 true 还是 false，都必须 return True 结束当前任务！
            # 否则继续往下走会去读已经被删掉的图片，报错 No such file or directory。
            return True
        else:
            log("[pub] 中转群转发失败，退回普通发送")
            if staging_only:
                # 「先发中转」是一条硬约束：中转没成功就不该出现在目标群
                log("[pub] 只进中转模式下中转发送失败，不回退到目标群")
                return False

    # 普通发送模式（逐张发图）
    mode = str(_cfg.get("image_pack_mode", "stitch"))
    if mode == "stitch" and len(imgs) > 1 and not _cfg.get("staging_group"):
        merged = stitch_images(imgs)
        if merged and os.path.exists(merged):
            imgs = [merged]
            log(f"[pack] 多张图已拼成一张（{os.path.getsize(merged)//1024} KB）")
            
    delay = max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0
    sent_pairs, failed = [], 0
    for t in pending_targets:
        label = f"{t['kind']}:{t['id']}"
        group = t["kind"] == "group"
        action = "send_group_msg" if group else "send_private_msg"
        base = {"group_id": t["id"]} if group else {"user_id": t["id"]}
        try:
            # 2026-12-23 第 12 条：热聊期预计刷屏（≥ 阈值屏）→ 合并成一张合并转发卡再发
            if group and _hot_take_merge(t["id"]):
                _mnodes = _card_nodes(row["roast"], _body, imgs,
                                      cap=int(_cfg.get("max_images_publish", 9)),
                                      layout=_layout_of(row))
                if _mnodes:
                    _mmids = {}
                    _mok, _merrs = _send_card_nodes(_mnodes, [t], tag="pub-hotmerge",
                                                    out_ids=_mmids)
                    if _mok:
                        sent_pairs.append((label, (_mmids.get(label) or [None])[0]))
                        log(f"[pub] {label} 热聊期预计刷屏 → 已合并成一张合并转发卡")
                        continue
                    log(f"[pub] {label} 合并成卡没成功，回退普通发送：{'；'.join(_merrs)[:120]}")
            got = None
            if text_segs:
                data = OB.call(action, {**base, "message": text_segs}, timeout=90) or {}
                got = data.get("message_id")
                time.sleep(delay)
            for img in imgs:
                with open(img, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
                data = OB.call(action, {**base, "message": [{"type": "image", "data": {"file": f"base64://{b64}"}}]},
                               timeout=120) or {}
                got = got or data.get("message_id")
                time.sleep(delay)
            if vids and vmode == "forward":
                for u in vids[:3]:
                    data = OB.call(action, {**base, "message": [{"type": "video", "data": {"file": u}}]}, timeout=120) or {}
                    got = got or data.get("message_id")
                    time.sleep(delay)
            if got is None and not text_segs and not imgs:
                log(f"[pub] {label} 没有可发内容")
                continue
            sent_pairs.append((label, got))
        except Exception as exc:  # noqa: BLE001
            failed += 1
            log(f"[pub] 发往 {label} 失败: {exc}")
            
    if not sent_pairs:
        log("[pub] 所有目标都发送失败，保持 pending")
        return False

    with db() as conn:
        conn.execute("UPDATE candidate_pool SET status='published', published_at=?, sent_message_id=?, "
                     "sent_ids=? WHERE id=?",
                     (now_str(), sent_pairs[0][1],
                      json.dumps([x[1] for x in sent_pairs], ensure_ascii=False), row["id"]))
        conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,1,?) "
                     "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+1, "
                     "updated_at=excluded.updated_at", (row["source_group"], now_str()))
        for label, mid in sent_pairs:
            index_one(conn, row["content_text"] or "", row["image_path"] or "", mid, "sent", label, ocr_text=_row_ocr_text(row), category=row["category"] or "")
            dedupe_store_remember_cid(conn, row["id"], target=label)
            
    log(f"[pub] 已投放 #{row['id']}（源 {group_name}，{row['score']}分）{preview} → "
        f"{', '.join(x[0] for x in sent_pairs)}" + (f"；失败 {failed} 个" if failed else ""))
    for label, mid in sent_pairs:
        if mid is not None:
            _quote_fact_to_target(row, label, mid)
    return True


def _fact_gate_for_release(row) -> dict:
    """隔离后人工放行 / 审核群确认发送前补查真假（2026-12-24 第 3 条）。

    人工放行、审核群确认发送的见闻/知识类发送前仍要补查一次（不能因人工放行跳过）；
    不适用/查不到只记日志不引用回复；明确结论随目标群/中转群引用回复附出。
    失败不影响放行，返回更新后的 row。
    """
    try:
        # 2026-12-26：走统一入口 _fact_prepare_row，图片新闻（正文空、文字在
        # ocr_text/reason 里）也能被拼进 _fact_text 查真假，不再用 content_text 判空漏查。
        d = _fact_prepare_row(row, tag="放行前", force=True)
        fgv = None
        return d
    except Exception as exc:  # noqa: BLE001
        log(f"[fact] 放行前补查真假失败（不影响放行）：{exc}")
        return row


def release_candidate(cid: int, dry: bool = False, only=None) -> dict:
    """把「待放行 / 仅中转」的条目手动发到目标群。

    和 publish_one 的区别：它不挑最优、不看间隔和每日额度，只认你点的那一条。
    先试直转原卡片，不行再重建，再不行退回文字+图片——三步都失败才算失败。
    only：只发这些目标（"group:ID"/"private:ID" 集合，审核群 /直发 12 1,3 用）；
    None = 全部目标（老行为）。
    """
    if OB is None:
        return {"ok": False, "error": "协议端没连上"}
    with db() as conn:
        row = conn.execute(
            "SELECT p.*, r.content_text AS content_text, r.image_path AS image_path, "
            "r.image_paths AS image_paths, r.video_urls AS video_urls, "
            "r.card_json AS card_json, "
            "r.source_msg_id AS source_msg_id, r.forward_nodes AS forward_nodes, "
            "r.seg_order AS seg_order "
            "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.id=?", (int(cid),)).fetchone()
    if not row:
        return {"ok": False, "error": "找不到这条候选"}
    if row["status"] not in ("staged", "pending", "quarantined"):
        return {"ok": False, "error": f"当前状态是 {row['status']}，不需要再放行"}

    targets = _cfg.get("targets") or []
    if not targets:
        return {"ok": False, "error": "没配投放目标（targets 为空）"}
    if only is not None:
        _only_set = {str(x) for x in (only or [])}
        targets = [t for t in targets
                   if f"{t.get('kind') or 'group'}:{t.get('id')}" in _only_set]
        if not targets:
            return {"ok": False, "error": "指定的目标群序号不存在（在审核群发 /发 看目标群列表）"}

    imgs = []
    try:
        imgs = [x for x in json.loads(row["image_paths"] or "[]") if x and os.path.exists(x)]
    except Exception:  # noqa: BLE001
        imgs = []
    if not imgs and row["image_path"] and os.path.exists(row["image_path"]):
        imgs = [row["image_path"]]
    imgs = imgs[:int(_cfg.get("max_images_publish", 9))]

    text_segs = []
    if row["roast"]:
        text_segs.append({"type": "text", "data": {"text": row["roast"]}})
    if row["content_text"]:
        text_segs.append({"type": "text", "data": {"text": row["content_text"][:1200]}})

    try:
        fwd_nodes = json.loads(row["forward_nodes"] or "[]")
    except Exception:  # noqa: BLE001
        fwd_nodes = []

    # 目标去重：已经发过同款的群跳过
    dh = dhash(row["image_path"]) if (row["image_path"] and os.path.exists(row["image_path"])) else ""
    with db() as conn:
        _r_ocr = ""
        try:
            _r_ocr = row["ocr_text"] or ""
        except Exception:  # noqa: BLE001
            _r_ocr = ""
        todo, _why_dup = [], ""
        for t in targets:
            _lbl = f"{t['kind']}:{t['id']}"
            if target_has_dup(conn, row["content_text"] or "", row["image_path"] or "", _lbl, dh, ocr=_r_ocr, ocr_known=_ocr_enabled(), category=row["category"] or ""):
                _why_dup = _why_dup or f"{_lbl} 历史里已有同款"
                continue
            _ds_r = dedupe_store_hit(conn, row["content_text"] or "", imgs, [_r_ocr], target=_lbl, ocr_known=_ocr_enabled(), category=row["category"] or "")
            if _ds_r:
                _why_dup = _why_dup or f"{_lbl} 去重仓：{_ds_r}"
                continue
            todo.append(t)
        if not todo and _why_dup:
            # 只有「所有目标都已有同款」才整体不发；部分目标缺的去补发
            pass
    if not todo:
        return {"ok": False, "error": "所有目标都已有同款，没发"}

    if dry:
        return {"ok": True, "title": "演习", "message": f"会给 {len(todo)} 个目标发送 #{cid}"}

    # 2026-12-23 第 3 条：隔离后人工放行也要补查真假（隔离条目没过发布前闸门）
    row = _fact_gate_for_release(row)

    fwd_mode = str(_cfg.get("forward_mode") or "auto")
    done, left = [], list(todo)
    rel_ids: dict = {}        # 目标标签 → 发出去的消息/卡片 id（引用回复靠它反查）
    fail_notes: list = []     # 2026-12-21 第 19 条：每个目标的真实失败原因，最后要贴给用户
    # 2026-12-27：QQ 回执缺失（group message delivery was not confirmed / no message receipt）
    # 时不能再换 3 种方式轮番重试：要么是群禁言/账号风控/机器人不在群，重试全败还刷日志；
    # 要么其实已经发出去了，换方式重发=群里重复。记下来，这个目标后面各阶段一律跳过。
    _uncertain: set = set()

    def _mark_uncertain(label: str, exc) -> None:
        if label in _uncertain:
            return
        _uncertain.add(label)
        fail_notes.append(
            f"{label}：QQ 未回执（消息可能已发出，也可能被群禁言/风控/机器人不在群拦截）"
            f"— 已停止对该目标换方式重试，请到群里确认后手动处理")
        log(f"[release] #{row['id']} {label} QQ 未回执（{str(exc)[:70]}）"
            f" → 不再换发送方式重试；多半是群禁言/账号风控/机器人不在群，去群里看一眼")

    # 0) 原消息是分享卡片（B站/小黑盒/贴吧小程序）→ 优先原样以卡片发出
    if left and _row_card_payloads(row):
        _c_ok, _c_errs, _c_mids = _send_share_card_to(row, left, tag="release")
        if _c_mids:
            rel_ids.update(_c_mids)
        for _lbl in _c_ok:
            done.append(_lbl)
            left[:] = [t for t in left if f"{t['kind']}:{t['id']}" != _lbl]
        fail_notes.extend(_c_errs)
        if _c_ok:
            log(f"[release] #{row['id']} 以原分享卡片发出 → {', '.join(_c_ok)}")
        if not _c_ok and _c_errs:
            fail_notes.append("原分享卡片发送失败，改走文字/图片回退")

    # ① 直转原卡片。做不了要留原因：消息号缺失在这里说明，协议端动作失败
    # 的逐目标原因由 _direct_forward_all 逐条打出来。
    if fwd_nodes and fwd_mode in ("auto", "direct"):
        if not row["source_msg_id"]:
            log(f"[release] #{row['id']} 直转原卡片做不了：没记下原消息号"
                f"（source_msg_id 为空）→ 走回退链")
        else:
            _dfe: list = []
            done = _direct_forward_all(row["source_msg_id"], left, rel_ids, errs=_dfe)
            for _en in _dfe:
                if _is_receipt_gap(_en):
                    _mark_uncertain(str(_en).split("：")[0], _en)
            fail_notes.extend(x for x in _dfe if not _is_receipt_gap(x))
            left = [t for t in left if f"{t['kind']}:{t['id']}" not in done
                    and f"{t['kind']}:{t['id']}" not in _uncertain]

    # ② 重建卡片
    if left and fwd_nodes and fwd_mode in ("auto", "rebuild"):
        batch = max(1, int(_cfg.get("forward_batch_nodes", 30)))
        batches = [fwd_nodes[k:k + batch] for k in range(0, len(fwd_nodes), batch)]
        for t in list(left):
            label = f"{t['kind']}:{t['id']}"
            if label in _uncertain:
                continue
            base = {"group_id": t["id"]} if t["kind"] == "group" else {"user_id": t["id"]}
            got = 0
            for nb in batches:
                try:
                    d = OB.call("send_forward_msg", {**base, "messages": nb}, timeout=180) or {}
                    if isinstance(d, dict) and d.get("message_id"):
                        rel_ids.setdefault(label, []).append(d["message_id"])
                    got += 1
                    time.sleep(0.8)
                except Exception as exc:  # noqa: BLE001
                    log(f"[release] 重建卡片到 {label} 失败: {str(exc)[:80]}")
                    if _is_receipt_gap(exc):
                        _mark_uncertain(label, exc)
                    else:
                        fail_notes.append(f"{label}：重建卡片失败：{str(exc)[:120]}")
                    break
            if got and label not in _uncertain:
                done.append(label)
                left.remove(t)

    # ②.5 原消息是普通单条消息（单条多图 / 图文混排）：按原消息格式整条发出
    #     （同一条消息数组里按 seg_order 排文字和图），不建卡、不拆气泡。
    if left and _single_plain_row(row):
        pieces_s = _pieces(row["roast"], row["content_text"], imgs, layout=_layout_of(row))
        msgs = _single_msg_bubbles(pieces_s)
        delay_s = max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0
        for t in list(left):
            label = f"{t['kind']}:{t['id']}"
            if label in _uncertain:
                continue
            group = t.get("kind") == "group"
            act = "send_group_msg" if group else "send_private_msg"
            base = {"group_id": t["id"]} if group else {"user_id": t["id"]}
            got = 0
            for msg in msgs:
                try:
                    d = OB.call(act, {**base, "message": msg}, timeout=120) or {}
                    if isinstance(d, dict) and d.get("message_id"):
                        rel_ids.setdefault(label, []).append(d["message_id"])
                    got += 1
                    time.sleep(delay_s)
                except Exception as exc:  # noqa: BLE001
                    if _is_receipt_gap(exc):
                        _mark_uncertain(label, exc)
                    else:
                        log(f"[release] #{row['id']} 单条原格式发往 {label} 失败: {str(exc)[:120]}")
                        fail_notes.append(f"{label}：单条原格式发送失败：{str(exc)[:120]}")
                    break
            if got and got >= len(msgs):
                done.append(label)
                left.remove(t)
                log(f"[release] #{row['id']} 按原消息格式发出（{got}/{len(msgs)} 条）→ {label}")
            elif got:
                fail_notes.append(f"{label}：只发出 {got}/{len(msgs)} 条，剩余失败（见上）")

    # ③ 多图 / 多条 → 合成一张合并转发卡（默认 auto）
    # 以前这里直接掉到「文字一条、图片一张一张发」：九宫格一次发九张，
    # 群里刷屏，搬运的人自己看着也像在刷。卡是一页能展开的，不会挤爆。
    if left:
        parts = 1
        try:
            parts = int((json.loads(row["extra"] or "{}").get("agg") or {}).get("parts") or 1)
        except Exception:  # noqa: BLE001
            parts = 1
        # 2026-12-15：多图 / 图文混排（parts≥2）一律建卡，不受 single_as_card 影响
        # ——旧逻辑关着时会把一条多图消息拆成「文字一条、图一张张发」，用户第 17 条点名要改。
        if _release_wants_card(imgs, parts):
            # 一页一样东西：吐槽 / 群友N：原文 / 每张图。整条塞进一页的话，
            # 点开卡片只看到一坨文字加一堆图，分不清哪句配哪张。
            nodes = _card_nodes(row["roast"], row["content_text"], imgs,
                                cap=int(_cfg.get("max_images_publish", 9)),
                                layout=_layout_of(row))
            if nodes:
                _left3 = [t for t in left if f"{t['kind']}:{t['id']}" not in _uncertain]
                ok_labels, errs = _send_card_nodes(nodes, _left3, tag="release",
                                                   out_ids=rel_ids)
                _errs_keep = []
                for _en in (errs or []):
                    if _is_receipt_gap(_en):
                        _mark_uncertain(str(_en).split("：")[0], _en)
                    else:
                        _errs_keep.append(_en)
                fail_notes.extend(_errs_keep)
                for label in ok_labels:
                    done.append(label)
                    left[:] = [t for t in left if f"{t['kind']}:{t['id']}" != label]
                if ok_labels:
                    log(f"[release] #{row['id']} 合成一张卡（{len(nodes)} 页 / {len(imgs)} 图 / {parts} 条）"
                        f" → {', '.join(ok_labels)}")

    # ④ 一条一条发（建卡失败，或本来就是单图单条）
    # 顺序同卡片：吐槽 / 群友N：原文 / 每张图，各占一个气泡，不再并成一条。
    delay = max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0
    seq_pieces = _pieces(row["roast"], row["content_text"], imgs, layout=_layout_of(row))
    for t in list(left):
        label = f"{t['kind']}:{t['id']}"
        if label in _uncertain:
            continue
        group = t["kind"] == "group"
        act = "send_group_msg" if group else "send_private_msg"
        base = {"group_id": t["id"]} if group else {"user_id": t["id"]}
        try:
            for pc in seq_pieces:
                if pc["kind"] == "text":
                    msg = [{"type": "text", "data": {"text": _bubble_text(pc)[:800]}}]
                    tmo = 90
                else:
                    with open(pc["path"], "rb") as f:
                        b64 = base64.b64encode(f.read()).decode()
                    msg = [{"type": "image", "data": {"file": f"base64://{b64}"}}]
                    tmo = 120
                d = OB.call(act, {**base, "message": msg}, timeout=tmo) or {}
                if isinstance(d, dict) and d.get("message_id"):
                    rel_ids.setdefault(label, []).append(d["message_id"])
                time.sleep(delay)
            if seq_pieces:
                done.append(label)
        except Exception as exc:  # noqa: BLE001
            if _is_receipt_gap(exc):
                _mark_uncertain(label, exc)
            else:
                log(f"[release] 发往 {label} 失败: {str(exc)[:120]}")
                fail_notes.append(f"{label}：逐条发送失败：{str(exc)[:120]}")

    if not done:
        _why = "；".join(dict.fromkeys(fail_notes))[:600]
        _ufix = ""
        if _uncertain:
            _ufix = ("（QQ 未回执通常是：① 机器人在该群被禁言 / 群全员禁言 ② 账号被风控限流 "
                     "③ 机器人不在该群 / 群号填错；先到群里看一眼有没有收到，确认没发再手动重试）")
        return {"ok": False,
                "error": ("所有目标都发送失败，保持原状态" + (f"。失败原因：{_why}" if _why else "")
                          + _ufix)}

    with db() as conn:
        _rel = [m for v in rel_ids.values() for m in (v or [])]
        conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                     "defer_reason='', sent_message_id=?, sent_ids=? WHERE id=?",
                     (now_str(), (_rel[0] if _rel else None),
                      json.dumps(_rel, ensure_ascii=False), row["id"]))
        conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,1,?) "
                     "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+1, "
                     "updated_at=excluded.updated_at", (row["source_group"], now_str()))
        for label in done:
            index_one(conn, row["content_text"] or "", row["image_path"] or "", None, "sent", label, ocr_text=_row_ocr_text(row), category=row["category"] or "")
            dedupe_store_remember_cid(conn, row["id"], target=label)
    log(f"[release] #{row['id']} 已放行 → {', '.join(done)}")
    for label in done:
        _mids = rel_ids.get(label) or []
        if _mids:
            _quote_fact_to_target(row, label, _mids[0])
    _msg = f"#{row['id']} 已发到 {', '.join(done)}"
    if fail_notes:
        _msg += f"；未发出：{'；'.join(dict.fromkeys(fail_notes))[:400]}"
    return {"ok": True, "title": "已放行", "message": _msg}


def find_target_candidate(evt: dict):
    segments = evt.get("message") or []
    reply_id = None
    for seg in segments:
        if seg.get("type") == "reply":
            try:
                reply_id = int((seg.get("data") or {}).get("id"))
            except (TypeError, ValueError):
                reply_id = None
    with db() as conn:
        if reply_id:
            row = conn.execute("SELECT * FROM candidate_pool WHERE sent_message_id=?", (reply_id,)).fetchone()
            if not row:
                row = conn.execute("SELECT * FROM candidate_pool WHERE sent_ids LIKE ?",
                                   (f"%{reply_id}%",)).fetchone()
            if row:
                return row, "reply"
        row = conn.execute("SELECT * FROM candidate_pool WHERE status='published' "
                           "AND published_at >= datetime('now','localtime','-6 hours') "
                           "ORDER BY published_at DESC LIMIT 1").fetchone()
        return (row, "window") if row else (None, None)


# ---------------------------------------------------------------- 审核群指令
# 隔离区只留在本机，人得开电脑才能放行。审核群是「手机上的复核台」：
# 推送过去时记下 msg_id → 条目号，群里**引用那条推送消息**直接回指令就能处理，
# 不用再打编号（2026-12-19）：
#   （引用推送）回 /发        ← 直发到全部目标群
#   （引用推送）回 /发 1,3    ← 只发指定目标群
#   （引用推送）回 /撤        ← 撤回这条直发出去的消息（2 分钟内）
#   （引用推送）回 /丢        ← 后台销毁
#   （引用推送）回 /看        ← 重发详情
#   （引用推送）回 /依据      ← 查看完整判定依据（各层明细 / 模型原始理由）
# 老写法 /发 12、/发 12 1,3、/撤 12、/丢 12、/看 12、/依据 12 继续兼容；
# /发 不带编号且没引用 → 列目标群名单。
_REVIEW_CMD_RX = re.compile(
    r"^\s*[/／]?\s*(直发|发|丢|删|看|详情|依据|证据|明细|详细|撤回|撤)\s*#?\s*(\d{1,9})([^\r\n]*)",
    re.IGNORECASE)
# 引用推送消息回复时：指令后面可带群序号（/发 1,3），也可什么都不带（/发、/撤、/丢、/看、/依据）
_REVIEW_QUOTE_RX = re.compile(
    r"^\s*[/／]?\s*(直发|发|丢|删|看|详情|依据|证据|明细|详细|撤回|撤)\s*(.*)$",
    re.IGNORECASE | re.DOTALL)
# 没引用、也没写编号，只回了「/撤」「/丢」「/看」「/依据」→ 提醒要引用哪条消息
_REVIEW_BARE_RX = re.compile(
    r"^\s*[/／]\s*(直发|发|丢|删|看|详情|依据|证据|明细|详细|撤回|撤)\s*[?？]?\s*$")
# 不带序号：/发、/直发、/目标群 … → 回目标群名单 + 用法
_REVIEW_DIRECT_LIST_RX = re.compile(
    r"^\s*[/／]?\s*(?:直发|目标群|目标列表|发)\s*(?:列表)?\s*[?？]?\s*$")
_RECALL_WINDOW_S = 120   # QQ 群/私聊普通消息的撤回时限（2 分钟）


def _review_targets() -> list:
    """当前配置的目标群/私聊，按顺序编号 1..N（/直发 的群聊序号就是它）。"""
    out = []
    for t in (_cfg.get("targets") or []):
        if not isinstance(t, dict):
            continue
        kind = str(t.get("kind") or "group")
        try:
            tid = int(t.get("id") or 0)
        except Exception:  # noqa: BLE001
            tid = 0
        if not tid:
            continue
        name = ""
        if kind == "group" and OB is not None:
            try:
                name = str(OB.get_group_name(tid) or "")
            except Exception:  # noqa: BLE001
                name = ""
        out.append({"idx": len(out) + 1, "kind": kind, "id": tid,
                    "label": f"{kind}:{tid}",
                    "name": name or str(tid)})
    return out


def _review_direct_help() -> str:
    """「/发」不带序号时回到审核群的目标群清单 + 用法（第 14 条）。"""
    ts = _review_targets()
    if not ts:
        return "当前没有配置投放目标群（去面板「连接与群号」里填 targets）"
    lines = ["当前目标群（/发 后面跟的群聊序号）："]
    for t in ts:
        if t["kind"] == "group":
            lines.append(f"{t['idx']}. 群「{t['name']}」({t['id']})")
        else:
            lines.append(f"{t['idx']}. 私聊 {t['name']}")
    lines += [
        "用法（在审核群引用机器人的那条推送回复指令即可）：",
        "· /发 → 到策略目标群（目标群策略实际命中的群；被策略判未投的不发）",
        "· /发 1,2… → 只发指定群（多个用英文逗号/顿号/空格隔开；写「群1」也认；可越过策略硬发）",
        "· /撤 → 撤回已直发出去的消息（QQ 限发出后 2 分钟内）",
        "· /丢 → 后台删掉该条",
        "· /依据 → 查看这条的完整判定依据（各层明细 / 模型原始理由）",
        "· 审核群只发原内容时：引用原内容回一句 → 调出这条的审核消息；再引用审核消息回上面的指令",
    ]
    return "\n".join(lines)


def _parse_target_pick(rest: str):
    """解析「/直发 12 1,3」里的群聊序号。返回 (labels|None, err)。

    None = 没写序号（发全部）；labels 是 'kind:ID' 列表。分隔符：中英文逗号、
    顿号、分号、空格都行；序号前写「群」也认（群1）。写错/超范围返回说明文字。
    """
    rest = str(rest or "").strip()
    if not rest:
        return None, ""
    parts = [x for x in re.split(r"[,，、;；/\s]+", rest) if x]
    ts = _review_targets()
    keys, bad = [], []
    for p in parts:
        q = p.lstrip("群#＃").strip()
        if not q.isdigit():
            bad.append(p)
            continue
        i = int(q)
        if 1 <= i <= len(ts):
            if ts[i - 1]["label"] not in keys:
                keys.append(ts[i - 1]["label"])
        else:
            bad.append(p)
    if bad:
        return [], (f"群聊序号「{'、'.join(bad[:5])}」无效（当前共 {len(ts)} 个目标，"
                    f"发 /发 看列表）")
    if not keys:
        return [], "没给要发的群聊序号（发 /发 看列表）"
    return keys, ""


def _quote_strip_cid(rest: str, cid: int) -> str:
    """引用回复里有人还按老习惯写「/发 12 1,3」或「/发 12」：把开头的条目号剥掉。

    · 后面还有内容且开头数字 == 引用条目号 → 剥掉，余下当群序号（12 → 23 这种不是同一条，不动）；
    · 只有数字且 == 引用条目号、又明显不可能是群序号（条目号 > 目标群数量）→ 当「全部目标」；
    · 其余原样返回，交给 _parse_target_pick 当群序号解析（引用回复下「/发 1」= 1 号目标群）。
    """
    mm = re.match(r"^[#＃]?(\d{1,9})(?:\s+(.*))?$", str(rest or "").strip())
    if not mm:
        return rest
    n = int(mm.group(1))
    tail = (mm.group(2) or "").strip()
    if tail:
        return tail if n == int(cid) else rest
    if n == int(cid):
        try:
            n_tgt = len(_review_targets())
        except Exception:  # noqa: BLE001
            n_tgt = 0
        if int(cid) > n_tgt:
            return ""
    return rest


def _review_cmd_text(segs) -> str:
    """审核群指令文本：先去掉「引用段」和「@ 段」，再取文字。

    QQ / 手机端「引用回复」会自动在消息里塞一个 @机器人 段，seg_text 会把它
    渲染成「@某人」，整句变成「@某人 发」——指令正则从行首匹配永远对不上，
    表现就是「引用了、回了指令、机器人一点反应都没有」。@ 段本来就不是指令
    的一部分，统一剥掉；个别协议端把 @ 直接写进 text 段的也兜底剥掉。
    """
    if not isinstance(segs, list):
        return seg_text(segs)
    cleaned = [s for s in segs
               if not (isinstance(s, dict) and s.get("type") in ("reply", "at"))]
    txt = seg_text(cleaned)
    txt = re.sub(r"^(?:\s*@[^\s@]+\s*)+", "", txt)
    return txt.strip()


def _review_reply(gid: int, text: str, limit: int = 600) -> None:
    try:
        OB.call("send_group_msg", {"group_id": int(gid),
                                   "message": [{"type": "text", "data": {"text": str(text)[:limit]}}]},
                timeout=20)
    except Exception as exc:  # noqa: BLE001
        log(f"[review] 回执发送失败: {exc}")


def _review_perm_ok(uid: int) -> bool:
    """谁能操作审核群里的条目。

    优先 review_admin，退回 admin_qq；两个都没配就放行整个群
    （审核群是自己建的，成员本来就该能复核），并在回执里提醒去配一个。
    """
    owner = int(_cfg.get("review_admin") or 0) or int(_cfg.get("admin_qq") or 0)
    return True if not owner else int(uid) == owner


def _review_detail_text(cid: int) -> str:
    """`/依据 <编号>` 的完整判定依据：优先用推送时缓存的明细，重启后回退读库拼。"""
    ci = int(cid)
    ent = _REVIEW_DETAIL_CACHE.get(ci)
    if ent:
        lines = [f"#{ci} 完整判定依据" + (f"（{ent.get('head')}）" if ent.get("head") else "")]
        if ent.get("score") is not None:
            lines.append(f"分数：{float(ent.get('score') or 0):g} 分")
        if ent.get("rule"):
            lines.append(f"触发规则：{ent.get('rule')}")
        if ent.get("layer_raw") or ent.get("layer"):
            lines.append(f"判定来源（完整）：{ent.get('layer_raw') or ent.get('layer')}")
            if ent.get("layer") and ent.get("layer_raw") and ent.get("layer") != ent.get("layer_raw"):
                lines.append(f"判定来源（规范）：{ent.get('layer')}")
        if ent.get("disp"):
            lines.append(f"处置：{ent.get('disp')}")
        det = str(ent.get("detail") or "").strip()
        if det:
            lines.append("依据明细：\n" + det)
        elif ent.get("basis"):
            lines.append("依据：" + str(ent.get("basis")))
        return "\n".join(lines)[:1800]
    # 重启/旧条目：回退读库，拿已有字段拼一份尽量详细的
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT p.*, r.content_text AS r_ct, r.image_paths AS r_ips "
                "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id=p.raw_message_id "
                "WHERE p.id=?", (ci,)).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    if not row:
        return f"#{ci} 找不到这条的完整依据（可能已被清理，或还没推过审核消息）"
    try:
        ex = json.loads(row["extra"] or "{}")
    except Exception:  # noqa: BLE001
        ex = {}
    if not isinstance(ex, dict):
        ex = {}
    lines = [f"#{ci} 完整判定依据（重启后从记录恢复）"]
    lines.append(f"分类：{row['category'] or '—'} · {float(row['score'] or 0):g} 分 · 状态：{row['status'] or '—'}")
    _flags = [
        f"类别={row['sensitive_kind']}" if row["sensitive_kind"] else "",
        f"身份={row['safety_role']}" if row["safety_role"] else "",
        f"规则码={row['block_reason']}" if row["block_reason"] else ""]
    if any(_flags):
        lines.append("敏感标记：" + " · ".join(x for x in _flags if x))
    _why = str(row["reason"] or "").strip()
    _defer = str(row["defer_reason"] or "").strip()
    if _why:
        lines.append("判定理由：" + _why[:600])
    if _defer and _defer != _why:
        lines.append("落库说明：" + _defer[:200])
    if ex.get("route_why"):
        lines.append("路由：" + str(ex.get("route_why"))[:200])
    _loc = ex.get("local") if isinstance(ex.get("local"), dict) else {}
    if _loc:
        lines.append("本地初分：" + f"{_loc.get('score')}（{_loc.get('category') or '—'}，"
                                    f"{_loc.get('engine') or '—'}）"
                     + (f" {_loc.get('engine_note')}" if _loc.get("engine_note") else ""))
    for key, label in (("pack", "外链资源包"), ("vt_no_review", "图片复核"), ("saved", "省 token")):
        if ex.get(key):
            lines.append(f"{label}：{str(ex.get(key))[:160]}")
    _ft = ex.get("fact") if isinstance(ex.get("fact"), dict) else None
    if _ft and _ft.get("verdict"):
        lines.append("查真假：" + str(_ft.get("verdict")) + " · " + str(_ft.get("basis") or "")[:300])
    _ocr = str(row["ocr_text"] or "").strip()
    if _ocr:
        lines.append("OCR：" + _ocr[:300])
    return "\n".join(lines)[:1800]


def _review_detail_resend(gid: int, cid: int) -> None:
    """`/依据 <编号>`：把完整判定依据（各层明细/模型原始理由）发回审核群。"""
    txt = _review_detail_text(cid)
    _review_reply(gid, txt, limit=1800)
    log(f"[review] 审核群指令「依据 #{cid}」→ 已发完整依据（{len(txt)} 字符）")


def _review_policy_only_targets(cid: int):
    """「/发」不带群序号时的目标：目标群策略实际命中的群（'kind:ID' 列表）。

    返回 None = 没配目标群策略（照旧全部目标）；[] = 配了策略但一个都没命中。
    2026-12-26：文案从「到全部目标群」改成「到策略目标群」，代码同步按策略过滤，
    未投的目标不硬发；要越过策略发指定群，用「/发 1,2…」显式指定。
    """
    try:
        if not _target_policy_raw():
            return None
    except Exception:  # noqa: BLE001
        return None
    try:
        with db() as conn:
            row = conn.execute(
                "SELECT p.category AS category, p.score AS score, p.reason AS reason, "
                "p.roast AS roast, p.keywords AS keywords, p.tags AS tags, "
                "p.defer_reason AS defer_reason, p.ocr_text AS ocr_text, "
                "r.content_text AS content_text "
                "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                "WHERE p.id=?", (int(cid),)).fetchone()
    except Exception as exc:  # noqa: BLE001
        log(f"[review] 查目标群策略失败（按全部目标处理）：{exc}")
        return None
    if not row:
        return None
    obj = {k: row[k] for k in row.keys()}
    out = []
    for t in _review_targets():
        try:
            ev = target_policy_eval(t["label"], obj)
        except Exception:  # noqa: BLE001
            continue
        if ev.get("decision") == "allow":
            out.append(t["label"])
    return out


def _review_send_group_text(gid: int, text: str, reply_to: int = 0, role: str = "review",
                            cid: int = 0, limit: int = 1800) -> bool:
    """往审核群发一段文字（可选引用回复某条消息）；成功时记「消息 id → cid, role」映射。"""
    if OB is None:
        return False
    _txt = str(text or "")[:int(limit)]
    _segs = []
    if reply_to:
        _segs.append({"type": "reply", "data": {"id": str(int(reply_to))}})
    _segs.append({"type": "text", "data": {"text": _txt}})
    try:
        _sent = OB.call("send_group_msg", {"group_id": int(gid), "message": _segs}, timeout=20)
        if cid:
            _review_map_note(_sent, cid, role)
        return True
    except Exception as exc:  # noqa: BLE001
        if reply_to:
            # 有的协议端不认引用段：退回普通消息再试一次
            try:
                _sent = OB.call("send_group_msg", {"group_id": int(gid), "message": [
                    {"type": "text", "data": {"text": _txt}}]}, timeout=20)
                if cid:
                    _review_map_note(_sent, cid, role)
                return True
            except Exception as exc2:  # noqa: BLE001
                log(f"[review] 回执发送失败（引用/普通都失败）: {exc2}")
                return False
        log(f"[review] 回执发送失败: {exc}")
        return False


def _review_rebuild_text(cid: int) -> str:
    """重启后缓存丢失时，从候选库重建一条审核消息（不含原图，只给文字版）。"""
    with db() as conn:
        row = conn.execute(
            "SELECT p.*, r.image_path AS ip, r.image_paths AS ips "
            "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.id=?", (int(cid),)).fetchone()
    if not row:
        return ""
    status = row["status"] or ""
    tip = {"quarantined": "隔离中", "blocked": "已拦截（原图已删）",
           "destroyed": "已销毁", "staged": "在中转群", "published": "已投放",
           "pending": "待放行"}.get(status, status or "未知")
    # 敏感原因优先取真实规则/敏感属性，不能拿「隔离中」这种状态词顶替（否则重建/查看时
    # 敏感原因一栏会变成「敏感原因：隔离中」）。
    _code = str(row["block_reason"] or "")
    _kind = str(row["sensitive_kind"] or "")
    _rule_r = ""
    if _code:
        _rule_r = sc_safety.code_label(_code)
    elif _kind:
        _rl = sc_safety.ROLE_LABEL.get(sc_safety.norm_role(row["safety_role"]), "")
        _rule_r = (f"{_rl}·" if _rl else "") + _kind
    if not _rule_r:
        # 图内文字规则（只有敏感词、没有硬规则码）的条目：block_reason/kind 都为空，
        # 从理由里取回「图内文字命中敏感词：…」，否则重建时会落到「敏感原因：隔离中」。
        _r0 = str(row["reason"] or row["defer_reason"] or "").strip()
        _m0 = re.match(r"((?:图内文字)?命中敏感词[:：][^（(]+)", _r0)
        if _m0:
            _rule_r = _m0.group(1).strip()
    return _review_text(None, category=row["category"] or "", score=row["score"] or 0,
                        reason=row["defer_reason"] or row["reason"] or "",
                        group_name=str(row["source_group"] or ""),
                        group=row["source_group"] or "", nickname="（详情）",
                        title=f"#{cid} · {tip}", cid=int(cid),
                        layer="人工查看/重发（隔离条目详情）", rule=_rule_r or tip,
                        evidence=row["defer_reason"] or row["reason"] or "", cache=False)


def _review_show_cid(gid: int, cid: int, reply_to: int = 0) -> bool:
    """引用原内容时：把该条的审核消息回出来（新消息按 role=review 记映射，再引用即可下指令）。"""
    ci = int(cid)
    txt = str(_REVIEW_LAST_TEXT.get(ci) or "").strip()
    if not txt:
        try:
            txt = _review_rebuild_text(ci)
        except Exception as exc:  # noqa: BLE001
            log(f"[review] 重建 #{ci} 审核消息失败：{exc}")
            txt = ""
    if not txt:
        _review_send_group_text(gid, f"#{ci} 找不到这条的审核消息（可能已被清理）", reply_to)
        return False
    ok = _review_send_group_text(gid, txt, reply_to=reply_to, role="review",
                                 cid=ci, limit=1800)
    if ok:
        log(f"[review] 引用原内容 → 已回 #{ci} 的审核消息（{len(txt)} 字符）")
    return ok


def _review_cmd_do(gid: int, cmd: str, cid: int, only=None) -> None:
    """真正执行。放后台线程跑：发群、发目标群都是网络操作，不能卡住 WS 心跳。
    only：/直发 指定的目标标签列表（None = 全部目标，老行为）。"""
    try:
        if cmd not in ("依据", "证据", "明细", "详细"):
            try:
                _pcat = _cand_category(cid)
                if _review_mode(_review_kind_of(_pcat), _pcat) == "ping":
                    _review_reply(gid, f"#{cid} 是「仅消息提醒」模式：原内容未推送，需去源群查看；只支持 /依据")
                    log(f"[review] 审核群指令「{cmd} #{cid}」→ 该条为仅提醒模式，拒绝依赖原内容的指令")
                    return
            except Exception:  # noqa: BLE001
                pass
        if cmd in ("看", "详情"):
            _review_resend(gid, cid)
            return
        if cmd in ("依据", "证据", "明细", "详细"):
            _review_detail_resend(gid, cid)
            return
        if cmd in ("撤", "撤回"):
            _review_recall(gid, cid)
            return
        # 直接复用面板那三套动作，逻辑只有一份：
        #   发 / 直发 → 目标群（按状态分流：已在中转的走合并转发，隔离的现发）
        #   丢 / 删   → 删图 + 标 destroyed
        # 2026-12-19 第 2 条：/发 就是原来的 /直发（不再有「进中转」的群指令）；
        # /直发 保留为老写法兼容。
        action = {"发": "quarantine_send",
                  "直发": "quarantine_send",
                  "丢": "quarantine_destroy",
                  "删": "quarantine_destroy"}.get(cmd, "quarantine_destroy")
        # 2026-12-26：「/发」不带群序号 = 到策略目标群（策略命中的群）；显式 /发 1,2 才按指定群硬发
        _only_use = only
        _pol_note = ""
        if cmd in ("直发", "发") and _only_use is None:
            _pol_only = _review_policy_only_targets(cid)
            if _pol_only is not None:
                if not _pol_only:
                    _review_reply(gid, f"#{cid} 没有策略命中的目标群（全部被目标群策略挡住，未投）；"
                                       f"要硬发某个群请写 /发 群序号（发 /发 看目标群列表）")
                    log(f"[review] 审核群指令「{cmd} #{cid}」→ 目标群策略全部未命中，未发送")
                    return
                _only_use = _pol_only
                _pol_note = "（只发策略命中的目标群）"
        payload = {"ids": [int(cid)]}
        if cmd in ("直发", "发") and _only_use:
            payload["only"] = list(_only_use)
        r = panel_action(action, payload)
        if r.get("ok"):
            msg = f"#{cid} {r.get('title') or '已处理'}{_pol_note}"
            if r.get("message"):
                msg += f"：{r.get('message')}"
            _review_reply(gid, msg)
            log(f"[review] 审核群指令「{cmd} #{cid}」→ {r.get('title') or 'ok'}")
            # 2026-12-27：指令发出的条目状态变了（quarantined→published / destroyed），
            # 面板隔离区/候选列表要立刻跟着变，不等下一次手动刷新。
            try:
                sc_bus.emit("quarantine", {"cid": int(cid), "cmd": cmd, "action": action})
            except Exception:  # noqa: BLE001
                pass
        else:
            _review_reply(gid, f"#{cid} 没做成：{r.get('error') or '未知原因'}")
            log(f"[review] 审核群指令「{cmd} #{cid}」失败：{r.get('error')}")
    except Exception as exc:  # noqa: BLE001
        _review_reply(gid, f"#{cid} 执行出错：{exc}")
        log(f"[review] 审核群指令「{cmd} #{cid}」异常: {exc}")


def _review_resend(gid: int, cid: int) -> None:
    """把某条候选的详情 + 原图重发一遍（群里翻不到、图刷掉了时用）。

    2026-12-26：不再走 notify_review——开了「审核群只发原内容」时那条路只会发原内容。
    这里直接以审核消息形式发文字（记 role=review），再补发原图（记 role=content）。
    """
    ci = int(cid)
    with db() as conn:
        row = conn.execute(
            "SELECT p.*, r.image_path AS ip, r.image_paths AS ips "
            "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.id=?", (ci,)).fetchone()
    if not row:
        _review_reply(gid, f"#{ci} 找不到这条（可能已被清理）")
        return
    txt = str(_REVIEW_LAST_TEXT.get(ci) or "").strip()
    if not txt:
        txt = _review_rebuild_text(ci)
    _review_send_group_text(gid, txt, role="review", cid=ci, limit=1800)
    imgs = [p for p in ([row["ip"]] + _split_json_list(row["ips"])) if p and os.path.exists(p)]
    # 原图按「一条消息多段」发（和原消息一样），不要拆成好几条独立消息
    _seg = []
    for p in imgs:
        try:
            with open(p, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            _seg.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        except Exception as exc:  # noqa: BLE001
            log(f"[review] 重发 #{ci} 读图失败: {exc}")
    if _seg:
        try:
            _sent = OB.call("send_group_msg", {"group_id": int(gid), "message": _seg}, timeout=120)
            _review_map_note(_sent, ci, "content")
        except Exception as exc:  # noqa: BLE001
            log(f"[review] 重发 #{ci} 原图失败: {exc}")


def _recall_forget_dedupe(conn, row) -> None:
    """撤回成功后，把这条记在目标去重索引 / 去重仓里的账抹掉，否则重新 /直发 到同一个群
    会被当成「历史已有同款」拦下。图片发出后可能已被清理、算不出 dHash，那部分只能漏掉；
    文字类的仍然能清掉。"""
    try:
        ct = row["content_text"] or ""
        th = norm_hash(ct)
        paths = _split_json_list(row["image_paths"]) or ([row["image_path"]] if row["image_path"] else [])
        if th:
            conn.execute("DELETE FROM target_index WHERE kind='sent' AND hash=?", (th,))
        dhs = []
        for p in paths:
            dh = dhash(p) if (p and os.path.exists(p)) else ""
            if dh and dh not in dhs:
                dhs.append(dh)
                conn.execute("DELETE FROM target_index WHERE kind='sent' AND dhash=?", (dh,))
        # 去重仓：与 dedupe_store_add 同一套键（t:<norm_hash> / t:<ocr hash> / i:<dh>）
        _en, _days, tmin = _ds_opts()
        if th and len(ct.strip()) >= tmin:
            conn.execute("DELETE FROM dedupe_store WHERE hash=?", ("t:" + th,))
        oh = _ds_ocr_hash(row["ocr_text"] or "")
        if oh:
            conn.execute("DELETE FROM dedupe_store WHERE hash=?", ("t:" + oh,))
        for dh in dhs:
            conn.execute("DELETE FROM dedupe_store WHERE hash=?", ("i:" + dh,))
    except Exception as exc:  # noqa: BLE001
        log(f"[review] 撤回后清去重记账失败（不影响撤回）：{exc}")


def _review_recall(gid: int, cid: int) -> None:
    """第 14 条：撤回「/直发」发出去的消息。

    · 消息 id 来自 candidate_pool.sent_ids / sent_message_id（直发 / 放行时落的库）；
    · QQ 撤回时效 2 分钟：超时仍然尝试一次（协议端 / 群管理可能还能删），失败了照实回报；
    · 全部撤回成功 → 状态退回 quarantined（可再引用推送回 /发 重新选群发，或老写法 /发 cid [群序号]），清 sent_ids；
    · 部分成功 → 只把撤回来的 id 从 sent_ids 里去掉，状态不动，失败原因写回执。
    """
    if OB is None:
        _review_reply(gid, f"#{cid} 撤回失败：协议端没连上")
        return
    with db() as conn:
        row = conn.execute(
            "SELECT p.id AS id, p.status AS status, p.sent_message_id AS sent_message_id, "
            "p.sent_ids AS sent_ids, p.published_at AS published_at, p.ocr_text AS ocr_text, "
            "r.content_text AS content_text, r.image_paths AS image_paths, r.image_path AS image_path "
            "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.id=?", (int(cid),)).fetchone()
    if not row:
        _review_reply(gid, f"#{cid} 找不到这条（可能已被清理）")
        return
    try:
        mids = [int(x) for x in json.loads(row["sent_ids"] or "[]") if str(x).strip()]
    except Exception:  # noqa: BLE001
        mids = []
    sm = int(row["sent_message_id"] or 0)
    if sm and sm not in mids:
        mids.insert(0, sm)
    mids = list(dict.fromkeys(mids))
    if not mids:
        _review_reply(gid, f"#{cid} 没有记录到已发出的消息（当前状态：{row['status'] or '未知'}），"
                           f"没有可撤回的")
        return
    age = _seconds_since(row["published_at"] or "")
    warn = ""
    if age > _RECALL_WINDOW_S:
        warn = (f"⚠ 这条是 {int(age // 60)} 分 {int(age % 60)} 秒前发的，"
                f"已超过 QQ 的 2 分钟撤回时效，仍尝试撤回…\n")
    ok_ids, fails = [], []
    for mid in mids:
        try:
            OB.call("delete_msg", {"message_id": int(mid)}, timeout=20)
            ok_ids.append(mid)
        except Exception as exc:  # noqa: BLE001
            fails.append((mid, str(exc)[:80]))
    remain = [m for m in mids if m not in set(ok_ids)]
    with db() as conn:
        if ok_ids and not fails:
            conn.execute("UPDATE candidate_pool SET status='quarantined', sent_message_id=NULL, "
                         "sent_ids='[]', published_at=NULL, defer_reason='已撤回（审核群指令）' "
                         "WHERE id=?", (int(cid),))
        elif ok_ids:
            conn.execute("UPDATE candidate_pool SET sent_ids=?, sent_message_id=? WHERE id=?",
                         (json.dumps(remain, ensure_ascii=False),
                          (remain[0] if remain else None), int(cid)))
        if ok_ids:
            _recall_forget_dedupe(conn, row)
    if ok_ids and not fails:
        msg = (f"#{cid} 已撤回 {len(ok_ids)} 条消息（状态已退回隔离区，"
               f"可用 /发 {cid} 群序号 重新选群发）")
    elif ok_ids:
        detail = "；".join(f"{m}：{why}" for m, why in fails[:3])
        msg = (f"#{cid} 部分撤回：成功 {len(ok_ids)} 条，失败 {len(fails)} 条（{detail}）。"
               f"失败的多半是超过 2 分钟时效 / 消息已被删 / 协议端报错，可去目标群手动撤回")
    else:
        detail = "；".join(f"{m}：{why}" for m, why in fails[:3])
        msg = (f"#{cid} 撤回失败（{detail}）。超过 2 分钟的消息 QQ 不允许撤回，"
               f"只能让群管理员手动删除或忽略")
    _review_reply(gid, warn + msg)
    log(f"[review] 审核群指令「撤回 #{cid}」：成功 {len(ok_ids)}/{len(mids)}，失败 {len(fails)}")


def handle_review_cmd(evt: dict) -> None:
    """审核群里的一句话指令（斜杠可省、全角也行）。

    新玩法（2026-12-19）：**引用机器人推的那条审核消息**，在引用里回复指令即可，
    直接引用回复：
      引用 + /发 → 全部目标群；引用 + /发 1,3 → 只发指定群；
      引用 + /撤 → 撤回；引用 + /丢 → 销毁；引用 + /看 → 重发详情；
      引用 + /依据 → 查看完整判定依据（各层明细 / 模型原始理由）。
    老写法继续兼容：/发 12、/发 12 1,3、/撤 12、/丢 12、/看 12。
    /发（不带编号、不引用）→ 列目标群名单。
    其他聊天一律不碰——审核群里也会有人闲聊。
    """
    segs = evt.get("message") or []
    text = _review_cmd_text(segs)
    gid = int(evt.get("group_id") or 0)
    uid = int(evt.get("user_id") or 0)
    _has_reply = isinstance(segs, list) and any(
        isinstance(s, dict) and s.get("type") == "reply" for s in segs)

    # [1] 引用回复：从被引用的那条推送消息反查条目号与类型，指令里不用再写编号
    #     2026-12-26 角色分流：
    #       · 引用「原内容」(role=content，审核群只发原内容模式) → 回该条的审核消息（不执行指令）；
    #       · 引用「审核消息」(role=review) → 按下面指令执行 /发 /丢 /撤 /看 /依据。
    qcid, qrole, qmid = _review_quote_lookup(evt)
    if qcid:
        _qtxt = (text or "").strip()
        qm = _REVIEW_QUOTE_RX.match(_qtxt)
        # 2026-12-27：仅提醒模式的条目没有原内容，只支持 /依据；/发 /丢 等一律拒绝并说明。
        if qrole == "ping":
            if qm and qm.group(1) in ("依据", "证据", "明细", "详细"):
                pass
            elif qm:
                _review_reply(gid, f"#{qcid} 是「仅消息提醒」：原内容未推送，需去源群查看；"
                                   f"只支持引用本条回复 /依据（/发 /丢 等依赖原内容的指令不可用）")
                return
            else:
                return
        # 2026-12-26：引用原内容时，「直接回复指令」必须真是指令——带 /（/发、/丢…）
        # 或完整指令词（发/丢/撤/看 + 可选编号），不能把「看看」「发个图」这种闲聊
        # 误当指令执行；不是指令 → 回该条审核消息。
        _is_direct = bool(qm) and (
            _qtxt[:1] in ("/", "／")
            or bool(re.fullmatch(r"(?:直发|发|丢|删|看|详情|依据|证据|明细|详细|撤回|撤)\s*[#＃]?\s*\d{0,9}",
                                _qtxt)))
        if qrole == "content" and not _is_direct:
            # 2026-12-26：引用原内容只回一句话（不是指令）→ 回该条审核消息；
            # 若直接回的是 /发 /丢 /撤 /看 /依据 这类指令 → 不先回【待审】通知，直接执行。
            _now = time.time()
            if _now - float(_REVIEW_SHOW_AT.get(int(qmid)) or 0) < 3.0:
                return
            _REVIEW_SHOW_AT[int(qmid)] = _now
            if len(_REVIEW_SHOW_AT) > 200:
                _REVIEW_SHOW_AT.clear()
            threading.Thread(target=_review_show_cid, args=(gid, qcid, int(qmid)),
                             daemon=True).start()
            return
        if not qm:
            return                                   # 引用了但没在说指令 → 不插嘴
        cmd = qm.group(1)
        rest = (qm.group(2) or "").strip()
        if not _review_perm_ok(uid):
            _review_reply(gid, f"#{qcid} 只能由管理员操作"
                               f"（在「连接与群号」页填审核管理员，或配 admin_qq）")
            return
        target_cid = qcid
        only = None
        if cmd in ("直发", "发"):
            rest = _quote_strip_cid(rest, qcid)
            if rest:
                # 「发的什么玩意」「发个屁」这种以指令字开头的闲聊别当群序号去报错，
                # 只有长得像序号（数字 / 群N / 分隔符）才按「只发指定群」解析。
                if not re.fullmatch(r"[\d\s,，、;；群#＃]+", rest):
                    return
                only, err = _parse_target_pick(rest)
                if err:
                    _review_reply(gid, err)
                    return
        elif rest:
            # 撤/丢/看 后面跟了数字：老习惯显式指定条目号（比如引用 12 却要处理 15）就认它；
            # 跟的是别的话（「这个不错」之类）说明不是指令，静默略过。
            rm = re.fullmatch(r"[#＃]?\s*(\d{1,9})", rest)
            if not rm:
                return
            target_cid = int(rm.group(1))
        threading.Thread(target=_review_cmd_do,
                         args=(gid, cmd, target_cid, only), daemon=True).start()
        return

    # [2] /发（不带编号、没引用）→ 目标群名单 + 用法
    if not _has_reply and _REVIEW_DIRECT_LIST_RX.match(text or ""):
        if not _review_perm_ok(uid):
            _review_reply(gid, "目标群列表只能由管理员查看"
                               "（在「连接与群号」页填审核管理员，或配 admin_qq）")
            return
        _review_reply(gid, _review_direct_help())
        return

    # [3] 老写法：/发 12、/发 12 1,3、/撤 12、/丢 12、/看 12
    m = _REVIEW_CMD_RX.match(text or "")
    if m:
        cmd, cid = m.group(1), int(m.group(2))
        rest = (m.group(3) or "").strip()
        if not _review_perm_ok(uid):
            _review_reply(gid, f"#{cid} 只能由管理员操作"
                               f"（在「连接与群号」页填审核管理员，或配 admin_qq）")
            return
        only = None
        if cmd in ("直发", "发") and rest:
            only, err = _parse_target_pick(rest)
            if err:
                _review_reply(gid, err)
                return
        threading.Thread(target=_review_cmd_do, args=(gid, cmd, cid, only), daemon=True).start()
        return

    # [3.5] 引用了旧消息（重启前推的 / 超 30 天清掉的，查不到映射）又只回了指令
    # → 别静默装死，告诉对方这条认不出来 + 老写法兜底
    if _has_reply:
        qm2 = _REVIEW_QUOTE_RX.match((text or "").strip())
        if qm2:
            r2 = (qm2.group(2) or "").strip()
            if not r2 or re.fullmatch(r"[\d\s,，、;；群#＃]+", r2):
                _review_reply(gid, "没认出引用的那条（可能是重启前推的旧消息/协议端没给消息号）。"
                                   "看卡片顶部的「编号 #xxx」或老写法：/发 条目号 [群序号]、/丢 条目号、/撤 条目号")
                return

    # [4] 只回了 /撤、/丢、/看 却既没引用也没写编号 → 教一下怎么用
    if _REVIEW_BARE_RX.match(text or ""):
        _review_reply(gid, "引用机器人推的那条审核消息再回指令就行："
                           "/发 到策略目标群 · /发 1,2 只发指定群 · /撤 撤回 · /丢 删掉 · /依据 看完整依据"
                           "（若你引用的是原内容：会先回这条的审核消息，再引用那条回指令）")


def _index_target_msg(evt: dict, gid: int) -> None:
    """把目标群里收到的一条消息写进去重索引（文本 hash + 图片 dHash）。

    为什么要实时写：定期重扫有 10 分钟间隔，别人在这个窗口里发过的内容
    程序根本不知道，搬过去就是「当着人再发一遍」。这里在消息到达时就记一笔，
    成本只有一次哈希（图要下载一次算 dHash，算完删掉）。
    失败只记日志，绝不影响消息处理——去重是减法，不能因为它挂掉正事。
    """
    if not _cfg.get("dedupe_target", True) or not _cfg.get("dedupe_index_others", True):
        return
    try:
        segs = evt.get("message") or []
        if isinstance(segs, str):
            text, img_seg = CQ_RE.sub("", segs), None
        else:
            text = seg_text(segs)
            img_seg = first_image(segs)
        if not text and not img_seg:
            return
        # 实时收到目标群消息 = 这份索引刚刚被刷过，发送前不必再为「超过 5 分钟」拉一次历史
        _INDEX_SEEN[f"group:{int(gid)}"] = (time.time(), True)
        img = ""
        if img_seg:
            img = _fetch_tmp_image(img_seg)
        try:
            th = norm_hash(text)
            fp = image_fingerprints(img) if img else {}
            dh = fp.get("dh8") or ""
            dh16 = fp.get("dh16") or ""
            dh16s = json.dumps(fp.get("dh16s") or [], ensure_ascii=False) if fp.get("dh16s") else ""
            md5 = fp.get("md5") or ""
            if not th and not (dh16 or dh or md5):
                return
            _known, _otxt = _ocr_for_image(img) if img else (False, "")
            ocr_val = _otxt if _known else None
            label = f"group:{int(gid)}"
            with db() as conn:
                if th and conn.execute("SELECT 1 FROM target_index WHERE hash=? AND target=?",
                                       (th, label)).fetchone():
                    return
                if dh16 or dh or md5:
                    _same = conn.execute(
                        "SELECT dhash,dh16,dh16s,md5,ocr_text FROM target_index "
                        "WHERE (dhash!='' OR dh16!='' OR dh16s!='') AND target=?", (label,))
                    if _ImgIndex(_same).hit(fp, _otxt, _known):
                        return
                conn.execute(
                    "INSERT OR IGNORE INTO target_index "
                    "(hash,target,kind,preview,msg_id,dhash,created_at,dh16,dh16s,md5,ocr_text) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (th or f"img:{uuid.uuid4().hex}", label, "seen", (text or "")[:60],
                     evt.get("message_id"), dh, now_str(), dh16, dh16s, md5, ocr_val))
        finally:
            if img:
                try:
                    _rm_file(img)
                except OSError:
                    pass
    except Exception as exc:  # noqa: BLE001
        log(f"[dedupe] 目标群 {gid} 实时收录失败（不影响搬运）：{exc}")


def handle_feedback(evt: dict) -> None:
    text = seg_text(evt.get("message") or [])
    if "/好活" not in text and "/烂活" not in text:
        return
    positive = "/好活" in text
    row, how = find_target_candidate(evt)
    if not row:
        log("[fb] 没有可关联的投放，忽略")
        return
    cid = row["id"]
    with db() as conn:
        dup = conn.execute("SELECT 1 FROM feedback WHERE candidate_id=? AND user_id=? AND created_at>=?",
                           (cid, int(evt.get("user_id") or 0),
                            (datetime.now() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"))).fetchone()
        if dup:
            return
        conn.execute("INSERT INTO feedback (candidate_id,feedback_type,user_id,created_at) VALUES (?,?,?,?)",
                     (cid, "good" if positive else "bad", int(evt.get("user_id") or 0), now_str()))
        delta = 3 if positive else -3
        col = "total_positive" if positive else "total_negative"
        conn.execute(
            f"INSERT INTO source_credit (group_id,credit_score,{col},updated_at) VALUES (?,?,1,?) "
            f"ON CONFLICT(group_id) DO UPDATE SET credit_score=credit_score+?, "
            f"{col}={col}+1, updated_at=excluded.updated_at",
            (row["source_group"], delta, now_str(), delta))
    log(f"[fb] {'好活' if positive else '烂活'} → #{cid}（{how} 关联，源 {row['source_group']}）")


# ---------------------------------------------------------------- 日报 / 清理
def _day_bump(k: str, n: int = 1, day: str = "") -> None:
    """按「指定日（默认今天）」累加一个计数（史报「今日拦截」、史报各目标送达状态等）。失败静默。"""
    day = day or datetime.now().strftime("%Y-%m-%d")
    try:
        with db() as conn:
            conn.execute("INSERT INTO day_counters (day,k,n) VALUES (?,?,?) "
                         "ON CONFLICT(day,k) DO UPDATE SET n = n + excluded.n",
                         (day, str(k), int(n)))
    except Exception:  # noqa: BLE001
        pass


def _day_get(k: str, day: str = "") -> int:
    day = day or datetime.now().strftime("%Y-%m-%d")
    try:
        with db() as conn:
            r = conn.execute("SELECT n FROM day_counters WHERE day=? AND k=?",
                             (day, str(k))).fetchone()
            return int(r[0]) if r and r[0] is not None else 0
    except Exception:  # noqa: BLE001
        return 0


def _report_targets() -> list:
    """史报投放目标：所有配置的投放目标（群 + 私聊都发，和内容投放一致）。
    老配置没有 targets 结构时退回 target_groups / target_group。"""
    out = []
    for t in (_cfg.get("targets") or []):
        if isinstance(t, dict) and t.get("kind") in ("group", "private") and t.get("id"):
            out.append({"kind": t["kind"], "id": int(t["id"])})
        elif isinstance(t, (str, int)) and str(t).strip().isdigit():
            out.append({"kind": "group", "id": int(str(t).strip())})
    if not out:
        out = [{"kind": "group", "id": int(g)} for g in (_cfg.get("target_groups") or []) if g]
    if not out and _cfg.get("target_group"):
        out = [{"kind": "group", "id": int(_cfg["target_group"])}]
    return out


def daily_report(day: str = "", force: bool = False) -> dict:
    """发每日史报：逐个目标发，记每个目标送达状态（day_counters report_sent:<kind>:<id>）。
    之前只要 sent>0 就把整天标成已发 → 某个群被踢/网络失败后永远补不上（12-17 只到了 1/2 个群）。
    现在：送过的跳过，没送到的调度器会按 5 分钟间隔重试；全部送达才标记 report 完成。"""
    day = day or datetime.now().strftime("%Y-%m-%d")
    try:
        import sc_usage
        sc_usage.snapshot(day, _cfg)
    except Exception as exc:  # noqa: BLE001
        log(f"[usage] 每日用量快照失败（不影响史报）：{exc}")
    targets = _report_targets()
    res = {"ok": False, "total": len(targets), "sent": 0, "already": 0,
           "failed": 0, "failed_targets": []}
    if not targets:
        log("[report] 没有配置任何投放目标，史报未发")
        return res
    with db() as conn:
        raw = conn.execute("SELECT COUNT(*) c FROM raw_messages WHERE date(created_at)=?", (day,)).fetchone()["c"]
        pub = conn.execute("SELECT COUNT(*) c FROM candidate_pool WHERE status='published' "
                           "AND date(published_at)=?", (day,)).fetchone()["c"]
        usage = conn.execute("SELECT COALESCE(SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)),0) t "
                             "FROM api_logs WHERE date(created_at)=?", (day,)).fetchone()
        saved = conn.execute("SELECT COALESCE(SUM(token_saved),0) s FROM candidate_pool "
                             "WHERE date(created_at)=?", (day,)).fetchone()["s"]
        # 最佳源群：按「当天投放条数」最多的源群（史报要的是当天的量，不是历史信用分）
        top = conn.execute("SELECT source_group g, COUNT(*) c FROM candidate_pool "
                           "WHERE status='published' AND date(published_at)=? "
                           "AND source_group IS NOT NULL GROUP BY source_group "
                           "ORDER BY c DESC, source_group ASC LIMIT 1", (day,)).fetchone()
        topcats = conn.execute("SELECT category, COUNT(*) c FROM candidate_pool "
                               "WHERE status='published' AND date(published_at)=? "
                               "AND category<>'' GROUP BY category ORDER BY c DESC, category ASC LIMIT 3",
                               (day,)).fetchall()
        dedup = conn.execute("SELECT COUNT(*) c FROM candidate_pool WHERE date(created_at)=? "
                             "AND status IN ('dup_target','dup_store','dup_text')", (day,)).fetchone()["c"]
        # 云端拦截 = 云端判拦截/隔离（送隔离区）的条数
        cloud_block = conn.execute("SELECT COUNT(*) c FROM candidate_pool WHERE status='quarantined' "
                                   "AND date(created_at)=? AND lower(COALESCE(route,''))='cloud'",
                                   (day,)).fetchone()["c"]
    # 史报只报条数和 token；不再报钱（账单整套已移除，不在这里估一个数）。
    # 2026-12-17 第 6 条：屎报→史报 + 用户要的格式（图6）。
    lines = [f"今日史报 {day}",
             f"采集 {raw} / 投放 {pub}",
             f"token消耗约 {int(usage['t'] or 0):,} ｜ 本地省下约 {int(saved or 0):,}"]
    if top:
        gname = OB.get_group_name(int(top["g"])) if OB.alive else str(top["g"])
        lines.append(f"最佳源群：{gname}（{top['c']}条）")
    if topcats:
        lines.append("投放 Top3：" + " / ".join(f"{r['category']} {r['c']}" for r in topcats))
    lines.append(f"今日拦截：云端拦截 {int(cloud_block or 0)} ｜ "
                 f"去重拦截 {int(dedup or 0)} ｜ 表情包 {_day_get('meme', day)} ｜ "
                 f"器官检测拦截 {_day_get('organ', day)} ｜ 敏感信息拦截 {_day_get('sens', day)}")
    text = "\n".join(lines)
    msg = [{"type": "text", "data": {"text": text}}]
    for t in targets:
        label = f"{t['kind']}:{t['id']}"
        skey = "report_sent:" + label
        if not force and _day_get(skey, day) > 0:
            res["already"] += 1
            continue
        if t["kind"] == "private":
            act, params = "send_private_msg", {"user_id": t["id"], "message": msg}
        else:
            act, params = "send_group_msg", {"group_id": t["id"], "message": msg}
        try:
            if OB is None:
                raise RuntimeError("OneBot 未连接")
            OB.call(act, params)
            _day_bump(skey, 1, day)
            res["sent"] += 1
        except Exception as exc:  # noqa: BLE001
            res["failed"] += 1
            res["failed_targets"].append(label)
            log(f"[report] 史报发送到 {label} 失败: {exc}")
    done = res["sent"] + res["already"]
    if res["failed"] == 0:
        if _day_get("report", day) == 0:
            _day_bump("report", 1, day)
        res["ok"] = True
    if done:
        tail = (f"，未送达 {'、'.join(res['failed_targets'])}（稍后重试）"
                if res["failed"] else "")
        log(f"[report] 史报已送达 {done}/{res['total']} 个目标（本次新发 {res['sent']}）{tail}")
    return res


def cleanup() -> dict:
    """按保留期清库（2026-12-23 第 13 条细化）。

    三类记录各有期限，互不混淆：
      · 待投 / 隔离 / 低分：超过 candidate_retention_days（默认 30 天）直接删行 + 删图；
      · 已投放：投放成功即瘦身（purge_published_batch 删本地原图与正文大字段，只留
        cid/分类/分数/来源群/投放时间/sent_ids/原因摘要）；超过 published_light_days
        （默认 60 天，0=永久）只留审计必需字段；超过 published_audit_days（默认 365 天）
        才删行。去重靠 target_index，不受影响；
      · 图片：没人引用的一律删（1 小时内的新图先放过，可能正在判）。
    最后维护去重索引（优化/压缩/必要时清理最早索引），每次都记 maintenance_log。
    """
    days = max(1, int(_cfg.get("retention_days") or 90))
    cdays = max(1, int(_cfg.get("candidate_retention_days") or 30))
    try:
        ldays = int(_cfg.get("published_light_days", 60) or 0)
    except (TypeError, ValueError):
        ldays = 60
    try:
        adays = max(30, int(_cfg.get("published_audit_days", 365) or 365))
    except (TypeError, ValueError):
        adays = 365
    now = datetime.now()
    raw_cut = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    cand_cut = (now - timedelta(days=cdays)).strftime("%Y-%m-%d %H:%M:%S")
    audit_cut = (now - timedelta(days=adays)).strftime("%Y-%m-%d %H:%M:%S")
    light_cut = ((now - timedelta(days=ldays)).strftime("%Y-%m-%d %H:%M:%S")
                 if ldays > 0 else "")
    out = {"candidates": 0, "raw": 0, "files": 0, "days": days, "candidate_days": cdays,
           "published_light_days": ldays, "published_audit_days": adays,
           "published_purged": 0, "published_light": 0, "published_audit": 0}

    # 先把投放成功超过 5 秒、还没瘦身的已投放记录瘦身（删原图/正文大字段）
    out["published_purged"] = purge_published_batch(grace_s=5, limit=2000)

    with db() as conn:
        doomed = conn.execute(
            "SELECT p.id, r.image_path AS ip, r.image_paths AS ips FROM candidate_pool p "
            "LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.status != 'published' AND p.created_at < ?",
            (cand_cut,)).fetchall()
        if doomed:
            ids = [int(r["id"]) for r in doomed]
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                conn.execute("DELETE FROM candidate_pool WHERE id IN (%s)"
                             % ",".join("?" * len(chunk)), tuple(chunk))
            out["candidates"] = len(ids)

        # 已投放：超过审计期才删行；超过轻量保留期只留审计必需字段
        cur = conn.execute(
            "DELETE FROM candidate_pool WHERE status='published' "
            "AND COALESCE(published_at, created_at) < ?", (audit_cut,))
        out["published_audit"] = max(0, cur.rowcount or 0)
        if light_cut:
            # 2026-12-24 第 6 条：轻量保留同样不能清 staging_msg_ids 与 extra.src/fact——
            # 中转群里的气泡还在，引用查来源/查真假旁证要靠它们；只清正文类大字段。
            _lite_rows = conn.execute(
                "SELECT id, extra FROM candidate_pool WHERE status='published' "
                "AND COALESCE(published_at, created_at) < ? AND ("
                "COALESCE(ocr_text,'')<>'' OR COALESCE(keywords,'')<>'' OR COALESCE(roast,'')<>'' "
                "OR COALESCE(tags,'')<>'' OR COALESCE(extra,'') NOT IN ('','{}') "
                "OR raw_message_id IS NOT NULL)", (light_cut,)).fetchall()
            for _lr in _lite_rows:
                try:
                    _exl = json.loads(_lr["extra"] or "{}")
                except Exception:  # noqa: BLE001
                    _exl = {}
                _keep_ex = {"_light": True}
                if isinstance(_exl, dict):
                    if isinstance(_exl.get("src"), dict):
                        _keep_ex["src"] = _exl["src"]
                    if isinstance(_exl.get("fact"), dict):
                        _keep_ex["fact"] = _exl["fact"]
                conn.execute(
                    "UPDATE candidate_pool SET extra=?, ocr_text='', keywords='', roast='', "
                    "tags='', defer_reason='', raw_message_id=NULL WHERE id=?",
                    (json.dumps(_keep_ex, ensure_ascii=False) if len(_keep_ex) > 1 else "{}",
                     int(_lr["id"])))
            out["published_light"] = len(_lite_rows)

        # 候选还引用着的原始消息不删：删了面板上那条就成了「无正文」的孤儿
        cur = conn.execute(
            "DELETE FROM raw_messages WHERE created_at < ? AND id NOT IN "
            "(SELECT raw_message_id FROM candidate_pool WHERE raw_message_id IS NOT NULL)",
            (raw_cut,))
        out["raw"] = max(0, cur.rowcount or 0)

        conn.execute("DELETE FROM seen_messages WHERE created_at < ?", (raw_cut,))
        conn.execute("DELETE FROM image_hashes WHERE created_at < ?", (raw_cut,))
        out["dedupe_store"] = dedupe_store_cleanup(conn)
        out["pending_fp"] = _pending_fp_cleanup(conn)
        # 去重索引维护（记录原因/阈值/条数/时间范围/耗时）
        out["index"] = maintain_target_index(conn, force=True, reason="每日清理")

        keep = set()
        for r in conn.execute("SELECT image_path, image_paths FROM raw_messages").fetchall():
            if r["image_path"]:
                keep.add(r["image_path"])
            keep.update(_split_json_list(r["image_paths"]))

    # 图片：没人引用的一律删。1 小时内的新图跳过，可能正有一条消息在判它。
    idle_before = time.time() - 3600
    try:
        names = os.listdir(_cfg["image_dir"])
    except OSError:
        names = []
    for name in names:
        path = os.path.join(_cfg["image_dir"], name)
        if path in keep:
            continue
        try:
            if os.path.getmtime(path) < idle_before:
                if _rm_file(path):
                    out["files"] += 1
        except OSError:
            pass

    if (out["candidates"] or out["raw"] or out["files"] or out["published_purged"]
            or out["published_light"] or out["published_audit"]):
        log(f"[clean] 候选 -{out['candidates']} 条（>{cdays} 天）、已投放瘦身 "
            f"{out['published_purged']} 条、压审计 {out['published_light']} 条、"
            f"过审计期删 {out['published_audit']} 条、原始 -{out['raw']} 条"
            f"（>{days} 天）、图片 -{out['files']} 张")
    return out


# ---------------------------------------------------------------- 主循环
ROAST_ONLY_PREFIX = "吐槽："


def _publish_caption(roast, content_text) -> str:
    """发出去的文字部分。

    原文没有配文时，吐槽不能冒充配文。以前攒批把「吐槽 + 原文」拼起来，
    原文是空的就只剩一句模型自己写的话，看起来像是原群的配文——
    用户的原话是「也没有相关配文啊」。现在加一个前缀，谁写的清清楚楚。
    """
    body = str(content_text or "").strip()
    joke = str(roast or "").strip()
    if body and joke:
        return joke + chr(10) + body
    if body:
        return body
    if joke:
        return ROAST_ONLY_PREFIX + joke
    return ""


_ANON_NAMES = {"群友", "某群友", ""}

# 合并转发里每段的发言人前缀。以前自己写「用户1：」，协议端节点名又叫「群友1」，
# 落到群里就是「群友1：用户1：…」——既重复又不统一（2026-11-29 用户反馈）。
# 现在一律读成「群友N」，写出去也只有这一个叫法。
# 行内也可能挤着好几个前缀：老版本把「用户1：…。用户1：…」按句号拼成了一行。
_SPEAKER_INLINE_RE = re.compile(r"(?:用户|群友|某群友)\s*([0-9]{1,3}|[A-Z])\s*[：:]")
_FWD_INNER_MARK = "〔内嵌转发〕"


def _split_inline(ln: str) -> list:
    """一行里可能塞了好几条「群友1：…」，按前缀切开。返回 [(编号 or None, 内容)]。"""
    hits = list(_SPEAKER_INLINE_RE.finditer(ln))
    if not hits:
        return [(None, ln.strip())]
    out = []
    head = ln[:hits[0].start()].strip()
    if head:
        out.append((None, head))
    for i, m in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(ln)
        body = ln[m.end():end].strip()
        if body:
            out.append((m.group(1), body))
    return out


def _split_speakers(text: str) -> list:
    """把正文拆成 [(发言人, 这一条的内容), ...]，发言人统一叫「群友N」。

    · 行首已经是「用户2：」「群友 2 :」的，读成群友2 —— 原编号保留，
      同一个人在内层外层、在文字和节点名之间都是同一个号。
    · 老数据里几条消息被「。」并成了一行，行内前缀也切开。
    · 没有前缀的行（纯文本消息、连发聚合拼起来的正文）算同一个人，
      一起拿下一个空号。
    · 「〔内嵌转发〕」是解包时插的分隔标记，读者不需要它，去掉即可。
    """
    pairs = []          # [编号 or None, 内容]
    used = set()
    for raw in str(text or "").replace("\r\n", "\n").split("\n"):
        ln = raw.strip()
        if not ln:
            continue
        if ln.startswith(_FWD_INNER_MARK):
            ln = ln[len(_FWD_INNER_MARK):].strip()
            if not ln:
                continue
        for num, body in _split_inline(ln):
            if not body:
                continue
            if num and num.isdigit():
                used.add(int(num))
            pairs.append([num, body])

    # 没有编号的行（以及「群友：」这种无号写法）统一分一个新号，
    # 且从已有最大号往后排，避免和原文里的群友2 撞号。
    next_num = max(used, default=0) + 1
    anon_num = None
    for p in pairs:
        if p[0] is None:
            if anon_num is None:
                anon_num = next_num
                next_num += 1
            p[0] = str(anon_num)
    return [(f"群友{p[0]}", p[1]) for p in pairs]


def _formalize_body(text: str, keep_layout: bool = False) -> str:
    """落库前的正文：保行、去重，已有的「用户N：」统一改叫「群友N：」。

    只改**已有的**发言人前缀，不给纯文本硬加编号——一条正常配文变成
    「群友1：今天…」很怪，而且卡片节点名还会再显示一次同样的编号。
    keep_layout=True（普通单条消息）：没有发言人前缀时原样保留换行、空行与行首缩进，
    不丢重复行；否则回车排版会被抹成一整段（2026-12-25 格式排布变样反馈）。
    """
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if keep_layout and not _SPEAKER_INLINE_RE.search(raw):
        lines = [ln.rstrip() for ln in raw.split("\n")]
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        return "\n".join(lines)
    out = []
    for ln in dedupe_lines(text).split("\n"):
        ln = ln.strip()
        if not ln:
            continue
        for num, body in _split_inline(ln):
            if not body:
                continue
            out.append(f"群友{num}：{body}" if num else body)
    return "\n".join(out)


def _bubble_text(pc: dict) -> str:
    """气泡里的一行：群聊没有节点名，发言人只能写在正文开头。"""
    spk = str(pc.get("speaker") or "").strip()
    if pc.get("plain"):
        # 普通单条文字消息：整段原样发（保留换行/缩进），不加「群友N：」前缀
        return str(pc.get("text") or "").strip("\n")
    body = str(pc.get("text") or "").strip()
    if pc.get("roast"):
        return ROAST_ONLY_PREFIX + body
    if not spk:
        return body
    return f"{spk}：{body}"


def _build_seg_order(segments, images, sender=0, nickname="", n_top_downloaded=None) -> str:
    """按原消息顺序记下「文字段 / 图片段」的排列，供转发时还原图文顺序。

    只记本地已下载成功的图在 image_paths 里的下标；文字段走同样的 anonymize，
    避免把昵称/QQ 号带进展示文案。格式：
        [{"t":"text","x":"..."}, {"t":"img","i":0}, ...]
    顶层图片数量与下载成功数对不上（失败/超预算）时返回空串，转发退回旧顺序，
    宁可按老顺序发也不把图配错位置。
    """
    segs = [s for s in (segments or []) if isinstance(s, dict)]
    n_top = sum(1 for s in segs if s.get("type") == "image")
    if n_top_downloaded is not None and n_top != n_top_downloaded:
        return ""
    toks = []
    img_i = 0
    n_imgs = len(images or [])
    for seg in segs:
        typ = seg.get("type")
        if typ == "image":
            if img_i < n_imgs:
                toks.append({"t": "img", "i": img_i})
            img_i += 1
        elif typ in ("text", "at", "face", "mface", "json", "xml"):
            # 保留原换行/缩进：普通文字消息转发后排版不变（2026-12-25）
            tx = CQ_RE.sub("", seg_text([seg]))
            if tx.strip():
                toks.append({"t": "text",
                             "x": anonymize(_formalize_body(tx, keep_layout=True),
                                            sender, nickname)})
    # 合并记录里追加下载的图排在末尾，不能丢
    for k in range(img_i, n_imgs):
        toks.append({"t": "img", "i": k})
    return json.dumps(toks, ensure_ascii=False) if toks else ""


def _layout_of(row) -> list:
    """从行/JSON 里取图文顺序；没有或坏了返回 []（调用方退回老顺序）。"""
    try:
        raw = row["seg_order"] if (hasattr(row, "keys") and "seg_order" in row.keys()) else row
    except Exception:  # noqa: BLE001
        return []
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else []


def _pieces(roast, body, paths, layout=None) -> list:
    """把一条候选拆成「按顺序一条一条发」的气泡序列。

    顺序：吐槽 → 原消息内容（按原消息里的图文顺序，layout 有值时严格照它排）
    → 末尾补上没被 layout 覆盖的图。

    以前固定成「所有文字在前、所有图在后」：原消息是「图—文字—图」时，
    转发出去会变成「文字—图—图」，配文和图的对应关系全乱了。2026-12-15
    用户要求单条消息内多图/图文混排的原始顺序在转发时不可改变。

    返回的 text 项是**纯内容**，不带「群友N：」前缀：气泡由 _bubble_text 拼前缀，
    卡片直接拿 speaker 当节点名——两边各写各的，才不会出现「群友1：用户1：」。
    """
    out = []
    joke = str(roast or "").strip()
    if joke:
        out.append({"kind": "text", "speaker": "吐槽", "text": joke, "roast": True})
    paths = list(paths or [])
    lay = layout if isinstance(layout, list) else []
    last_spk = "群友1"
    if lay:
        used: set = set()
        had_text = False
        for tok in lay:
            if not isinstance(tok, dict):
                continue
            t = tok.get("t")
            if t == "text":
                tx_raw = str(tok.get("x") or "")
                if not tx_raw.strip():
                    continue
                if not _SPEAKER_INLINE_RE.search(tx_raw):
                    # 纯正文段（没有 用户N：/群友N： 前缀）：整段保留换行与缩进，不拆气泡不加前缀
                    last_spk = ""
                    had_text = True
                    out.append({"kind": "text", "speaker": "", "text": tx_raw, "plain": True})
                    continue
                for spk, ln in _split_speakers(tx_raw):
                    last_spk = spk
                    had_text = True
                    out.append({"kind": "text", "speaker": spk, "text": ln})
            elif t == "img":
                try:
                    idx = int(tok.get("i", -1))
                except (TypeError, ValueError):
                    idx = -1
                if 0 <= idx < len(paths) and idx not in used:
                    used.add(idx)
                    out.append({"kind": "image", "path": paths[idx], "speaker": last_spk})
        # 兜底：layout 里没文字但正文有内容（极旧/手改数据）时仍要把正文带上
        if not had_text and str(body or "").strip():
            for spk, ln in _split_speakers(body):
                last_spk = spk
                out.append({"kind": "text", "speaker": spk, "text": ln})
        # 没被 layout 覆盖的图（例如后续追加/截断后剩余的）按原顺序补在末尾
        for idx, p in enumerate(paths):
            if idx not in used:
                out.append({"kind": "image", "path": p, "speaker": last_spk})
        return out
    _body_s = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    if _body_s.strip() and not _SPEAKER_INLINE_RE.search(_body_s):
        # 普通单条文字（没有发言人前缀）：整段一个气泡，保留换行/缩进，不加「群友N：」
        out.append({"kind": "text", "speaker": "", "text": _body_s.strip("\n"), "plain": True})
        last_spk = ""
    else:
        said = _split_speakers(body)
        for spk, ln in said:
            last_spk = spk
            out.append({"kind": "text", "speaker": spk, "text": ln})
    for p in paths:
        out.append({"kind": "image", "path": p, "speaker": last_spk})
    return out


def _single_plain_row(row) -> bool:
    """原消息是不是「一条普通单条消息」（不是合并聊天记录卡、不是连发聚合多条）。

    这种单条消息里的多图 / 图文混排，转发时必须保持原消息格式（同一条消息里
    按原顺序排文字和图），不能拆成气泡也不能变成合并转发卡。
    """
    try:
        if not _plain_history_row(row):
            return False
    except Exception:  # noqa: BLE001
        return False
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    parts = 1
    if "extra" in keys:
        try:
            parts = int((json.loads(row["extra"] or "{}").get("agg") or {}).get("parts") or 1)
        except Exception:  # noqa: BLE001
            parts = 1
    return parts <= 1


def _single_msg_bubbles(pieces: list) -> list:
    """单条原消息的 pieces → 一串「单条消息」的 OneBot 段数组（保持原文图文顺序）。

    吐槽（如果有）单独一条；原消息内容里的文字/图片按 seg_order 顺序放进
    同一条消息数组：单条多图 → [图, 图…]；图文混排 → [文字, 图] 等。
    """
    out, cur = [], []
    for pc in (pieces or []):
        if pc.get("roast"):
            if cur:
                out.append(cur)
                cur = []
            out.append([{"type": "text", "data": {"text": _bubble_text(pc)[:800]}}])
            continue
        if pc.get("kind") == "text":
            tx = _bubble_text(pc)
            if tx:
                cur.append({"type": "text", "data": {"text": tx[:800]}})
        elif pc.get("kind") == "image":
            try:
                with open(pc["path"], "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
            except Exception as exc:  # noqa: BLE001
                log(f"[single] 读图失败: {exc}")
                continue
            cur.append({"type": "image", "data": {"file": f"base64://{b64}"}})
    if cur:
        out.append(cur)
    return out


def _card_nodes(roast, body, paths, cap: int = 9, layout=None) -> list:
    """一条候选 → 合并卡的若干页，顺序和「一条一条发」完全一致。

    每页一个 node，发言人写「群友N」；图片页沿用同一编号——
    这样卡片点开是一页一页往上翻，不是一坨文字加一堆图。
    正文里不再重复写一遍发言人：节点名已经显示了，内容里再来一次就是
    「群友1：用户1：…」（2026-11-29 用户反馈的重复）。
    """
    nodes = []
    for pc in _pieces(roast, body, list(paths or [])[:cap], layout=layout):
        spk = str(pc.get("speaker") or "群友1")
        if pc["kind"] == "text":
            nd = _card_node([{"type": "text", "data": {"text": pc["text"][:800]}}], [], spk)
        else:
            nd = _card_node([], [pc["path"]], spk)
        if nd:
            nodes.append(nd)
    return nodes


def index_refresher() -> None:
    every = max(60, int(_cfg.get("target_index_refresh_minutes", 10)) * 60)
    # 启动后先等协议端连上：连不上时 refresh 会立刻失败，然后睡 10 分钟，
    # 于是「开机后第一条」永远查不了重。这里最多等 60 秒，连上就立刻刷一次。
    for _ in range(120):
        if OB.alive:
            break
        time.sleep(0.5)
    while True:
        if _PAUSED.is_set():
            # 急停：不向协议端拉目标群历史，等恢复/停止
            time.sleep(1.0)
            continue
        try:
            refresh_target_index()
            wait = every
        except Exception as exc:  # noqa: BLE001
            log(f"[dedupe] 刷新异常: {exc}")
            wait = 60
        time.sleep(wait)


def _digest_skip_reason(row) -> str:
    """攒批要不要跳过这一条。返回空串 = 可以发；返回文字 = 原因（直接写进日志）。

    抽成函数是为了能测：以前的 bug 就是攒批完全不看门槛，
    把 3 分的二次元图跟着一批一起发进了中转群。
    """
    cat = str(row["category"] or "")
    if not cat_exists(cat):
        return "分类已不存在"
    try:
        if not cat_rule(cat)["enabled"]:
            return "分类已关闭"
        floor = effective_floor(cat)
    except Exception:  # noqa: BLE001
        return "分类已不存在"
    score = float(row["score"] or 0)
    if score < floor:
        return f"{row['score']} 分低于门槛 {floor:.1f}"
    return ""


# 上一次 _stage_rows 的结果。为什么用模块级而不是返回值：
# 四个调用点都只解两个值，改成三元组要同时动四处，风险比这个状态大。
#   failed          真的没发出去（网络/限流/参数错）
#   uncertain       协议端说「发出去了但没回执」——不能重试，重试会刷屏
#   uncertain_rows  这些候选要按「已进中转」处理，否则下一轮会再发一遍
_STAGE_LAST: dict = {"failed": 0, "uncertain": 0, "uncertain_rows": [], "error": ""}
# 攒批失败后的退避时间点。调度器 10 秒一轮，不设退避的话同一批会一直撞。
_DIGEST_BACKOFF = {"until": 0.0}


def _is_receipt_gap(exc) -> bool:
    """协议端「消息发出去了但没拿到 QQ 回执」——不是没发出去。

    SnowLuma 在群消息没有回执时会返回 status=failed / wording 里带
    "delivery was not confirmed … no message receipt"。这时候重试的后果
    是同一批内容在中转群出现两遍，比失败一次更糟。所以按「已发送、待人工确认」处理。
    """
    s = str(exc or "").lower()
    return ("not confirmed" in s or "no message receipt" in s
            or "回执" in s or "未确认" in s)


def _stage_rows(rows) -> tuple:
    """把一批候选逐条发到中转群，返回 (全部 message_id, {候选 id: [自己的 message_id]})。

    逐条发是刻意的：一条一条进中转群，才能按原始顺序合并成一张卡。
    每条内容再拆成「吐槽 / 群友N：原文 / 每张图」，各自一个气泡，
    图片不再配「群友：[图片]」那行占位文字。
    """
    ids: list = []
    row_ids: dict = {}
    _STAGE_LAST.update({"failed": 0, "uncertain": 0, "uncertain_rows": [], "error": ""})
    sg = int(_cfg.get("staging_group", 0) or 0)
    if not sg or OB is None:
        return [], row_ids
    delay = max(0, int(_cfg.get("image_send_delay_ms", 600))) / 1000.0
    for r in rows:
        if _PAUSED.is_set():
            log("[stage] 急停：停在当前这一条之后，这一批剩下的下次调度再发")
            break
        mine: list = []
        keys = set(r.keys()) if hasattr(r, "keys") else set()
        roast = r["roast"] if "roast" in keys else ""
        # 第 1 条（2026-12-17）：已经进过中转群的（staging_msg_ids 非空）直接复用 id，
        # 绝不重发——中转群同一内容出现两遍就是这么来的。
        try:
            if "staging_msg_ids" in keys and r["staging_msg_ids"]:
                mine = [int(x) for x in json.loads(r["staging_msg_ids"] or "[]") if str(x).strip()]
        except Exception:  # noqa: BLE001
            mine = []
        if not mine:
            try:
                with db() as conn:
                    _ex = conn.execute(
                        "SELECT staging_msg_ids FROM candidate_pool WHERE id=?",
                        (int(r["id"]),)).fetchone()
                if _ex:
                    mine = [int(x) for x in json.loads(_ex["staging_msg_ids"] or "[]")
                            if str(x).strip()]
            except Exception:  # noqa: BLE001
                mine = []
        if mine:
            row_ids[int(r["id"])] = mine
            ids.extend(mine)
            continue
        # 2026-12-24 第 3 条：进中转群前先查真假（after-before-send）
        try:
            _r2 = _fact_prepare_row(r, tag="进中转前")
            if hasattr(_r2, "keys"):
                r = _r2
        except Exception:  # noqa: BLE001
            pass
        # 2026-12-25：分享卡片（B站/平台小程序/视频分享卡）进中转群也按原卡片发，
        # QQ 端显示为卡片而不是一行「标题 + 链接」。
        _cards = _row_card_payloads(r)
        if _cards:
            for data in _cards[:2]:
                try:
                    d = OB.call("send_group_msg",
                                {"group_id": sg, "message": [{"type": "json", "data": data}]},
                                timeout=90) or {}
                except Exception as exc:  # noqa: BLE001
                    log(f"[stage] #{r['id']} 分享卡片发中转群失败：{str(exc)[:80]}")
                    continue
                if isinstance(d, dict) and d.get("message_id") is not None:
                    mine.append(d["message_id"])
                time.sleep(delay)
            if mine:
                row_ids[int(r["id"])] = mine
                ids.extend(mine)
                try:
                    with db() as conn:
                        conn.execute("UPDATE candidate_pool SET staging_msg_ids=? WHERE id=? "
                                     "AND IFNULL(staging_msg_ids,'') IN ('','[]')",
                                     (json.dumps(mine), int(r["id"])))
                except Exception as exc:  # noqa: BLE001
                    log(f"[stage] 记录中转 id 失败（{str(exc)[:60]}），下轮可能重发")
                continue
        try:
            paths = [x for x in json.loads(r["image_paths"] or "[]") if x and os.path.exists(x)]
        except Exception:  # noqa: BLE001
            paths = []
        pieces_r = _pieces(roast, r["content_text"],
                           paths[:int(_cfg.get("max_images_publish", 50))],
                           layout=_layout_of(r))
        if _single_plain_row(r):
            # 单条消息的图文混排 / 多图：按原消息格式发成同一条气泡（保持原文顺序），
            # 不再拆成「文字一条、图各一条」。
            msgs = _single_msg_bubbles(pieces_r)
        else:
            msgs = []
            for pc in pieces_r:
                if pc["kind"] == "text":
                    msgs.append([{"type": "text", "data": {"text": _bubble_text(pc)[:800]}}])
                else:
                    try:
                        with open(pc["path"], "rb") as f:
                            b64 = base64.b64encode(f.read()).decode()
                    except Exception as exc:  # noqa: BLE001
                        log(f"[stage] 读图失败: {str(exc)[:60]}")
                        continue
                    msgs.append([{"type": "image", "data": {"file": f"base64://{b64}"}}])
        for msg in msgs:
            tmo = 120 if any(x.get("type") == "image" for x in msg) else 90
            try:
                d = OB.call("send_group_msg", {"group_id": sg, "message": msg}, timeout=tmo) or {}
            except Exception as exc:  # noqa: BLE001
                # 一条发不出去不能把整批带走：以前这里是裸调用，第一条失败就直接
                # 冒到调度器，整批 0 条、下一轮又从头再来——用户看到的就是
                # 「聚合连发失败」每 10 秒刷一次，实际一条都没进中转群。
                if _is_receipt_gap(exc):
                    # 消息很可能已经到群里了，只是 QQ 没给回执。重试 = 重复刷屏。
                    _STAGE_LAST["uncertain"] += 1
                    _STAGE_LAST["uncertain_rows"].append(int(r["id"]))
                    try:
                        _brief = str(r["content_text"] or "")[:16]
                    except Exception:  # noqa: BLE001
                        _brief = f"#{r['id']}"
                    log(f"[stage] 「{_brief}…」回执缺失"
                        f"（{str(exc)[:60]}）→ 按已发送处理，不重试；请去中转群看一眼")
                else:
                    _STAGE_LAST["failed"] += 1
                    _STAGE_LAST["error"] = str(exc)[:120]
                    log(f"[stage] 发送失败（{str(exc)[:80]}）→ 这条跳过，继续下一条")
                break
            if d.get("message_id") is not None:
                mine.append(d["message_id"])
            time.sleep(delay)
        row_ids[int(r["id"])] = mine
        ids.extend(mine)
        # 发完立刻落库：后面的 _plain_send_rows / 下一轮调度回库查得到，不会再补发一遍
        if mine:
            try:
                with db() as conn:
                    conn.execute("UPDATE candidate_pool SET staging_msg_ids=? WHERE id=? "
                                 "AND IFNULL(staging_msg_ids,'') IN ('','[]')",
                                 (json.dumps(mine), int(r["id"])))
            except Exception as exc:  # noqa: BLE001
                log(f"[stage] 记录中转 id 失败（{str(exc)[:60]}），下轮可能重发")
    if _STAGE_LAST["failed"] or _STAGE_LAST["uncertain"]:
        log(f"[stage] 本批结果：正常 {len(ids)} 条 / 失败 {_STAGE_LAST['failed']} 条 / "
            f"回执缺失 {_STAGE_LAST['uncertain']} 条")
    return ids, row_ids


def stage_candidates(cids: list, dry: bool = False) -> dict:
    """把候选（含隔离区里的）手动送进中转群，状态落 staged，等「发到目标群」。

    和 publish_one 的区别：不看门槛、不看额度、不看分类开关，只认你点的那几条。
    存在的主要理由是「判定上不该自动放行、但你看过之后想让它出去」——
    报道体涉未成年（台版游戏被检方起诉那类新闻截图）就是典型。

    拦截状态（原图已删）的条目直接拒绝：发出去只会剩一个文字空壳。
    已经在中转群里的（staged 且记着 message_id）也跳过，避免中转群出现两份。
    """
    sg = int(_cfg.get("staging_group", 0) or 0)
    if not sg:
        return {"ok": False, "error": "没配中转群，发不过去"}
    if OB is None and not dry:
        return {"ok": False, "error": "协议端没连上"}
    ids = [int(x) for x in (cids or [])][:100]
    if not ids:
        return {"ok": False, "error": "没选中条目"}
    qmarks = ",".join("?" * len(ids))
    with db() as conn:
        rows = conn.execute(
            f"SELECT p.id, p.status, p.sensitive_kind AS sensitive_kind, "
            f"p.block_reason AS block_reason, p.roast AS roast, "
            f"p.staging_msg_ids AS staging_msg_ids, p.extra AS extra, "
            f"r.content_text AS content_text, r.image_paths AS image_paths, "
            f"r.image_path AS image_path, r.seg_order AS seg_order, "
            f"r.forward_nodes AS forward_nodes, r.card_json AS card_json "
            f"FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            f"WHERE p.id IN ({qmarks})", tuple(ids)).fetchall()

    todo, skip = [], []
    for r in rows:
        if r["status"] in ("blocked", "destroyed"):
            skip.append(int(r["id"]))
            continue
        try:
            already = bool([x for x in json.loads(r["staging_msg_ids"] or "[]") if x])
        except Exception:  # noqa: BLE001
            already = False
        if r["status"] == "staged" and already:
            skip.append(int(r["id"]))
            continue
        try:
            paths = [x for x in json.loads(r["image_paths"] or "[]") if x and os.path.exists(x)]
        except Exception:  # noqa: BLE001
            paths = []
        if not paths and r["image_path"] and os.path.exists(r["image_path"]):
            paths = [r["image_path"]]
        body = r["content_text"] or ""
        if not paths and not body.strip() and not (r["roast"] or "").strip():
            skip.append(int(r["id"]))
            continue
        todo.append({"id": int(r["id"]), "roast": r["roast"] or "",
                     "content_text": body, "image_paths": json.dumps(paths),
                     "extra": r["extra"] or "", "forward_nodes": r["forward_nodes"] or "[]",
                     "seg_order": r["seg_order"] or "", "card_json": r["card_json"] or ""})

    if dry:
        return {"ok": True, "title": "演习", "refresh": False,
                "message": f"会把 {len(todo)} 条发到中转群" + (f"；{len(skip)} 条跳过" if skip else "")}
    if not todo:
        return {"ok": False, "refresh": True,
                "error": "没有可发的条目（已拦截的没有原图，已经在中转群的不用再发）"}

    sent_ids, row_ids = _stage_rows(todo)
    unc = set(_STAGE_LAST.get("uncertain_rows") or [])
    if not sent_ids and not unc:
        return {"ok": False, "error": "一条都没发出去，看日志里的 [stage]"}

    batch = new_staging_batch()
    until = _staged_until()
    ok_n = 0
    with db() as conn:
        for item in todo:
            mine = row_ids.get(item["id"]) or []
            if not mine and item["id"] in unc:
                conn.execute(
                    "UPDATE candidate_pool SET status='staged', published_at=?, "
                    "defer_reason='仅中转待人工（回执缺失·去中转群确认）', "
                    "staging_msg_ids='[]', staging_batch=?, staged_until=? WHERE id=?",
                    (now_str(), batch, until, item["id"]))
                ok_n += 1
                continue
            if not mine:
                continue
            ok_n += 1
            conn.execute(
                "UPDATE candidate_pool SET status='staged', published_at=?, "
                "defer_reason='仅中转待人工', staging_msg_ids=?, staging_batch=?, "
                "staged_until=? WHERE id=?",
                (now_str(), json.dumps(mine), batch, until, item["id"]))
    sc_bus.bump("staged", ok_n)
    log(f"[staging] 手动发中转 {ok_n} 条（{len(sent_ids)} 个气泡），批次 {batch}"
        + (f"；{_STAGE_LAST['failed']} 条失败" if _STAGE_LAST["failed"] else ""))
    return {"ok": True, "title": "已发到中转群",
            "message": f"{ok_n} 条已进中转群（批次 {batch}）；确认没问题再点「发到目标群」"
                       + (f"；{len(skip)} 条跳过（已拦截或已在中转群）" if skip else "")
                       + (f"；{len(unc)} 条回执缺失，请去中转群核对" if unc else "")
                       + (f"；{_STAGE_LAST['failed']} 条没发出去" if _STAGE_LAST["failed"] else ""),
            "refresh": True}


def _direct_card_publish(rows, targets, out_ids: dict | None = None) -> int:
    """第 9 条（2026-12-18）：不经过中转群，直接用本地内容拼好一张合并聊天记录卡发目标群。

    以前每批都要先把每条拆成「吐槽 / 原文 / 每张图」逐条发进中转群，再拿气泡 id
    合成卡片发目标群——中转群里先刷一长串。这里跳过中转：每条按原图文顺序占若干页，
    整批拼成一张卡一次 send_forward_msg。返回成功发出的目标数。
    """
    if OB is None or not targets:
        return 0
    # 中转群也一样只收**一张卡**（不再逐条气泡刷屏）：它仍是留痕/引用查来源的地方。
    _tlist = list(targets)
    _sg = int(_cfg.get("staging_group", 0) or 0)
    if _sg and not any(t.get("kind") == "group" and int(t.get("id") or 0) == _sg for t in _tlist):
        _tlist.append({"kind": "group", "id": _sg})
    cap = int(_cfg.get("max_images_publish", 9) or 9)

    def _nodes_for(rows_):
        out = []
        for r in rows_:
            keys = set(r.keys()) if hasattr(r, "keys") else set()
            roast = r["roast"] if "roast" in keys else ""
            try:
                paths = [x for x in json.loads(r["image_paths"] or "[]") if x and os.path.exists(x)]
            except Exception:  # noqa: BLE001
                paths = []
            if not paths and "image_path" in keys and r["image_path"] and os.path.exists(r["image_path"]):
                paths = [r["image_path"]]
            out.extend(_card_nodes(roast, r["content_text"], paths, cap=cap, layout=_layout_of(r)))
        return out

    _want = {f"{t.get('kind')}:{t.get('id')}" for t in targets}
    if _target_policy_raw():
        # 有按目标群定制策略：每个目标只拿自己策略允许的那些候选，分别拼卡发送。
        ok_n = 0
        for t in _tlist:
            lbl = f"{t.get('kind')}:{t.get('id')}"
            allowed = [r for r in rows if target_policy_eval(lbl, r)["decision"] == "allow"]
            if not allowed:
                continue
            nodes = _nodes_for(allowed)
            if not nodes:
                continue
            oks, _errs = _send_card_nodes(nodes, [t], tag="direct", out_ids=out_ids)
            if any(lb in _want for lb in oks):
                ok_n += 1
        return ok_n
    nodes = _nodes_for(rows)
    if not nodes:
        return 0
    ok_labels, _errs = _send_card_nodes(nodes, _tlist, tag="direct", out_ids=out_ids)
    return sum(1 for lb in ok_labels if lb in _want)


def _forward_card(ids: list, targets: list, out_ids: dict | None = None) -> int:
    """把一串中转消息合并成卡片发出去，返回发出的卡数。

    out_ids 传了就把「目标标签 → 卡片 message_id」填进去（目标群查真假引用要用）。
    """
    if not ids or OB is None:
        return 0
    batch = max(1, int(_cfg.get("forward_batch_nodes", 30)))
    cards = 0
    for t in targets or []:
        label = f"{t.get('kind')}:{t.get('id')}"
        base = {"group_id": t["id"]} if t.get("kind") == "group" else {"user_id": t["id"]}
        for k in range(0, len(ids), batch):
            nb = [{"type": "node", "data": {"id": str(i)}} for i in ids[k:k + batch]]
            try:
                d = OB.call("send_forward_msg", {**base, "messages": nb}, timeout=180) or {}
                if out_ids is not None and isinstance(d, dict) and d.get("message_id") is not None:
                    out_ids.setdefault(label, []).append(d.get("message_id"))
                cards += 1
                time.sleep(0.8)
            except Exception as exc:  # noqa: BLE001
                log(f"[fwd] 合并转发失败: {str(exc)[:80]}")
    return cards


def _mark_published(rows, ids: list, cards: int, row_ids: dict | None = None,
                    sent_ids: list | None = None) -> None:
    """一批内容发出去后的落库收尾：状态、索引、来源信用、删本地图。

    中转群那几条气泡的 id 一定要落库（staging_msg_ids）：这批内容虽然已经
    合并转发走了，但用户回中转群引用任意一个气泡查来源时，靠的就是它。
    以前这里只写 status/published_at，攒批/定时转发出去的条目在中转群
    引用等于石沉大海（用户 2026-12-13 22:38 实测）。
    """
    now = now_str()
    with db() as conn:
        for r in rows:
            mine = (row_ids or {}).get(int(r["id"])) or []
            if sent_ids is not None:
                # 直发合并卡（不经中转）：没有中转气泡，把卡片的 message_id 记进
                # sent_message_id/sent_ids，目标群/中转群里引用这张卡仍能反查来源。
                _flat = [m for m in (sent_ids or []) if m]
                conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                             "defer_reason='', staging_msg_ids=?, sent_message_id=?, sent_ids=? WHERE id=?",
                             (now, json.dumps(mine, ensure_ascii=False),
                              (_flat[0] if _flat else None),
                              json.dumps(_flat, ensure_ascii=False), r["id"]))
            elif mine:
                conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                             "defer_reason='', staging_msg_ids=? WHERE id=?",
                             (now, json.dumps(mine, ensure_ascii=False), r["id"]))
            else:
                # 没有中转气泡可记（例如走 _plain_send_rows 自己发的中转）：别把
                # 已经落库的 staging_msg_ids 覆盖成空，留着才能引用查来源。
                conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                             "defer_reason='' WHERE id=?", (now, r["id"]))
            try:
                paths = json.loads(r["image_paths"] or "[]")
            except Exception:  # noqa: BLE001
                paths = []
            for label in (f"{t.get('kind')}:{t['id']}" for t in (_cfg.get("targets") or [])):
                index_one(conn, r["content_text"] or "", paths[0] if paths else "",
                          None, "sent", label, ocr_text=_row_ocr_text(r), category=r["category"] or "")
                dedupe_store_remember_cid(conn, r["id"], target=label)
        conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,?,?) "
                     "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+?, "
                     "updated_at=excluded.updated_at",
                     (rows[0]["source_group"], len(rows), now, len(rows)))
    if _cfg.get("delete_images_after_send", True):
        del_fail = 0
        for r in rows:
            try:
                for pth in json.loads(r["image_paths"] or "[]"):
                    _rm_file(pth)
            except Exception:  # noqa: BLE001
                del_fail += 1
        if del_fail:
            # 删不掉不影响发布，但图片会一直堆在 data/images 里把磁盘撑满，
            # 而用户只会觉得「程序越跑越占地方」。留一行痕迹。
            log(f"[digest] 攒批结束后有 {del_fail} 条记录的图片没删掉（磁盘会慢慢涨）")


def digest_tick() -> bool:
    """美图类攒批：够 10 张或等满 60 分钟就合并成一条聊天记录发出去。

    这里以前是「按分类抓 pending，抓到就发」——不看分数、不看门槛、不看开关，
    于是 3 分的二次元图、4 分的日常照、被关掉的分类，全都跟着攒批一起进了中转群。
    用户看到的就是「发了一堆按提示词和参数根本过不了的东西」。
    现在每一步都和单条投放用同一把尺子：分类还开着吗、分够这个分类的门槛吗、
    今天额度还有吗。不够的当场判低分落库，不再留着一个「下次攒批说不定能混出去」的念想。
    """
    if not _disclaimer_ok():
        return False
    # 上一轮整批失败后的退避：不发的话这次直接跳过，避免每 10 秒撞一次。
    if time.time() < _DIGEST_BACKOFF["until"]:
        return False
    cats = _cfg.get("batch_categories") or []
    if not cats or not _cfg.get("staging_group"):
        return False
    with db() as conn:
        if published_today(conn) >= _cfg["max_publish_per_day"]:
            log("[digest] 今日额度已满，攒批暂停")
            return False
        _expire_stale(conn)
        cutoff = _stale_cutoff()
        rows = conn.execute(
            "SELECT p.*, r.content_text AS content_text, r.image_paths AS image_paths, "
            "r.image_path AS image_path, r.seg_order AS seg_order, "
            "r.forward_nodes AS forward_nodes "
            "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.status='pending' AND p.category IN (%s) "
            "AND COALESCE(r.created_at, p.created_at, '9999') >= ? "
            "ORDER BY p.id ASC LIMIT 90"
            % ",".join("?" * len(cats)), tuple(cats) + (cutoff,)).fetchall()
        if not rows:
            return False

        # 门槛与开关：和 pick_candidate 一致，差一分都不进这批
        kept, low = [], []
        for r in rows:
            why = _digest_skip_reason(r)
            if why:
                low.append((r, why))
                continue
            # 擦线不并进攒批：它够线但没有「值得发」的证据，合进一张卡更看不出来。
            # 不动状态，留给单条轮转/面板人工确认；上面多取 60 行就是给它留的位。
            if _border_skip(conn, r):
                continue
            kept.append((r, ""))
        for r, why in low:
            conn.execute("UPDATE candidate_pool SET status='rejected_low', defer_reason=? WHERE id=?",
                         (f"攒批：{why}", r["id"]))
            # 原始消息同步标低分：不然它在 raw_messages 里还是 pending，
            # 下次统计/清理会把它当成「还没处理」的内容。
            conn.execute("UPDATE raw_messages SET status='rejected_low' WHERE id=?",
                         (r["raw_message_id"],))
            log(f"[digest] 跳过 #{r['id']}（{r['category']} {r['score']} 分）：{why}")
        if low:
            sc_bus.bump("rejected", len(low))
        rows = [r for r, _ in kept][:30]
        if not rows:
            return False

        alive, dead = [], []
        for r in rows:
            try:
                paths = [x for x in json.loads(r["image_paths"] or "[]") if x and os.path.exists(x)]
            except Exception:  # noqa: BLE001
                paths = []
            (alive if paths else dead).append(r)
        for r in dead:
            conn.execute("UPDATE candidate_pool SET status='no_image' WHERE id=?", (r["id"],))
        if dead:
            log(f"[digest] 跳过 {len(dead)} 条图片已丢失的候选")
        rows = alive
        if not rows:
            return False
        # 2026-12-24 第 3 条：攒批发送前统一查真假（之后发中转/直发/转发统一带旁证）
        rows = [_fact_prepare_row(r, tag="攒批发送前") for r in rows]
        total = 0
        for r in rows:
            try:
                total += len([x for x in json.loads(r["image_paths"] or "[]") if x and os.path.exists(x)])
            except Exception:  # noqa: BLE001
                pass
        oldest = min((r["batch_hold_at"] or r["created_at"]) for r in rows)
        try:
            waited = (datetime.now() - datetime.strptime(oldest, "%Y-%m-%d %H:%M:%S")).total_seconds() / 60
        except Exception:  # noqa: BLE001
            waited = 0
        if total < int(_cfg.get("batch_images_threshold", 10)) and waited < float(_cfg.get("batch_flush_minutes", 60)):
            for r in rows:
                if not r["batch_hold_at"]:
                    conn.execute("UPDATE candidate_pool SET batch_hold_at=? WHERE id=?", (now_str(), r["id"]))
            return False

    cap = int(_cfg.get("batch_max_items", 6))
    rows = rows[:cap]
    log(f"[digest] 触发攒批：{len(rows)} 条候选 / {total} 张图 / 已等 {waited:.0f} 分钟")
    # 只发中转：攒批内容留在中转群，标 staged，不转发目标（BUG-2 同类问题）。
    # stage_first 也要算进来：以前这里只读 staging_only，等于 stage_first 开着的
    # 用户攒批时会被绕过人工审核直接发目标群。
    staging_mode = (bool(_cfg.get("stage_first", True))
                    or bool(_cfg.get("staging_only", False)))
    ids, row_ids, unc = [], {}, set()
    # 中转群那条腿（先逐条进中转拿气泡 id）只在真要经过中转时才发：
    # 只发中转模式 / 老流程拼卡；直发合并卡（第 9 条）不再在发之前先刷一遍中转群。
    _need_stage = staging_mode or not bool((_cfg.get("forward") or {}).get("direct_card", True))

    def _stage_once():
        nonlocal ids, row_ids, unc
        ids, row_ids = _stage_rows(rows)
        unc = set(_STAGE_LAST.get("uncertain_rows") or [])
        if not ids and not unc:
            # 一条都没进中转群：退避几分钟，别每 10 秒把同一批再撞一遍。
            # 这是「聚合连发失败」刷屏的直接来源——以前失败后立刻重来，
            # 每次都从第一条开始，失败日志十秒一条，人以为程序在无限重试。
            _DIGEST_BACKOFF["until"] = time.time() + 180
            log(f"[digest] 中转群一条都没发出去（{_STAGE_LAST.get('error') or '协议端没回执'}），"
                f"3 分钟内不再重试；先确认协议端在线")
            return False
        _DIGEST_BACKOFF["until"] = 0.0
        return True

    if _need_stage and not _stage_once():
        return False
    batch = max(1, int(_cfg.get("forward_batch_nodes", 30)))
    if staging_mode:
        one_batch = new_staging_batch()   # 一整批共用批次号：将来一次合并成一张卡
        until = _staged_until()
        done, lost = 0, 0
        with db() as conn:
            for r in rows:
                cid = int(r["id"])
                mine = row_ids.get(cid) or []
                # 回执缺失的按「已进中转」落库：不落的话下一轮会再发一遍，
                # 中转群里就会出现两份一模一样的内容。理由里写清楚让人去核对。
                if not mine and cid in unc:
                    conn.execute("UPDATE candidate_pool SET status='staged', published_at=?, "
                                 "defer_reason='仅中转待人工（回执缺失·去中转群确认）', "
                                 "staging_msg_ids='[]', staging_batch=?, staged_until=? WHERE id=?",
                                 (now_str(), one_batch, until, cid))
                    done += 1
                    continue
                if not mine:
                    lost += 1        # 真没发出去：保持原状态，下轮再来
                    continue
                conn.execute("UPDATE candidate_pool SET status='staged', published_at=?, "
                             "defer_reason='仅中转待人工', staging_msg_ids=?, staging_batch=?, "
                             "staged_until=? WHERE id=?",
                             (now_str(), json.dumps(mine), one_batch, until, cid))
                done += 1
        sc_bus.bump("staged", done)
        log(f"[digest] 只发中转：{done} 条已留中转群（{len(ids)} 节点，批次 {one_batch}）"
            + (f"，{lost} 条没发出去、下轮重试" if lost else "")
            + (f"，{len(unc)} 条回执缺失待核对" if unc else "")
            + "，不转发目标")
        return done > 0
    # 攒批到点但这一批不到 5 条：不拼「查看 N 条转发消息」，逐条直发到目标群。
    # 中转群那几条在上面已经发过（审核缓冲照常），这里只是不再合成卡片。
    min_merge = max(1, int((_cfg.get("forward") or {}).get("batch_min_merge", 5) or 5))
    if len(rows) < min_merge:
        ok_rows = _plain_send_rows(rows, _cfg.get("targets") or [])
        if ok_rows:
            _mark_published(ok_rows, [], 0,
                            {int(r["id"]): (row_ids.get(int(r["id"])) or []) for r in ok_rows})
            log(f"[digest] 只攒到 {len(rows)} 条（<{min_merge}），不打包，"
                f"逐条直发 {len(ok_rows)} 条")
            return True
        log(f"[digest] 只攒到 {len(rows)} 条（<{min_merge}），逐条直发没成功，下轮重试")
        _DIGEST_BACKOFF["until"] = time.time() + 180
        return False
    # 第 9 条（2026-12-18）：不再先逐条刷中转群——直接用本地内容拼一张合并卡发目标群。
    # 发卡失败（例如协议端不认内联图片节点）才退回老流程：进中转群再拿气泡 id 拼卡。
    if bool((_cfg.get("forward") or {}).get("direct_card", True)):
        _card_ids: dict = {}
        _cards = _direct_card_publish(rows, _cfg.get("targets") or [], out_ids=_card_ids)
        if _cards:
            # 带查真假旁证的条目：在各目标群引用刚发出的卡，追一条判定+依据
            _tl = {f"{t.get('kind')}:{t.get('id')}" for t in (_cfg.get("targets") or [])}
            for _r in rows:
                for _lbl, _mids in _card_ids.items():
                    if _lbl in _tl and _mids:
                        _quote_fact_to_target(_r, _lbl, _mids[-1])
            _flat = [m for v in _card_ids.values() for m in (v or [])]
            _mark_published(rows, [], _cards, {}, sent_ids=_flat)
            log(f"[digest] 直发合并卡：{len(rows)} 条合成 1 张卡发到 {_cards} 个目标（不经中转群）")
            return True
        log("[digest] 直接合成卡片失败（协议端可能不认内联图片节点）→ 退回中转群拼卡")
        if not ids and not _stage_once():
            return False
    cards = 0
    gaps = 0
    _fallback_ids: dict = {}
    for t in (_cfg.get("targets") or []):
        label = f"{t.get('kind')}:{t.get('id')}"
        base = {"group_id": t["id"]} if t["kind"] == "group" else {"user_id": t["id"]}
        for k in range(0, len(ids), batch):
            nb = [{"type": "node", "data": {"id": str(i)}} for i in ids[k:k + batch]]
            try:
                d = OB.call("send_forward_msg", {**base, "messages": nb}, timeout=180) or {}
                if isinstance(d, dict) and d.get("message_id") is not None:
                    _fallback_ids.setdefault(label, []).append(d.get("message_id"))
                cards += 1
                time.sleep(0.8)
            except Exception as exc:  # noqa: BLE001
                # 和单条发送同一个坑：QQ 侧经常「消息到了、回执没回」。
                # 当成失败去重发，目标群里就是同一张卡出现两遍——比漏发一次更糟。
                if _is_receipt_gap(exc):
                    cards += 1
                    gaps += 1
                    log(f"[digest] 合并转发回执缺失（{str(exc)[:60]}）"
                        f"→ 按已发送处理，不重试；请去 {t['id']} 看一眼这张卡在不在")
                    continue
                log(f"[digest] 转发失败: {exc}")
    if not ids:
        # 一条消息 id 都没拿到（全批都回执缺失）：没有节点就没法拼卡，重试也拼不出来。
        # 以前这里 return False，于是这一条每两分钟被重新发一遍——中转群里
        # 同一段内容出现十几次，日志每轮刷「回执缺失 1 条」。按已发出处理，停手。
        if unc:
            with db() as conn:
                for r in rows:
                    if int(r["id"]) in unc:
                        conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                                     "defer_reason='回执缺失·已按发出处理，请去中转群核对' WHERE id=?",
                                     (now_str(), int(r["id"])))
            log(f"[digest] {len(unc)} 条回执缺失、又没有消息 id，无法合并转发；"
                f"已按已发送处理，不再重试（去中转群看一眼）")
        return False
    if not cards:
        return False
    # 直发目标群时，只把「真的有消息 id」的条目算已投：没发出去的那几条
    # 以前也会被一起标 published，等于永久丢掉（下轮不会再尝试）。
    ok_rows = [r for r in rows if (row_ids.get(int(r["id"])) or [])]
    # 回执缺失的那条没有自己的 message_id，进不了卡，但内容确实发进中转群了。
    # 标成「仅中转待人工」而不是留在原状态：留在原状态每轮都会被重新发一遍。
    gap_rows = [r for r in rows
                if not (row_ids.get(int(r["id"])) or []) and int(r["id"]) in unc]
    if not ok_rows and not gap_rows:
        return False
    if gap_rows:
        with db() as conn:
            for r in gap_rows:
                conn.execute("UPDATE candidate_pool SET status='staged', published_at=?, "
                             "defer_reason='仅中转待人工（回执缺失·去中转群确认）', "
                             "staging_msg_ids='[]', staged_until=? WHERE id=?",
                             (now_str(), _staged_until(), int(r["id"])))
        log(f"[digest] {len(gap_rows)} 条回执缺失、没有消息 id，进不了合并卡；"
            f"已留在中转群待人工，不再自动重发")
    with db() as conn:
        for r in ok_rows:
            # 中转群气泡 id 必须留下：投出去之后回中转群引用任意一条，还要能反查来源。
            conn.execute("UPDATE candidate_pool SET status='published', published_at=?, "
                         "staging_msg_ids=? WHERE id=?",
                         (now_str(),
                          json.dumps(row_ids.get(int(r["id"])) or [], ensure_ascii=False),
                          r["id"]))
            for label in (f"{t['kind']}:{t['id']}" for t in (_cfg.get("targets") or [])):
                try:
                    paths = json.loads(r["image_paths"] or "[]")
                except Exception:  # noqa: BLE001
                    paths = []
                index_one(conn, r["content_text"] or "", paths[0] if paths else "",
                          None, "sent", label, ocr_text=_row_ocr_text(r), category=r["category"] or "")
        conn.execute("INSERT INTO source_credit (group_id,total_published,updated_at) VALUES (?,?,?) "
                     "ON CONFLICT(group_id) DO UPDATE SET total_published=total_published+?, "
                     "updated_at=excluded.updated_at",
                     (ok_rows[0]["source_group"], len(ok_rows), now_str(), len(ok_rows)))
    if _cfg.get("delete_images_after_send", True):
        # 只删真发出去的那几条的图：失败的那条下轮还要发，图删了就成空壳。
        for r in ok_rows:
            try:
                for pth in json.loads(r["image_paths"] or "[]"):
                    _rm_file(pth)
            except Exception:  # noqa: BLE001
                pass
    log(f"[digest] 已投 {len(ok_rows)} 条 / {len(ids)} 节点 / {cards} 张卡"
        + (f"；{len(rows) - len(ok_rows)} 条没发出去，留到下轮" if len(ok_rows) < len(rows) else ""))
    for _r in ok_rows:
        for _lbl, _mids in _fallback_ids.items():
            if _mids:
                _quote_fact_to_target(_r, _lbl, _mids[-1])
    return True

# 定时转发：上次真正发过一批的时间。放模块级是因为要跨调度轮次保留。
_SCHED = {"last": 0.0, "last_why": ""}


_RANGE_RE = re.compile(r"^\s*(\d{1,2}:\d{2})\s*[-~—到]\s*(\d{1,2}:\d{2})\s*$")

# 全角标点 → 半角（只用于时间窗这类**结构化**输入；正文/词库不该动）。
_STRUCT_PUNCT = str.maketrans({
    "：": ":", "，": ",", "；": ";", "－": "-", "–": "-", "—": "-", "～": "~", "　": " ",
})


def _norm_struct(s) -> str:
    return str(s or "").translate(_STRUCT_PUNCT).strip()


def _parse_ranges(lines) -> list:
    """['12:00-13:30'] → [('12:00','13:30')]。写错的整行忽略，不抛。
    2026-12-20：全角冒号/横线自动转半角；24:00 当作当天结束（= 覆盖到 23:59）。"""
    out = []
    for ln in lines or []:
        ln = _norm_struct(ln)
        m = _RANGE_RE.match(str(ln or ""))
        if not m:
            continue
        a, b = m.group(1), m.group(2)
        try:
            a = "%02d:%s" % (int(a.split(":")[0]), a.split(":")[1])
            b = "%02d:%s" % (int(b.split(":")[0]), b.split(":")[1])
        except (ValueError, IndexError):
            continue
        out.append((a, b))
    return out


def _bad_range_lines(lines) -> list:
    """哪些行根本没解析出来。写错了不能悄悄当成「没有限制」。"""
    return [_norm_struct(x) for x in (lines or [])
            if _norm_struct(x) and not _RANGE_RE.match(_norm_struct(x))]


def _in_ranges(hhmm: str, ranges: list) -> bool:
    """在不在时段里。支持跨午夜（23:00-01:00）。"""
    for a, b in ranges:
        if a <= b:
            if a <= hhmm < b:
                return True
        elif hhmm >= a or hhmm < b:
            return True
    return False


def _max_age_seconds() -> float:
    """内容时效上限（秒）。0 = 不限。"""
    try:
        h = float((_cfg.get("publish") or {}).get("max_age_hours", 6.0))
    except (TypeError, ValueError, AttributeError):
        h = 6.0
    return max(0.0, h * 3600.0)


def _stale_cutoff() -> str:
    """早于这个时间戳（源消息时间）的待投 = 超时效，不再自动补发。空串=不限。"""
    lim = _max_age_seconds()
    if lim <= 0:
        return ""
    return (datetime.now() - timedelta(seconds=lim)).strftime("%Y-%m-%d %H:%M:%S")


def _expire_stale(conn) -> int:
    """把压到超时效的 pending 转『过期未发』留档，别在几天后当新内容补发。

    2026-12-17 用户：border_band 调 0 后积压的 6 分全解锁，pick_candidate 只按
    分数/轮转挑、完全不看内容多旧，于是 00:13–00:53 一条接一条把 12-13/12-15
    的旧候选发了出去（#649 #788 #810 等）。按源消息时间设闸：
    超过 publish.max_age_hours（默认 6h）的 pending 不再自动发，转 expired 留档
    （不删图、不进中转、面板仍能看到）。面板手动点发不受限；defer_reason='人工放行'
    的条目也不动（人工明确点的）。只跑一次更新，调用于各自动投放入口。
    """
    cutoff = _stale_cutoff()
    if not cutoff:
        return 0
    try:
        rows = conn.execute(
            "SELECT p.id, p.category, p.score, "
            "COALESCE(r.created_at, p.created_at) AS ts "
            "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.status='pending' AND IFNULL(p.defer_reason,'') <> '人工放行' "
            "AND COALESCE(r.created_at, p.created_at) < ? ORDER BY p.id", (cutoff,)).fetchall()
        if not rows:
            return 0
        lim_h = _max_age_seconds() / 3600.0
        for r in rows:
            conn.execute(
                "UPDATE candidate_pool SET status='expired', defer_reason=? WHERE id=?",
                (f"超过内容时效 {lim_h:g} 小时（源消息 {str(r['ts'] or '')[:16]}）→ 不自动补发",
                 r["id"]),
            )
        newest = max(str(r["ts"] or "") for r in rows)
        oldest = min(str(r["ts"] or "") for r in rows)
        log(f"[age] {len(rows)} 条待投超过内容时效 {lim_h:g} 小时（源消息 {oldest[:16]} ~ "
            f"{newest[:16]}）→ 转「过期未发」，不再自动补发")
        try:
            sc_bus.bump("expired", len(rows))
        except Exception:  # noqa: BLE001
            pass
        return len(rows)
    except Exception as exc:  # noqa: BLE001
        log(f"[age] 时效清理失败（不影响本轮投放）：{exc}")
        return 0


def _eligible_pending(conn, limit: int = 300) -> list:
    """待投里「现在真能发」的那些：分类开着、分够门槛、来源额度没满、没过时效。"""
    _expire_stale(conn)
    cutoff = _stale_cutoff()
    rows = conn.execute(
        "SELECT p.*, r.content_text AS content_text, r.image_paths AS image_paths, "
        "r.image_path AS image_path, r.seg_order AS seg_order, "
        "r.forward_nodes AS forward_nodes FROM candidate_pool p "
        "LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
        "WHERE p.status='pending' "
        "AND COALESCE(r.created_at, p.created_at, '9999') >= ? "
        "ORDER BY p.score DESC, p.id ASC LIMIT ?",
        (cutoff, limit)).fetchall()
    quota = _published_today_map(conn)
    cap = int(_cfg.get("max_per_source_per_day", 200) or 200)
    out = []
    for r in rows:
        cat = str(r["category"] or "")
        if not cat_exists(cat) or not cat_rule(cat)["enabled"]:
            continue
        if float(r["score"] or 0) + 1e-9 < effective_floor(cat):
            continue
        if quota.get(int(r["source_group"] or 0), 0) >= cap:
            continue
        out.append(r)
    return out


_RANGE_WARNED: set = set()
_PUB_GATE_NOTE: dict = {}          # 时段挡住时别每轮刷日志（5 分钟一条）


def _warn_ranges_once(bad: list) -> None:
    """同一个写错的行只吼一次，别每 30 秒刷一条日志。"""
    key = tuple(bad[:3])
    if key in _RANGE_WARNED:
        return
    if len(_RANGE_WARNED) > 20:
        _RANGE_WARNED.clear()
    _RANGE_WARNED.add(key)
    log(f"[sched] 投放时间窗有 {len(bad)} 行看不懂：「{bad[0]}」已忽略（格式 06:00-23:00）")


def publish_gate(now: datetime | None = None) -> dict:
    """现在能不能发，为什么不能。面板状态条也用这个，口径只有一份。"""
    now = now or datetime.now()
    sc = (_cfg.get("publish") or {}).get("scheduled") or {}
    hhmm = now.strftime("%H:%M")
    quiet = _parse_ranges(sc.get("quiet_text"))
    if _in_ranges(hhmm, quiet):
        return {"allowed": False, "why": f"{hhmm} 在安静时段", "hhmm": hhmm}
    wins = _parse_ranges(sc.get("windows_text"))
    # 时间窗写错时，旧逻辑会当成「没设时间窗」= 全天都能发。用户以为限了时段，
    # 实际在裸奔。这里把「没解析出来的行」明说出来，别让它悄悄变成全天。
    bad = _bad_range_lines(sc.get("windows_text"))
    if bad and not wins:
        why = (f"时间窗没有一行能解析（{bad[0]}），实际按「全天」在发；"
               f"格式应该是 06:00-23:00")
        _warn_ranges_once(bad)
        return {"allowed": True, "why": why, "hhmm": hhmm, "windows": [], "bad_windows": bad}
    if bad:
        _warn_ranges_once(bad)
    if wins and not _in_ranges(hhmm, wins):
        return {"allowed": False, "why": f"{hhmm} 不在投放时段", "hhmm": hhmm,
                "windows": [f"{a}-{b}" for a, b in wins], "bad_windows": bad}
    return {"allowed": True, "why": "在投放时段", "hhmm": hhmm,
            "windows": [f"{a}-{b}" for a, b in wins], "bad_windows": bad}


def scheduled_tick(dry: bool = False, quiet: bool = False) -> dict:
    """定时转发（方案第十一节）。返回 {"sent": n, "why": "..."}。

    规则优先级：
      安静时段 → 不发
      不在时间窗 → 不发
      有时效内容（新鲜度 ≥ urgent_freshness）→ 立刻发一条，不等攒批
      没到检查间隔 → 等
      条数不够且有得等 → 等；等太久（max_wait）→ 单条兜底
      够一批 → 取 max_batch 条，合成一张卡（as_digest）或逐条发
    """
    sc = (_cfg.get("publish") or {}).get("scheduled") or {}
    gate = publish_gate()
    if not gate["allowed"]:
        return {"sent": 0, "why": gate["why"]}

    with db() as conn:
        rows = _eligible_pending(conn)
        if not rows:
            return {"sent": 0, "why": "没有可发的待投"}
        urgent_fs = float(sc.get("urgent_freshness", 8.5) or 0)
        urgent = [r for r in rows if float(r["freshness"] or 0) >= urgent_fs] if urgent_fs < 10 else []
        min_batch = max(1, int(sc.get("min_batch", 2) or 1))
        max_batch = max(1, int(sc.get("max_batch", 5) or 5))
        max_wait = float(sc.get("max_wait_minutes", 180) or 180)
        check = max(1.0, float(sc.get("check_interval_minutes", 30) or 30))

        oldest = rows[-1]["created_at"] or rows[0]["created_at"] or now_str()
        try:
            waited = (datetime.now() - datetime.strptime(oldest, "%Y-%m-%d %H:%M:%S")).total_seconds() / 60
        except Exception:  # noqa: BLE001
            waited = 0.0

        if urgent:
            log(f"[sched] 时效豁免：#{urgent[0]['id']} 新鲜度 {float(urgent[0]['freshness'] or 0):g} 达标，立刻发")
        else:
            if time.time() - _SCHED["last"] < check * 60:
                return {"sent": 0, "why": f"距上次 < {check:g} 分钟"}
            if len(rows) < min_batch and waited < max_wait:
                return {"sent": 0, "why": f"只攒到 {len(rows)}/{min_batch} 条，已等 {waited:.0f} 分钟"}

        n = 1 if urgent and len(rows) < min_batch else min(max_batch, len(rows))
        pick = rows[:n]
        _SCHED["last"] = time.time()

        if dry:
            log(f"[dry] 定时转发会发 {n} 条（{gate['hhmm']}，已等 {waited:.0f} 分钟）")
            return {"sent": n, "why": "演习"}

        # 只发中转 / 先发中转：和单条投放同一条规则，绝不绕过人工审核
        staging_mode = (bool(_cfg.get("stage_first", True))
                        or bool(_cfg.get("staging_only", False)))
        if staging_mode:
            ids, row_ids = _stage_rows(pick)
            unc = set(_STAGE_LAST.get("uncertain_rows") or [])
            if not ids and not unc:
                return {"sent": 0, "why": "中转群没发出去"}
            one_batch, until = new_staging_batch(), _staged_until()
            ok_n = 0
            with db() as conn2:
                for r in pick:
                    cid = int(r["id"])
                    mine = row_ids.get(cid) or []
                    if not mine and cid in unc:
                        conn2.execute(
                            "UPDATE candidate_pool SET status='staged', published_at=?, "
                            "defer_reason='仅中转待人工（回执缺失·去中转群确认）', "
                            "staging_msg_ids='[]', staging_batch=?, staged_until=? WHERE id=?",
                            (now_str(), one_batch, until, cid))
                        ok_n += 1
                        continue
                    if not mine:
                        continue
                    conn2.execute(
                        "UPDATE candidate_pool SET status='staged', published_at=?, "
                        "defer_reason='仅中转待人工', staging_msg_ids=?, staging_batch=?, "
                        "staged_until=? WHERE id=?",
                        (now_str(), json.dumps(mine), one_batch, until, cid))
                    ok_n += 1
            sc_bus.bump("staged", ok_n)
            log(f"[sched] 定时转发：{ok_n} 条已进中转群（批次 {one_batch}），等你确认"
                + (f"；{len(unc)} 条回执缺失" if unc else ""))
            return {"sent": ok_n, "why": "已进中转"}

        if bool(sc.get("as_digest", True)):
            min_merge = max(1, int((_cfg.get("forward") or {}).get("batch_min_merge", 5) or 5))
            if len(pick) < min_merge:
                # 攒批到点但只攒到几条：合成一张「查看 N 条转发消息」在群里
                # 又碎又占地方，不如逐条发。走的是和「关掉 as_digest」同一条
                # 逐条投放路径，不重开会话、不重判（2026-12-14 用户要求）。
                sent = 0
                for _ in range(n):
                    if publish_one(dry=dry, quiet=quiet):
                        sent += 1
                log(f"[sched] 定时转发：只攒到 {len(pick)} 条（<{min_merge}），"
                    f"不打包，逐条发 {sent} 条")
                return {"sent": sent, "why": "条数不足，逐条"}
            if bool((_cfg.get("forward") or {}).get("direct_card", True)):
                # 第 9 条：直接拼卡发目标群（中转群只收一张卡），不再逐条刷中转群。
                _card_ids: dict = {}
                _cards = _direct_card_publish(pick, _cfg.get("targets") or [], out_ids=_card_ids)
                if _cards:
                    _tl = {f"{t.get('kind')}:{t.get('id')}" for t in (_cfg.get("targets") or [])}
                    for _r in pick:
                        for _lbl, _mids in _card_ids.items():
                            if _lbl in _tl and _mids:
                                _quote_fact_to_target(_r, _lbl, _mids[-1])
                    _flat = [m for v in _card_ids.values() for m in (v or [])]
                    _mark_published(pick, [], _cards, {}, sent_ids=_flat)
                    log(f"[sched] 定时转发：{len(pick)} 条直接合成卡发到 {_cards} 个目标（不经中转群）")
                    return {"sent": len(pick), "why": f"{_cards} 张卡（直发）"}
                log("[sched] 直接合成卡片失败 → 退回中转群拼卡")
            ids, _row_ids = _stage_rows(pick)
            if not ids:
                # 回执缺失时手里没有 message_id，合并转发无从谈起；
                # 直接说清楚，别让它重试到天荒地老。
                return {"sent": 0, "why": ("中转群回执缺失，无法合并转发；请去中转群确认"
                                           if _STAGE_LAST.get("uncertain")
                                           else "中转群没发出去")}
            _sched_ids: dict = {}
            cards = _forward_card(ids, _cfg.get("targets") or [], out_ids=_sched_ids)
            if not cards:
                return {"sent": 0, "why": "合并转发失败"}
            for _r in pick:
                for _lbl, _mids in _sched_ids.items():
                    if _mids:
                        _quote_fact_to_target(_r, _lbl, _mids[0])
            _mark_published(pick, ids, cards, _row_ids)
            log(f"[sched] 定时转发：{len(pick)} 条合成 {cards} 张卡发往目标群")
            return {"sent": len(pick), "why": f"{cards} 张卡"}

        sent = 0
        for _ in range(n):
            if publish_one(dry=dry, quiet=quiet):
                sent += 1
        log(f"[sched] 定时转发：逐条发了 {sent}/{n} 条")
        return {"sent": sent, "why": "逐条"}


def staged_tick() -> int:
    """中转待审的超时处理（E2：staged 流程细化）。

    进「仅中转」的条目以前只有两种结局：你点了转发，或者永远躺在池子里。
    现在按 staged.ttl_hours 记一个到期时间，到点按 staged.on_expire 处理：
      drop    → 删本地图片、状态记 expired（中转群里那几条消息仍然在，不删）
      publish → 直接合并转发到目标群（中转只是缓冲、你一定会发的场景）
      keep    → 续期，只记一行日志
    """
    try:
        mode = str((_cfg.get("staged") or {}).get("on_expire", "drop") or "drop")
        ttl = float((_cfg.get("staged") or {}).get("ttl_hours", 72) or 0)
    except (TypeError, ValueError):
        mode, ttl = "drop", 72.0
    if ttl <= 0:
        return 0
    now = now_str()
    with db() as conn:
        rows = conn.execute(
            "SELECT p.id, r.image_paths AS image_paths FROM candidate_pool p "
            "LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
            "WHERE p.status='staged' AND IFNULL(p.staged_until,'')<>'' AND p.staged_until<=? "
            "ORDER BY p.id ASC LIMIT 200", (now,)).fetchall()
    if not rows:
        return 0
    ids = [int(r["id"]) for r in rows]

    if mode == "keep":
        until = _staged_until()
        with db() as conn:
            for cid in ids:
                conn.execute("UPDATE candidate_pool SET staged_until=? WHERE id=?", (until, cid))
        log(f"[staging] {len(ids)} 条中转待审已超 {ttl:g} 小时，按配置续期（不丢弃）")
        return 0

    if mode == "publish":
        fr = forward_staged(ids)
        if fr.get("ok"):
            log(f"[staging] {len(ids)} 条中转待审超时，已自动合并转发：{fr.get('message')}")
            return len(ids)
        log(f"[staging] 中转待审超时自动转发失败：{fr.get('error')}")
        return 0

    # drop：删本地图片，状态记 expired。候选行留着给日报/排查用，
    # 由 candidate_retention_days 统一清理，不在这里硬删。
    removed = 0
    with db() as conn:
        for r in rows:
            try:
                paths = json.loads(r["image_paths"] or "[]")
            except Exception:  # noqa: BLE001
                paths = []
            for pth in paths:
                try:
                    if pth and os.path.exists(pth):
                        if _rm_file(pth):
                            removed += 1
                except OSError:
                    pass
            conn.execute("UPDATE candidate_pool SET status='expired', "
                         "defer_reason='中转待审超时未处理' WHERE id=?", (r["id"],))
    log(f"[staging] {len(ids)} 条中转待审超过 {ttl:g} 小时未处理，已丢弃本地副本"
        f"（图片 {removed} 张；中转群里那几条消息还在）")
    return len(ids)


def scheduler_loop() -> None:
    """调度器：每轮重新读配置，所以面板一保存，下一轮就用新参数。"""
    next_pub = time.time() + 10
    next_staged = 0.0
    next_report = 0.0
    next_maint = 0.0
    done_cleanup = ""
    last_phase = ""
    log("[sched] 调度器启动（配置热更新已启用）")

    while not _STOP.is_set():
        if _PAUSED.is_set():
            # 急停：不投放、不攒批、不补处理；每秒醒一次看是否恢复/重启/停止
            if _STOP.wait(1.0):
                break
            continue
        try:
            now = datetime.now()
            # 2026-12-23 第 13 条：每 30 秒给已投放记录瘦身（删原图/正文大字段，只留轻量元数据）
            # 并体检去重索引（慢查询/超上限时优化、压缩、必要时清理最早索引）。
            if time.time() >= next_maint:
                next_maint = time.time() + 30
                try:
                    _npg = purge_published_batch(grace_s=15, limit=200)
                    if _npg:
                        log(f"[maint] 已投放记录瘦身 {_npg} 条（删本地原图与正文大字段，留轻量元数据）")
                    with db() as _mc:
                        maintain_target_index(_mc)
                except Exception as _me:  # noqa: BLE001
                    log(f"[maint] 定时维护失败（忽略，不影响投放）：{_me}")
            # 2026-12-27 用户要求：投放间隔设 0 = 不排队，有达标待投就发（调度心跳粒度）。
            # 其余闸门（定时攒批 / 时段 / 热聊避让 / 中转 / 峰谷 / 时效 / 额度）照常生效。
            _mi_raw = float(_cfg.get("min_interval_minutes") or 0)
            interval = max(5.0, _mi_raw * 60.0) if _mi_raw > 0 else 0.0
            # 只进中转时没有「刷屏」风险：中转群只有你自己，早一秒发出来就早一秒能审。
            # 把间隔压到 15 秒，让达标内容几乎立刻出现在待放行列表里。
            staging_mode = bool(_cfg.get("stage_first", True)) or bool(_cfg.get("staging_only", False))
            if staging_mode and interval > 0:
                interval = max(5.0, min(15.0, interval))
            tick = max(1.0, float(_cfg.get("scheduler_tick_seconds", 3)))

            # ---- 峰谷状态机：进谷时先补处理挂起项
            p = sc_pricing.info(_cfg)
            if p["phase"] != last_phase:
                if last_phase:
                    if p["phase"] == "offpeak":
                        log(f"[峰谷] 进入谷时（{p['start']}–{p['end']}，约 {p['discount']:.0%} 价），开始批量补处理")
                    else:
                        log(f"[峰谷] 回到峰时，只放行分 ≥ {p['peak_min_share']:.1f} 的内容")
                last_phase = p["phase"]
                sc_bus.emit("phase", p)
            if p["enabled"] and p["phase"] == "offpeak":
                n = flush_deferred()
                if n:
                    log(f"[峰谷] 谷时补处理 {n} 条挂起候选")

            # 敏感中转：判成「附带内容/提到」的条目发到私聊/小群等你确认
            deliver_staged_sensitive()

            # ---- 中转待审超时处理（E2）：每 30 秒查一次有没有过期的
            if time.time() >= next_staged:
                try:
                    staged_tick()
                except Exception as exc:  # noqa: BLE001
                    log(f"[staging] 超时检查失败：{exc}")
                next_staged = time.time() + 30

            if time.time() >= next_pub:
                # 整组收口先跑：同一条史里有一份没过，剩下的先改判「整组不发」，
                # 否则这一轮就可能把半条史发出去。
                try:
                    _story_sweep()
                except Exception as exc:  # noqa: BLE001
                    log(f"[story] 收口出错（不影响本轮投放）：{exc}")
                # 2026-12-12：原来的 publish.mode（immediate/scheduled 下拉框）
                # 换成一个总开关 publish.scheduled.enabled，老配置在 sc_config.normalize 里迁移。
                _sched_on = bool((((_cfg.get("publish") or {}).get("scheduled") or {})
                                  .get("enabled", False)))
                if _sched_on:
                    # 定时模式的节奏由它自己控制（时间窗/攒批/检查间隔），
                    # 这里只负责每轮问一次「现在该不该发」。
                    try:
                        scheduled_tick(dry=bool(_cfg.get("dry_run")), quiet=staging_mode)
                    except Exception as exc:  # noqa: BLE001
                        log(f"[sched] 定时转发出错：{exc}")
                elif not digest_tick():
                    publish_one(dry=bool(_cfg.get("dry_run")), quiet=staging_mode)
                next_pub = time.time() + interval

            report_at = str(_cfg.get("daily_report_time") or "23:00")
            # 2026-12-17 第 6 条：以前用「当前分钟 == 设定时间」精确比对，调度器一轮
            # 几秒~几分钟、稍一错开就整天不发（12-16 起史报就断了）。改成「过了设定
            # 时间且当天还没全部送达」，用 day_counters 记已送达目标，重启也不会重复发。
            # 2026-12-18：某目标发送失败（如被移出群/风控）不再当作已发，5 分钟后重试；
            # 跨过 0 点后仍会补前一天未送完的史报（最多补 6 小时，按前一天数据生成）。
            try:
                _rh, _rm = (int(x) for x in report_at.split(":")[:2])
            except Exception:  # noqa: BLE001
                _rh, _rm = 23, 0
            _rdt = now.replace(hour=_rh, minute=_rm, second=0, microsecond=0)
            if now >= _rdt:
                _rday = now.strftime("%Y-%m-%d")
            else:
                _rday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
                _rdt = _rdt - timedelta(days=1)
            if (_day_get("report", _rday) == 0
                    and (now - _rdt).total_seconds() <= 6 * 3600
                    and time.time() >= next_report):
                try:
                    _rr = daily_report(_rday)
                except Exception as exc:  # noqa: BLE001
                    log(f"[report] 史报发送出错：{exc}")
                    _rr = {"ok": False}
                # 没全部送达 → 5 分钟后再试（当天已送达的目标不会重复收到）
                next_report = 0.0 if _rr.get("ok") else time.time() + 300

            if now.strftime("%H:%M") == "04:00" and done_cleanup != now.strftime("%Y-%m-%d"):
                cleanup()
                done_cleanup = now.strftime("%Y-%m-%d")

        except Exception as exc:  # noqa: BLE001
            log(f"[sched] {exc}")
        # 用 wait 而不是 sleep：点「停止」后最多等一个 tick 就能退出，
        # 不用等满 min_interval 那么久。
        if _STOP.wait(tick):
            break

    # 走到这里说明是优雅停止（不是崩溃）。把最后的状态说清楚再返回。
    log(f"[sched] 调度器已停止{('：' + _STOP_REASON) if _STOP_REASON else ''}")


def print_stats() -> None:
    with db() as conn:
        rows = [
            ("原始消息", "SELECT COUNT(*) c FROM raw_messages"),
            ("候选", "SELECT COUNT(*) c FROM candidate_pool"),
            ("待投", "SELECT COUNT(*) c FROM candidate_pool WHERE status='pending'"),
            ("已投放", "SELECT COUNT(*) c FROM candidate_pool WHERE status='published'"),
            ("目标群重复跳过", "SELECT COUNT(*) c FROM candidate_pool WHERE status='dup_target'"),
            ("目标群索引条数", "SELECT COUNT(*) c FROM target_index"),
            ("今日投放", "SELECT COUNT(*) c FROM candidate_pool WHERE status='published' AND date(published_at)=date('now','localtime')"),
            ("今日 token", "SELECT COALESCE(SUM(prompt_tokens),0) c FROM api_logs WHERE date(created_at)=date('now','localtime')"),
            ("今日缓存命中", "SELECT COALESCE(SUM(cache_hit_tokens),0) c FROM api_logs WHERE date(created_at)=date('now','localtime')"),
        ]
        for label, sql in rows:
            print(f"{label}: {conn.execute(sql).fetchone()['c']}")
        print("--- 待投分类 ---")
        for row in conn.execute("SELECT category, COUNT(*) c FROM candidate_pool "
                                "WHERE status='pending' GROUP BY category ORDER BY c DESC"):
            rule = cat_rule(row["category"])
            mark = "转发" if rule["enabled"] else "不发"
            print(f"  {row['category']}: {row['c']} 条 [{mark}] weight={rule['weight']} min={rule['min_score']}")
        print("--- 源群信用 ---")
        for row in conn.execute("SELECT group_id,credit_score,total_published,total_positive,"
                                "total_negative FROM source_credit ORDER BY credit_score DESC"):
            print(f"  {row['group_id']}: {row['credit_score']} 分 "
                  f"(投{row['total_published']} 好{row['total_positive']} 烂{row['total_negative']})")


# ---------------------------------------------------------------- 面板桥接
def _group_name_of(gid) -> str:
    if not gid:
        return ""
    try:
        if OB is not None:
            return OB.get_group_name(int(gid))
    except Exception:  # noqa: BLE001
        pass
    return str(gid)


def _mask_uin(uin) -> str:
    """面板上展示的发送者号。

    隐私开着就只留头尾各两位——够认人，不够被抄走；
    privacy.anonymize_sender 关掉才显示完整 QQ。正文那边始终走 anonymize()。
    """
    s = str(uin or "").strip()
    if not s or s == "0":
        return ""
    if _priv_on("anonymize_sender") and len(s) >= 7:
        return s[:2] + "***" + s[-2:]
    return s


_IMG_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


def panel_image(rid: int, idx: int) -> dict:
    """给面板读一张原图：按 (raw_message_id, 第几张) 定位，不接任意路径。

    路径只从库里取，且必须落在 image_dir 下——面板端口对外是关的，
    但「本地端口 + 任意路径读文件」仍然是个不该留的口子。
    """
    try:
        with db() as conn:
            row = conn.execute("SELECT image_path, image_paths FROM raw_messages WHERE id=?",
                               (int(rid),)).fetchone()
    except Exception:  # noqa: BLE001
        return {}
    if not row:
        return {}
    paths = _split_json_list(row["image_paths"])
    if not paths and row["image_path"]:
        paths = [row["image_path"]]
    if not (0 <= int(idx) < len(paths)):
        return {}
    path = paths[int(idx)]
    try:
        if not os.path.isfile(path):
            return {}
        ext = os.path.splitext(path)[1].lower()
        if ext not in _IMG_EXTS:
            return {}
        base = _cfg.get("image_dir") or "data/images"
        if not os.path.isabs(base):
            base = os.path.join(ROOT, base)
        base = os.path.realpath(base)
        real = os.path.realpath(path)
        if os.path.commonpath([base, real]) != base:
            log(f"[panel] 拒绝读取 image_dir 之外的图片：{path}")
            return {}
    except (OSError, ValueError):
        return {}
    return {"path": path}


def panel_heartbeat() -> dict:
    try:
        ws_ok = bool(OB and OB.alive)
    except Exception:  # noqa: BLE001
        ws_ok = False
    deferred = 0
    try:
        with db() as conn:
            row = conn.execute("SELECT COUNT(*) c FROM candidate_pool WHERE status='deferred'").fetchone()
            deferred = int(row["c"] if row else 0)
    except Exception:  # noqa: BLE001
        pass
    return {
        "ws": ws_ok,
        "ws_name": "SnowLuma",
        # 仅面板模式（--panel-only）根本没去连协议端，这时候红点说"未连接"是误导，
        # 前端按 mode 显示成"仅面板模式"。
        "mode": "panel-only" if OB is None else "running",
        "groups": len(_cfg.get("source_groups") or []),
        "api_key": bool(sc_vlmapi.primary(_cfg)),
        "queue": SCORE_QUEUE.qsize(),
        "deferred": deferred,
        "dry_run": bool(_cfg.get("dry_run")),
        "panel_port": _SESSION.get("panel_port", 0),
        "targets": len(_cfg.get("targets") or []),
        # 投放闸门（时间是「现在能不能发」），面板状态条直接显示 why。
        # 时间窗写错时 why 会明说「实际按全天在发」，不然用户以为限了时段。
        "gate": _gate_brief(),
        "hot_chat": _hot_status_text(),
    }


def _gate_brief() -> dict:
    try:
        g = publish_gate()
        return {"allowed": bool(g.get("allowed")), "why": g.get("why") or "",
                "bad_windows": g.get("bad_windows") or []}
    except Exception:  # noqa: BLE001
        return {}


def staged_count() -> int:
    """还有多少条躺在中转群等人工确认。面板保存配置时用它提醒。"""
    try:
        with db() as conn:
            row = conn.execute("SELECT COUNT(*) c FROM candidate_pool WHERE status='staged'").fetchone()
        return int(row["c"] if row else 0)
    except Exception:  # noqa: BLE001
        return 0


_HOLD_CTX_CACHE = {"at": 0.0, "ctx": None}


def _pending_hold_ctx() -> dict:
    """达标待投条目的「为什么还没发」判定上下文（5 秒缓存，列表里每行都要用）。"""
    now_ts = time.time()
    c = _HOLD_CTX_CACHE.get("ctx")
    if c is not None and now_ts - (_HOLD_CTX_CACHE.get("at") or 0) < 5.0:
        return c
    ctx = {"cap_g": 8, "cap_s": 2, "pub": 0, "src": {}, "batch": set()}
    try:
        ctx["cap_g"] = int(_cfg.get("max_publish_per_day", 8) or 8)
        ctx["cap_s"] = int(_cfg.get("max_per_source_per_day", 2) or 2)
        if _cfg.get("staging_group"):
            ctx["batch"] = set(_cfg.get("batch_categories") or [])
        with db() as conn:
            ctx["pub"] = published_today(conn)
            ctx["src"] = _published_today_map(conn)
    except Exception:  # noqa: BLE001
        pass
    _HOLD_CTX_CACHE["at"], _HOLD_CTX_CACHE["ctx"] = now_ts, ctx
    return ctx


def _pending_hold_why(row) -> str:
    """「达标待投」为什么还没发出去（2026-12-27 用户要求：显示成「达标待投 · [原因]」）。

    优先级：条目自己的 defer_reason > 等攒批进中转群 > 来源群今日额度满 >
    全局今日额度满 > 排队等投放轮次（正常排队）。"""
    try:
        rk = row.keys() if hasattr(row, "keys") else []
        defer = str(row["defer_reason"] or "") if "defer_reason" in rk else ""
        cat = str(row["category"] or "") if "category" in rk else ""
        sg = int(row["source_group"] or 0) if "source_group" in rk else 0
    except Exception:  # noqa: BLE001
        defer, cat, sg = "", "", 0
    if defer:
        return defer[:24]
    # 2026-12-27：常见的人为/全局原因先讲清楚，否则面板只剩一句「达标待投」
    # 看不出为什么停在这（急停 / 演练 / 不在可投时段）。
    try:
        if _PAUSED.is_set():
            return "急停中（发 /恢复 继续）"
    except Exception:  # noqa: BLE001
        pass
    try:
        if _cfg.get("dry_run"):
            return "演练模式（不实际发）"
    except Exception:  # noqa: BLE001
        pass
    c = _pending_hold_ctx()
    if cat and cat in (c.get("batch") or ()):
        return "等攒批进中转群"
    n_src = (c.get("src") or {}).get(sg, 0)
    if c.get("cap_s") and n_src >= c["cap_s"]:
        return f"来源群今日额度已满（{n_src}/{c['cap_s']}）"
    if c.get("cap_g") and (c.get("pub") or 0) >= c["cap_g"]:
        return f"今日投放额度已满（{c['pub']}/{c['cap_g']}）"
    try:
        _g = publish_gate() or {}
        if _g and _g.get("allowed") is False:
            _why = str(_g.get("why") or "").strip()
            return f"不在可投时段（{_why}）"[:24] if _why else "不在可投时段"
    except Exception:  # noqa: BLE001
        pass
    # 投放间隔：算一下离「上次投放 + 间隔」还差多久，别只给一句「排队」。
    try:
        _mi = float(_cfg.get("min_interval_minutes") or 0)
    except Exception:  # noqa: BLE001
        _mi = 0.0
    if _mi > 0:
        try:
            with db() as conn:
                _lrow = conn.execute("SELECT MAX(published_at) p FROM candidate_pool "
                                     "WHERE status='published' AND published_at IS NOT NULL").fetchone()
            _lps = str(_lrow["p"] or "") if _lrow else ""
            if _lps:
                _lt = datetime.strptime(_lps[:19], "%Y-%m-%d %H:%M:%S")
                _remain = (_lt + timedelta(seconds=_mi * 60) - datetime.now()).total_seconds()
                if _remain > 0:
                    return (f"等投放间隔（还剩约 {_remain / 60:.1f} 分钟）" if _remain >= 60
                            else f"等投放间隔（还剩 {int(_remain) + 1} 秒）")
        except Exception:  # noqa: BLE001
            pass
    return "排队等投放轮次"


def _disp_with_hold(disp: str, row) -> str:
    """「达标待投」后面补上原因；其余状态原样返回。"""
    if disp == "达标待投":
        try:
            why = _pending_hold_why(row)
        except Exception:  # noqa: BLE001
            why = ""
        if why:
            return f"达标待投 · {why}"
    return disp


def candidates_page(offset: int = 0, limit: int = 20, q: str = "") -> dict:
    """候选队列分页/搜索（2026-12-21 第 16 条）：滚动加载旧消息 + 关键字搜全部候选。

    q 命中范围：候选号/分数/状态/分类/理由/吐槽/延迟原因/标签/关键词/原文/图内文字/屏蔽原因/
    发送者昵称与脱敏 QQ/消息号/来源群号。
    返回 {items, total, offset, limit, q}。
    """
    offset = max(0, int(offset or 0))
    limit = max(1, min(100, int(limit or 20)))
    q = str(q or "").strip()
    where, args = [], []
    kws = [w for w in re.split(r"\s+", q) if w] if q else []
    if kws:
        fields = ["CAST(p.id AS TEXT)", "CAST(p.score AS TEXT)", "COALESCE(p.status,'')",
                  "COALESCE(p.category,'')", "COALESCE(p.reason,'')", "COALESCE(p.roast,'')",
                  "COALESCE(p.defer_reason,'')", "COALESCE(p.tags,'')", "COALESCE(p.keywords,'')",
                  "COALESCE(p.block_reason,'')", "COALESCE(p.ocr_text,'')",
                  "COALESCE(r.content_text,'')",
                  # 2026-12-24：补发送者昵称/脱敏 QQ/消息号/来源群——之前「发布人昵称 + 内容」
                  # 联合搜索时昵称不在字段列表里，整组 AND 条件永远不命中、一条都搜不到。
                  "COALESCE(r.sender_name,'')", "COALESCE(r.sender_uin,'')",
                  "CAST(COALESCE(r.source_msg_id,0) AS TEXT)", "COALESCE(r.source_group,'')"]
        # 2026-12-23 第 11 条：空格分隔多个关键词 → 各关键词分组 OR、组间 AND（联合查找）
        for _kw in kws:
            like = "%" + _kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(" + " OR ".join(f"{f} LIKE ? ESCAPE '\\'" for f in fields) + ")")
            args.extend([like] * len(fields))
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    kw_panel = sc_ocr.kw_opts(_cfg)["in_panel"]
    with db() as conn:
        total = int(conn.execute(
            "SELECT COUNT(*) c FROM candidate_pool p LEFT JOIN raw_messages r "
            "ON r.id = p.raw_message_id" + wsql, tuple(args)).fetchone()["c"] or 0)
        rows = conn.execute(
            "SELECT p.*, r.content_text AS content_text, r.id AS raw_id, "
            "r.image_path AS image_path, r.image_paths AS image_paths, "
            "r.sender_name AS sender_name, r.sender_uin AS sender_uin, "
            "r.source_msg_id AS source_msg_id FROM candidate_pool p "
            "LEFT JOIN raw_messages r ON r.id = p.raw_message_id" + wsql +
            " ORDER BY p.id DESC LIMIT ? OFFSET ?", tuple(args) + (limit, offset)).fetchall()
        items = []
        for r in rows:
            try:
                ev = json.loads(r["extra"] or "{}") if "extra" in r.keys() else {}
            except Exception:  # noqa: BLE001
                ev = {}
            items.append({
                "id": r["id"], "score": r["score"], "category": r["category"],
                "tags": [t for t in (r["tags"] or "").split(",") if t],
                "share": r["share"], "freshness": r["freshness"], "info": r["info_gain"],
                "delight": r["delight"], "reason": r["reason"], "roast": r["roast"],
                "keywords": ([k for k in (r["keywords"] or "").split(",") if k] if kw_panel else []),
                "status": r["status"], "route": r["route"], "engine": r["engine"],
                "agg": ev.get("agg") or {}, "screenshot": ev.get("screenshot") or {},
                "text_only": ev.get("text_only") or {}, "punch": ev.get("punch") or {},
                "local": ev.get("local") or {}, "route_why": ev.get("route_why") or "",
                "vt_no_review": ev.get("vt_no_review") or "",
                "fact": (lambda _f: {
                    "verdict": _f.get("verdict") or "",
                    "basis": _f.get("basis") or "",
                    "mode": _f.get("mode") or "",
                    "via": _f.get("via") or "",
                    "source": _f.get("source") or "",
                    "claim": _f.get("claim") or "",
                    "supported_parts": list(_f.get("supported_parts") or []),
                    "unsupported_parts": list(_f.get("unsupported_parts") or []),
                    "supported_links": list(_f.get("supported_links") or []),
                    "unsupported_links": list(_f.get("unsupported_links") or []),
                    "silent": bool(_f.get("silent")),
                    "links": (list(_f.get("links") or [])
                              or _fact_links(_f.get("source"))
                              or _fact_links(_f.get("basis"))),
                })(ev.get("fact") if isinstance(ev.get("fact"), dict) else {}),
                "disposition": _disp_with_hold(disposition_of(r["status"], r["score"], r["category"],
                                              r["route"], defer=(r["defer_reason"] or ""),
                                              engine=str(r["engine"] or ""), extra=ev), r),
                "source_group": r["source_group"], "group_name": _group_name_of(r["source_group"]),
                "created_at": (r["created_at"] or "")[5:16],
                "created_full": r["created_at"] or "",
                "text": (r["content_text"] or "")[:1200],
                "images": [{"rid": r["raw_id"], "i": i}
                           for i in range(min(len(_split_json_list(r["image_paths"])
                                                or ([r["image_path"]] if r["image_path"] else [])), 9))],
                "sender_name": r["sender_name"] or "",
                "sender_uin": _mask_uin(r["sender_uin"]),
                "msg_id": r["source_msg_id"] or 0,
            })
    return {"items": items, "total": total, "offset": offset, "limit": limit, "q": q}


def config_doctor() -> dict:
    """一键体检（2026-12-21 第 3 条）：逐项检查参数是否真的配置完整、能生效。

    只读检查 + 少量本地探活，不改配置、不发消息。返回 checks 列表（ok/level/detail/fix）。
    """
    checks = []

    def add(name, ok, detail, level="", fix=""):
        checks.append({"name": name, "ok": bool(ok),
                       "level": level or ("ok" if ok else "warn"),
                       "detail": str(detail or "")[:300], "fix": fix})

    cfg = _cfg
    try:
        sc_config.load()
        add("配置文件解析", True, f"config.yaml 可读，字段 {sum(1 for _ in sc_config.all_fields())} 项")
    except Exception as exc:  # noqa: BLE001
        add("配置文件解析", False, f"config.yaml 读不了：{exc}", "error", "检查 config.yaml 语法/编码")

    # 时段
    sc = (cfg.get("publish") or {}).get("scheduled") or {}
    bad = _bad_range_lines(sc.get("windows_text")) + _bad_range_lines(sc.get("quiet_text"))
    try:
        gate = publish_gate()
        if bad:
            add("投放时段", False, f"看不懂的时段行：{'、'.join(bad[:3])}（格式 06:00-23:00）", "error",
                "到「投放方式」把时段改成 HH:MM-HH:MM")
        else:
            add("投放时段", True, f"现在{'在' if gate.get('allowed') else '不在'}可投时段：{gate.get('why') or '可投'}"
                f"｜允许 {sc.get('windows_text') or '全天'}｜禁发 {sc.get('quiet_text') or '无'}")
    except Exception as exc:  # noqa: BLE001
        add("投放时段", False, f"时段闸门计算失败：{exc}", "error")

    # 本地模型
    lm = cfg.get("local_model") or {}
    lm_on = bool(lm.get("enabled", True))
    decide = str(lm.get("decide") or "local")
    if not lm_on:
        if decide == "local":
            add("本地模型", False, "local_model.enabled=false，但 local_model.decide=local："
                "本地裁判/本地定稿参数全部不会生效，实际走规则初筛 + 云端", "error",
                "到「本地模型」打开总开关，或把本地定稿改成云端定稿")
        else:
            add("本地模型", True, f"总开关关闭，本地定稿模式 {decide}（按云端/规则运行）")
    else:
        try:
            st = sc_local.status_cached(cfg=cfg)
        except Exception as exc:  # noqa: BLE001
            st = {"ok": False, "message": str(exc)}
        if st.get("ok"):
            add("本地模型", True, f"已连上：{st.get('backend') or lm.get('backend') or 'auto'} · "
                f"{st.get('message') or '可用'}")
            try:
                roles = sc_local.resolve_roles(cfg=cfg, live=st.get("models") or [])
                main_model = str(roles.get("main") or "").strip()
                if main_model:
                    add("本地模型角色", True,
                        f"单模型兼任：{main_model}（裁判/安全预筛/图文兜底都由它自动担任）", "ok")
                else:
                    add("本地模型角色", False,
                        "服务在线但没挑到可用模型（先到「本地模型」载入一个）", "warn",
                        "到「本地模型」点「载入」，载入/识别到的那个模型会自动兼任全部角色")
            except Exception as exc:  # noqa: BLE001
                add("本地模型角色", False, f"角色解析失败：{exc}", "warn")
        else:
            add("本地模型", False, f"总开关开着但服务不可用：{st.get('message') or st.get('error') or '未启动'}",
                "error", "到「本地模型」点启动/探活，或先关掉总开关改用云端")

    # 云端 API
    try:
        api = sc_vlmapi.primary(cfg)
    except Exception:  # noqa: BLE001
        api = None
    has_api = bool(api and str(api.get("model") or "").strip())
    need_api = (not lm_on) or decide == "cloud"
    if has_api:
        add("云端 API", True, f"可用：{api.get('name') or api.get('base')} / {api.get('model')}")
    else:
        add("云端 API", not need_api,
            "API 池没有可用模型" + ("，而当前是云端定稿/本地关闭，云端判分不会工作" if need_api
                                else "（本地可用，纯本地模式可接受）"),
            "error" if need_api else "warn", "到「云端 API」填 key 与模型名并点探活")

    # 群号与连接
    add("源群", bool(cfg.get("source_groups")), f"source_groups：{len(cfg.get('source_groups') or [])} 个")
    add("投放目标", bool(cfg.get("targets")), f"targets：{len(cfg.get('targets') or [])} 个")
    rg = int(cfg.get("review_group") or 0)
    add("审核群", bool(rg), f"review_group：{rg or '未配置'}（未配置时隔离通知只走私聊/不推送）")
    if OB is None:
        add("协议端连接", False, "引擎未连接协议端（当前可能面板孤立运行）", "warn")
    else:
        try:
            alive = bool(getattr(OB, "alive", False))
            add("协议端连接", alive, "已连接" if alive else "未连接/已断开", "ok" if alive else "error",
                "检查 SnowLuma 是否在跑、WS 端口/令牌")
        except Exception as exc:  # noqa: BLE001
            add("协议端连接", False, str(exc), "error")

    # 表情包 / 截图 / 链接 / 峰谷 / 查真假 / 策略等开关组合
    im = cfg.get("images") or {}
    add("表情包尺寸兜底", True,
        (f"开：小方图 ≤{im.get('meme_max_side', 400)}px、长宽容差 {im.get('meme_ratio_pct', 12)}%、"
         f"正文 <40 字才丢") if im.get("meme_size_guard", True) else "关：只认协议端标记的表情包")

    lp = cfg.get("link_policy") or {}
    lg = cfg.get("image_link_gate") or {}
    lmode = str(lg.get("mode") or "risky")
    if lmode == "off":
        add("链接审查", True, "mode=off：图内/正文链接完全不审（高风险链接也不会拦）", "warn",
            "想防引流/博彩/邪教站就改回 risky")
    elif not lp.get("local_review_enabled") and not lp.get("cloud_review_enabled"):
        add("链接审查", False, "本地/云端链接复核都关着：陌生链接会直接按 unknown_action="
            f"{lp.get('unknown_action') or 'review'} 处理", "warn",
            "至少开一个本地/云端链接复核")
    else:
        add("链接审查", True, f"mode={lmode} · 本地复核 {'开' if lp.get('local_review_enabled') else '关'} · "
            f"云端复核 {'开' if lp.get('cloud_review_enabled') else '关'} · "
            f"白名单内置+{len(lp.get('whitelist') or [])}条 · 黑名单内置+{len(lp.get('blacklist') or [])}条")

    op = cfg.get("offpeak") or {}
    if op.get("enabled", True):
        wins = op.get("windows") or []
        add("峰谷调度", bool(wins), f"谷时窗口 {len(wins)} 段 · 云端策略 {op.get('cloud_policy')}"
            if wins else "峰谷已开但 windows 解析为空，峰谷门槛不会生效", "ok" if wins else "warn",
            "到「峰谷调度」检查时段格式 HH:MM-HH:MM 折扣 门槛")
    else:
        add("峰谷调度", True, "总开关关闭（不分峰谷）")

    tp_raw = _target_policy_raw()
    if tp_raw:
        doc = _target_policy_doc()
        add("目标群策略", bool(doc), f"已配置 {len(doc)} 个目标的定制策略" if doc
            else "target_policy 解析失败或为空，已忽略（按统一策略）", "ok" if doc else "error",
            "target_policy 用 YAML/JSON：群号: {categories, deny_categories, min_score, block_words, allow_words}")
    else:
        add("目标群策略", True, "未配置（所有目标群同一套门槛）")

    # ------------------------------------------------------------------ 全字段体检（2026-12-21 第 1 条）
    # 以前只查 11 组开关组合，很多字段写错/超范围/正则写坏/路径不存在都不报。
    # 现在遍历 schema 的每一个字段：类型/范围/选项/正则/格式/路径/策略/关键词逐一检查。
    raw_cfg = {}
    raw_err = ""
    try:
        import yaml as _yaml
        with open(sc_config.CONFIG_PATH, "r", encoding="utf-8") as _fh:
            raw_cfg = _yaml.safe_load(_fh.read()) or {}
        if not isinstance(raw_cfg, dict):
            raw_cfg = {}
            raw_err = "顶层不是映射"
    except Exception as exc:  # noqa: BLE001
        raw_err = str(exc)[:120]
    _MISS = object()
    fields_total = 0
    fields_ok = 0
    sec_stats = []
    for sec in sc_config.SECTIONS:
        sec_n, sec_bad, sec_warn = 0, 0, 0
        for f in sec["fields"]:
            fields_total += 1
            sec_n += 1
            path = f["path"]
            val = sc_config.get_path(cfg, path, f.get("default"))
            rv = sc_config.get_path(raw_cfg, path, _MISS) if raw_cfg else _MISS
            issues = []       # (level, detail, fix)
            typ = f.get("type")
            # 1) 类型/枚举/时间格式：raw 里写的值若不被接受，normalize 会静默重置成默认，这里抓出来。
            if rv is not _MISS and rv is not None:
                if typ == "bool" and not isinstance(rv, bool):
                    issues.append(("warn", f"配置里写的是 {type(rv).__name__} 值「{rv}」，建议写 true/false",
                                   "改成 true 或 false"))
                elif typ == "int" and (isinstance(rv, bool) or not isinstance(rv, int)):
                    issues.append(("warn", f"配置里不是整数：「{rv}」，保存/加载时会转换或退回默认",
                                   "填写整数"))
                elif typ == "float" and (isinstance(rv, bool) or not isinstance(rv, (int, float))):
                    issues.append(("warn", f"配置里不是数字：「{rv}」", "填写数字"))
                elif typ == "select" and str(rv) not in [str(x) for x in (f.get("options") or [])]:
                    issues.append(("error", f"值「{rv}」不在可选范围（{' / '.join(f.get('options') or [])}），"
                                   f"当前不会按它生效", "改成下拉选项里的值"))
                elif typ == "time":
                    _sv = str(rv).replace("：", ":").strip()
                    if not re.match(r"^\d{1,2}:\d{2}$", _sv):
                        issues.append(("error", f"时间格式「{rv}」不对（应 HH:MM）", "改成 06:00 这种格式"))
                elif typ in ("intlist",):
                    if not isinstance(rv, list):
                        issues.append(("warn", f"配置里不是列表：「{rv}」", "改成一行的数字列表"))
                    elif any((not str(x).strip().isdigit()) or int(str(x)) <= 0 for x in rv):
                        issues.append(("error", f"列表里有非正整数：{rv}", "只填正整数，逗号分隔"))
                elif typ in ("strlist",):
                    if not isinstance(rv, list) or any(not str(x).strip() for x in (rv or [])):
                        issues.append(("warn", "词表里有空项或不是列表，加载时会被清理", "逐行填写非空词"))
            # 2) 数值范围
            if typ in ("int", "float") and isinstance(val, (int, float)) and not isinstance(val, bool):
                lo, hi = f.get("min"), f.get("max")
                if lo is not None and val < lo:
                    issues.append(("error", f"当前值 {val} 小于允许下限 {lo}", f"调到 ≥ {lo}"))
                if hi is not None and val > hi:
                    issues.append(("error", f"当前值 {val} 大于允许上限 {hi}", f"调到 ≤ {hi}"))
            # 3) 正则写坏（lex.*_extra）
            if str(path).endswith("_extra") and isinstance(val, str) and val.strip():
                try:
                    re.compile(val)
                except re.error as exc:
                    issues.append(("error", f"正则写错：{exc}", "改成合法正则，或先清空这项"))
            # 4) 路径类：填了但不存在（仅提醒，程序可能会自动创建）
            if isinstance(val, str) and val.strip() and (
                    str(path).endswith(("_dir", "_root")) or "目录" in str(f.get("label") or "")
                    or str(path) in ("local_model.override_file",)):
                try:
                    import os as _os
                    _p = val if _os.path.isabs(val) else _os.path.join(ROOT, val)
                    if not _os.path.exists(_p):
                        issues.append(("warn", f"路径不存在：{val}", "检查目录是否填错；用到时会跳过该功能"))
                except Exception:  # noqa: BLE001
                    pass
            # 5) 特定字段专项
            if path == "target_policy" and str(val or "").strip():
                _doc_tp, _err_tp = sc_config.parse_target_policy(val)
                for _e in _err_tp:
                    issues.append(("error", _e, "到「连接与群号 → 目标群策略」用卡片编辑，或按提示改源码"))
            if path == "mode.keywords":
                _bad_kw = sc_config.validate_keywords(val or [])
                for _w in _bad_kw[:5]:
                    issues.append(("error", f"关键词含违法/敏感词：{_w}", "删掉该词；保存时也会被拒绝"))
            if path == "offpeak.windows_text":
                for _i, _line in enumerate(val or [], 1):
                    if str(_line).strip() and not sc_config.parse_window_line(_line):
                        issues.append(("error", f"第 {_i} 行看不懂：{_line}", "格式：[工作日|周末] HH:MM-HH:MM 折扣 门槛"))
            if path in ("publish.scheduled.windows_text", "publish.scheduled.quiet_text"):
                _bl = _bad_range_lines(val)
                for _line in _bl[:5]:
                    issues.append(("error", f"时段行看不懂：{_line}", "格式 HH:MM-HH:MM"))
            if path == "snowluma_ws" and str(val or "").strip() and not re.match(r"^wss?://", str(val).strip()):
                issues.append(("warn", f"地址不是 ws:// 或 wss:// 开头：{val}", "改成 ws://127.0.0.1:3001 这种"))
            if path == "vlm_api.items":
                try:
                    _rows = sc_vlmapi.parse(cfg)
                    _nonempty = [str(x) for x in (val or []) if str(x).strip() and not str(x).strip().startswith("#")]
                    if _nonempty and len(_rows) < len(_nonempty):
                        issues.append(("warn", f"API 列表有 {len(_nonempty) - len(_rows)} 行格式无法识别（需含 http(s) 地址）",
                                       "按「地址 | 模型名 | key」或「地址 | key」检查"))
                except Exception:  # noqa: BLE001
                    pass
            if path in ("db_path", "image_dir", "log_file") and isinstance(val, str) and val.strip():
                try:
                    import os as _os
                    _p = val if _os.path.isabs(val) else _os.path.join(ROOT, val)
                    _parent = _os.path.dirname(_p)
                    if _parent and not _os.path.isdir(_parent):
                        issues.append(("warn", f"所在目录还不存在：{_parent}", "首次运行会自动创建，可忽略"))
                except Exception:  # noqa: BLE001
                    pass
            lvl = "ok" if not issues else ("error" if any(x[0] == "error" for x in issues) else "warn")
            if issues:
                sec_bad += sum(1 for x in issues if x[0] == "error")
                sec_warn += sum(1 for x in issues if x[0] == "warn")
                detail = "；".join(x[1] for x in issues)
                fix = "；".join(dict.fromkeys(x[2] for x in issues if x[2]))
            else:
                fields_ok += 1
                _show = val
                if typ == "password" or "key" in path or "token" in path:
                    _show = "（已隐藏）" if val else "（空）"
                detail = f"已检查，当前值 {str(_show)[:80]}" if _show not in ("", None, []) else "已检查，当前为空（使用默认/关闭）"
                fix = ""
            checks.append({"name": f"字段 · {f.get('label') or path}", "ok": not issues,
                           "level": lvl, "detail": detail[:300], "fix": fix,
                           "kind": "field", "path": path, "sec": sec["id"]})
        sec_stats.append({"id": sec["id"], "title": sec["title"], "fields": sec_n,
                          "issues": sec_bad + sec_warn, "errors": sec_bad, "warnings": sec_warn})
        checks.append({"name": f"分节检查 · {sec['title']}", "ok": not (sec_bad or sec_warn),
                       "level": "ok" if not (sec_bad or sec_warn) else ("error" if sec_bad else "warn"),
                       "detail": f"已逐项检查 {sec_n} 个字段"
                                 + (f"，{sec_bad} 个错误 / {sec_warn} 个提醒，明细见下方字段行" if (sec_bad or sec_warn) else "，全部正常"),
                       "fix": "", "kind": "section", "sec": sec["id"]})
    # 互斥/被上游关掉的字段：配了值但当前不生效 → 提醒（别让人以为改了会有用）
    for _c in sc_config.FIELD_CONFLICTS:
        try:
            _cur = sc_config.get_path(cfg, _c["if_path"], None)
            if _cur not in (_c.get("if_in") or []):
                continue
            for _p in _c.get("disables") or []:
                _fld = next((ff for _, ff in sc_config.all_fields() if ff["path"] == _p), None)
                if not _fld:
                    continue
                _pv = sc_config.get_path(cfg, _p, _fld.get("default"))
                if _pv != _fld.get("default"):
                    checks.append({"name": f"字段不生效 · {_fld.get('label') or _p}", "ok": False,
                                   "level": "warn", "kind": "field", "path": _p, "sec": "conflict",
                                   "detail": f"{_c['if_path']} 当前为 {_cur!r}，这项被上游开关禁用：{_c.get('reason') or ''}",
                                   "fix": f"想用就唤醒 {_c['if_path']}；不用可忽略"})
        except Exception:  # noqa: BLE001
            pass
    if raw_err:
        add("原始配置读取", False, f"config.yaml 原始文件读取告警：{raw_err}", "warn")
    na = str((cfg.get("panel") or {}).get("nickname") or "搬屎")
    errs = sum(1 for c in checks if c["level"] == "error")
    warns = sum(1 for c in checks if c["level"] == "warn")
    return {"ok": errs == 0,
            "title": f"参数体检：全量 {fields_total} 个字段（{fields_ok} 个正常），{errs} 个错误 / {warns} 个提醒",
            "message": ("；".join(f"[{c['level']}] {c['name']}：{c['detail']}"
                                for c in checks if c.get("kind") != "field" and c["level"] != "ok")[:500]
                        or ("全量检查通过：所有字段和专项配置都能生效" if fields_ok == fields_total
                            else f"已检查全部 {fields_total} 个字段，详见下方列表")),
            "checks": checks,
            "detail": {"checks": checks, "errors": errs, "warnings": warns,
                       "fields_total": fields_total, "fields_ok": fields_ok, "sections": sec_stats},
            "refresh": False}


def panel_stats() -> dict:
    """面板要的一切数字，一次查完。"""
    TODAY = "date(created_at)=date('now','localtime')"
    TODAY_P = "date(published_at)=date('now','localtime')"
    with db() as conn:
        def val(sql: str, args=()):
            row = conn.execute(sql, args).fetchone()
            if not row:
                return 0
            return row[0] if row[0] is not None else 0

        # 条数 = 原始消息去重后的条数（一条消息带多张图只算 1 条）
        published = int(val(f"SELECT COUNT(DISTINCT COALESCE(raw_message_id, -id)) FROM candidate_pool WHERE status='published' AND {TODAY_P}") or 0)
        scored = int(val(f"SELECT COUNT(*) FROM candidate_pool WHERE {TODAY}") or 0)
        avg_share = val(f"SELECT AVG(share) FROM candidate_pool WHERE {TODAY} AND share > 0")
        calls = int(val(f"SELECT COUNT(*) FROM api_logs WHERE {TODAY}") or 0)
        # 谷时调用占比：以前这里显示「谷时省下 ¥x」，那个数同样是按手填单价估的。
        # 现在只报事实——今天多少次调用落在谷时窗口，钱由官方用量导出给。
        try:
            _acols = {r["name"] for r in conn.execute("PRAGMA table_info(api_logs)")}
        except Exception:  # noqa: BLE001
            _acols = set()
        _off_cond = "billing='offpeak'" if "billing" in _acols else "phase='offpeak'"
        off_calls = int(val(f"SELECT COUNT(*) FROM api_logs WHERE {_off_cond} AND {TODAY}") or 0)
        tokens = int(val(f"SELECT COALESCE(SUM(prompt_tokens+completion_tokens),0) FROM api_logs WHERE {TODAY}") or 0)
        saved_tokens = int(val(f"SELECT COALESCE(SUM(token_saved),0) FROM candidate_pool WHERE {TODAY}") or 0)
        pending_raw = int(val("SELECT COUNT(*) FROM candidate_pool WHERE status='pending'") or 0)
        # 「待投」必须真的能投：分类开着 + 分数达标 + 源群今天没超额度。
        # 以前直接拿 status='pending' 的行数当待投，于是分类关着、差两分的全算进去，
        # 面板说"待投 58 条"但一条也发不出去——数字和实际对不上就是这么来的。
        pending = 0
        batched = 0
        # 攒批分类（batch_categories）不参与单条投放，pick_candidate 里会跳过它们。
        # 计数必须跟着跳，否则面板说「待投 2 条」、实际只发 1 条——
        # A5 就是用「面板待投 vs 看排序达标之和」抓出来的这个不一致。
        batch_cats = set(_cfg.get("batch_categories") or []) if _cfg.get("staging_group") else set()
        for r in conn.execute("SELECT category, score, source_group FROM candidate_pool WHERE status='pending'"):
            if not cat_exists(r["category"]):
                continue      # 和 pick_candidate 同一条规则：分类没了就不算待投
            rule = cat_rule(r["category"])
            if not rule["enabled"]:
                continue
            # 面板计数必须和实际投放用同一套门槛，否则又会出现「显示 58 条待投、一条也发不出去」
            if float(r["score"] or 0) < effective_floor(r["category"]):
                continue
            if source_published_today(conn, r["source_group"]) >= _cfg["max_per_source_per_day"]:
                continue
            if r["category"] in batch_cats:
                batched += 1          # 攒够一批才发成合集，不算「待投单条」
                continue
            pending += 1
        deferred = int(val("SELECT COUNT(*) FROM candidate_pool WHERE status='deferred'") or 0)
        staged = int(val("SELECT COUNT(*) FROM candidate_pool WHERE status='staged'") or 0)
        quarantined = int(val("SELECT COUNT(*) FROM candidate_pool WHERE status='quarantined'") or 0)
        dup = int(val("SELECT COUNT(*) FROM candidate_pool WHERE status='dup_target'") or 0)
        raw_today = int(val(f"SELECT COUNT(*) FROM raw_messages WHERE {TODAY}") or 0)
        skipped = int(val(f"SELECT COUNT(*) FROM raw_messages WHERE status LIKE 'skipped%' AND {TODAY}") or 0)
        # ---- 2026-12-17 第 5 条：今日投放细分 + 云端分析细分（全是本地 SQL，0 token）----
        pub_images = pub_texts = cloud_images = cloud_texts = 0
        for r in conn.execute(
                "SELECT r.image_paths AS ip, r.image_path AS ip1 FROM candidate_pool p "
                "LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                "WHERE p.status='published' AND date(p.published_at)=date('now','localtime')"):
            _imgs = _split_json_list(r["ip"] or "") or ([r["ip1"]] if r["ip1"] else [])
            if _imgs:
                pub_images += len(_imgs)
            else:
                pub_texts += 1
        for r in conn.execute(
                "SELECT r.image_paths AS ip, r.image_path AS ip1, r.content_text AS ct FROM candidate_pool p "
                "LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                "WHERE date(p.created_at)=date('now','localtime') "
                "AND lower(COALESCE(p.route,''))='cloud'"):
            _imgs = _split_json_list(r["ip"] or "") or ([r["ip1"]] if r["ip1"] else [])
            if _imgs:
                cloud_images += len(_imgs)                 # 云端分析的图片：总张数
            else:
                cloud_texts += len((r["ct"] or "").strip())  # 云端分析的文字：总字数
        cloud_out_chars = int(val(f"SELECT COALESCE(SUM(completion_chars),0) FROM api_logs WHERE {TODAY}") or 0)

        hist = [0] * 10
        for r in conn.execute(
                f"SELECT CAST(MIN(9,MAX(0,CAST(share AS INT))) AS INT) b, COUNT(*) c "
                f"FROM candidate_pool WHERE {TODAY} AND share IS NOT NULL GROUP BY b"):
            try:
                hist[int(r["b"])] = int(r["c"])
            except Exception:  # noqa: BLE001
                pass

        cats = [{"category": r["category"], "n": int(r["c"])} for r in conn.execute(
            f"SELECT category, COUNT(*) c FROM candidate_pool WHERE {TODAY} "
            "GROUP BY category ORDER BY c DESC LIMIT 6")]

        # keywords.in_panel 关掉：标签云不查库，条目上的标签也一并清空（前端再挡一层）
        kw_panel = sc_ocr.kw_opts(_cfg)["in_panel"]
        kw_count: dict = {}
        if kw_panel:
            for r in conn.execute(f"SELECT keywords FROM candidate_pool WHERE {TODAY} AND keywords != '' "
                                  "ORDER BY id DESC LIMIT 200"):
                for k in (r["keywords"] or "").split(","):
                    k = k.strip()
                    if k:
                        kw_count[k] = kw_count.get(k, 0) + 1
        keywords = [{"word": k, "n": n} for k, n in
                    sorted(kw_count.items(), key=lambda x: -x[1])[:16]]

        recent = []
        for r in conn.execute(
                "SELECT p.*, r.content_text AS content_text, r.id AS raw_id, "
                "r.image_path AS image_path, r.image_paths AS image_paths, "
                "r.sender_name AS sender_name, r.sender_uin AS sender_uin, "
                "r.source_msg_id AS source_msg_id FROM candidate_pool p "
                "LEFT JOIN raw_messages r ON r.id = p.raw_message_id ORDER BY p.id DESC LIMIT 15"):
            try:
                ev = json.loads(r["extra"] or "{}") if "extra" in r.keys() else {}
            except Exception:  # noqa: BLE001
                ev = {}
            recent.append({
                "id": r["id"], "score": r["score"], "category": r["category"],
                # 副标签：这条内容同时还像哪些分类，前端显示成 +见闻 这种小字
                "tags": [t for t in (r["tags"] or "").split(",") if t],
                "share": r["share"], "freshness": r["freshness"], "info": r["info_gain"],
                "delight": r["delight"], "reason": r["reason"], "roast": r["roast"],
                "keywords": ([k for k in (r["keywords"] or "").split(",") if k] if kw_panel else []),
                "status": r["status"], "route": r["route"], "engine": r["engine"],
                "agg": ev.get("agg") or {}, "screenshot": ev.get("screenshot") or {},
                "text_only": ev.get("text_only") or {},
                # 笑点：模型抄的那句 + 梗型 + 原文核对结果（ok=false 表示它编的）
                "punch": ev.get("punch") or {},
                # 本地裁判这一票 + 路由原因：面板上要能回答「本地在跑，为什么还上云」
                "local": ev.get("local") or {}, "route_why": ev.get("route_why") or "",
                # 本该交云端复核、但因为没配 key 成了本地终审的，单独带一条提醒
                "vt_no_review": ev.get("vt_no_review") or "",
                "disposition": _disp_with_hold(disposition_of(r["status"], r["score"], r["category"],
                                              r["route"], defer=(r["defer_reason"] or ""),
                                              engine=str(r["engine"] or ""), extra=ev), r),
                "source_group": r["source_group"], "group_name": _group_name_of(r["source_group"]),
                "created_at": (r["created_at"] or "")[5:16],
                "created_full": r["created_at"] or "",
                # 候选卡也要能看图、能定位：只看一句 reason 判断不了「这条值不值得发」
                "text": (r["content_text"] or "")[:1200],
                "images": [{"rid": r["raw_id"], "i": i}
                           for i in range(min(len(_split_json_list(r["image_paths"])
                                                or ([r["image_path"]] if r["image_path"] else [])), 9))],
                "sender_name": r["sender_name"] or "",
                "sender_uin": _mask_uin(r["sender_uin"]),
                "msg_id": r["source_msg_id"] or 0,
            })

        latest = None
        row = conn.execute(
            "SELECT p.* FROM candidate_pool p WHERE p.share IS NOT NULL"
            + " ORDER BY p.id DESC LIMIT 1").fetchone()
        if row:
            latest = {
                "id": row["id"], "share": row["share"], "freshness": row["freshness"],
                "info": row["info_gain"], "delight": row["delight"], "category": row["category"],
                "engine": row["engine"], "reason": row["reason"],
                "keywords": ([k for k in (row["keywords"] or "").split(",") if k] if kw_panel else []),
                "ts": (row["created_at"] or "")[11:16],
            }

    return {
        "today": {
            "published": published, "scored": scored,
            "avg_share": round(float(avg_share), 1) if avg_share else None,
            "api_calls": calls, "off_calls": off_calls,
            "tokens": tokens, "tokens_saved": saved_tokens, "raw": raw_today, "skipped": skipped,
            # 第 5 条：今日投放的图片总数 / 文字类消息总数；云端分析的图片条数 / 文字条数；
            # 云端输出文字总数（api_logs.completion_chars 累加，老记录为 0）
            "pub_images": pub_images, "pub_texts": pub_texts,
            "cloud_images": cloud_images, "cloud_texts": cloud_texts,
            "cloud_out_chars": cloud_out_chars,
        },
        "pending": pending, "pending_raw": pending_raw, "batched": batched,
        "deferred": deferred, "staged": staged, "quarantined": quarantined, "dup": dup,
        "share_hist": hist, "cats": cats, "keywords": keywords, "recent": recent, "latest": latest,
        "kw_panel": kw_panel,
        # 正在攒的连发组数：面板上能看到「有几组还没结清」，不用猜为什么某条还没出现
        "agg_pending": AGG.pending(),
        # 保留期：面板要把「几天后自动删」写在列表头上，不然用户看见条目消失会以为丢数据
        "retention": {
            "candidate_days": int(_cfg.get("candidate_retention_days") or 30),
            "raw_days": int(_cfg.get("retention_days") or 90),
            "published_light_days": int(_cfg.get("published_light_days", 60) or 0),
            "published_audit_days": int(_cfg.get("published_audit_days", 365) or 365),
            "cleanup_at": "04:00",
        },
        # 2026-12-23 第 13 条：去重索引条数、库体积、最近查询耗时与状态、最近维护记录
        "index_health": index_health(),
        "phase": sc_pricing.info(_cfg),
    }


def _request_stop(reason: str = "") -> None:
    """置位停止标记。调度器会在当前任务收尾后自行退出，不 kill 进程。"""
    global _STOP_REASON
    if _STOP.is_set():
        return
    _STOP_REASON = reason or "手动停止"
    log(f"[stop] 收到停止指令（{_STOP_REASON}）：当前任务收尾后退出，不再接新内容")
    # 守护联动：故意停止要写「暂停」标记，否则崩溃守护 1 分钟内会把它拉起来
    try:
        os.makedirs("logs", exist_ok=True)
        with open(os.path.join("logs", "watchdog.pause"), "w", encoding="utf-8") as _f:
            _f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {_STOP_REASON}\n")
    except Exception:  # noqa: BLE001
        pass
    _STOP.set()


def _panel_closed_stop(reason: str = "") -> None:
    """面板最后一个标签页关闭（sc_panel 心跳判定）：快速退出，但仍做完整收尾。"""
    _PAGE_CLOSE.set()
    _request_stop(reason or "控制台页面已关闭")


def _emergency_stop(reason: str = "控制台紧急停止指令") -> None:
    """急停（QQ 控制台 /急停）：只停「搬屎的业务动作」，不停 QQ 协议端。

    停掉的：
      · 新消息不再进流程（采集入队 / 连发聚合 / 判分 / 打标 / 隔离推送全停）；
      · 调度器不再投放、攒批、定点冲刺；
      · 打分线程不再取新活（队列里的任务原样留着，恢复后接着判）。
    不停掉的：
      · OneBot WS 连接与 SnowLuma 协议端——会话保持在线，/恢复 或 /重启 后
        启动补采能立刻把暂停期间的消息翻回来（协议断了就没法补采了）；
      · 进程本身、面板、QQ 控制台（/恢复、/重启 仍然收得到）。
    正在进行的操作：
      · 已经发出的那一次协议调用不追回（单次调用最长 120 秒超时）；
      · 多步投放（逐行/逐批发中转、逐组转发）在每一步开始前检查 _PAUSED，
        命中就停下，已发出的不回滚、没发出的保留原状态，/恢复 后接着发；
      · 连发聚合缓冲留在内存与 agg_buffer 表里不动，恢复后按原时间继续计时。
    """
    global _STOP_REASON
    _STOP_REASON = reason
    _PAUSED.set()
    _write_pause_flag(reason)
    log(f"[stop] 急停（{reason}）：业务已暂停（不采集/不判分/不投放），"
        f"QQ 协议连接保持在线；/恢复 继续，/重启 重启搬屎")
    # 本地占资源的进程/模型立即释放：视觉子进程（风格+图库+器官+人形）、OCR 引擎、
    # 由本进程拉起的本地 VLM 服务（LM Studio / Ollama）。释放后下次用到会自动重新加载，
    # /恢复 或 /重启 都不受影响。放后台线程做：杀进程/停服务可能要等几秒，
    # 别把 WS 线程（还要收 /恢复 /重启）卡住。
    threading.Thread(target=_release_local_resources, args=(reason,), daemon=True,
                     name="rel-local").start()


def _release_local_resources(reason: str = "") -> None:
    """急停时把本地模型/子进程占的内存、显存还给系统（可逆，不影响重启）。"""
    freed = []
    try:
        import sc_vision
        r = sc_vision.release_all() or {}
        if r.get("released") or r.get("memory"):
            freed.append("本地鉴图子进程/器官/人形模型")
    except Exception as exc:  # noqa: BLE001
        log(f"[stop] 释放本地鉴图资源失败（忽略）：{exc}")
    try:
        import sc_anime
        sc_anime.release()
        freed.append("二次元角色识别（WD14）")
    except Exception as exc:  # noqa: BLE001
        log(f"[stop] 释放角色识别模型失败（忽略）：{exc}")
    try:
        import sc_ocr
        sc_ocr.release()
        freed.append("OCR 引擎")
    except Exception as exc:  # noqa: BLE001
        log(f"[stop] 释放 OCR 引擎失败（忽略）：{exc}")
    try:
        import sc_local
        if sc_local.stop_server():
            freed.append("本地 VLM 服务")
    except Exception as exc:  # noqa: BLE001
        log(f"[stop] 停止本地 VLM 服务失败（忽略）：{exc}")
    try:
        import sc_models as _smr
        _mgr = _smr.manager(_cfg)
        _st = _mgr.status()
        _mgr.stop()
        if _st.get("running") and not _st.get("external"):
            freed.append("搬屎拉起的本地 VLM（llama-server）")
        elif _st.get("pid"):
            freed.append("搬屎拉起的本地 VLM（llama-server）")
    except Exception as exc:  # noqa: BLE001
        log(f"[stop] 停止 llama-server 失败（忽略）：{exc}")
    # 兜底：就算 manager 手里没握住（上次遗留、只经 pid 文件认回来的），也按 pid 文件收尸
    try:
        import sc_models as _smr2
        _k = _smr2.cleanup_stale()
        if _k:
            freed.append(f"遗留 llama-server #{_k}")
    except Exception:  # noqa: BLE001
        pass
    try:
        import gc
        gc.collect()
    except Exception:  # noqa: BLE001
        pass
    log(f"[stop] 本地资源已释放（{reason}）：{('、'.join(freed) if freed else '本机没有在跑的本地模型/子进程')}")


def _write_pause_flag(reason: str = "") -> None:
    """急停标记落盘：进程被重启后还能知道「上一次是急停着退出的」。"""
    try:
        os.makedirs(os.path.dirname(_PAUSE_FLAG), exist_ok=True)
        with open(_PAUSE_FLAG, "w", encoding="utf-8") as f:
            f.write((now_str() + " " + (reason or "")).strip())
    except Exception as exc:  # noqa: BLE001
        log(f"[stop] 写急停标记失败（忽略，不影响本次急停）：{exc}")


def _clear_pause_flag() -> None:
    try:
        _rm_file(_PAUSE_FLAG)
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        log(f"[stop] 清急停标记失败（忽略）：{exc}")


def _read_pause_flag() -> str:
    try:
        with open(_PAUSE_FLAG, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""
    except Exception:  # noqa: BLE001
        return ""


def _resume_business() -> None:
    """恢复（控制台 /恢复）：撤掉急停，业务从下一轮调度继续。

    恢复后立刻在后台补采一遍源群历史：急停期间新消息不进流程、启动补采也跳过了，
    不补的话「恢复」只接得到今后的消息，暂停那段时间群里的内容永远漏掉——
    用户看到的现象就是「/恢复 了怎么还不搬史、像不监听群聊了」（2026-12-20）。
    补采按水位线只翻上次之后的消息，已入库的会跳过；不花 token。
    """
    _clear_pause_flag()
    if not _PAUSED.is_set():
        return
    _PAUSED.clear()
    log("[stop] 已恢复（控制台 /恢复）：采集/判分/投放继续，聚合缓冲按原时间接着算")
    try:
        if OB is not None and not _STOP.is_set():
            log("[补采] 恢复后补采：后台翻回急停期间源群漏掉的消息（按水位线，不花 token）")
            threading.Thread(target=backfill_sources, kwargs={"reason": "恢复"},
                             name="backfill", daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        log(f"[补采] 恢复后补采启动失败（忽略，不影响恢复）：{exc}")


def _restart_engine(reason: str = "控制台重启指令") -> None:
    """重启（控制台 /重启）：正常收尾（落库、关面板）后自动拉起新进程。

    协议端（SnowLuma）不动。新进程启动后照常走启动补采，把这几秒里源群的消息翻回来。
    """
    if _RESTART.is_set():
        return
    _RESTART.set()
    _PAUSED.clear()
    _clear_pause_flag()
    log(f"[stop] 重启指令（{reason}）：收尾后自动拉起新进程（QQ 协议端保持在线）")
    _request_stop(reason)


def _commit_config(new: dict, reason: str) -> dict:
    """把一份已经规范化好的完整配置落盘 + 热更新。

    单独抽出来是因为有两种改法：
      · 改的是 schema 里的字段 → _save_paths 用「扁平键」合并；
      · 改的是分类的 desc / rule → 那些不是 schema 字段，merge_patch 根本不认，
        只能直接改 cfg["categories"][名字]，再走同一个落盘口。
    """
    changed = sc_config.diff_paths(_cfg, new)
    if not changed:
        return {"ok": True, "title": reason, "message": "内容没变化，不用保存",
                "changed": [], "refresh": False}
    sc_config.save(new, CFG_PATH)
    r = apply_config(new) or {}
    try:
        sc_bus.emit("config", {"changed": changed, "restart": r.get("restart") or []})
    except Exception:  # noqa: BLE001
        pass
    log(f"[config] {reason}：{len(changed)} 项已保存并热更新")
    return {"ok": True, "title": reason,
            "message": f"{len(changed)} 项已写入 config.yaml，下一轮判定就按新的来",
            "changed": changed, "refresh": True,
            "config": sc_config.flatten_values(new)}


def _save_paths(patch: dict, reason: str) -> dict:
    """面板上「词库 / 提示词」这类零散编辑的落盘通道。

    /api/config 走的是整份配置；这里只有几个键在变，但必须做同样三件事：
    规范化 → 写 config.yaml（带备份）→ 热更新。少一样就会出现
    「面板上改了、重启就没了」或者「文件改了、引擎还用旧的」。
    """
    new = sc_config.normalize(sc_config.merge_patch(_cfg, patch))
    return _commit_config(new, reason)


# ============================================================ 本地模型：载入 / 接管（2026-12-27）
# 用户要求（第 8 条）：发现已有服务只提示、不自动接管；载入前校验空闲显存并拦截；
# 同一时间只允许一个本地模型服务 / 一个被接管模型（防连点、防拉起多个）。
_MODEL_LOAD_LOCK = threading.Lock()
_MODEL_LOADING = False


def _model_path_match(target: str, cur: str) -> bool:
    """target 是模型文件路径，cur 是服务报出来的模型名/路径：粗略判断是不是同一个模型。"""
    t = os.path.basename(str(target or "")).lower()
    c = str(cur or "").lower()
    if not t or not c:
        return False
    stem = t.split(".")[0]
    return (t in c) or (os.path.basename(c).split(".")[0] == stem) or (len(stem) >= 12 and stem[:12] in c)


def _model_need(model: dict) -> dict:
    """按同一套 estimate_table 估算这个模型要多少显存、全量放不放得下。"""
    try:
        est = sc_models.estimate_table([model], _cfg) or {}
    except Exception as exc:  # noqa: BLE001
        log(f"[model] 显存预估失败（按不校验处理）：{exc}")
        return {}
    row = next((x for x in (est.get("rows") or []) if x.get("path") == model.get("path")), {}) or {}
    return {"need": float(row.get("need_gb") or 0), "level": str(row.get("level") or ""),
            "free": float(est.get("free_gb") or 0), "floor": float(est.get("floor_gb") or 0), "ctx": row.get("ctx")}


def _model_load_action(payload: dict) -> dict:
    """载入某个模型：单实例 / 防连点 / 显存校验 / 替换确认都在这。"""
    global _MODEL_LOADING
    target = str(payload.get("path") or "")
    replace = bool(payload.get("replace"))
    with _MODEL_LOAD_LOCK:
        if _MODEL_LOADING:
            return {"ok": False, "error": "正在载入另一个模型…同一时间只允许一个本地模型服务，请等它载完"}
        _MODEL_LOADING = True
    try:
        return _model_load_inner(target, replace)
    finally:
        _MODEL_LOADING = False


def _model_load_inner(target: str, replace: bool) -> dict:
    mgr = sc_models.manager(_cfg)
    st = mgr.status()
    if st.get("running"):
        cur = str(st.get("model") or "")
        if _model_path_match(target, cur):
            return {"ok": True, "title": "当前模型已载入",
                    "message": f"{cur or '当前模型'} 已在运行（:{st.get('port')}），无需重复载入。",
                    "detail": {"already": True, "port": st.get("port"), "model": cur}, "refresh": True}
        if not replace:
            return {"ok": False,
                    "error": f"已有模型在运行：{cur or '当前模型'}（:{st.get('port')}）。"
                             f"换模型需要先停止当前模型并载入新模型。",
                    "detail": {"need_replace": True, "current": cur, "port": st.get("port")}}
    root = (_cfg.get("local_model") or {}).get("models_root", "")
    ms = sc_models.scan(root)
    model = next((m for m in ms if os.path.normcase(m["path"]) == os.path.normcase(target)), None)
    if model is None:
        return {"ok": False, "error": "找不到这个模型（可能刚被移走或改过名）"}
    # 显存校验：空闲 < 预估占用 + 保留线 → 拦截，不拉起（不强行再起第二个）
    if not st.get("running"):
        nd = _model_need(model)
        if nd and nd.get("need"):
            g = sc_env.gpu() or {}
            free = float(g.get("free_gb") or nd.get("free") or 0)
            floor = float(nd.get("floor") or 0)
            if free + 1e-9 < nd["need"] + floor:
                return {"ok": False,
                        "error": (f"当前空闲显存 {free:.1f}G，不足以载入该模型"
                                  f"（预估 {nd['need']:.1f}G + 保留 {floor:.1f}G）。"
                                  f"可先释放显存 / 停止当前模型，或改走云端。"),
                        "detail": {"vram_short": True, "free": round(free, 1),
                                   "need": nd["need"], "floor": floor,
                                   "hint": "也可以到参数里把「最低空闲显存」调低一点再载入。"}}
    free = float((sc_env.gpu() or {}).get("free_gb") or 8.0)
    r = mgr.start(model, free)
    if r.get("ok"):
        lm = _cfg.get("local_model") or {}
        base = f"http://127.0.0.1:{r['port']}/v1"
        auto = str(lm.get("backend") or "auto") == "auto"
        same = auto or str(lm.get("base") or "").rstrip("/").replace("/v1", "") == base.replace("/v1", "")
        log(f"[model] 已载入 {model['name']} → :{r['port']} ctx {r['ctx']} ngl {r['ngl']}"
            + ("" if same else f"（配置里 base 还是 {lm.get('base')}，要改成 {base}）"))
        lm_now = sc_local.detect(_cfg, force=True)
        tail = "" if lm_now.get("ok") else f"；但试聊失败：{lm_now.get('error') or '未知原因'}"
        sc_bus.emit("local_server", {"ok": bool(lm_now.get("ok")), "port": r["port"], "model": model["name"],
                                     "message": f"{model['name']} 已就绪 → 127.0.0.1:{r['port']}{tail}"})
        return {"ok": True, "title": "已载入",
                "message": f"{model['name']} · 127.0.0.1:{r['port']} · ctx {r['ctx']} · 约 {r['est_vram']}G"
                           + ("" if same else f"　← 记得把「本地模型 → 服务地址」改成 {base}") + tail,
                "detail": {**r, "local": lm_now}, "refresh": True}
    return {"ok": False, "error": r.get("error", "载入失败"), "detail": r}


def _model_adopt_action(payload: dict) -> dict:
    """手动接管检测到的本地服务（不再自动接管）。接管后剩余显存不够其他本地模块时先警告。"""
    run = sc_models.probe_running(_cfg)
    if not run.get("ok"):
        return {"ok": False, "error": "现在没检测到本地已有服务（可能刚关掉）"}
    force = bool(payload.get("force"))
    g = sc_env.gpu() or {}
    free = float(g.get("free_gb") or 0)
    floor = float((_cfg.get("local_model") or {}).get("min_free_vram_gb", 2.5) or 0)
    if (not force) and floor > 0 and free < floor:
        return {"ok": False,
                "error": (f"接管后空闲显存只剩 {free:.1f}G，低于保留线 {floor:g}G——"
                          f"OCR / 器官检测等本地模块可能跑不动。确认仍要接管请再点一次。"),
                "detail": {"warn_vram": True, "free": round(free, 1), "floor": floor}}
    r = sc_models.manager(_cfg).attach(run)
    models = run.get("models") or []
    pick = run.get("model") or ""
    _owned = bool(r.get("owned") or run.get("owned_pid"))
    lm_now = sc_local.detect(_cfg, force=True)
    tail = "" if lm_now.get("ok") else f"；但试聊失败：{lm_now.get('error') or '未知原因'}"
    log(f"[model] 手动接管本地服务 {run.get('base')}（{run.get('backend')}），模型 {pick}，"
        f"{'搬屎自己拉起的进程（停止/关面板时会一起释放）' if _owned else '外部服务（停止搬屎不杀它）'}，"
        f"试聊{'成功' if lm_now.get('ok') else '失败：' + str(lm_now.get('error'))}")
    sc_bus.emit("local_server", {"ok": bool(lm_now.get("ok")), "port": run.get("port"), "model": pick,
                                 "message": f"已接管 {run.get('base')}{tail}"})
    return {"ok": True, "title": "已接管",
            "message": f"已接管 {run.get('base')}（{pick or '未知模型'}）。"
                       + ("这是搬屎自己拉起的进程，停止搬屎 / 关面板时会一并释放。" if _owned
                          else "这是外部服务；停止搬屎只会断开，不会关它。")
                       + tail,
            "detail": {**r, "models": models, "local": lm_now}, "refresh": True}


def panel_action(name: str, payload: dict) -> dict:
    """面板上的按钮都走这里。每个动作都必须快速返回，慢活丢线程。"""
    if name == "stop":
        _request_stop("面板点了「停止搬屎」")
        return {"ok": True, "title": "正在停止",
                "message": "已收到停止指令：正在发的那条会发完，最多等几秒。停止后不再接新内容、不再投放。",
                "detail": {"stopping": True}, "refresh": True}
    if name == "quarantine_list":
        with db() as conn:
            rows = conn.execute(
                "SELECT p.*, r.id AS raw_id, r.content_text AS content_text, "
                "r.image_path AS image_path, r.image_paths AS image_paths, "
                "r.sender_uin AS sender_uin, r.sender_name AS sender_name, "
                "r.source_msg_id AS source_msg_id FROM candidate_pool p "
                "LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                # blocked 也要列出来：被敏感规则直接拦掉的条目只留一条脱敏记录，
                # 以前不进这个列表，用户在隔离区怎么翻都找不到，只能猜「是不是没抓到」。
                "WHERE p.status IN ('quarantined','staged','blocked') "
                "ORDER BY p.id DESC LIMIT 100").fetchall()
        items = []
        for r in rows:
            full = r["content_text"] or ""
            # 2026-12-26：原文按隐私设置没落库时，显示「命中词已打码」的上下文片段
            # （extra.mask_text），用户不用回源群就能判断是不是误判。
            _ex = {}
            try:
                _ex = json.loads(r["extra"] or "{}") or {}
            except Exception:  # noqa: BLE001
                _ex = {}
            _masked_txt = str(_ex.get("mask_text") or "").strip() if isinstance(_ex, dict) else ""
            _is_ph = (not full.strip()) or full.lstrip().startswith("（原文未保存")
            _use_mask = bool(_masked_txt and _is_ph)
            if _use_mask:
                full = _masked_txt
            kind = r["sensitive_kind"] or ""
            role = r["safety_role"] or "unknown"
            paths = _split_json_list(r["image_paths"])
            if not paths and r["image_path"]:
                paths = [r["image_path"]]
            items.append({
                "id": r["id"], "category": r["category"], "score": r["score"],
                "share": r["share"], "reason": r["reason"],
                "created_at": r["created_at"],
                # 折叠态给前 12 字，展开态给全文：只给 12 字等于逼人回源群翻记录
                "excerpt": full[:12] + ("…" if len(full) > 12 else ""),
                "text": full[:2000],
                "masked_text": _use_mask,
                "ocr": (r["ocr_text"] or "")[:400],
                "has_image": bool(paths),
                "images": [{"rid": r["raw_id"], "i": i} for i in range(min(len(paths), 9))],
                "image_count": len(paths),
                # ---- 定位消息源：群 / 发送者 / 消息 ID / 精确时间，缺一就得靠猜 ----
                "group_id": r["source_group"],
                "group_name": _group_name_of(r["source_group"]),
                "sender_name": r["sender_name"] or "",
                "sender_uin": _mask_uin(r["sender_uin"]),
                "msg_id": r["source_msg_id"] or 0,
                "source_group": r["source_group"],
                # 卡上那句「附带内容·色情 → 已隔离」，鼠标悬停看命中哪条理由码
                "badge": sc_safety.badge(kind, role, r["status"], bool(r["fictional"]),
                                         r["block_reason"] or "") if (kind or r["block_reason"]) else "",
                "block_reason": r["block_reason"] or "",
                "block_label": sc_safety.code_label(r["block_reason"] or ""),
                "sensitive_kind": kind, "safety_role": role,
                "fictional": bool(r["fictional"]),
                "status": r["status"],
                # 已拦截的条目没有原文、没有图（记录是在下载图片之前写的），
                # 面板要说清「只能看，不能放行」，否则点放行会像没反应
                "blocked": r["status"] == "blocked",
                "sent": (r["defer_reason"] or "").startswith("已发中转"),
            })
        blocked_n = sum(1 for it in items if it["blocked"])
        return {"ok": True, "items": items, "count": len(items),
                "counts": {"total": len(items), "blocked": blocked_n,
                           "pending_review": len(items) - blocked_n},
                "enforcement": (_cfg.get("sensitive") or {}).get("enforcement", "quarantine")}

    if name == "quarantine_destroy":
        ids = [int(x) for x in (payload.get("ids") or [])][:200]
        if not ids:
            return {"ok": False, "error": "没选中条目"}
        qmarks = ",".join("?" * len(ids))
        removed_files = 0
        with db() as conn:
            rows = conn.execute(
                f"SELECT p.id, r.image_path AS ip, r.image_paths AS ips FROM candidate_pool p "
                f"LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                f"WHERE p.id IN ({qmarks})", tuple(ids)).fetchall()
            for r in rows:
                for pth in [r["ip"]] + _split_json_list(r["ips"]):
                    if pth and os.path.exists(pth):
                        try:
                            if _rm_file(pth):
                                removed_files += 1
                        except OSError:
                            pass
            conn.execute(f"UPDATE candidate_pool SET status='destroyed' WHERE id IN ({qmarks})",
                         tuple(ids))
        log(f"[隔离] 销毁 {len(ids)} 条（删除图片 {removed_files} 个）")
        return {"ok": True, "title": "已销毁", "message": f"{len(ids)} 条已删除，图片 {removed_files} 个",
                "refresh": True}

    if name == "quarantine_stage":
        # 隔离区 → 中转群。判定上不该自动放的（报道体涉未成年）靠这个人工送出去；
        # 送进中转群之后就能用「发到目标群」合并转发，两条出口都留给人。
        return stage_candidates([int(x) for x in (payload.get("ids") or [])][:100],
                                dry=bool(_cfg.get("dry_run")))

    if name == "quarantine_release":
        ids = [int(x) for x in (payload.get("ids") or [])][:50]
        if not ids:
            return {"ok": False, "error": "没选中条目"}
        # to=staging：面板上「发到中转群」直接复用放行这个入口，
        # 免得前端为「勾了就发中转」再传一套参数
        if str(payload.get("to") or "") == "staging":
            return stage_candidates(ids, dry=bool(_cfg.get("dry_run")))
        qmarks = ",".join("?" * len(ids))
        moved = 0
        send_ids: list = []
        news_minor: list = []
        with db() as conn:
            # 一起发过来的「已拦截」条目只能看不能放：拦截发生在下载图片之前，
            # 本地只有一条脱敏记录，放行等于发一条空消息
            blocked_n = int(conn.execute(
                f"SELECT COUNT(*) FROM candidate_pool WHERE id IN ({qmarks}) AND status='blocked'",
                tuple(ids)).fetchone()[0] or 0)
            rows = conn.execute(
                f"SELECT p.id, p.status, p.sensitive_kind, p.safety_role, p.block_reason, "
                f"r.content_text AS ct, p.ocr_text AS ocr FROM candidate_pool p "
                f"LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                f"WHERE p.id IN ({qmarks}) AND p.status IN ('quarantined','staged')", tuple(ids)).fetchall()
            for r in rows:
                code = r["block_reason"] or ""
                # 报道体涉未成年：判定本身没变，打回队列只会被再判一次隔离，白转一圈。
                # 这种条目想出去就明确点「发到中转群」或「发到目标群」。
                if code == "minor" and r["status"] == "quarantined":
                    news_minor.append(int(r["id"]))
                    continue
                if code in sc_safety.CODES:
                    continue          # 行为性硬规则不放行：放行它等于放行「怎么做」
                # 已经在「仅中转」的条目，放行 = 真发目标群；
                # 否则设回 pending 会被调度器再次送进中转，来回打转。
                if r["status"] == "staged":
                    send_ids.append(int(r["id"]))
                    continue
                conn.execute("UPDATE candidate_pool SET status='pending', defer_reason='人工放行' "
                             "WHERE id=?", (r["id"],))
                moved += 1
        sent, errs = 0, []
        # 「仅中转」的条目走 forward_staged：把中转群那几条**原样合并成一张卡**，
        # 而不是重新发一遍再把新的打包。同一批（staging_batch 相同）的多条合成一张。
        if send_ids:
            fr = forward_staged(send_ids, dry=bool(_cfg.get("dry_run")))
            if fr.get("ok"):
                sent = len(send_ids)
                errs.extend(fr.get("errors") or [])
            else:
                errs.append(fr.get("error") or "合并转发失败")
        log(f"[隔离] 人工放行 {len(rows)} 条：{moved} 条回到待投队列，{sent} 条直接发往目标群"
            + (f"；{len(news_minor)} 条报道体涉未成年待定" if news_minor else "")
            + (f"；{blocked_n} 条已拦截跳过" if blocked_n else ""))
        if not rows:
            if blocked_n:
                return {"ok": False, "refresh": True,
                        "error": f"选中的 {blocked_n} 条是「已拦截」：拦截发生在下载图片之前，"
                                 f"本地只留了一条脱敏记录，放行也没有内容可发。"
                                 f"要清理请用「销毁」。"}
            return {"ok": False, "error": "没有可放行的条目", "refresh": True}
        if not sent and not moved:
            if news_minor:
                return {"ok": False, "refresh": True,
                        "error": f"{len(news_minor)} 条是「报道体·涉未成年」：判定不会因为放行而改变，"
                                 f"打回队列只会被再判一次隔离。想发请点「发到中转群」"
                                 f"或「发到目标群」。"}
            return {"ok": False, "error": "；".join(errs) or "没有可放行的条目", "refresh": True}
        return {"ok": True, "title": "已放行",
                "message": (f"{moved} 条回到待投队列" if moved else "")
                           + (f"，{sent} 条已发目标群" if sent else "")
                           + (f"；{len(news_minor)} 条报道体涉未成年没动，"
                              f"要发请用「发到中转群 / 发到目标群」" if news_minor else "")
                           + (f"；{blocked_n} 条已拦截的已跳过" if blocked_n else "")
                           + ("；" + "；".join(errs) if errs else ""),
                "refresh": True}

    if name == "candidate_destroy":
        # 候选队列手动删：面板上条目一多，光靠保留期要等七天，人已经看不下去了
        ids = [int(x) for x in (payload.get("ids") or [])][:300]
        if not ids:
            return {"ok": False, "error": "没选中条目"}
        today = datetime.now().strftime("%Y-%m-%d")
        qmarks = ",".join("?" * len(ids))
        files = 0
        with db() as conn:
            rows = conn.execute(
                f"SELECT p.id, p.status, p.published_at, p.created_at, "
                f"r.image_path AS ip, r.image_paths AS ips FROM candidate_pool p "
                f"LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                f"WHERE p.id IN ({qmarks})", tuple(ids)).fetchall()
            gone, keep_pub = [], 0
            for r in rows:
                # 已投放且是今天的：删了日报就少一条，先留着
                if r["status"] == "published" and (r["published_at"] or r["created_at"] or "")[:10] >= today:
                    keep_pub += 1
                    continue
                gone.append(int(r["id"]))
                for pth in [r["ip"]] + _split_json_list(r["ips"]):
                    if pth and os.path.exists(pth):
                        try:
                            if _rm_file(pth):
                                files += 1
                        except OSError:
                            pass
            if gone:
                for i in range(0, len(gone), 400):
                    chunk = gone[i:i + 400]
                    conn.execute("DELETE FROM candidate_pool WHERE id IN (%s)"
                                 % ",".join("?" * len(chunk)), tuple(chunk))
        if not gone:
            return {"ok": False, "title": "没删",
                    "error": f"选中的 {keep_pub} 条都是今天已投放的，删了日报就少一条。明天起再删。",
                    "refresh": True}
        log(f"[候选] 手动删除 {len(gone)} 条（图片 {files} 张）"
            + (f"；{keep_pub} 条今天已投放的保留" if keep_pub else ""))
        return {"ok": True, "title": "已删除",
                "message": f"{len(gone)} 条已删除，图片 {files} 张"
                           + (f"；{keep_pub} 条今天已投放的留着算日报" if keep_pub else ""),
                "refresh": True}

    if name == "regate_pool":
        # 手动重判：改了门槛、或者不信自动那一跑，点一下把池子按现值重新过一遍。
        r = regate_pool()
        log(f"[重判] 查 {r['checked']} 条低分，捞回 {r['revived']} 条"
            + (f"，{r['closed']} 条因分类关闭未动" if r["closed"] else "")
            + (f"，{sum(r['stuck'].values())} 条被分类门槛压着" if r["stuck"] else ""))
        # 「一条都没捞回」最容易让人以为按钮坏了。把原因拆开写：分类关着 / 分类门槛更严。
        why = []
        if r["closed"]:
            why.append(f"{r['closed']} 条在关闭的分类里")
        if r["stuck"]:
            who = "、".join(f"{c}（{n} 条）" for c, n in
                            sorted(r["stuck"].items(), key=lambda kv: -kv[1])[:4])
            why.append(f"{sum(r['stuck'].values())} 条被分类自己的门槛压着：{who}。"
                       f"它们的门槛比及格线 {r['base']:g} 更严，"
                       f"要去「分类」里把那条门槛降到 {r['base']:g} 才会被捞回")
        if not r["revived"]:
            return {"ok": True, "title": "重判完成",
                    "message": f"查了 {r['checked']} 条低分记录，按当前门槛没有能捞回来的"
                               + ("；" + "；".join(why) if why else "") + "。",
                    "refresh": True}
        return {"ok": True, "title": "已重判",
                "message": f"{r['revived']} 条回到待投（共查 {r['checked']} 条）"
                           + (f"；{r['closed']} 条分类关着，先不动" if r["closed"] else "")
                           + (f"；另有 {sum(r['stuck'].values())} 条被分类门槛压着" if r["stuck"] else ""),
                "refresh": True}

    if name == "cleanup_now":
        # 真删可能涉及几百条和一堆图，别卡住面板请求
        import threading as _th

        def _run():
            try:
                r = cleanup()
                sc_bus.emit("cleanup", r)
                sc_bus.emit_log(f"[clean] 手动清理完成：候选 -{r['candidates']}、"
                                f"原始 -{r['raw']}、图片 -{r['files']}")
            except Exception as exc:  # noqa: BLE001
                sc_bus.emit_log(f"[clean] 手动清理失败：{exc}")

        _th.Thread(target=_run, daemon=True).start()
        return {"ok": True, "title": "正在清理",
                "message": f"候选超过 {int(_cfg.get('candidate_retention_days') or 30)} 天、"
                           f"原始超过 {int(_cfg.get('retention_days') or 90)} 天的会删掉，图片一起删。"
                           f"结果看日志。",
                "refresh": True}

    if name == "env_refresh":
        root = (_cfg.get("local_model") or {}).get("models_root", "")
        ms = sc_models.scan(root)
        env = sc_panel.env_payload(_cfg, ms, force=True)
        return {"ok": True, "title": "本机体检完成",
                "message": "；".join((env.get("advice") or [])[:2]) or "探测完成",
                "detail": env, "refresh": True}

    if name == "model_scan":
        root = (_cfg.get("local_model") or {}).get("models_root", "")
        ms = sc_models.scan(root)
        ov = str((_cfg.get("local_model") or {}).get("override_file") or "")
        if ov and os.path.exists(ov):
            ms = sc_models.merge_override(ms, sc_models.load_override(ov))
        est = sc_models.estimate_table(ms, _cfg)
        # 预估占用直接挂在模型上，面板不用自己再算一遍（算的地方一多就会漂）
        by_path = {r["path"]: r for r in est.get("rows") or []}
        for m in ms:
            e = by_path.get(m.get("path")) or {}
            m["est_vram"] = e.get("need_gb")
            m["est_level"] = e.get("level")
            m["est_ctx"] = e.get("ctx")
        return {"ok": True, "title": f"扫描到 {len(ms)} 个模型",
                "message": f"目录 {root}", "models": ms, "estimate": est, "refresh": True}

    if name == "model_load":
        return _model_load_action(payload)

    if name == "model_adopt":
        return _model_adopt_action(payload)

    if name == "model_ignore":
        info = sc_models.probe_running(_cfg)
        if info.get("ok"):
            sc_models.ignore_running(_cfg, info)
            log(f"[model] 已忽略检测到的本地服务 {info.get('base')}（{info.get('model') or '未知模型'}）")
            return {"ok": True, "title": "已忽略", "message": "不再提示这个服务；想用时在「本地模型」页点「载入」拉起自己的模型。",
                    "refresh": True}
        return {"ok": True, "title": "没有需要忽略的服务", "message": "", "refresh": True}

    if name in ("model_unload", "model_unadopt", "model_release"):
        # 2026-12-27 用户要求：无论「已接管」还是「检测到服务但未接管」，都要有一个
        # 明确能停掉本地模型、把显存还回去的按钮（「释放模型」）。
        # 规则：搬屎自己拉起的 llama-server（含上次遗留、经 pid 文件/端口日志认领的）→ 杀掉并释放显存；
        # 外部起的服务（LM Studio / Ollama / 手动）→ 只断开，不杀别人进程，提示去对应软件停。
        mgr = sc_models.manager(_cfg)
        st = mgr.status()
        _was_external = bool(st.get("external"))
        _had = bool(st.get("running") or st.get("pid"))
        mgr.stop()
        # 没握住进程时也要兜底：按 pid 文件 + 端口日志认领自家遗留 llama-server 再收尸
        _stale = 0
        try:
            _stale = int(sc_models.cleanup_stale() or 0)
        except Exception:  # noqa: BLE001
            _stale = 0
        lm_now = sc_local.detach()
        if _was_external and not _stale:
            log("[model] 已取消接管（外部服务还在，模型文件没动）")
            sc_bus.emit("local_server", {"ok": False, "message": "已取消接管"})
            return {"ok": True, "title": "已取消接管",
                    "message": f"搬屎这边已经不再使用 {st.get('base')}，判分改走规则初判。"
                               f"它本身是外部启动的服务（LM Studio / 手动起的），进程还占着显存——"
                               f"要真释放，去对应软件里 Stop Server / 关掉它；模型文件没有删。"
                               f"想重新用：点「载入」或「重新体检」。",
                    "detail": {"freed": False, "external": True}, "refresh": True}
        if _had or _stale:
            log(f"[model] 已释放本地模型（停止搬屎拉起的 llama-server{' #' + str(_stale) if _stale else ''}，显存释放）")
            sc_bus.emit("local_server", {"ok": False, "message": "已释放本地模型，显存已释放"})
            return {"ok": True, "title": "已释放模型",
                    "message": "已停止由搬屎拉起的本地服务并释放显存。模型文件没有删，想重新用点「载入」或「接管」即可。",
                    "detail": {"freed": True, "external": False, "pid": _stale or st.get("pid") or 0},
                    "refresh": True}
        # 一个都没停：看看是不是外部服务还占着（搬屎不杀，只断开）
        _pr = {}
        try:
            _pr = sc_models.probe_running(_cfg) or {}
        except Exception:  # noqa: BLE001
            _pr = {}
        if _pr.get("ok"):
            log(f"[model] 释放模型：检测到仍在运行的服务 {_pr.get('base')}，但不是搬屎拉起的（不杀），已断开")
            sc_bus.emit("local_server", {"ok": False, "message": "已断开本地模型"})
            return {"ok": True, "title": "已断开本地模型",
                    "message": f"搬屎这边已经不再使用本地模型。不过 {_pr.get('base')} 上还有一个服务在跑"
                               f"（不是搬屎拉起的，搬屎不会杀它）；要释放显存请到对应软件里停止它"
                               f"（LM Studio：Stop Server；Ollama：退出 / ollama stop）或手动关掉那个进程。"
                               f"模型文件没有删。",
                    "detail": {"freed": False, "external": True}, "refresh": True}
        log("[model] 释放模型：当前没有在运行的本地服务")
        sc_bus.emit("local_server", {"ok": False, "message": "没有本地服务在运行"})
        return {"ok": True, "title": "没有可释放的模型",
                "message": "当前没有在运行的本地服务（已处于未接管状态），不需要释放。",
                "detail": {"freed": False, "external": False}, "refresh": True}

    if name == "guard_check":
        # 手动跑一次：不等到超线，也能看清现在离保留线还有多远。
        r = sc_guard.check(_cfg, force=True)
        s = r.get("sample") or {}
        head = ("已卸载：" + "、".join(r.get("done") or [])) if r.get("fired") else "没到保留线"
        msg = (f"可用内存 {s.get('mem_free_mb')}MB / 共 {s.get('mem_total_mb')}MB"
               f"（保留线 {s.get('mem_floor_mb')}MB）\n"
               f"空闲显存 {s.get('vram_free_mb')}MB（保留线 {s.get('vram_floor_mb')}MB）\n"
               f"本进程 {s.get('rss_mb')}MB\n{head}")
        if r.get("fired"):
            log(f"[guard] 手动检查触发卸载：{r.get('reason')} → {'、'.join(r.get('done') or [])}")
        return {"ok": True, "title": "资源检查", "message": msg,
                "detail": r, "refresh": True}

    if name in ("search_api_probe", "vlm_probe_one"):
        # 2026-12-27：每条 API 行一个连通性测试按钮（测当前填写值，没保存也能测）。
        line = str((payload or {}).get("line") or "").strip()
        if not line:
            return {"ok": False, "error": "这一行还是空的，先填接口地址"}
        try:
            if name == "search_api_probe":
                import sc_linkfetch as _lf
                _apis = _lf.parse_search_apis([line])
                if not _apis:
                    return {"ok": False, "error": "接口地址为空或不是 http(s) 开头"}
                _api = _apis[0]
                r = _lf.probe_search_api(_api, query=str((payload or {}).get("query") or "人工智能"),
                                         timeout=12.0)
                _nm = str(r.get("name") or _api.get("name") or "搜索 API")
                if r.get("ok"):
                    _msg = f"{_nm} 连通正常（{r.get('ms')}ms，返回 {r.get('count')} 条）"
                    log(f"[search] 连通性测试 {_nm}：OK {r.get('ms')}ms，{r.get('count')} 条")
                else:
                    _msg = f"{_nm} 不通（{r.get('ms')}ms）：{r.get('error') or '未知错误'}"
                    log(f"[search] 连通性测试 {_nm}：FAIL {r.get('error')}")
                return {"ok": bool(r.get("ok")), "title": "连通性测试", "message": _msg, "detail": r}
            # 视觉语言 API 池单行测试
            import sc_vlmapi as _va
            _items = _va.parse({"vlm_api": {"items": [line]}})
            if not _items:
                return {"ok": False, "error": "这一行格式不对（需要：名称 | 地址 | 模型 | key）"}
            r = _va.probe_one(_items[0], _cfg)
            _nm = str(r.get("name") or "API")
            if r.get("ok"):
                _msg = f"{_nm} 连通正常（{r.get('ms')}ms，{r.get('model') or '自动'}）"
                log(f"[vlmapi] 单行连通性测试 {_nm}：OK {r.get('ms')}ms")
            else:
                _msg = f"{_nm} 不通（{r.get('ms')}ms）：{r.get('error') or '未知错误'}"
                log(f"[vlmapi] 单行连通性测试 {_nm}：FAIL {r.get('error')}")
            return {"ok": bool(r.get("ok")), "title": "连通性测试", "message": _msg, "detail": r}
        except Exception as exc:  # noqa: BLE001
            log(f"[{name}] 连通性测试异常：{type(exc).__name__}: {str(exc)[:100]}")
            return {"ok": False, "error": f"测试异常：{type(exc).__name__}: {str(exc)[:100]}"}

    if name == "vlm_probe":
        # 面板上点「探活」：强制重打一遍，不用缓存的 60 秒结果。
        r = sc_vlmapi.probe_all(_cfg, force=True)
        rows = r.get("rows") or []
        if not rows:
            return {"ok": True, "title": "没有可探的 API",
                    "message": r.get("why") or "先在参数页填一行「名称 | 地址 | 模型 | key」",
                    "refresh": True}
        good = [x for x in rows if x.get("ok")]
        bad = [x for x in rows if not x.get("ok")]
        lines = [f"✓ {x['name']}（{x['ms']}ms，{x['model']}）" for x in good]
        lines += [f"✗ {x['name']}：{x['error']}" for x in bad]
        log(f"[vlmapi] 手动探活：{len(good)}/{len(rows)} 可用")
        return {"ok": True, "title": f"探活完成：{len(good)}/{len(rows)} 可用",
                "message": "\n".join(lines), "detail": r, "refresh": True}

    if name == "vision_selftest":
        # 鉴图自检：把「环境能不能起子进程」「worker 为什么秒退」一次问清（2026-12-14）
        r = sc_vision.selftest()
        wk = r.get("worker") or {}
        log(f"[vt] 自检：control={r.get('control', {}).get('ok')} "
            f"worker_rc={wk.get('rc')} alive={wk.get('alive')} "
            f"err_new={wk.get('err_new_bytes')}")
        return {"ok": bool(wk.get("alive")), "title": "鉴图自检",
                "message": str(r.get("hint") or ""), "detail": r, "refresh": True}

    if name == "vision_release":
        r = sc_vision.release_all()
        try:
            sc_anime.release()
        except Exception:  # noqa: BLE001
            pass
        log(f"[vt] 手动释放鉴图模型：{'、'.join(r.get('released') or []) or '本来就没载入'}")
        return {"ok": True, "title": "已释放鉴图模型",
                "message": ("释放了 " + "、".join(r.get("released") or [])) if r.get("released")
                           else "本来就没有载入，显存没变化",
                "refresh": True}

    if name == "model_status":
        return {"ok": True, "status": sc_models.manager(_cfg).status()}

    if name == "model_log":
        p = str(sc_models.manager(_cfg).status().get("log") or "")
        if not p or not os.path.exists(p):
            return {"ok": False, "error": "还没有日志（模型没通过面板起过）"}
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-60:]
        return {"ok": True, "title": "模型日志（末 60 行）", "message": p,
                "detail": {"path": p, "lines": [ln.rstrip() for ln in lines]}}

    if name == "lex_test":
        kind = str(payload.get("kind") or "ad")
        text = str(payload.get("text") or "")
        r = sc_lex.test(kind, text, _cfg)
        return {"ok": bool(r.get("ok")), "title": f"{r['label']}测试",
                "message": ("命中 " + "、".join(r.get("hits") or [])) if r.get("hits")
                           else (r.get("error") or "没有命中"),
                "detail": r, "refresh": False}

    # ---- 词库：面板上逐词增删改 / 整表恢复默认 -------------------------
    # 只改 config.yaml 里的追加与停用清单，不动代码里的内置表——
    # 这样「恢复默认」永远回得去，版本升级带来的新词也不会被冻结。
    if name in ("lex_save", "lex_reset"):
        kind = str(payload.get("kind") or "")
        if kind not in sc_lex.KINDS:
            return {"ok": False, "error": f"没有这张词表：{kind}"}
        if kind == "sensitive":
            return {"ok": False, "error": "敏感词表不开放编辑：它只认内置表，"
                                          "写进 config.yaml 会让分发和截图变成事故"}
        patch = {
            f"lex.{kind}_words": [],
            f"lex.{kind}_drop": [],
            f"lex.{kind}_no_builtin": False,
            f"lex.{kind}_extra": "",
        } if name == "lex_reset" else None
        if patch is None:
            p = sc_lex.plan(kind, payload.get("words") or [], _cfg)
            patch = {f"lex.{kind}_words": p["custom"],
                     f"lex.{kind}_drop": p["drop"],
                     f"lex.{kind}_no_builtin": False}
            if "extra" in payload:
                patch[f"lex.{kind}_extra"] = str(payload.get("extra") or "")
        r = _save_paths(patch, ("词库·" + sc_lex.label(kind))
                        + ("·恢复默认" if name == "lex_reset" else ""))
        r["detail"] = {"kind": kind, "status": sc_lex.status(_cfg).get(kind, {})}
        return r

    # ---- 必拦规则：面板上逐词增删、逐条开关 ---------------------------
    # 和词库一样只改 config.yaml 里的「追加 / 停用 / 关掉哪条」三份清单，
    # 内置规则不动，所以「恢复默认」永远回得去。
    if name == "hard_save":
        code = str(payload.get("code") or "")
        on = bool(payload.get("on", True))
        try:
            patch = sc_safety.plan_hard(code, payload.get("words") or [], on, _cfg)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        r = _save_paths({f"sensitive.{k}": v for k, v in patch.items()},
                        "必拦规则·" + sc_safety.code_label(code))
        r["detail"] = {"rules": sc_safety.rules_view(_cfg)}
        return r

    if name == "hard_vlm_review":
        on = bool(payload.get("on"))
        r = _save_paths({"sensitive.rule_vlm_review": on},
                        "必拦规则·本地VLM复核（开/关）：" + ("开（命中后先复核语境）" if on else "关（直接按规则处置，纯规则 0 Token）"))
        r["detail"] = {"rules": sc_safety.rules_view(_cfg),
                       "vlm_review": sc_safety.rule_vlm_review(_cfg)}
        return r

    if name == "hard_reset":
        r = _save_paths({"sensitive.hard_rule_off": [],
                         "sensitive.hard_words_extra": [],
                         "sensitive.hard_words_drop": [],
                         "sensitive.rule_vlm_review": False},
                        "必拦规则·全部恢复默认")
        r["detail"] = {"rules": sc_safety.rules_view(_cfg)}
        return r

    if name == "prompt_save":
        text = str(payload.get("text") or "")
        if len(text) > 4000:
            return {"ok": False, "error": f"太长了（{len(text)} 字）。补充规则写 4000 字以内，"
                                          "太长的提示词会把模型的注意力摊薄，反而判不准"}
        r = _save_paths({"llm.system_prompt": text}, "补充提示词")
        # 「必须归类为色情」+ 色情分类关着 = 模型被要求填一个不存在的名字。
        # 不拦（这是用户的写法自由），但必须说破，否则这条规则一直在帮倒忙。
        dead = _closed_cats_mentioned(text)
        if dead and r.get("ok", True):
            r["message"] = (r.get("message") or "") + \
                "｜提醒：规则里点了「" + "、".join(dead) + "」，但这个分类当前是关的，" \
                "模型看到的候选里没有它——它会写进 sensitive_kind，或者造个名字被改成 见闻。" \
                "要么把分类打开，要么把规则改成「归到最贴近的分类，用 sensitive_kind 标出来」。"
        return r

    if name == "prompt_reset":
        return _save_paths({"llm.system_prompt": ""}, "提示词恢复默认")

    if name == "prompt_preview":
        # 分段返回：内置 / 你追加的 / 收尾。前端按段渲染，只有中间那段高亮——
        # 以前是「从『你追加的规则』一直标到结尾」，把收尾指令也圈进去了。
        parts = build_prompt_parts()
        v = validate_prompt_template(prompt_template_raw())
        return {"ok": True, "title": "系统提示词预览",
                "message": f"现在 {len(parts['text'])} 字"
                           f"（内置 {len(parts['builtin'])} + 你写的 {len(parts['extra'])}）",
                "detail": {"text": parts["text"], "segments": parts["segments"],
                           "has_custom": parts["has_custom"],
                           "using_default": parts["using_default"],
                           "broken": bool(v["errors"]),
                           "errors": v["errors"], "warnings": v["warnings"]},
                "refresh": False}

    if name == "prompt_check":
        # 只检查不保存：改内置模板前先按一下，比存完发现模型不吐 JSON 再回滚便宜。
        # 传进来的是「编辑稿」（三段正文已摊开），先拆回模板再校验。
        try:
            tpl, _b, _c = split_prompt_edit(str(payload.get("text") or ""))
        except ValueError as exc:
            return {"ok": False, "title": "格式不对", "error": str(exc), "refresh": False}
        v = validate_prompt_template(tpl)
        # 敏感分类口径放宽也在这里先查出来：点「校验」就该看到，不用等到保存被拦。
        relax_errs = check_sensitive_rule_relaxation(_c.get("rule"))
        if relax_errs and not v["errors"]:
            v["errors"] = list(relax_errs)
        elif relax_errs:
            v["errors"] = list(v["errors"]) + list(relax_errs)
        if v["errors"]:
            return {"ok": False, "title": "模板不能保存",
                    "error": "；".join(v["errors"]), "detail": v, "refresh": False}
        return {"ok": True, "title": "模板检查通过",
                "message": ("格式契约和占位符都在，可以保存"
                            + ("；另有提醒：" + "；".join(v["warnings"]) if v["warnings"] else "")),
                "detail": v, "refresh": False}

    if name == "prompt_save_builtin":
        text = str(payload.get("text") or "")
        try:
            tpl, blocks, cat_patch = split_prompt_edit(text)
        except ValueError as exc:
            return {"ok": False, "title": "没保存", "error": str(exc)}
        v = validate_prompt_template(tpl)
        if v["errors"]:
            return {"ok": False, "title": "没保存",
                    "error": "；".join(v["errors"]), "detail": v}
        if len(tpl) > 8000:
            return {"ok": False, "error": f"太长了（{len(tpl)} 字），8000 字以内"}
        # 三段正文：只有真的跟「当前生效值」不一样才写回。
        # 原样保存不该把内置默认文案抄进 config.yaml——抄进去以后内置更新就跟不上了。
        try:
            ctx = _prompt_ctx(prompt_categories(has_images=True), "", True)
        except Exception:  # noqa: BLE001
            ctx = {}
        patches = {"llm.system_prompt_builtin": tpl.strip()}
        touched = []
        for var, path, label in EDIT_BLOCKS:
            if path not in blocks:
                continue
            cur = str(ctx.get(var) or "").strip()
            val = blocks[path]
            # 三种「没改」都不写：
            #  · 跟当前生效值一样；
            #  · 这段当前本来就不注入（比如查真假开关关着），而他停在默认文案上——
            #    这时候写进配置等于把内置文案抄死，以后内置更新跟不上。
            if val == cur:
                continue
            if not cur and val == str(_EDIT_DEFAULT_BODY.get(var) or "").strip():
                continue
            patches[path] = val
            touched.append(label)
        # 分类含义 / 判定口径：这两段是从每个分类的 desc / rule 拼出来的，
        # 在编辑框里改了就按分类写回去——左栏「分类规则」的 ✎ 里看到的就是同一份。
        # 注意：categories.<名字>.desc 不是 schema 字段，merge_patch 会直接丢掉，
        # 所以这里改成先合并 schema 键、再直接改 categories 字典，最后一起归一化。
        new = sc_config.normalize(sc_config.merge_patch(_cfg, patches))
        need_cat = bool(cat_patch.get("desc") or cat_patch.get("rule"))
        # 敏感分类口径只能加严不能放宽：改了色情/暴力/血腥/政治的封顶分数（上调或删除）
        # 直接拦下，不让保存。想放宽只能走「补充规则」追加，那里优先级更高、责任也在用户。
        relax_errs = check_sensitive_rule_relaxation(cat_patch.get("rule"))
        if relax_errs:
            return {"ok": False, "title": "没保存：敏感分类口径不能放宽",
                    "error": "；".join(relax_errs), "detail": {"errors": relax_errs},
                    "refresh": False}
        for name, val in (cat_patch.get("desc") or {}).items():
            new.setdefault("categories", {}).setdefault(name, {})["desc"] = val
            touched.append(name + "·含义")
        for name, val in (cat_patch.get("rule") or {}).items():
            new.setdefault("categories", {}).setdefault(name, {})["rule"] = val
            touched.append(name + "·口径")
        if need_cat:
            # 再归一化一次：长度上限（含义 120 / 口径 400）、老分类名都在这层兜
            new = sc_config.normalize(new)
        msg = "内置提示词" + ("恢复默认" if not tpl.strip() else "（高级）")
        if touched:
            head = "、".join(touched[:8]) + ("等" if len(touched) > 8 else "")
            msg += "｜改动写入：" + head
        r = _commit_config(new, msg)
        # 存完把「按新配置展开的那一版」发回前端：用户能当场看见口径已经落到分类里，
        # 不用刷新页面猜自己改没改成功。
        try:
            editor = build_prompt_edit()
            cats_now = _cfg.get("categories") or {}
        except Exception:  # noqa: BLE001
            editor, cats_now = "", {}
        r["detail"] = {"default": build_prompt_edit(use_default_blocks=True),
                       "template": tpl.strip(),
                       "editor": editor,
                       "categories": cats_now,
                       "using_default": not tpl.strip()}
        if v["warnings"]:
            r["message"] = (r.get("message") or "") + "；提醒：" + "；".join(v["warnings"])
        return r

    if name == "prompt_block_save":
        # 两个自动段落（{beauty_block} / {screenshot_block}）的正文。
        # 以前它们只写在 _prompt_ctx 里：面板上看不见、改不了，想调一句措辞只能改代码。
        which = str(payload.get("which") or "")
        text = str(payload.get("text") or "").strip()
        target = {"beauty": ("llm.prompt_beauty_block", "美图判定段"),
                  "screenshot": ("llm.prompt_screenshot_block", "影视截图判定段")}.get(which)
        if not target:
            return {"ok": False, "error": f"不认识的段落：{which}"}
        if len(text) > 2000:
            return {"ok": False,
                    "error": f"太长了（{len(text)} 字）。这段是往提示词里插的，2000 字以内；"
                             "写太长模型会抓不住重点，反而判得更差"}
        r = _save_paths({target[0]: text},
                        target[1] + ("恢复默认" if not text else "（自定义）"))
        if r.get("ok") is False:
            return r
        r["message"] = (r.get("message") or "") + (
            "｜已恢复内置文案，将来内置更新会自动跟随" if not text
            else f"｜{len(text)} 字，下一轮云端判定生效")
        return r

    if name == "ws_probe":
        r = probe_ws_token(cfg=_cfg)
        tok = r.get("token") or ""
        if tok:
            msg = (f"在 {r['matched']} 找到 token（{len(tok)} 位，端口"
                   f"{'对得上' if r['port_ok'] else '对不上'}）")
        else:
            msg = r.get("reason") or "没找到"
        return {"ok": bool(tok), "title": "协议端 token 探测", "message": msg,
                "detail": {"ws_url": r["ws_url"], "want_port": r["want_port"],
                           "searched": r["searched"], "profiles": r["profiles"],
                           "matched": r["matched"], "port_ok": r["port_ok"],
                           "token_len": len(tok), "reason": r["reason"]},
                "refresh": False}

    if name == "test_safety":
        path = str(payload.get("path") or "")
        if not path:
            # 没指定就拿最近的一张：面板上只点一下就能知道这套预筛到底有没有效果
            with db() as conn:
                row = conn.execute(
                    "SELECT image_path FROM raw_messages WHERE image_path != '' "
                    "ORDER BY id DESC LIMIT 1").fetchone()
            path = (row["image_path"] if row else "") or ""
        if not path or not os.path.exists(path):
            return {"ok": False, "error": "找不到可测的图片（先搬一条带图的，或指定路径）"}
        r = sc_local.safety_screen(path, _cfg)
        if r.get("skipped"):
            return {"ok": False, "error": r.get("error") or "安全预筛没跑起来",
                    "detail": r,
                    "title": "预筛被跳过",
                    "message": "没指派「安全预筛」的多模态模型，或本地模型没在跑。不影响搬运。"}
        hits = r.get("hits") or []
        return {"ok": True,
                "title": f"安全预筛：{'命中 ' + '、'.join(hits) if hits else '干净'}",
                "message": f"风险 {r.get('risk')} · {r.get('why') or '无说明'} · "
                           f"{r.get('model')} · {r.get('ms')}ms",
                "detail": {"path": path, **r}, "refresh": False}

    if name == "test_local":
        r = sc_local.self_test(_cfg)
        st = r.get("status") or {}
        return {"ok": True, "title": f"本地打分：{r.get('share')} 分",
                "message": f"{r.get('engine')} · 新{r.get('freshness')}/增{r.get('info')}/乐{r.get('delight')} · {r.get('total_ms')}ms",
                "summary": (r.get("comment") or "") + "｜" + "、".join(r.get("keywords") or []),
                "detail": {"status": st, "keywords": r.get("keywords"),
                           "latency": st.get("latency_ms")}}
    if name == "test_ocr":
        r = sc_ocr.self_test()
        msg = (f"{r.get('engine')} · {r.get('chars')} 字 · {r.get('quality')} 分 · {r.get('ms')}ms"
               if r.get("ok") else (r.get("error") or "未识别到文字"))
        kw = "、".join(r.get("keywords") or []) or (r.get("text") or "")[:40]
        return {"ok": bool(r.get("ok")), "title": "OCR 自检", "message": msg, "summary": kw,
                "detail": {"path": r.get("path"), "keywords": r.get("keywords")}}
    if name == "test_llm":
        api = sc_vlmapi.primary(_cfg)
        if not api:
            return {"ok": False, "error": "API 池没启用或没填行（面板「视觉语言 API 池」），当前是纯本地模式"}
        if not api.get("model"):
            return {"ok": False, "error": f"池中第一家（{api.get('name') or api['base']}）没写模型名，先点「探活」让它自动补"}
        key = api["key"]
        t0 = time.time()
        try:
            _pl = {"model": api["model"],
                   "messages": [{"role": "user", "content": "只回复两个字：在的"}],
                   "max_tokens": 24, "temperature": 0,
                   **({"thinking": {"type": "disabled"}} if _cfg.get("disable_thinking", True) else {})}
            resp = requests.post(
                f"{api['base']}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=_pl, timeout=25)
            # 「始终思考」模型（智谱 code 1210）：关思考被拒 → 自动降级低思考档再试
            if resp.status_code == 400 and _is_think_disabled_reject(resp.status_code, resp.text):
                _mark_always_think(api.get("base") or "", api.get("model") or "")
                _pl.pop("thinking", None)
                _pl["reasoning_effort"] = "low"
                resp = requests.post(
                    f"{api['base']}/chat/completions",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json=_pl, timeout=25)
            ms = int((time.time() - t0) * 1000)
            if resp.status_code != 200:
                _SESSION["api_ok"] = False
                _SESSION["api_error"] = f"HTTP {resp.status_code}"
                return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:160]}"}
            data = resp.json()
            usage = data.get("usage") or {}
            record_usage(usage)
            _SESSION["api_ok"] = True
            _SESSION["api_error"] = ""
            text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
            return {"ok": True, "title": "云端连接正常",
                    "message": f"{api['model']} · {ms}ms · 回复「{text.strip()[:12]}」",
                    "summary": f"prompt {usage.get('prompt_tokens', 0)} / completion {usage.get('completion_tokens', 0)}"}
        except Exception as exc:  # noqa: BLE001
            _SESSION["api_ok"] = False
            _SESSION["api_error"] = str(exc)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if name == "test_ws":
        try:
            if not OB or not OB.alive:
                return {"ok": False, "error": "协议端未连接（检查 SnowLuma 是否在跑、端口/令牌是否对）"}
            info = OB.call("get_login_info", {}, timeout=8) or {}
            nick = info.get("nickname") or info.get("user_id") or "未知"
            return {"ok": True, "title": "协议端在线", "message": f"已登录：{nick}",
                    "summary": f"源群 {len(_cfg.get('source_groups') or [])} 个 · 目标 {len(_cfg.get('targets') or [])} 个"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if name == "release_candidate":
        ids = [int(x) for x in (payload.get("ids") or [])][:20]
        if not ids:
            return {"ok": False, "error": "没选中条目"}
        ok, msgs, errs = 0, [], []
        for cid in ids:
            r = release_candidate(cid, dry=bool(_cfg.get("dry_run")))
            if r.get("ok"):
                ok += 1
                msgs.append(r.get("message") or f"#{cid} 已放行")
            else:
                errs.append(f"#{cid}：{r.get('error')}")
        if not ok:
            return {"ok": False, "error": "；".join(errs) or "发送失败", "refresh": True}
        return {"ok": True, "title": f"已放行 {ok} 条",
                "message": "；".join(msgs + errs)[:300], "refresh": True}
    if name == "quarantine_send":
        # 隔离区/中转里的「发到目标群」。一条命令里按状态分流：
        # 已在中转的走 forward_staged（拿群里那几条合并成一张卡，不重发）；
        # 还隔离着的走 release_candidate（本地内容现发）。
        # 以前前端先调 staged_forward、失败再调 release_candidate——只要选中的
        # 有一条是 staged，前者就返回成功，隔离的那几条被静默漏掉。
        ids = [int(x) for x in (payload.get("ids") or [])][:200]
        if not ids:
            return {"ok": False, "error": "没选中条目"}
        qmarks = ",".join("?" * len(ids))
        with db() as conn:
            rows = conn.execute(f"SELECT id, status FROM candidate_pool WHERE id IN ({qmarks})",
                                tuple(ids)).fetchall()
        staged_ids = [int(r["id"]) for r in rows if r["status"] == "staged"]
        other_ids = [int(r["id"]) for r in rows
                     if r["status"] in ("quarantined", "pending", "rejected_low")]
        ok_n, msgs, errs = 0, [], []
        # 第 14 条：审核群 /直发 12 1,3 → 只发选中的目标（only 是 'kind:ID' 列表）；不传 = 全部
        _only = payload.get("only")
        only = ([str(x) for x in _only]
                if isinstance(_only, (list, tuple, set)) and _only else None)
        if staged_ids:
            r = forward_staged(staged_ids, dry=bool(_cfg.get("dry_run")), only=only)
            if r.get("ok"):
                ok_n += len(staged_ids)
                msgs.append(r.get("message") or f"{len(staged_ids)} 条已合并转发")
            else:
                errs.append(r.get("error") or "合并转发失败")
        for cid in other_ids:
            r = release_candidate(cid, dry=bool(_cfg.get("dry_run")), only=only)
            if r.get("ok"):
                ok_n += 1
                msgs.append(r.get("message") or f"#{cid} 已发")
            else:
                errs.append(f"#{cid}：{r.get('error')}")
        if not ok_n:
            return {"ok": False, "error": "；".join(errs) or "没有可发的条目", "refresh": True}
        return {"ok": True, "title": f"已发到目标群 {ok_n} 条",
                "message": "；".join(msgs + errs)[:300], "refresh": True}

    if name == "staged_forward":
        # 把中转群里已有的那几条**原样合并成一张卡**发出去，不重发一遍。
        ids = [int(x) for x in (payload.get("ids") or [])][:200]
        if not ids:
            return {"ok": False, "error": "没选中条目"}
        r = forward_staged(ids, dry=bool(_cfg.get("dry_run")))
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "合并转发失败", "refresh": True}
        return {"ok": True, "title": r.get("title") or "已发到目标群",
                "message": r.get("message") or "", "refresh": True}
    if name == "staged_list_ids":
        # 面板上「中转群还有 N 条」那个按钮：一次把全部待确认的都取出来
        with db() as conn:
            rows = conn.execute("SELECT id FROM candidate_pool WHERE status='staged' "
                                "ORDER BY id ASC LIMIT 200").fetchall()
        return {"ok": True, "ids": [int(x["id"]) for x in rows], "refresh": False}
    if name == "backfill_now":
        # 面板上的「补采历史」：不改配置就能立刻回头翻一遍源群。
        # 走强制模式（忽略水位线），所以点一次就是「按当前时间窗全部重翻」——
        # 重复内容由 seen_messages 的正文 hash 兜住，不会重复进候选池。
        if not OB or not OB.alive:
            return {"ok": False, "error": "协议端未连接，补采要先连上（看顶栏「连接」那行）"}
        if not (_cfg.get("source_groups") or []):
            return {"ok": False, "error": "源群还没填（连接与群号 → 源群）"}
        threading.Thread(target=backfill_sources, kwargs={"force": True, "reason": "手动"},
                         name="backfill", daemon=True).start()
        hours = int((_cfg.get("backfill") or {}).get("hours", 12) or 12)
        return {"ok": True, "title": "开始补采",
                "message": f"正在回翻各源群最近 {hours} 小时的历史，进度和结果看日志（数据与日志 → 打开日志）"}
    if name == "publish_now":
        ok = publish_one(force=True, dry=bool(_cfg.get("dry_run")))
        return {"ok": bool(ok), "title": "投放一次", "message": "已尝试投放，细节看日志"}
    if name == "dry_run_now":
        ok = publish_one(force=True, dry=True)
        return {"ok": bool(ok), "title": "演习一次", "summary": "只打印不发送"}
    if name == "open_data":
        try:
            os.startfile(os.path.dirname(_cfg["db_path"]))  # type: ignore[attr-defined]
            return {"ok": True, "message": "已打开数据目录"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
    if name == "open_log":
        try:
            os.startfile(_cfg["log_file"])  # type: ignore[attr-defined]
            return {"ok": True, "message": "已打开日志文件"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
    if name == "reset_stats":
        return {"ok": True, "message": "统计不会重置（数据留着复盘更有用）"}
    if name == "config_doctor":
        return config_doctor()
    if name == "validate_target_policy":
        raw = payload.get("raw") if isinstance(payload, dict) else ""
        doc, errs = sc_config.parse_target_policy(raw)
        return {"ok": not errs, "errors": errs, "doc": doc,
                "message": ("策略格式校验通过" if not errs else "；".join(errs[:6]))}
    return {"ok": False, "error": f"未知动作：{name}"}


def _open_browser(port: int) -> None:
    import webbrowser
    url = f"http://127.0.0.1:{port}"
    for _ in range(20):
        try:
            import socket
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    try:
        webbrowser.open(url)
        log(f"[panel] 已打开浏览器 {url}")
    except Exception as exc:  # noqa: BLE001
        log(f"[panel] 打开浏览器失败：{exc}，手动访问 {url}")


def start_panel(args) -> None:
    panel_cfg = _cfg.get("panel") or {}
    if getattr(args, "no_panel", False) or not panel_cfg.get("enabled", True):
        return
    sc_panel.HOOKS.update({
        "get_cfg": lambda: _cfg,
        "apply_cfg": apply_config,
        "stats": panel_stats,
        "candidates": candidates_page,
        "action": panel_action,
        "heartbeat": panel_heartbeat,
        "staged_count": staged_count,
        "image": panel_image,
        # 页面关掉 → 跟点「停止搬屎」走同一条收尾路径：断 WS、落库、关面板。
        "shutdown": _panel_closed_stop,
        "log": log,
    })
    port = int(getattr(args, "port", 0) or panel_cfg.get("port", 8765))
    real = sc_panel.start(port)
    _SESSION["panel_port"] = real
    log(f"[panel] 控制台就绪 → http://127.0.0.1:{real}  （只监听本机）")
    if real != port:
        log(f"[panel] 端口 {port} 被占用，已顺延到 {real}")
    if panel_cfg.get("open_browser", True) and not getattr(args, "no_browser", False):
        threading.Thread(target=_open_browser, args=(real,), daemon=True).start()


def _idle_forever(reason: str) -> None:
    """出问题时别让进程直接死掉：面板还开着，用户能自己改配置。

    但不能睡死在 time.sleep(3600) 上——关掉控制台页面、或者点了停止，
    这个循环也得能醒过来收尾，否则进程会以「看不见」的方式赖在后台。
    """
    log(f"[idle] {reason}（面板保持在线，改完配置保存即可，无需重启）")
    try:
        while not _STOP.wait(5):
            pass
    except KeyboardInterrupt:
        _request_stop("Ctrl+C")
    log("[idle] 收到停止指令，开始收尾")


def _scheduler_guard() -> None:
    """调度器守护：只有收到停止指令（`_STOP` 置位）才允许退出主循环。

    2026-12-25 排查「还是自动关闭了」：
      日志里多次出现「前面没有任何 `[stop] 收到停止指令`，也没有 `[sched] 调度器已停止`，
      却直接 `[exit] 开始收尾…`」的自动退出（12-22 08:26、12-24 00:31、12-24 19:44、12-25 10:09）。
      能走到 `_graceful_shutdown` 只有两条路：`_STOP` 被置位（一定会先打 `[stop]`），
      或者 `scheduler_loop()` 抛出了 `except Exception` 兜不住的 BaseException（典型是 SystemExit）
      → `finally` 顺手把整个进程收尾了。用户看到的就是「它自己关了」。
    这里把 scheduler_loop 包一层：
      · 收到停止指令后的正常退出 / KeyboardInterrupt（Ctrl+C）：照旧去收尾；
      · 其它 BaseException 或「没收到停止指令就返回」：把完整堆栈写进日志和 boot_error.log，
        没收到停止指令就**自动续跑**，不让莫名的退出信号把进程带走；
      · 连续 5 次都这样才放弃（说明是真的坏了），按停止收尾。
    """
    tries = 0
    while True:
        tb = ""
        try:
            scheduler_loop()
            if _STOP.is_set():
                return
            why = "调度器在未收到停止指令的情况下返回"
        except KeyboardInterrupt:
            _request_stop("Ctrl+C")
            return
        except BaseException as exc:  # noqa: BLE001  含 SystemExit：非停止指令不许带走进程
            if _STOP.is_set():
                log(f"[sched] 收尾途中异常（忽略，继续收尾）：{type(exc).__name__}: {exc}")
                return
            tb = traceback.format_exc()
            why = f"调度器意外中断：{type(exc).__name__}: {exc}"
        tries += 1
        if not tb:
            tb = "(scheduler_loop 正常返回，无异常堆栈)"
        log(f"[sched] {why}；已自动续跑（{tries}/5）\n{tb}")
        try:
            os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
            with open(os.path.join(ROOT, "logs", "boot_error.log"), "a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} [sched-guard] {why} =====\n{tb}\n")
        except Exception:  # noqa: BLE001
            pass
        if tries >= 5:
            log("[sched] 连续 5 次意外中断，放弃自动续跑，按停止收尾")
            _request_stop("调度器反复意外中断")
            return
        time.sleep(1.0)


def _graceful_shutdown() -> None:
    """优雅退出：断 WS → 落库 → 通知面板 → 关面板。

    顺序有讲究：先断 WS，否则关了面板还在收消息；落库在关面板之前，
    因为面板停止后进程就准备返回了。
    """
    if not _STOP.is_set():
        # 没收到任何停止指令就进来了：把调用栈写进日志，方便追查「怎么会自己关了」
        try:
            log("[exit] 注意：未收到停止指令就进入收尾，调用栈：\n"
                + "".join(traceback.format_stack()))
        except Exception:  # noqa: BLE001
            pass
    log("[exit] 开始收尾…")

    # 1) 断开协议端：不再收新消息，也不会再有新的 publish
    try:
        if OB is not None and getattr(OB, "alive", False):
            OB.stop()
            log("[exit] 协议端连接已断开")
    except Exception as exc:  # noqa: BLE001
        log(f"[exit] 断 WS 时出错（忽略，继续收尾）: {exc}")

    # 2) 把 SQLite 的 WAL 落盘，避免刚投的记录丢在 -wal 里
    try:
        with db() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        log("[exit] 数据已落库")
    except Exception as exc:  # noqa: BLE001
        log(f"[exit] 落库检查失败（忽略）: {exc}")

    # 2.5) 连发缓冲结清。
    # 停之前已经收到、但还没攒够静默时间的消息，如果直接丢在内存里，
    # 用户重启后就永远看不到那几条了——先放行让它们走完流程，来不及判的也已落库。
    # 紧急停止跳过：用户要的是"现在立刻别干了"，不是再把缓冲里的内容判一遍。
    if _EMERGENCY.is_set():
        log("[exit] 紧急停止：跳过连发缓冲结清与面板停止动画")
    else:
        try:
            left = AGG.flush_all("退出前结清")
            if left:
                log(f"[exit] 连发缓冲还有 {len(left)} 组，已放行处理")
                for evt in left:
                    try:
                        process_source_event(evt)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as exc:  # noqa: BLE001
            log(f"[exit] 结清连发缓冲失败（忽略）: {exc}")

    # 2.8) 退出前把本地资源还回去（2026-12-23）：
    #      视觉子进程 / WD14 / OCR / 本地 VLM 服务 / 资源守护线程，一个都不留在后台；
    #      放在缓冲结清之后，是因为结清时还可能用到 OCR 和本地模型。
    try:
        _release_local_resources("退出收尾")
    except Exception as exc:  # noqa: BLE001
        log(f"[exit] 释放本地资源失败（忽略）: {exc}")
    try:
        import sc_guard
        sc_guard.stop()
    except Exception as exc:  # noqa: BLE001
        log(f"[exit] 停止资源守护失败（忽略）: {exc}")

    # 3) 通知前端进入「已停止」态。留 2.5 秒让浏览器把遮罩画出来再关服务，
    #    否则用户只会看到「无法连接」，不知道是正常停止还是崩了。
    #    紧急停止、以及「页面已经关了」的快速退出都不等动画。
    fast = _EMERGENCY.is_set() or _PAGE_CLOSE.is_set()
    if not fast:
        try:
            sc_bus.emit("stopping", {"reason": _STOP_REASON, "at": now_str(),
                                     "panel_port": _SESSION.get("panel_port", 0)})
            time.sleep(2.5)
        except Exception:  # noqa: BLE001
            pass
    elif _PAGE_CLOSE.is_set():
        log("[exit] 页面已关闭：跳过停止动画等待，直接收尾")

    # 4) 关面板
    try:
        sc_panel.stop()
        log("[exit] 面板已关闭")
    except Exception:  # noqa: BLE001
        pass

    _SESSION["stopped_at"] = now_str()
    log("[exit] 已完全停止。要重新开始：双击「启动搬屎.bat」")
    # 控制台 /重启：收尾完成后再拉起新进程（协议端 SnowLuma 不动）。
    if _RESTART.is_set():
        try:
            global _LOCK_FH
            if _LOCK_FH is not None:
                try:
                    _LOCK_FH.close()
                except Exception:  # noqa: BLE001
                    pass
                _LOCK_FH = None
            exe = sys.executable or ""
            pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
            if exe and os.path.exists(pyw):
                exe = pyw
            flags = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED | NEW_GROUP | NO_WINDOW
            subprocess.Popen(
                [exe, os.path.join(ROOT, "shicurator.py")], cwd=ROOT,
                creationflags=flags, close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            log("[exit] 重启：已拉起新进程（原协议端连接由新进程自动重连）")
        except Exception as exc:  # noqa: BLE001
            log(f"[exit] 重启拉起新进程失败：{exc}，请手动双击「启动搬屎.bat」")


def main() -> None:
    global _cfg, OB
    parser = argparse.ArgumentParser(description="ShiCurator v3 —— 本地优先的搬屎副官")
    parser.add_argument("--once", action="store_true", help="立刻投放一次后退出")
    parser.add_argument("--dry-run", action="store_true", help="只看会投什么，不发")
    parser.add_argument("--stats", action="store_true", help="打印统计后退出")
    parser.add_argument("--force", action="store_true", help="忽略每日额度")
    parser.add_argument("--panel", action="store_true", help="（默认已开）启动可视化面板")
    parser.add_argument("--no-panel", action="store_true", help="不启动面板，回到黑窗口模式")
    parser.add_argument("--panel-only", action="store_true", help="只开面板，不连协议端")
    parser.add_argument("--backfill", action="store_true",
                        help="启动时强制补采源群历史（忽略水位线，把时间窗内全部重翻一遍）")
    parser.add_argument("--no-browser", action="store_true", help="启动面板但不自动开浏览器")
    parser.add_argument("--port", type=int, default=0, help="面板端口（默认读配置）")
    args = parser.parse_args()

    _cfg = load_config()
    _open_log(_cfg["log_file"])
    # 2026-12-27：上一次搬屎若没来得及停自家 llama-server（崩溃/强杀），显存和内存会一直被
    # 占着，新进程一启动还显示「本地模型链路通、载入开关亮着」。按 pid 文件收尸（只认 llama-server）。
    try:
        import sc_models as _sm0
        _stale = _sm0.cleanup_stale()
        if _stale:
            log(f"[model] 启动清理：已停掉上次遗留的 llama-server 进程 #{_stale}，释放显存")
    except Exception as exc:  # noqa: BLE001
        log(f"[model] 启动清理遗留本地模型失败（忽略）：{exc}")
    # 守护联动：服务起来了就删「故意停止」标记，崩溃守护恢复正常工作
    try:
        _wp = os.path.join("logs", "watchdog.pause")
        if os.path.exists(_wp):
            _rm_file(_wp)
    except Exception:  # noqa: BLE001
        pass
    init_db()
    _pf = _read_pause_flag()
    if _pf:
        _PAUSED.set()
        log(f"[stop] 上次急停还没恢复（{_pf[:80]}）→ 本次启动保持暂停；"
            f"发 /恢复 继续，发 /重启 清掉急停状态再重启")

    # 资源看门狗：爆内存/爆显存之前先卸模型。原来只有「自拉 llama-server」
    # 那条路有看门狗，attach 到 Ollama / LM Studio 时没有——这条补的就是那个空档。
    try:
        sc_guard.start(lambda: _cfg, targets=[
            ("视觉鉴图（风格/人形/器官）", 10, sc_vision.release_all),
            ("器官/人体/角色识别（onnx）", 20,
             lambda: (sc_organ.release(), sc_person.release(), sc_anime.release())),
            ("本地 VLM（从搬屎卸载）", 30,
             lambda: sc_local.detach("资源看门狗：可用内存/显存过低，已从搬屎卸载")),
        ])
        log("[guard] 资源看门狗已启动（可用内存/显存低于保留线时按序卸模型）")
    except Exception as exc:  # noqa: BLE001
        log(f"[guard] 启动失败：{exc}")

    # 视觉语言 API 池：启动时后台探一次（3 秒超时、并发跑）。
    # 放线程里是刻意的——启动流程不该为了「看看哪几个 key 还有额度」多等 N 秒；
    # 面板上会显示「探活中」，结果一到就刷新。
    try:
        if sc_vlmapi.opts(_cfg)["enabled"]:
            sc_vlmapi.warm(_cfg)
            log("[vlmapi] 后台探活已启动（3 秒超时）")
    except Exception as exc:  # noqa: BLE001
        log(f"[vlmapi] 探活启动失败：{exc}")

    if args.stats:
        print_stats()
        return
    if args.dry_run:
        _cfg["dry_run"] = True

    if args.once and not args.no_panel:
        args.no_panel = True

    lock = None
    if not args.panel_only:
        global _LOCK_FH
        lock = acquire_single_instance()
        _LOCK_FH = lock
        if lock is None and not (args.once or args.dry_run):
            port = int(args.port or (_cfg.get("panel") or {}).get("port", 8765))
            log(f"！已有一个 ShiCurator 在跑；本次只打开面板 http://127.0.0.1:{port}")
            if not args.no_browser:
                _open_browser(port)
            return

    start_panel(args)
    threading.Thread(target=hot_reload_loop, daemon=True, name="hotreload").start()

    if args.panel_only:
        _idle_forever("仅面板模式（--panel-only），未连接协议端")
        _graceful_shutdown()
        return

    if not _cfg["source_groups"]:
        _idle_forever("source_groups 是空的，先在面板「连接与群号」里填源群")
        _graceful_shutdown()
        return
    if not _cfg["target_group"]:
        log("！target_group 没填，只能采集不能投放")
    _api0 = sc_vlmapi.primary(_cfg)
    if not _api0:
        log("！API 池没启用或没填行，走纯本地模式（能跑，但文案朴素）")
    else:
        log(f"[cloud] 云端定稿用池子第一家：{_api0.get('name') or _api0['base']} · {_api0.get('model') or '模型名待探活补上'}")

    OB = OneBot(_cfg["snowluma_ws"], _cfg["snowluma_token"], handle_event)
    OB.start()

    # 聚合器：先把上次没结清的缓冲捞回来，再起心跳线程
    AGG.bind_store(_agg_save, _agg_load, _agg_clear)
    restored = AGG.restore()
    if restored:
        log(f"[agg] 上次退出时还有 {restored} 组连发没结清，已恢复并优先处理")
    threading.Thread(target=agg_loop, daemon=True, name="agg").start()

    workers = max(1, int(_cfg.get("score_workers", 3)))
    for i in range(workers):
        threading.Thread(target=scorer_worker, args=(str(i + 1),), daemon=True).start()
    log(f"[queue] 打分线程 {workers} 个")

    if not (args.once or args.dry_run):
        threading.Thread(target=index_refresher, daemon=True).start()

    deadline = time.time() + 15
    while time.time() < deadline and not OB.alive:
        time.sleep(0.5)
    if not OB.alive:
        log("[ws] 15 秒内没连上，仍继续（后台会重连）")

    # 启动补采：把「关机/断网那段时间群里发的」翻回来。
    # 必须等协议端连上才拉得到历史，所以放在这个位置；放后台线程，别让 30 秒的
    # 历史请求把启动流程卡住（面板这时已经在浏览器里打开了）。
    if not (args.once or args.dry_run):
        if _PAUSED.is_set():
            log("[补采] 急停中：启动补采跳过；/恢复 时会自动补采，或发 /重启 也会翻回来")
        else:
            threading.Thread(target=backfill_sources,
                             kwargs={"reason": "启动", "force": args.backfill},
                             name="backfill", daemon=True).start()
        # 启动兜底重试：把「下载+入库后、打分前」被上次重启打断的僵尸记录（status='new'）
        # 重新投回打分。放在补采之后、打分线程已就绪时运行，0 token（重投不花 token）。
        threading.Thread(target=_recover_stuck_new,
                         name="recover-stuck-new", daemon=True).start()

    if args.once or args.dry_run:
        time.sleep(1)
        refresh_target_index()
        publish_one(force=args.force, dry=args.dry_run)
        print_stats()
        return

    log("ShiCurator 已启动（面板里可以改所有参数；Ctrl+C 或面板「停止搬屎」退出）")
    try:
        _scheduler_guard()
    except KeyboardInterrupt:
        _request_stop("Ctrl+C")
    finally:
        _graceful_shutdown()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:  # noqa: BLE001
        # pythonw 没有控制台，异常必须落到文件里，否则就是「双击没反应」
        import traceback
        tb = traceback.format_exc()
        try:
            os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
            with open(os.path.join(ROOT, "logs", "boot_error.log"), "a", encoding="utf-8") as f:
                f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n{tb}\n")
        except Exception:  # noqa: BLE001
            pass
        try:
            if sys.stdout is not None:
                print(tb)
        except Exception:  # noqa: BLE001
            pass
