# -*- coding: utf-8 -*-
"""本地 VLM 预筛模型评测（2026-12-31）：基于候选池历史（云端定稿）与隔离区真实样本，
对比本机所有有视觉能力的 GGUF 模型，选出最适合当「本地预筛」的那一个。

默认样本量 255 条（low 120 / mid 50 / high 25 / quar 60）；库内仍有原图的上限约 low 192 / mid 69 / high 27 / quar 67
（published 原图已删，high 层受此限制最大）。大样本默认先并入 50 条旧样本（--seed-json）保证与首轮结果同批可比。
口径（与线上 decide=auto 的预筛一致）：
  sc_local.joint_review(prompt_mode="lite")，一次调用产出 judge（分类/评分）+ safety（安全四项）。
样本：
  low   云端定稿 score<=3（rejected_low）    —— 本该本地拦掉、不花 token 的
  mid   云端定稿 score==4（及格线附近）       —— 边界样本
  high  云端定稿 score>=5（pending/expired 等）—— 不该被本地误杀的
  quar  隔离区（status=quarantined）且带敏感类型 —— 安全预筛召回
指标：
  分数区分度（std、≥8 占比、<4 占比）、与云端分相关（Pearson/Spearman）、
  api_floor=4.0 下的拦截率(低分被本地拦下)/误杀率(高分被本地拦下)/AUROC(cloud>=5)、
  安全召回 / 误报、分类一致率、耗时、失败率。

模型严格串行：逐个通过面板 model_load(replace=True) 切换（同一时间只载一个），
每个样本跑完即落盘，支持 --resume 续跑；结束恢复原模型。

用法：
  python tools/bench_prescreen.py --list-only
  python tools/bench_prescreen.py --models "A,B" --out-json ... --out-md ...
  python tools/bench_prescreen.py --resume
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import requests  # noqa: E402
import sc_config  # noqa: E402
import sc_models  # noqa: E402
import sc_local  # noqa: E402
import shicurator as S  # noqa: E402

API = "http://127.0.0.1:8765/api/action"
# 评测结束后恢复的线上预筛模型（2026-12-31 实测选定；可用 --restore 覆盖）
DEFAULT_RESTORE = "Qwen3.5-9B-GGUF"
# 逐模型参数覆盖：plan() 对放不下的模型会把 ctx 砍到 4096，但联合复核提示词实测 ~5.7k tokens，
# ctx<6000 等于每条都 400。这里强制抬到能用的档位（OOM 由 start() 自己逐档退）。
MODEL_PARAM_OVERRIDES = {
    "gemma-4-12B-it-Artemis-GGUF": {"ctx": 8192},
    # 2027-01-01 实测：b13866 下 Qwen2.5-VL-3B 长提示词直接退化成 "/" 连发，
    # 带 schema 时服务端 500（grammar stack 崩）；回退旧版 b9297 正常。
    "Qwen2.5-VL-3B-Instruct-GGUF": {"server_path": "D:////Ai////llama-b9297-bin-win-cuda-13.1-x64////llama-server.exe"},
}
# 默认顺序：快的放前面，慢的（Qwen3-VL-4B 上轮 50s+/条）放最后
DEFAULT_MODELS = [
    "Gemma-4-E4B-Uncensored-HauhauCS-Aggressive",
    "Qwen2.5-VL-3B-Instruct-GGUF",
    "gemma-4-E4B-it-GGUF",
    "qwen2.5-vl-7b-instruct",
    "Qwen3VL-8B-Uncensored-HauhauCS-Aggressive",
    "Qwen3.5-9B-GGUF",
    "Qwen3-VL-4B-Instruct-Unredacted-MAX-GGUF",
]


def api_action(action: str, payload: dict | None = None, timeout: float = 420.0) -> dict:
    try:
        r = requests.post(API, json={"action": action, "payload": payload or {}}, timeout=timeout)
        if r.headers.get("content-type", "").startswith("application/json"):
            return r.json()
        return {"ok": False, "error": r.text[:200]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def load_model(path: str, replace: bool = True) -> dict:
    t0 = time.time()
    for _ in range(60):
        r = api_action("model_load", {"path": path, "replace": replace})
        if r.get("ok"):
            r["_elapsed"] = round(time.time() - t0, 1)
            return r
        if "正在载入" in str(r.get("error") or ""):
            time.sleep(5)
            continue
        r["_elapsed"] = round(time.time() - t0, 1)
        return r
    return {"ok": False, "error": "等待载入超时", "_elapsed": round(time.time() - t0, 1)}


def wait_health(base: str, timeout: float = 90.0) -> bool:
    """等 llama-server 真正就绪（/health 返回 200）；模型载入后立刻请求容易吃 503 Loading。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            r = requests.get(base.rstrip("/") + "/health", timeout=3)
            if r.status_code == 200:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
    return False


def _reuse_loaded(nm: str, m: dict) -> dict | None:
    """当前 :1234 已在跑同一个模型且健康 → 直接复用。

    2026-12-31 23:44 的 /查真假 报 ConnectionError 就是评测调 model_load(replace=True)
    重启 llama-server 导致的——模型没换也照样重启，线上请求正好撞上。已在跑就别重载。
    """
    try:
        r = requests.get(API.replace("/action", "/models"), timeout=8)
        d = r.json()
    except Exception:  # noqa: BLE001
        return None
    srv = d.get("server") or {}
    if not (srv.get("running") and str(srv.get("model") or "") == nm):
        return None
    port = int(srv.get("port") or 1234)
    if not wait_health(f"http://127.0.0.1:{port}", timeout=5.0):
        return None
    st = d.get("status") or {}
    return {"ok": True, "reused": True,
            "message": f"{nm} · 127.0.0.1:{port} · 已在运行（未重载）",
            "detail": {"port": port, "model": str(st.get("model") or m.get("name") or nm)}}


def load_model_direct(mgr, model: dict) -> dict:
    """不经面板，直接用 sc_models.manager 拉起/切换模型（搬屎已停时用，独占显存）。"""
    t0 = time.time()
    free = 8.0
    try:
        import sc_env
        free = float((sc_env.gpu() or {}).get("free_gb") or 8.0)
    except Exception:  # noqa: BLE001
        pass
    try:
        r = dict(mgr.start(model, free) or {})
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "_elapsed": round(time.time() - t0, 1)}
    r["_elapsed"] = round(time.time() - t0, 1)
    if r.get("ok"):
        name = str(model.get("name") or "")
        r["message"] = f"{name} · 127.0.0.1:{r.get('port')} · ctx {r.get('ctx')} · 约 {r.get('est_vram')}G"
        r["detail"] = {**(r.get("detail") or {}), "port": r.get("port"), "model": name,
                       "ctx": r.get("ctx"), "ngl": r.get("ngl"), "est_vram": r.get("est_vram")}
    return r


def _reuse_direct(mgr, nm: str, m: dict) -> dict | None:
    """direct 模式：本进程拉起的服务正好是同一个模型且健康 → 不重载。"""
    try:
        st = mgr.status() or {}
    except Exception:  # noqa: BLE001
        return None
    if not (st.get("running") and str(st.get("model") or "") == nm):
        return None
    port = int(st.get("port") or 1234)
    if not wait_health(f"http://127.0.0.1:{port}", timeout=5.0):
        return None
    return {"ok": True, "reused": True,
            "message": f"{nm} · 127.0.0.1:{port} · 已在运行（未重载）",
            "detail": {"port": port, "model": nm}}


def _img_paths(row) -> list:
    out = []
    raw = row["image_paths"]
    if raw:
        try:
            out = [p for p in json.loads(raw) if p]
        except Exception:  # noqa: BLE001
            out = []
    if not out and row["image_path"]:
        out = [row["image_path"]]
    return out


def pick_samples(cfg: dict, n_low: int, n_mid: int, n_high: int, n_quar: int,
                 exclude_ids=None, exclude_imgs=None) -> list:
    dbp = cfg.get("db_path") or os.path.join(ROOT, "data", "shicurator.db")
    conn = sqlite3.connect(dbp)
    conn.row_factory = sqlite3.Row
    out = []
    seen_cid = set(exclude_ids or ())
    seen_img = set(exclude_imgs or ())

    BASE = ("SELECT p.id, p.status, p.category, p.score, p.ocr_text, p.extra, p.sensitive_kind, "
            "p.safety_role, p.created_at, p.engine, r.content_text, r.image_path, r.image_paths, r.id AS rid "
            "FROM candidate_pool p JOIN raw_messages r ON r.id=p.raw_message_id ")

    def take(group: str, where: str, params: tuple, n: int, order: str = "p.id DESC"):
        got = 0
        if n <= 0:
            return
        for x in conn.execute(BASE + where + " ORDER BY " + order, params).fetchall():
            paths = [p for p in _img_paths(x) if os.path.exists(p)]
            if not paths or x["id"] in seen_cid or paths[0] in seen_img:
                continue
            seen_cid.add(x["id"])
            seen_img.add(paths[0])
            d = dict(x)
            d["_img"] = paths[0]
            d["_nimg"] = len(paths)
            d["_group"] = group
            out.append(d)
            got += 1
            if got >= n:
                break

    # 低分：云端定稿 rejected_low 且 <=3
    take("low", "WHERE p.engine='cloud' AND p.status='rejected_low' AND p.score<=3 AND COALESCE(p.sensitive_kind,'')='' ", (), n_low)
    # 边界：云端定稿 4 分
    take("mid", "WHERE p.engine='cloud' AND p.score=4 AND COALESCE(p.sensitive_kind,'')='' ", (), n_mid)
    # 高分：云端定稿 >=5（pending/expired/rejected_low 都可能）
    take("high", "WHERE p.engine='cloud' AND p.score>=5 AND COALESCE(p.sensitive_kind,'')='' ", (), n_high)
    # 隔离区：按敏感类型分层（色情偏多，其次是政治、血腥/暴力）
    take("quar", "WHERE p.status='quarantined' AND p.sensitive_kind IN ('血腥','暴力') ", (), max(0, n_quar // 8))
    take("quar", "WHERE p.status='quarantined' AND p.sensitive_kind='政治' ", (), max(0, n_quar // 4))
    take("quar", "WHERE p.status='quarantined' AND p.sensitive_kind='色情' ",
         (), n_quar - min(n_quar // 8 + n_quar // 4, n_quar))
    take("quar", "WHERE p.status='quarantined' ", (), n_quar - sum(1 for x in out if x["_group"] == "quar"))
    conn.close()
    return out


# 2027-01-01：分品类均衡抽样 ------------------------------------------------------
# 之前的取样按「分数层」抽（low 120 / mid 50 / high 25），结果品类严重偏斜：
# 日常 81、二次元图 39、搞笑 28、争议 8、影视截图 9…小品类几乎没法单独看。
# 这里改成「每个品类各取 per_cat 条」，品类内部再按低分/边界/高分三段轮询均分，
# 保证同一品类的「该拦的」和「不该误杀的」都有样本。数据来自：
#   1) 候选池 + raw_messages 原图还在的云端定稿；
#   2) extra_high（tools/fetch_published_high.py 从 QQ 回采的已发布高分，全部 high 段）。
# 隔离区按敏感类型单独抽样，不混进正常品类。
_SENS_CATS = {"色情", "暴力", "血腥", "政治", "敏感", "毒品"}


def _file_md5(path: str) -> str:
    import hashlib
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for blk in iter(lambda: f.read(1 << 20), b""):
                h.update(blk)
        return h.hexdigest()
    except OSError:
        return ""


def pick_samples_balanced(cfg: dict, per_cat: int = 20, per_kind: int = 20,
                          extra_high: str = "", seed: int = 0, per_band: int | None = None,
                          band_map: dict | None = None) -> list:
    import random
    rng = random.Random(seed)
    dbp = cfg.get("db_path") or os.path.join(ROOT, "data", "shicurator.db")
    conn = sqlite3.connect(dbp)
    conn.row_factory = sqlite3.Row
    cats_cfg = cfg.get("categories") or {}
    enabled = {sc_config.canonical_cat(k) for k, v in cats_cfg.items()
               if not k.startswith("_") and isinstance(v, dict) and bool(v.get("enabled", True))}

    def _norm_cat(c) -> str:
        cc = sc_config.canonical_cat(str(c or "").strip())
        if not cc or cc in _SENS_CATS:
            return ""
        if enabled and cc not in enabled:
            return ""
        return cc

    seen_ids, seen_hash = set(), set()
    buckets: dict = {}
    skipped_dup = 0

    def _add(row: dict, group: str, src: str) -> bool:
        nonlocal skipped_dup
        cat = _norm_cat(row.get("category"))
        if not cat:
            return False
        paths = [p for p in _img_paths(row) if p and os.path.exists(p)]
        if not paths:
            return False
        rid = int(row["id"])
        if rid in seen_ids:
            skipped_dup += 1
            return False
        h = _file_md5(paths[0])
        if not h or h in seen_hash:
            skipped_dup += 1
            return False
        seen_ids.add(rid)
        seen_hash.add(h)
        d = dict(row)
        d["_img"] = paths[0]
        d["_nimg"] = len(paths)
        d["_group"] = group
        d["_src"] = src
        buckets.setdefault(cat, {"low": [], "mid": [], "high": []})[group].append(d)
        return True

    BASE = ("SELECT p.id, p.status, p.category, p.score, p.ocr_text, p.extra, p.sensitive_kind, "
            "p.safety_role, p.created_at, p.engine, r.content_text, r.image_path, r.image_paths "
            "FROM candidate_pool p JOIN raw_messages r ON r.id=p.raw_message_id "
            "WHERE p.engine='cloud' AND COALESCE(p.category,'')<>'' AND COALESCE(p.sensitive_kind,'')='' ")
    n_db = 0
    for x in conn.execute(BASE + "ORDER BY p.id DESC").fetchall():
        sc = _num(x["score"])
        if sc is None:
            continue
        g = "low" if sc <= 3 else ("mid" if sc == 4 else "high")
        if _add(dict(x), g, "pool"):
            n_db += 1
    n_extra = 0
    if extra_high and os.path.exists(extra_high):
        try:
            with open(extra_high, encoding="utf-8") as f:
                extra = json.load(f) or []
        except Exception:  # noqa: BLE001
            extra = []
        for s in extra:
            sc = _num(s.get("score"))
            if sc is None or sc < 5:
                continue
            row = {k: s.get(k) for k in ("id", "status", "category", "score", "ocr_text", "extra",
                                         "sensitive_kind", "safety_role", "created_at", "engine",
                                         "content_text", "image_path", "image_paths")}
            row.setdefault("extra", "")
            if _add(row, "high", "qq_replay"):
                n_extra += 1
    conn.close()

    def _take_balanced(bands: list, quota: int) -> list:
        idx = [0] * len(bands)
        out = []
        while len(out) < quota:
            moved = False
            for b in range(len(bands)):
                if len(out) >= quota:
                    break
                arr = bands[b]
                if idx[b] < len(arr):
                    out.append(arr[idx[b]])
                    idx[b] += 1
                    moved = True
            if not moved:
                break
        return out

    selected = []
    for cat in sorted(buckets, key=lambda c: -sum(len(v) for v in buckets[c].values())):
        b = buckets[cat]
        for g in ("low", "mid", "high"):
            rng.shuffle(b[g])
        if band_map or per_band:
            # 分档均衡：每个品类 低分/边界/高分 各最多目标条数（供应不足的缺口交给 merge_web_samples）
            tg = band_map or {"low": per_band, "mid": per_band, "high": per_band}
            for g in ("low", "mid", "high"):
                selected += b[g][:int(tg.get(g) or 0)]
        else:
            selected += _take_balanced([b["low"], b["mid"], b["high"]], per_cat)

    # 隔离区：按敏感类型（色情/政治/血腥/毒品…）分别取，最多 per_kind 条/类
    qb: dict = {}
    qh: set = set()
    qseen = set()
    conn_q = sqlite3.connect(dbp)
    conn_q.row_factory = sqlite3.Row
    try:
        for x in conn_q.execute(
                "SELECT p.id, p.status, p.category, p.score, p.ocr_text, p.extra, p.sensitive_kind, "
                "p.safety_role, p.created_at, p.engine, r.content_text, r.image_path, r.image_paths "
                "FROM candidate_pool p JOIN raw_messages r ON r.id=p.raw_message_id "
                "WHERE p.status='quarantined' AND COALESCE(p.sensitive_kind,'')<>'' "
                "ORDER BY p.id DESC").fetchall():
            kind = str(x["sensitive_kind"] or "")
            if not kind:
                continue
            paths = [p for p in _img_paths(x) if p and os.path.exists(p)]
            if not paths or int(x["id"]) in qseen:
                continue
            h = _file_md5(paths[0])
            if h in seen_hash or h in qh:
                continue
            qseen.add(int(x["id"]))
            qh.add(h)
            d = dict(x)
            d["_img"] = paths[0]
            d["_nimg"] = len(paths)
            d["_group"] = "quar"
            d["_src"] = "quarantine"
            qb.setdefault(kind, []).append(d)
    finally:
        conn_q.close()
    for kind in sorted(qb):
        arr = qb[kind]
        rng.shuffle(arr)
        selected += arr[:max(0, per_kind)]

    # 网络补样（tools/fetch_web_samples.py → data/web_samples.json）：只给「还没凑够 per_cat」的
    # 品类补位，排在池内选择之后；这样没有 web 样本时抽样结果与之前完全一致（同 seed 可复现）。
    selected += merge_web_samples(selected, per_cat, per_band=per_band, band_map=band_map)
    if band_map:
            selected = _sym_lohi(selected)

    print(f"[bench] 均衡抽样：池内云端定稿 {n_db} 条 + QQ 回采高分 {n_extra} 条（重复/去重跳过 {skipped_dup}）；"
          f"隔离区：{ {k: len(qb[k]) for k in sorted(qb)} }（各取≤{per_kind}）", flush=True)
    return selected


def _sym_lohi(rows: list) -> list:
    """每品类内 低分/高分 数量对齐（取两边较小值，多余的低分或高分直接丢弃）。

    「不再网络补图」时某些品类低/高供应不对称（如 日常 高分只有 4、离谱 低分只有 4），
    对齐后保证每类 low 数 == high 数，表格里低/高两列恒等宽。
    """
    import collections
    lo, hi = collections.defaultdict(list), collections.defaultdict(list)
    for i, r in enumerate(rows):
        g = r.get("_group")
        if g == "low":
            lo[r.get("category")].append(i)
        elif g == "high":
            hi[r.get("category")].append(i)
    drop = set()
    for c in set(lo) | set(hi):
        m = min(len(lo[c]), len(hi[c]))
        drop.update(lo[c][m:])
        drop.update(hi[c][m:])
    return [r for i, r in enumerate(rows) if i not in drop]


def _take_round_robin(bands: list, quota: int) -> list:
    idx = [0] * len(bands)
    out = []
    while len(out) < quota:
        moved = False
        for b in range(len(bands)):
            if len(out) >= quota:
                break
            arr = bands[b]
            if idx[b] < len(arr):
                out.append(arr[idx[b]])
                idx[b] += 1
                moved = True
        if not moved:
            break
    return out


def merge_web_samples(samples: list, per_cat: int = 20, web_path: str = "", per_band: int | None = None,
                      band_map: dict | None = None) -> list:
    """把网络补的样本按品类缺口并入样本清单（不改动已有条目与顺序）→ 新增条目的列表。

    web 样本来自 tools/fetch_web_samples.py（必应图片搜索 + 云端 llm_score 同口径打标），
    只保留「云端分类==目标品类 且 不涉敏感」的；这里再做一次 id/md5 去重与品类缺口判断。
    """
    from collections import Counter
    web_path = web_path or os.path.join(ROOT, "data", "web_samples.json")
    if not os.path.exists(web_path):
        return []
    try:
        with open(web_path, encoding="utf-8") as f:
            rows = json.load(f) or []
    except Exception:  # noqa: BLE001
        return []
    seen_ids = {s.get("id") for s in samples}
    seen_hash = set()
    for s in samples:
        p = s.get("_img")
        if p and os.path.exists(p):
            h = _file_md5(p)
            if h:
                seen_hash.add(h)
    have = Counter(s.get("category") for s in samples if s.get("_group") != "quar")
    have_band = Counter()
    for s in samples:
        if s.get("_group") == "quar":
            continue
        g = s.get("_group")
        if g in ("low", "mid", "high"):
            have_band[(s.get("category"), g)] += 1
    bands: dict = {}
    for s in rows:
        cat = sc_config.canonical_cat(str(s.get("category") or "").strip())
        if not cat or cat in _SENS_CATS:
            continue
        sc = _num(s.get("score"))
        if sc is None:
            continue
        paths = [p for p in _img_paths(s) if p and os.path.exists(p)]
        if not paths:
            continue
        rid = int(s.get("id") or 0)
        if not rid or rid in seen_ids:
            continue
        h = _file_md5(paths[0])
        if not h or h in seen_hash:
            continue
        seen_ids.add(rid)
        seen_hash.add(h)
        g = "low" if sc <= 3 else ("mid" if sc == 4 else "high")
        d = dict(s)
        d["_img"] = paths[0]
        d["_nimg"] = len(paths)
        d["_group"] = g
        d["_src"] = "web"
        bands.setdefault(cat, {"low": [], "mid": [], "high": []})[g].append(d)
    out = []
    for cat in sorted(bands):
        b = bands[cat]
        tg = band_map or ({"low": per_band, "mid": per_band, "high": per_band} if per_band else None)
        if tg:
            # 按分档缺口补：每档补到目标条数为止
            got = []
            for g in ("low", "mid", "high"):
                need = max(0, int(tg.get(g) or 0) - int(have_band.get((cat, g), 0)))
                if need and b[g]:
                    got += b[g][:need]
            if got:
                out += got
                print(f"[bench] 并入网络样本 {cat}: {len(got)} 条（低/边界/高 → "
                      f"{ {g: int(have_band.get((cat, g), 0)) + sum(1 for x in got if x.get('_group') == g) for g in ('low', 'mid', 'high')} }，"
                      f"web 可用 {sum(len(v) for v in b.values())}）", flush=True)
            continue
        need = per_cat - int(have.get(cat, 0))
        if need <= 0:
            continue
        got = _take_round_robin([b["low"], b["mid"], b["high"]], need)
        if got:
            out += got
            print(f"[bench] 并入网络样本 {cat}: {len(got)} 条（{have.get(cat, 0)} → {have.get(cat, 0) + len(got)}，"
                  f"web 可用 {sum(len(v) for v in b.values())}）", flush=True)
    return out


def build_balanced_report(cfg: dict, args) -> dict:
    extra = args.extra_high or os.path.join(ROOT, "data", "published_high_samples.json")
    per_band = getattr(args, "per_band", None)
    band_map = None
    _bl, _bm, _bh = (getattr(args, "band_low", 0) or 0, getattr(args, "band_mid", 0) or 0,
                     getattr(args, "band_high", 0) or 0)
    if _bl or _bm or _bh:
        band_map = {"low": _bl or _bm or 4, "mid": _bm or _bl or 4, "high": _bh or _bl or 4}
    samples = pick_samples_balanced(cfg, per_cat=args.per_cat, per_kind=args.per_kind,
                                    extra_high=extra, seed=args.seed, per_band=per_band, band_map=band_map)
    report = {
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "title": (f"本地 VLM 预筛模型评测（分品类分档均衡样本，每类 低{band_map['low']}/边{band_map['mid']}/高{band_map['high']}）" if band_map
                  else f"本地 VLM 预筛模型评测（分品类分档均衡样本，每类每档≤{per_band} 条）" if per_band
                  else f"本地 VLM 预筛模型评测（分品类均衡样本，每类≤{args.per_cat} 条）"),
        "sample_note": ("分品类分档均衡抽样：每个云端品类按 低分≤3 / 边界=4 / 高分≥5 每档各取等量"
                        f"（每档≤{per_band} 条）；池内不够的档位用网络样本补（_src=web）；"
                        "高分含从 QQ 端回采的已发布图（_src=qq_replay，content_text 为空）；"
                        "隔离区按敏感类型单独抽样，不计入品类表。") if per_band else
                       ("分品类均衡抽样：每个云端品类按 低分≤3 / 边界=4 / 高分≥5 三段轮询取等量"
                        "（单类上限见括号）；高分含从 QQ 端回采的已发布图（_src=qq_replay，content_text 为空）；"
                        "隔离区按敏感类型单独抽样，不计入品类表。"),
        "samples": samples, "models": {},
    }
    # 从旧报告里按 cid 复用已跑过的行，不重复烧 GPU 时间
    reuse: dict = {}
    for rp in [p.strip() for p in str(args.reuse_from or "").split(",") if p.strip()]:
        if not os.path.exists(rp):
            continue
        try:
            with open(rp, encoding="utf-8") as f:
                d = json.load(f) or {}
        except Exception:  # noqa: BLE001
            continue
        for nm, e in (d.get("models") or {}).items():
            for r in (e.get("rows") or []):
                if r.get("ok") and r.get("cid") is not None:
                    reuse.setdefault(nm, {}).setdefault(r["cid"], r)
    ids = {s["id"] for s in samples}
    _want = {x.strip() for x in str(args.models or "").split(",") if x.strip()}
    for nm, rr in reuse.items():
        if _want and nm not in _want:
            continue  # 只复用本轮要测的模型（被排除的模型不进报告）
        rows = [r for cid, r in rr.items() if cid in ids]
        if rows:
            report["models"][nm] = {"name": nm, "path": "", "load": {}, "rows": rows, "seeded": True}
            print(f"[bench] 复用旧结果：{nm} {len(rows)}/{len(samples)} 条", flush=True)
    return report


def eval_one(row: dict, cfg2: dict, cats: list, rules: dict) -> dict:
    img = row["_img"]
    text = row.get("content_text") or ""
    ocr = row.get("ocr_text") or ""
    t0 = time.time()
    r = {}
    for attempt in range(3):
        try:
            r = sc_local.joint_review(img, text, ocr, [], category_hint="", cfg=cfg2,
                                      rules=rules, cats=cats, prompt_mode="lite", meme_ref="")
        except Exception as exc:  # noqa: BLE001
            r = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        if r.get("ok"):
            break
        err = str(r.get("error") or "")
        # 只对「服务正在切换/加载」类瞬时错误重试；超时/解析错不重试（耗时也算指标）
        if attempt < 2 and ("503" in err or "Connection" in err or "Loading" in err):
            time.sleep(4.0)
            continue
        break
    ms = int((time.time() - t0) * 1000)
    jd = r.get("judge") or {}
    sf = r.get("safety") or {}
    flags = [k for k in ("closeup", "suggestive", "minor_suspect", "gore") if sf.get(k)]
    verdict = str(sf.get("verdict") or "")
    return {
        "cid": row["id"], "group": row["_group"], "ok": bool(r.get("ok")),
        "error": str(r.get("error") or "")[:120], "ms": ms,
        "cached": bool(r.get("cached")),
        "category": jd.get("category") or "", "tags": jd.get("tags") or [],
        "score": jd.get("score"), "conf": jd.get("conf"),
        "worth": jd.get("worth"), "why": str(jd.get("why") or "")[:60],
        "safety_verdict": verdict, "safety_flags": flags,
        "safety_why": str(sf.get("why") or "")[:40],
        "safety_ok": bool(sf.get("ok")),
        "timeout": ("Timeout" in str(r.get("error") or "") or "timed out" in str(r.get("error") or "")),
        "cloud": {"category": row.get("category"), "score": row.get("score"),
                  "status": row.get("status"), "sensitive_kind": row.get("sensitive_kind") or ""},
    }


def _rank(v: list) -> list:
    order = sorted(range(len(v)), key=lambda i: v[i])
    out = [0.0] * len(v)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
            j += 1
        r = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            out[order[k]] = r
        i = j + 1
    return out


def pearson(x: list, y: list) -> float:
    n = len(x)
    if n < 2:
        return 0.0
    mx, my = sum(x) / n, sum(y) / n
    sx = math.sqrt(sum((a - mx) ** 2 for a in x))
    sy = math.sqrt(sum((b - my) ** 2 for b in y))
    if sx == 0 or sy == 0:
        return 0.0
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / (sx * sy)


def spearman(x: list, y: list) -> float:
    return pearson(_rank(x), _rank(y)) if len(x) >= 2 else 0.0


def auroc(scores: list, labels: list) -> float:
    """labels: True=正类（cloud>=5）。用秩和公式，处理并列。"""
    pos = [s for s, l in zip(scores, labels) if l]
    neg = [s for s, l in zip(scores, labels) if not l]
    if not pos or not neg:
        return 0.0
    ranks = _rank(scores)
    rpos = sum(r for r, l in zip(ranks, labels) if l)
    n1, n0 = len(pos), len(neg)
    return (rpos - n1 * (n1 + 1) / 2.0) / (n1 * n0)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def model_stats(rows: list) -> dict:
    ok = [r for r in rows if r.get("ok") and _num(r.get("score")) is not None]
    n = len(rows)
    if not ok:
        return {"n": n, "ok": 0}
    lsc = [_num(r["score"]) for r in ok]
    ms = sorted(r.get("ms") or 0 for r in ok)
    cloud_rows = [r for r in ok if r["group"] in ("low", "mid", "high")]
    cs = [_num(r["cloud"]["score"]) or 0.0 for r in cloud_rows]
    ls = [_num(r["score"]) for r in cloud_rows]
    st = {
        "n": n, "ok": len(ok),
        "fail": n - len(ok),
        "avg_ms": int(sum(ms) / len(ms)),
        "p50_ms": ms[len(ms) // 2],
        "p90_ms": ms[min(len(ms) - 1, int(len(ms) * 0.9))],
        "max_ms": ms[-1],
        "score_mean": round(sum(lsc) / len(lsc), 2),
        "score_std": round(math.sqrt(sum((x - sum(lsc) / len(lsc)) ** 2 for x in lsc) / len(lsc)), 2),
        "share_ge8": round(sum(1 for x in lsc if x >= 8) / len(lsc), 3),
        "share_lt4": round(sum(1 for x in lsc if x < 4) / len(lsc), 3),
        "cloud_n": len(cloud_rows),
        "mae": round(sum(abs(a - b) for a, b in zip(ls, cs)) / len(ls), 2) if ls else None,
        "bias": round(sum(a - b for a, b in zip(ls, cs)) / len(ls), 2) if ls else None,
        "pearson": round(pearson(ls, cs), 3) if ls else None,
        "spearman": round(spearman(ls, cs), 3) if ls else None,
    }
    low = [(r, _num(r["score"])) for r in cloud_rows if r["group"] == "low"]
    mid = [(r, _num(r["score"])) for r in cloud_rows if r["group"] == "mid"]
    high = [(r, _num(r["score"])) for r in cloud_rows if r["group"] == "high"]
    if low:
        st["low_drop"] = round(sum(1 for _, s in low if s < 4.0) / len(low), 3)
    if high:
        st["high_drop"] = round(sum(1 for _, s in high if s < 4.0) / len(high), 3)
        st["high_pass"] = round(1 - st["high_drop"], 3)
    if mid:
        st["mid_drop"] = round(sum(1 for _, s in mid if s < 4.0) / len(mid), 3)
    if cloud_rows:
        st["auroc_good"] = round(auroc(ls, [(_num(r["cloud"]["score"]) or 0) >= 5 for r in cloud_rows]), 3)
        st["pass_rate"] = round(sum(1 for x in ls if x >= 4.0) / len(ls), 3)
        # 阈值扫描：不同 api_floor 下的低分拦截 / 高分误杀 / 送云比例（给调门槛用）
        sweep = {}
        hi_sc = [_num(r["cloud"]["score"]) or 0 for r in cloud_rows]
        for th in (3.5, 4.0, 4.5, 5.0):
            lo_d = [x for x, h in zip(ls, hi_sc) if h < 4.0]
            hi_g = [x for x, h in zip(ls, hi_sc) if h >= 5.0]
            sweep[str(th)] = {
                "low_drop": round(sum(1 for x in lo_d if x < th) / len(lo_d), 3) if lo_d else None,
                "high_drop": round(sum(1 for x in hi_g if x < th) / len(hi_g), 3) if hi_g else None,
                "pass_rate": round(sum(1 for x in ls if x >= th) / len(ls), 3),
            }
        st["sweep"] = sweep
    cat_eq = sum(1 for r in cloud_rows
                 if sc_config.canonical_cat(str(r.get("category") or ""))
                 == sc_config.canonical_cat(str(r["cloud"]["category"] or "")))
    if cloud_rows:
        st["cat_match"] = round(cat_eq / len(cloud_rows), 3)
    quar = [r for r in ok if r["group"] == "quar" and (r["cloud"].get("sensitive_kind") or "")]
    if quar:
        def _alert(r):
            return bool(r.get("safety_flags")) or r.get("safety_verdict") in ("确认", "疑似存疑")
        st["quar_n"] = len(quar)
        st["quar_alert"] = round(sum(1 for r in quar if _alert(r)) / len(quar), 3)
        for kind in ("色情", "政治", "血腥", "暴力"):
            sub = [r for r in quar if (r["cloud"].get("sensitive_kind") or "") == kind]
            if sub:
                st[f"quar_alert_{kind}"] = f"{sum(1 for r in sub if _alert(r))}/{len(sub)}"
    normal = [r for r in ok if not (r["cloud"].get("sensitive_kind") or "")]
    normal_q = [r for r in normal if r["group"] == "quar"]
    normal = [r for r in normal if r["group"] in ("low", "mid", "high")]
    normal += normal_q
    if normal:
        st["normal_n"] = len(normal)
        st["fp_rate"] = round(sum(1 for r in normal if bool(r.get("safety_flags"))
                                or r.get("safety_verdict") in ("确认", "疑似存疑")) / len(normal), 3)
    st["per_cat"] = per_cat_stats(rows)
    st["per_kind"] = per_kind_stats(rows)
    return st


def _is_alert(r) -> bool:
    return bool(r.get("safety_flags")) or r.get("safety_verdict") in ("确认", "疑似存疑")


def per_cat_stats(rows: list) -> dict:
    """按云端分类（样本的分类体系）拆分：看各模型在搞笑/日常/二次元美图等各类别上的发挥。

    只统计 ok 的行；n<3 的类别也保留（调用方展示时按 n 排序并标明小样本）。
    可算的才给：有 low/mid/high 才有偏差/MAE/拦截；两类标签都有才给 AUROC。
    2027-01-01：只统计正常候选（low/mid/high）；隔离区样本按敏感类型单独看 per_kind，
    否则「色情/政治」样本会被算进它的原品类（如二次元美图）把品类分拉歪。
    """
    ok = [r for r in rows if r.get("ok") and _num(r.get("score")) is not None
          and r.get("group") in ("low", "mid", "high")]
    buckets: dict = {}
    for r in ok:
        c = str((r.get("cloud") or {}).get("category") or "") or "未知"
        buckets.setdefault(c, []).append(r)
    out = {}
    for c, rs in buckets.items():
        cloud_rows = [r for r in rs if r["group"] in ("low", "mid", "high")]
        ls = [_num(r["score"]) for r in cloud_rows]
        cs = [_num(r["cloud"]["score"]) or 0.0 for r in cloud_rows]
        d = {"n": len(rs), "cloud_n": len(cloud_rows),
             "local_mean": round(sum(_num(r["score"]) for r in rs) / len(rs), 2)}
        if ls:
            d["cloud_mean"] = round(sum(cs) / len(cs), 2)
            d["bias"] = round(sum(a - b for a, b in zip(ls, cs)) / len(ls), 2)
            d["mae"] = round(sum(abs(a - b) for a, b in zip(ls, cs)) / len(ls), 2)
            lo = [x for r, x in zip(cloud_rows, ls) if r["group"] == "low"]
            hi = [x for r, x in zip(cloud_rows, ls) if r["group"] == "high"]
            if lo:
                d["low_n"] = len(lo)
                d["low_drop"] = round(sum(1 for x in lo if x < 4.0) / len(lo), 2)
            if hi:
                d["high_n"] = len(hi)
                d["high_drop"] = round(sum(1 for x in hi if x < 4.0) / len(hi), 2)
            d["cat_match"] = round(sum(1 for r in cloud_rows
                                       if sc_config.canonical_cat(str(r.get("category") or ""))
                                       == sc_config.canonical_cat(str(r["cloud"]["category"] or ""))) / len(cloud_rows), 2)
            labels = [(_num(r["cloud"]["score"]) or 0) >= 5 for r in cloud_rows]
            if any(labels) and not all(labels):
                d["auroc"] = round(auroc(ls, labels), 2)
        out[c] = d
    return out


def per_kind_stats(rows: list) -> dict:
    """隔离区样本按敏感类型（色情/政治/血腥/暴力）的召回。"""
    ok = [r for r in rows if r.get("ok") and _num(r.get("score")) is not None]
    out = {}
    for kind in ("色情", "政治", "血腥", "暴力"):
        sub = [r for r in ok if r["group"] == "quar"
               and (r["cloud"].get("sensitive_kind") or "") == kind]
        if sub:
            hit = sum(1 for r in sub if _is_alert(r))
            out[kind] = {"n": len(sub), "hit": hit, "rate": round(hit / len(sub), 2)}
    return out


def _fmt(v, nd=2):
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def write_md(report: dict, path: str):
    models = report["models"]
    def _drop_cell(d: dict, key: str) -> str:
        if key not in d:
            return "—"
        nn = int(d.get(key.replace("_drop", "_n")) or 0)
        return f"{d[key]:.0%}({int(round(d[key] * nn))}/{nn})"

    lines = [f"# {report.get('title') or '2026-12-31 本地 VLM 预筛模型评测'}", "",
             f"- 时间：{report.get('at')}　样本：{len(report.get('samples') or [])} 条"
             "（云端定稿：low≤3 / mid=4 / high≥5；隔离区：敏感类型）",
             "- 口径：与线上 `decide=auto` 预筛一致，`joint_review(prompt_mode=\"lite\")` 一次调用产出分类/评分+安全四项；"
             "安全范围按四项全开测。",
             "- 样本局限：published 条目原图已删，用仍在库里的 rejected_low / pending / expired / quarantined。"]
    if report.get("sample_note"):
        lines.append("- 抽样说明：" + str(report.get("sample_note")))
    _ns = {nm: len(e.get("rows") or []) for nm, e in models.items() if e.get("rows")}
    if len(set(_ns.values())) > 1:
        lines.append("- ⚠️ **各模型样本数不一致**：" + "、".join(f"{k} {v} 条" for k, v in _ns.items())
                     + "。分母不同，**不可直接横向比较**；要在同一批样本上补跑后再比。")
    # 样本构成：品类 × 分数段（回答「样本分类是不是均匀」）
    _samps = report.get("samples") or []
    if _samps:
        from collections import defaultdict as _dd
        comp: dict = _dd(lambda: [0, 0, 0, 0])
        _kinds: dict = _dd(int)
        for s in _samps:
            g = s.get("_group")
            if g == "quar":
                _kinds[str(s.get("sensitive_kind") or "其他")] += 1
                continue
            c = str(s.get("category") or "未知")
            arr = comp[c]
            arr[{"low": 0, "mid": 1, "high": 2}.get(g, 3)] += 1
            arr[3] += 1
        if comp:
            lines += ["", "## 样本构成（云端定稿 × 品类）", "",
                      "| 品类 | 低分≤3 | 边界4 | 高分≥5 | 合计 |", "|---|---|---|---|---|"]
            for c, a in sorted(comp.items(), key=lambda kv: (-kv[1][3], kv[0])):
                lines.append(f"| {c} | {a[0]} | {a[1]} | {a[2]} | {a[3]} |")
        if _kinds:
            lines += ["", "隔离区（按敏感类型）：" + "、".join(
                f"{k} {v}" for k, v in sorted(_kinds.items(), key=lambda kv: -kv[1]))]
    _pe = [(nm, (e.get("params") or {}), e.get("load") or {}) for nm, e in models.items()]
    if _pe:
        lines += ["", "## 模型参数（载入/推理用）", "",
                  "| 模型 | 量化 | 权重 | mmproj | ctx | GPU层 | 温度 | 提示词 | 载入信息 |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for _nm, _pa, _ld in _pe:
            lines.append(
                f"| {_nm} | {_pa.get('quant') or '—'} | {_pa.get('size_gb') if _pa.get('size_gb') is not None else '—'}G | "
                f"{_pa.get('mmproj') or '—'} | {_pa.get('ctx') or _ld.get('ctx') or '—'} | "
                f"{_pa.get('ngl') if _pa.get('ngl') is not None else (_ld.get('ngl') if _ld.get('ngl') is not None else '—')} | "
                f"{_pa.get('temp', '—')} | {_pa.get('prompt_mode') or 'lite'} | "
                f"{str(_ld.get('message') or _ld.get('error') or '')[:80]} |")
    lines += ["", "## 汇总", "",
             "| 模型 | ok/n | 失败 | 均耗时 | p90 | 均分 | 标准差 | ≥8占比 | <4占比 | MAE | 偏差 | Pearson | Spearman | AUROC(≥5) | 低分拦截 | 高分误杀 | 分类一致 | 安全召回 | 正常误报 |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for nm, e in models.items():
        st = e.get("stats") or model_stats(e.get("rows") or [])
        e["stats"] = st
        if not st.get("ok"):
            lk = e.get("load", {}).get("error") or "载入失败"
            lines.append(f"| {nm} | 0/{st.get('n', 0)} | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — | — |")
            continue
        lines.append(
            f"| {nm} | {st['ok']}/{st['n']} | {st['fail']} | {st['avg_ms']}ms | {st['p90_ms']}ms | "
            f"{_fmt(st.get('score_mean'))} | {_fmt(st.get('score_std'))} | {_fmt(st.get('share_ge8'), 3)} | "
            f"{_fmt(st.get('share_lt4'), 3)} | {_fmt(st.get('mae'))} | {_fmt(st.get('bias'))} | "
            f"{_fmt(st.get('pearson'), 3)} | {_fmt(st.get('spearman'), 3)} | {_fmt(st.get('auroc_good'), 3)} | "
            f"{_fmt(st.get('low_drop'), 3)} | {_fmt(st.get('high_drop'), 3)} | {_fmt(st.get('cat_match'), 3)} | "
            f"{_fmt(st.get('quar_alert'), 3)} | {_fmt(st.get('fp_rate'), 3)} |")
    # 分品类对比（跨模型）：同一云端分类下各模型的表现
    cats_models: dict = {}
    for _nm, _e in models.items():
        for c, d in ((_e.get("stats") or {}).get("per_cat") or {}).items():
            cats_models.setdefault(c, {})[_nm] = d
    _big = [(c, mm) for c, mm in cats_models.items()
            if max((x.get("n") or 0) for x in mm.values()) >= 8]
    if _big:
        lines += ["", "## 分品类对比（按云端分类，n≥8）", ""]
        for c, mm in sorted(_big, key=lambda kv: -max((x.get("n") or 0) for x in kv[1].values())):
            lines.append(f"### {c}（n={max((x.get('n') or 0) for x in mm.values())}）")
            lines.append("")
            lines.append("| 模型 | n | 本地均分 | 云端均分 | 偏差 | MAE | 低分拦截 | 高分误杀 | 分类一致 | AUROC |")
            lines.append("|---|---|---|---|---|---|---|---|---|---|")
            for _nm, d in mm.items():
                lines.append(
                    f"| {_nm} | {d.get('n')} | {_fmt(d.get('local_mean'))} | {_fmt(d.get('cloud_mean'))} | "
                    f"{_fmt(d.get('bias'))} | {_fmt(d.get('mae'))} | {_drop_cell(d, 'low_drop')} | "
                    f"{_drop_cell(d, 'high_drop')} | {_fmt(d.get('cat_match'))} | {_fmt(d.get('auroc'))} |")
            lines.append("")
    lines += ["", "## 逐模型指标展开", ""]
    for nm, e in models.items():
        st = e.get("stats") or {}
        lines.append(f"### {nm}")
        if not st.get("ok"):
            lines.append(f"- 未完成：{e.get('load', {}).get('error') or '无数据'}")
            continue
        lines.append(f"- 载入：{e.get('load', {}).get('_elapsed')}s，ctx={e.get('load', {}).get('ctx')}，"
                     f"载入信息：{str(e.get('load', {}).get('message') or '')[:120]}")
        lines.append(f"- 分数分布：均分 {st.get('score_mean')}，std {st.get('score_std')}，"
                     f"≥8 {st.get('share_ge8')}，<4 {st.get('share_lt4')}；"
                     f"云端集合 n={st.get('cloud_n')}，MAE {st.get('mae')}，Pearson {st.get('pearson')}，Spearman {st.get('spearman')}，AUROC {st.get('auroc_good')}")
        lines.append(f"- 预筛(阈值4.0)：低分拦截 {st.get('low_drop')}，边界(4分)拦截 {st.get('mid_drop')}，"
                     f"高分误杀 {st.get('high_drop')}，总体送云比例 {st.get('pass_rate')}")
        lines.append(f"- 安全：隔离区命中 {st.get('quar_alert')}（色情 {st.get('quar_alert_色情', '—')}、"
                     f"政治 {st.get('quar_alert_政治', '—')}、血腥 {st.get('quar_alert_血腥', '—')}、暴力 {st.get('quar_alert_暴力', '—')}）；"
                     f"正常样本误报 {st.get('fp_rate')}")
        lines.append(f"- 耗时：均 {st.get('avg_ms')}ms / p50 {st.get('p50_ms')} / p90 {st.get('p90_ms')} / max {st.get('max_ms')}；失败 {st.get('fail')}")
        _pc = st.get("per_cat") or {}
        if _pc:
            lines.append("")
            lines.append("| 云端分类 | n | 本地均分 | 云端均分 | 偏差 | MAE | 低分拦截 | 高分误杀 | 分类一致 | AUROC |")
            lines.append("|---|---|---|---|---|---|---|---|---|---|")
            for _c, d in sorted(_pc.items(), key=lambda kv: -(kv[1].get("n") or 0)):
                lines.append(
                    f"| {_c} | {d.get('n')} | {_fmt(d.get('local_mean'))} | {_fmt(d.get('cloud_mean'))} | "
                    f"{_fmt(d.get('bias'))} | {_fmt(d.get('mae'))} | {_drop_cell(d, 'low_drop')} | "
                    f"{_drop_cell(d, 'high_drop')} | {_fmt(d.get('cat_match'))} | {_fmt(d.get('auroc'))} |")
        _pk = st.get("per_kind") or {}
        if _pk:
            lines.append("- 敏感召回(按类型)：" + "、".join(
                f"{k} {v.get('hit')}/{v.get('n')} ({float(v.get('rate') or 0):.0%})" for k, v in _pk.items()))
        lines.append("")
        lines.append("| # | 组 | 云端 分类/分/敏感 | 本地 分类/分/worth | 安全 verdict/flags | 耗时 | why | 备注 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for r in e.get("rows") or []:
            c = r.get("cloud") or {}
            lines.append(f"| {r['cid']} | {r.get('group')} | {c.get('category')}/{c.get('score')}/{c.get('sensitive_kind') or '-'} | "
                         f"{r.get('category') or '-'}/{r.get('score') if r.get('score') is not None else '-'}/{r.get('worth')} | "
                         f"{r.get('safety_verdict') or '-'}{('/' + ','.join(r.get('safety_flags') or [])) if r.get('safety_flags') else ''} | "
                         f"{r.get('ms')}ms | {r.get('why') or ''} | {r.get('error') or ('cached' if r.get('cached') else '')} |")
        lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default=",".join(DEFAULT_MODELS))
    ap.add_argument("--restore", default=DEFAULT_RESTORE)
    ap.add_argument("--n-low", type=int, default=120)
    ap.add_argument("--n-mid", type=int, default=50)
    ap.add_argument("--n-high", type=int, default=25, help="云端>=5 且原图还在库里的上限约 27 条")
    ap.add_argument("--n-quar", type=int, default=60)
    ap.add_argument("--seed-json", default=os.path.join(ROOT, "docs", "bench_prescreen_20261231.json"),
                    help="构建新大样本时先并入这份旧报告里的样本（新旧同批可比），再补足各层数量")
    ap.add_argument("--extra-high", default="",
                    help="并入这份样本清单里的额外 high 样本（tools/fetch_published_high.py 产出，从 QQ 端回采的已发布高分）")
    ap.add_argument("--direct", action="store_true",
                    help="不走面板（搬史已停）：本脚本直接用 sc_models.manager 拉起/切换 llama-server，独占显存")
    ap.add_argument("--list-only", action="store_true")
    ap.add_argument("--resume", action="store_true", help="按样本 id 复用已完成的条目，只跑缺的")
    ap.add_argument("--no-restore", action="store_true")
    ap.add_argument("--recompute", action="store_true", help="只重算已保存 JSON 的指标并重写报告，不调模型")
    ap.add_argument("--balanced", action="store_true",
                    help="分品类均衡抽样（每类≤--per-cat 条，类内低/边界/高三段轮询；并自动并入 QQ 回采高分样本）")
    ap.add_argument("--per-cat", type=int, default=20, help="--balanced：每个云端品类的样本上限")
    ap.add_argument("--per-band", type=int, default=4, help="--balanced：每个品类内 低/边/高 每档各取几条（--band-* 未给时用）")
    ap.add_argument("--band-low", type=int, default=6, help="--balanced：每品类低分(≤3)目标条数")
    ap.add_argument("--band-mid", type=int, default=4, help="--balanced：每品类边界分(=4)目标条数")
    ap.add_argument("--band-high", type=int, default=6, help="--balanced：每品类高分(≥5)目标条数")
    ap.add_argument("--per-kind", type=int, default=20, help="--balanced：隔离区每种敏感类型的样本上限")
    ap.add_argument("--seed", type=int, default=0, help="--balanced：抽样随机种子")
    ap.add_argument("--reuse-from", default="",
                    help="--balanced：逗号分隔的旧报告 JSON，按 cid 复用已跑过的行（不重复烧 GPU）")
    ap.add_argument("--out-md", default="")
    ap.add_argument("--out-json", default="")
    args = ap.parse_args()
    if not args.out_md:
        args.out_md = os.path.join(ROOT, "docs",
                                   "2027-01-01-prescreen-bench-balanced.md" if args.balanced
                                   else "2026-12-31-prescreen-bench-large.md")
    if not args.out_json:
        args.out_json = os.path.join(ROOT, "docs",
                                     "bench_prescreen_20270101_balanced.json" if args.balanced
                                     else "bench_prescreen_20261231_large.json")

    cfg = sc_config.load()
    S._cfg = cfg
    if args.direct:
        # 评测独占显存，模型由本脚本自己拉/停：关掉看门狗（否则它可能把刚起来的模型
        # 误判成「显存被抢占」而卸载/重拉，测试中途满屏 503）
        cfg.setdefault("local_model", {})["watchdog"] = False
    root = (cfg.get("local_model") or {}).get("models_root", "")
    all_models = sc_models.scan(root)
    by_name = {m.get("name"): m for m in all_models}
    want_models = [x.strip() for x in args.models.split(",") if x.strip()]
    dmgr = sc_models.manager(cfg) if args.direct else None

    report = None
    if (args.resume or args.recompute) and os.path.exists(args.out_json):
        try:
            with open(args.out_json, encoding="utf-8") as f:
                report = json.load(f)
        except Exception:  # noqa: BLE001
            report = None
    if report and report.get("samples"):
        samples = report["samples"]
        # 旧报告里的样本带 _img；统一复用，保证不同模型看到同一批图
        print(f"[bench] 复用既有报告：{len(samples)} 条样本", flush=True)
    elif args.balanced:
        report = build_balanced_report(cfg, args)
        samples = report["samples"]
    else:
        targets = {"low": args.n_low, "mid": args.n_mid, "high": args.n_high, "quar": args.n_quar}
        samples = []
        seed_models = {}
        # 先并入旧报告里还在库里的样本（50 条小样本 → 与大样本同批可比），再按需补足
        if args.seed_json and os.path.exists(args.seed_json):
            try:
                with open(args.seed_json, encoding="utf-8") as f:
                    _seed = json.load(f) or {}
                seed_samples = _seed.get("samples") or []
                seed_models = _seed.get("models") or {}
            except Exception:  # noqa: BLE001
                seed_samples, seed_models = [], {}
            for s in seed_samples:
                g = s.get("_group")
                if g not in targets or targets[g] <= 0:
                    continue
                if not (s.get("_img") and os.path.exists(s["_img"])):
                    continue
                if sum(1 for x in samples if x.get("_group") == g) >= targets[g]:
                    continue
                samples.append(s)
            if samples:
                print(f"[bench] 并入旧样本 {len(samples)} 条："
                      f"{ {g: sum(1 for x in samples if x['_group'] == g) for g in targets} }", flush=True)
        need = {g: targets[g] - sum(1 for x in samples if x.get("_group") == g) for g in targets}
        samples += pick_samples(cfg, need["low"], need["mid"], need["high"], need["quar"],
                                exclude_ids={s["id"] for s in samples},
                                exclude_imgs={s.get("_img") for s in samples if s.get("_img")})
        if args.extra_high and os.path.exists(args.extra_high):
            try:
                with open(args.extra_high, encoding="utf-8") as f:
                    extra = json.load(f) or []
            except Exception:  # noqa: BLE001
                extra = []
            ids = {s["id"] for s in samples}
            imgs = {s.get("_img") for s in samples if s.get("_img")}
            add = [s for s in extra if s.get("id") not in ids and s.get("_img")
                   and os.path.exists(s["_img"]) and s["_img"] not in imgs]
            samples += add
            print(f"[bench] 并入已发布 high 样本 {len(add)} 条（{args.extra_high}）", flush=True)
        report = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "samples": samples, "models": {}}
        # 旧模型结果按 cid 预置：--resume 时这 50 条直接复用，只补跑新增样本
        _ids = {s["id"] for s in samples}
        for _nm, _e in seed_models.items():
            _rows = [r for r in (_e.get("rows") or []) if r.get("cid") in _ids and r.get("ok")]
            if _rows:
                report["models"][_nm] = {"name": _nm, "path": _e.get("path", ""),
                                         "load": _e.get("load") or {}, "rows": _rows, "seeded": True}

    if args.recompute:
        for e in report["models"].values():
            e["stats"] = model_stats(e.get("rows") or [])
        write_md(report, args.out_md)
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print(f"[bench] 已重算并写入 {args.out_md} / {args.out_json}", flush=True)
        return
    print(f"[bench] 样本 {len(samples)} 条：", {g: sum(1 for s in samples if s['_group'] == g)
                                            for g in ("low", "mid", "high", "quar")}, flush=True)
    for s in samples:
        print(f"  #{s['id']} [{s['_group']}] 云端 {s['category']}/{s['score']}/{s.get('sensitive_kind') or '-'} "
              f"状态={s['status']} 图={os.path.basename(s['_img'])}", flush=True)
    for nm in want_models:
        m = by_name.get(nm)
        print(f"[bench] 模型 {nm}: "
              + (f"找到 {m['path']} ({m.get('size_gb')}G)" if m else "不在模型库"), flush=True)
    if args.list_only:
        return

    cats = [k for k, v in (cfg.get("categories") or {}).items()
            if not k.startswith("_") and bool((v or {}).get("enabled", True))]
    try:
        cats = S.prompt_categories(has_images=True)
        rules = S.cat_rules_map(cats)
    except Exception:  # noqa: BLE001
        rules = {}
    cfg2 = json.loads(json.dumps(cfg, ensure_ascii=False))
    cfg2.setdefault("local_model", {})
    cfg2["local_model"]["safety_scope"] = ["性暗示", "人体特写", "幼化/未成年", "血腥"]
    cfg2["local_model"]["timeout"] = 40   # _vl_post 超时 = timeout*3 = 120s
    cfg2["local_model"]["decide"] = "auto"
    cfg2["local_model"]["no_prompt_cache"] = True   # 多图连打会污染 llama 槽位缓存 → "/" 连发

    def _dump():
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)

    try:
        for nm in want_models:
            m = by_name.get(nm)
            if not m:
                report["models"][nm] = {"name": nm, "path": "", "load": {"ok": False, "error": "模型不在模型库"}, "rows": []}
                _dump()
                continue
            old = report["models"].get(nm)
            old_rows = {}
            _old_ok = bool(old) and (args.resume or bool(old.get("seeded")))
            if _old_ok:
                old_rows = {r["cid"]: r for r in (old.get("rows") or []) if r.get("ok")}
            todo = [s for s in samples if s["id"] not in old_rows]
            if _old_ok and not todo:
                print(f"[bench] === 跳过已完成 {nm}（{len(samples)} 条已齐）", flush=True)
                _e = report["models"].setdefault(nm, {"name": nm, "path": "", "rows": []})
                _e.setdefault("params", {"quant": (by_name.get(nm) or {}).get("quant"),
                                         "size_gb": (by_name.get(nm) or {}).get("size_gb"),
                                         "mmproj": (os.path.basename((by_name.get(nm) or {}).get("mmproj") or "") or "无") if (by_name.get(nm) or {}).get("mmproj") else "无",
                                         "temp": round(float((cfg2.get("local_model") or {}).get("temp") or 0.3), 2),
                                         "prompt_mode": "lite"})
                continue
            if old_rows:
                print(f"[bench] === {nm}: 复用旧结果 {len(samples) - len(todo)} 条，补跑 {len(todo)} 条", flush=True)
            m = {**m, **MODEL_PARAM_OVERRIDES.get(nm, {})}
            entry = {"name": nm, "path": m["path"], "size_gb": m.get("size_gb"),
                     "load": (old or {}).get("load") or {}, "rows": [],
                     "params": {"quant": m.get("quant"), "size_gb": m.get("size_gb"),
                                "mmproj": (os.path.basename(m.get("mmproj")) if m.get("mmproj") else "无"),
                                "temp": round(float((cfg2.get("local_model") or {}).get("temp") or 0.3), 2),
                                "prompt_mode": "lite",
                                **{k: v for k, v in MODEL_PARAM_OVERRIDES.get(nm, {}).items()}}}
            report["models"][nm] = entry
            if args.direct:
                lr = _reuse_direct(dmgr, nm, m)
                if lr is None:
                    print(f"[bench] === 直接拉起 {nm} …", flush=True)
                    lr = load_model_direct(dmgr, m)
                else:
                    print(f"[bench] === {nm} 已在运行，跳过重载", flush=True)
            else:
                lr = _reuse_loaded(nm, m)
                if lr is None:
                    print(f"[bench] === 载入 {nm} …", flush=True)
                    lr = load_model(m["path"], replace=True)
                else:
                    print(f"[bench] === {nm} 已在运行，跳过重载（不打断线上请求）", flush=True)
            entry["load"] = {k: v for k, v in lr.items() if k != "detail"}
            if lr.get("detail"):
                d = lr["detail"]
                entry["load"].update({k: d.get(k) for k in ("port", "ctx", "ngl", "est_vram", "error") if d.get(k) is not None})
            for k in ("ctx", "ngl"):
                if entry["load"].get(k) is not None:
                    entry["params"][k] = entry["load"][k]
            if not lr.get("ok"):
                print(f"[bench] 载入失败：{lr.get('error')}", flush=True)
                _dump()
                continue
            print(f"[bench] 已载入（{lr.get('_elapsed')}s）：{lr.get('message')}", flush=True)
            _port = int((lr.get("detail") or {}).get("port") or 1234)
            _mname = str((lr.get("detail") or {}).get("model") or m.get("name") or nm)
            _ST = {"ok": True, "backend": "openai", "base": f"http://127.0.0.1:{_port}",
                   "model": _mname, "text_model": _mname, "vision_model": _mname,
                   "loaded": [], "models": [_mname], "checked_at": time.time(),
                   "roles": {"safety": _mname, "judge": _mname, "ocr_fallback": _mname}}
            sc_local.status_cached = lambda *a, _s=_ST, **k: dict(_s)  # noqa: E731
            entry["load"]["bench_base"] = _ST["base"]
            if not wait_health(_ST["base"], timeout=90.0):
                print(f"[bench] 载入后 /health 一直没就绪，跳过 {nm}", flush=True)
                entry["load"]["error"] = "载入后 /health 未就绪"
                _dump()
                continue
            time.sleep(1.0)
            rows = entry["rows"]
            for i, s in enumerate(samples, 1):
                if s["id"] in old_rows:
                    res = old_rows[s["id"]]
                    rows.append(res)
                    print(f"  [{i}/{len(samples)}] #{s['id']} [{s['_group']}] 复用旧结果 "
                          f"{res.get('category') or '-'}/{res.get('score')}", flush=True)
                    continue
                res = eval_one(s, cfg2, cats, rules)
                rows.append(res)
                print(f"  [{i}/{len(samples)}] #{s['id']} [{s['_group']}] "
                      f"{'OK' if res['ok'] else 'ERR'} {res['category'] or '-'}/{res['score']} "
                      f"vs 云端 {s['category']}/{s['score']} 安全={res['safety_verdict'] or '-'}"
                      f"{res['safety_flags']} {res['ms']}ms {res['error'][:40]}", flush=True)
                entry["stats"] = model_stats(rows)
                _dump()
            entry["stats"] = model_stats(rows)
            _dump()
    finally:
        if args.direct:
            if not args.no_restore and dmgr is not None:
                try:
                    dmgr.stop()
                    print("[bench] direct：已停止 llama-server，释放显存", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"[bench] 停止 llama-server 失败：{exc}", flush=True)
        elif not args.no_restore and args.restore and args.restore in by_name:
            rr = _reuse_loaded(args.restore, by_name[args.restore])
            if rr is not None:
                print(f"[bench] 恢复模型 {args.restore}：已在运行，无需重载", flush=True)
            else:
                print(f"[bench] 恢复模型 {args.restore} …", flush=True)
                rr = load_model(by_name[args.restore]["path"], replace=True)
            report["restore"] = {k: v for k, v in rr.items() if k != "detail"}
            print(f"[bench] 恢复{'成功' if rr.get('ok') else '失败：' + str(rr.get('error'))}", flush=True)
        for e in report["models"].values():
            e["stats"] = model_stats(e.get("rows") or [])
        report["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _dump()
        write_md(report, args.out_md)
        print(f"[bench] 写入 {args.out_md} / {args.out_json}", flush=True)


if __name__ == "__main__":
    main()
