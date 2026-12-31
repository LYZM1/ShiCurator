#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从网上（百度图片搜索）给评测的「小品类」补样本（2027-01-01）。

背景：分品类均衡抽样里，三次元美图/知识/故事/争议/影视截图 在候选池+QQ回采里
凑不够每类 20 条（三次元美图 5、知识 10、故事 11、争议 11、影视截图 18）。
做法：
  1) 按品类关键词 → 百度图片搜索（image.baidu.com/search/acjson）拿候选缩略图直链；
  2) 下载、PIL 校验（分辨率/格式）、md5 去重（对照 data/images、data/published_high、
     已抓过的 web 样本）；候选图只放内存/临时文件，被拒的不落盘（不留垃圾文件）；
  3) 用云端 llm_score（跟候选池的「云端定稿」同一套口径、同一个提示词，只传图不传文）
     打标，只留 云端分类 == 目标品类 且 不涉敏感 的；
  4) 写入 data/web_samples.json（bench_prescreen --balanced 自动按缺口并入），
     图片落 data/web_samples/<品类>/<md5>.jpg。

敏感品类（政治/血腥/毒品/色情）不抓：不从网上主动采这类素材。

用法：
  python tools/fetch_web_samples.py --dry-run          # 只算缺口，不抓
  python tools/fetch_web_samples.py --cats 影视截图     # 只补一类
  python tools/fetch_web_samples.py --cats 知识 --need 5
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import queue
import re
import sys
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import requests  # noqa: E402
import urllib3  # noqa: E402
from PIL import Image  # noqa: E402

import sc_config  # noqa: E402
import shicurator as S  # noqa: E402

urllib3.disable_warnings()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
REPORT_DEFAULT = os.path.join(ROOT, "docs", "bench_prescreen_20270101_balanced.json")
OUT_DEFAULT = os.path.join(ROOT, "data", "web_samples.json")
DIR_DEFAULT = os.path.join(ROOT, "data", "web_samples")

# 每个小品类给几组搜索词（按「云端判官也能认成这个品类」来选词）。
QUERIES = {
    "三次元美图": [
        "女生 写真 高清 壁纸",
        "街拍 美女 高清",
        "coser 正片 写真",
        "男生 写真 高清 帅气",
        "人像摄影 美女 高清",
        "氛围感 人像 写真 高清",
        "古风 汉服 写真 高清",
        "女生 日常 自拍 生活照",
        "路人 街拍 随手拍",
        "男生 日常 穿搭 照片",
        "素颜 自拍 生活照",
    ],
    "知识": [
        "冷知识 科普 图",
        "冷知识 长图",
        "科普 信息图 中文",
        "生活小技巧 图解",
        "一张图看懂 科普",
        "一张图 读懂 知识",
        "冷知识 图片 带文字",
        "科学 知识 图解 中文",
    ],
    "故事": [
        "知乎 故事 截图",
        "知乎 回答 故事 长图",
        "知乎 提问 截图 情感",
        "贴吧 故事 长图 截图",
        "网友 经历 长图 故事 全文",
        "情感 故事 长图 文字",
        "小说 片段 截图 文字",
        "离谱 经历 长文 截图",
    ],
    "争议": [
        "知乎 如何看待 截图",
        "微博 评论区 争论 截图",
        "网友 互撕 截图 长图",
        "贴吧 争论 截图",
        "评论区 吵翻天 截图",
        "游戏 社区 争论 截图",
        "观点 对立 评论区 截图",
        "抖音 评论区 争论 截图",
        "小红书 评论区 吵 截图",
        "豆瓣 小组 争论 截图",
        "B站 评论区 争论 截图",
        "知乎 争议 回答 截图",
    ],
    "影视截图": [
        "电影 名场面 截图",
        "电视剧 截图 台词",
        "电影 台词 截图 高清",
        "影视剧 经典 截图",
        "电影 截图 字幕 高清",
        "国产剧 截图 台词",
        "韩剧 截图 台词",
        "老电影 画面 截图",
        "动漫电影 截图 台词",
    ],
    "二次元美图": [
        "二次元 头像 简笔 可爱",
        "动漫 线稿 插画 简单",
        "可爱的 二次元 插画 日常",
        "动漫 少女 插画 清新",
    ],
    "日常": [
        "生活 趣事 朋友圈 截图",
        "生活 记录 文案 图 日常",
        "朋友圈 日常 分享 截图",
        "日常 随手拍 生活 碎片",
        "生活 小确幸 图文",
        "朋友圈 沙雕 日常 截图",
        "生活 翻车 朋友圈 截图",
        "社死 日常 经历 截图",
        "日常 吐槽 生活 截图",
    ],
    "离谱": [
        "离谱 事情 截图",
        "离谱 设计 吐槽 图",
        "离谱 新闻 标题 截图",
        "离谱 买家秀 图片",
        "离谱 操作 现场 图",
        "离谱 经历 截图 吐槽",
        "离谱 事件 吐槽 截图",
        "网购 离谱 买家秀 图",
        "离谱 装修 翻车 图",
        "离谱 招牌 翻译 图",
        "离谱 对比 图",
        "离谱 考试 答案 截图",
    ],
    "见闻": [
        "奇闻 趣事 图",
        "街头 见闻 照片",
        "生活 见闻 分享 图",
        "世界 奇闻 图片",
        "罕见 自然 现象 图",
    ],
}

_print_lock = threading.Lock()


def plog(msg: str) -> None:
    with _print_lock:
        print(f"{datetime.now():%H:%M:%S} [web] {msg}", flush=True)


def baidu_urls(q: str, pn: int = 0, rn: int = 30) -> list:
    """百度图片搜索（acjson 接口）→ 缩略图直链列表（img*.baidu.com 500px 宽）。

    注：必应 cn.bing.com/images/async 在本机实测返回的是与查询无关的缓存图（樱花/车标），
    不可用；百度这个接口返回的结果标题与查询吻合，缩略图可直接下载。
    """
    try:
        r = requests.get("https://image.baidu.com/search/acjson",
                         params={"tn": "resultjson_com", "ipn": "rj", "word": q, "pn": pn,
                                 "rn": rn, "ie": "utf-8", "oe": "utf-8"},
                         headers={"User-Agent": UA, "Referer": "https://image.baidu.com/"},
                         timeout=20, verify=False)
        if r.status_code != 200:
            return []
        out, seen = [], set()
        for m in re.findall(r'"thumbURL":"(http.*?)"', r.text):
            u = m.replace("\\/", "/").strip()
            if u.startswith("http") and u not in seen:
                seen.add(u)
                out.append(u)
        return out
    except Exception as exc:  # noqa: BLE001
        plog(f"搜索失败 {q!r}: {type(exc).__name__}")
        return []


def dl_image(url: str, timeout: float = 12.0):
    """下载并校验图片 → (jpeg_bytes, md5) 或 None（只在内存处理，不落盘）。"""
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Referer": "https://image.baidu.com/"},
                         timeout=timeout, verify=False)
        if r.status_code != 200:
            return None
        b = r.content
        if not (8 * 1024 <= len(b) <= 8 * 1024 * 1024):
            return None
        im = Image.open(io.BytesIO(b))
        im.load()
        w, h = im.size
        if min(w, h) < 200 or max(w, h) > 6000:
            return None
        if max(w, h) / max(1, min(w, h)) > 4.0:
            return None
        im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=88, optimize=True)
        data = buf.getvalue()
        return data, hashlib.md5(data).hexdigest()
    except Exception:  # noqa: BLE001
        return None


def _md5_file(path: str) -> str:
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for blk in iter(lambda: f.read(1 << 20), b""):
                h.update(blk)
        return h.hexdigest()
    except OSError:
        return ""


def load_seen_md5(extra_dirs=()) -> set:
    out = set()
    for d in [os.path.join(ROOT, "data", "images"), os.path.join(ROOT, "data", "published_high")] + list(extra_dirs):
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            for fn in files:
                if fn.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")):
                    h = _md5_file(os.path.join(root, fn))
                    if h:
                        out.add(h)
    return out


def label_one(path: str) -> dict:
    try:
        return S.llm_score("", [path]) or {}
    except Exception as exc:  # noqa: BLE001
        return {"category": "", "score": 0, "sensitive_kind": "",
                "reason": f"err {type(exc).__name__}: {str(exc)[:60]}"}


def compute_band_need(report: str, per_cat: int, per_band: int, cats: list) -> dict:
    """按 (品类, 分档) 统计缺口：{cat: {"low": n, "mid": n, "high": n}}。

    与 bench_prescreen 用同一套均衡抽样（池内 + QQ 回采 + 已并入的 web 样本），
    所以缺口 = 每档 per_band 条减去当前样本里该档已有的数量。
    """
    import bench_prescreen as B
    from collections import Counter
    cfg = sc_config.load()
    eh = os.path.join(ROOT, "data", "published_high_samples.json")
    sel = B.pick_samples_balanced(cfg, per_cat=per_cat, per_kind=20, seed=0, per_band=per_band,
                                  extra_high=eh if os.path.exists(eh) else "")
    cnt = Counter()
    for x in sel:
        if x.get("_group") == "quar":
            continue
        try:
            sc = float(x.get("score"))
        except Exception:  # noqa: BLE001
            continue
        g = "low" if sc <= 3 else ("mid" if sc == 4 else "high")
        cnt[(x.get("category"), g)] += 1
    need = {}
    for c in cats:
        if c in QUERIES:
            need[c] = {g: max(0, per_band - int(cnt.get((c, g), 0))) for g in ("low", "mid", "high")}
    return need


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cats", default="三次元美图,知识,故事,争议,影视截图")
    ap.add_argument("--report", default=REPORT_DEFAULT)
    ap.add_argument("--per-cat", type=int, default=20)
    ap.add_argument("--per-band", type=int, default=4, help="每品类每档（低/边界/高）目标条数")
    ap.add_argument("--need", default="", help="（旧参数，已忽略：改用 --per-band 按档补缺口）")
    ap.add_argument("--max-cand", type=int, default=45, help="每个品类最多取多少张候选去云端打标")
    ap.add_argument("--workers", type=int, default=3, help="云端打标并发")
    ap.add_argument("--per-query", type=int, default=2, help="同一个搜索词最多收几条（避免一类样本全是同源图）")
    ap.add_argument("--out", default=OUT_DEFAULT)
    ap.add_argument("--out-dir", default=DIR_DEFAULT)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cats = [c.strip() for c in args.cats.split(",") if c.strip()]
    band_need = compute_band_need(args.report, args.per_cat, args.per_band, cats)
    plog(f"分档缺口（每档目标 {args.per_band}）：{ {k: {g: n for g, n in v.items() if n > 0} for k, v in band_need.items()} }")
    if args.dry_run:
        return

    cfg = sc_config.load()
    S._cfg = cfg
    S.record_usage = lambda *a, **k: None  # 打标是评测成本，不污染线上用量统计

    out = []
    if os.path.exists(args.out):
        try:
            with open(args.out, encoding="utf-8") as f:
                out = json.load(f) or []
        except Exception:  # noqa: BLE001
            out = []
    seen_md5 = load_seen_md5([args.out_dir])
    for s in out:
        p = s.get("_img")
        if p and os.path.exists(p):
            seen_md5.add(_md5_file(p))
    state = {"next_id": max([int(s.get("id") or 0) for s in out if str(s.get("id", "")).isdigit()] + [900000]) + 1}
    io_lock = threading.Lock()

    def save_out():
        tmp = args.out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        os.replace(tmp, args.out)

    tmpdir = os.path.join(args.out_dir, "_tmp")
    os.makedirs(tmpdir, exist_ok=True)

    for cat in cats:
        band_room = {g: int(n) for g, n in (band_need.get(cat) or {}).items() if int(n) > 0}
        room = sum(band_room.values())
        if room <= 0:
            plog(f"{cat}：分档缺口已补齐，跳过")
            continue
        qs = QUERIES.get(cat) or []
        per_q = []
        for q in qs:
            arr = []
            for pn in (0, 30):
                arr += baidu_urls(q, pn)
            per_q.append((q, arr))
        # 各搜索词的结果轮流交错（否则前 max-cand 张全来自第一个词，同源太多/全灭）
        urls = []
        i = 0
        while any(i < len(a) for _, a in per_q):
            for qq, arr in per_q:
                if i < len(arr):
                    urls.append((arr[i], qq))
            i += 1
        # URL 去重
        seen_u, uu = set(), []
        for u, q in urls:
            if u not in seen_u:
                seen_u.add(u)
                uu.append((u, q))
        plog(f"=== {cat}: 分档缺口 {band_room}（共 {room} 条），候选 URL {len(uu)} 个")
        if not uu:
            continue

        # 下载到内存（并发 6），按 md5 去重（先占位，避免重复下载同一张）
        cdir = os.path.join(args.out_dir, cat)
        os.makedirs(cdir, exist_ok=True)
        cands: list = []
        cands_lock = threading.Lock()

        def _try(uq):
            u, q = uq
            with cands_lock:
                if len(cands) >= args.max_cand:
                    return
            got = dl_image(u)
            if not got:
                return
            data, md5 = got
            with cands_lock:
                if md5 in seen_md5 or len(cands) >= args.max_cand:
                    return
                seen_md5.add(md5)
                cands.append({"data": data, "md5": md5, "url": u, "query": q})

        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(_try, uu))
        plog(f"{cat}: 下到有效新图 {len(cands)} 张，开始云端打标（{args.workers} 并发）")

        # 云端打标：每个 worker 只用自己的临时文件（被拒的直接被下一张覆盖，不产生删除操作）
        q: "queue.Queue" = queue.Queue()
        for c in cands:
            q.put(c)
        got = {"n": 0}
        got_q: dict = {}
        got_band: dict = {}

        def _band_done() -> bool:
            return all(got_band.get(g, 0) >= n for g, n in band_room.items())

        def _worker(slot: int):
            tp = os.path.join(tmpdir, f"w{slot}.jpg")
            while True:
                with io_lock:
                    if _band_done():
                        return
                try:
                    c = q.get_nowait()
                except queue.Empty:
                    return
                qq = c["query"]
                with io_lock:
                    if args.per_query and got_q.get(qq, 0) >= args.per_query:
                        continue
                with open(tp, "wb") as f:
                    f.write(c["data"])
                r = label_one(tp)
                rc = str(r.get("category") or "").strip()
                sk = str(r.get("sensitive_kind") or "").strip()
                sc = r.get("score")
                why = str(r.get("reason") or "")[:60]
                ok = (rc == cat) and (not sk) and isinstance(sc, int)
                if ok:
                    band = "low" if sc <= 3 else ("mid" if sc == 4 else "high")
                    with io_lock:
                        if got_band.get(band, 0) >= band_room.get(band, 0) or (args.per_query and got_q.get(qq, 0) >= args.per_query):
                            continue
                        rid = state["next_id"]
                        state["next_id"] += 1
                        fpath = os.path.join(cdir, c["md5"][:16] + ".jpg")
                        with open(fpath, "wb") as f:
                            f.write(c["data"])
                        rec = {
                            "id": rid, "status": "web", "category": cat, "score": sc,
                            "ocr_text": "", "extra": "", "sensitive_kind": "", "safety_role": "unknown",
                            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "engine": "cloud", "content_text": "",
                            "image_path": fpath, "image_paths": json.dumps([fpath], ensure_ascii=False),
                            "_img": fpath, "_nimg": 1, "_group": band, "_src": "web",
                            "web_url": c["url"], "web_query": qq, "reason": why,
                        }
                        out.append(rec)
                        save_out()
                        got["n"] += 1
                        got_band[band] = got_band.get(band, 0) + 1
                        got_q[qq] = got_q.get(qq, 0) + 1
                        plog(f"{cat} [{got_band[band]}/{band_room[band]} {band}] ✓ #{rid} {rc}/{sc} | {why}")
                elif rc or sk:
                    plog(f"{cat} × 判成 {rc or '-'}/{sc}/{sk or '-'} | {why}")

        ths = [threading.Thread(target=_worker, args=(i,), daemon=True)
               for i in range(max(1, args.workers))]
        for t in ths:
            t.start()
        for t in ths:
            t.join()

    with io_lock:
        save_out()
    from collections import Counter
    c = Counter(s.get("category") for s in out)
    plog(f"完成：共 {len(out)} 条 web 样本 → {args.out}；{dict(c)}")


if __name__ == "__main__":
    main()
