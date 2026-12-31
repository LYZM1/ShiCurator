# -*- coding: utf-8 -*-
"""从 QQ 端补采已发布（published）高分消息的原图（2026-12-31）。

背景：published 时 raw_messages 行被删、原图也删了，库里 high 层只剩 25 条左右样本；
但 candidate_pool 还留着 `sent_message_id` / `sent_ids`（发到目标群的消息 id），
通过 OneBot `get_msg` → 图片段 `file` → `get_image` → QQ 多媒体 URL 下载，就能把原图取回来。
实测 2026-12-12 之后的条目都能取回（更早的 sent_message_id 为 NULL，取不到）。

输出：
  data/published_high/<cid>_<hash8>.<ext>   下载的原图
  data/published_high_meta.json             全量明细（含 reason / ocr_text 等）
  data/published_high_samples.json          bench_prescreen 可直接并入的 high 层样本清单

用法：
  python tools/fetch_published_high.py --limit 10          # 试跑
  python tools/fetch_published_high.py                     # 全量（可重复执行，断点续采）
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sqlite3
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import requests  # noqa: E402
import yaml  # noqa: E402


def load_onebot(cfg_path: str) -> tuple[str, str]:
    with open(cfg_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    return str(cfg.get("snowluma_ws") or "ws://127.0.0.1:3001"), str(cfg.get("snowluma_token") or "")


class Bot:
    def __init__(self, ws_url: str, token: str) -> None:
        import websocket  # 延迟导入，--dry-run 不需要
        url = ws_url
        if token:
            url += ("&" if "?" in url else "?") + "access_token=" + token
        self.ws = websocket.create_connection(url, timeout=15)
        self.ws.settimeout(15)

    def call(self, action: str, params: dict, timeout: float = 15.0) -> dict:
        echo = uuid.uuid4().hex[:8]
        self.ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
        self.ws.settimeout(timeout)
        for _ in range(200):
            try:
                m = json.loads(self.ws.recv())
            except Exception as exc:  # noqa: BLE001
                return {"status": "err", "_err": str(exc)[:80]}
            if isinstance(m, dict) and m.get("echo") == echo:
                return m
        return {"status": "err", "_err": "echo timeout"}

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass


def _mids(row) -> list:
    out = []
    if row["sent_message_id"]:
        out.append(int(row["sent_message_id"]))
    try:
        for x in json.loads(row["sent_ids"] or "[]"):
            if x is None:
                continue
            xi = int(x)
            if xi not in out:
                out.append(xi)
    except Exception:  # noqa: BLE001
        pass
    return out


def _expand_segs(bot: Bot, segs, depth: int = 0):
    """展开消息段：forward（合并转发）节点里的图片也要取（2708 就是这种）。"""
    out = []
    if not isinstance(segs, list):
        return out
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        t = seg.get("type")
        if t == "image":
            out.append(seg)
        elif t == "forward" and depth < 2:
            fid = str((seg.get("data") or {}).get("id") or "")
            if not fid:
                continue
            r = bot.call("get_forward_msg", {"id": fid})
            for node in ((r.get("data") or {}).get("messages") or []):
                msg = node.get("message")
                if isinstance(msg, dict):
                    msg = [msg]
                out.extend(_expand_segs(bot, msg or [], depth + 1))
    return out


def fetch_one(bot: Bot, row, out_dir: str, delay: float = 0.25) -> dict:
    """返回 {ok, path, bytes, mid, why}。"""
    for mid in _mids(row):
        r = bot.call("get_msg", {"message_id": mid})
        if r.get("status") != "ok":
            continue
        d = r.get("data") or {}
        segs = d.get("message") or []
        if not isinstance(segs, list):
            continue
        for seg in _expand_segs(bot, segs):
            dd = seg.get("data") or {}
            f = str(dd.get("file") or "")
            url = str(dd.get("url") or "")
            gi = bot.call("get_image", {"file": f}) if f else {}
            u = str((gi.get("data") or {}).get("url") or url)
            if not u:
                continue
            try:
                resp = requests.get(u, timeout=25, headers={"User-Agent": "Mozilla/5.0"})
            except Exception:  # noqa: BLE001
                continue
            if resp.status_code != 200 or not resp.content:
                continue
            time.sleep(delay)
            try:
                from PIL import Image
                img = Image.open(io.BytesIO(resp.content))
                fmt = (img.format or "JPEG").lower()
                img.verify()
            except Exception:  # noqa: BLE001
                continue
            ext = {"jpeg": "jpg", "gif": "gif", "png": "png", "webp": "webp", "bmp": "bmp"}.get(fmt, "jpg")
            h = hashlib.md5(resp.content).hexdigest()[:8]
            name = f"{row['id']}_{h}.{ext}"
            path = os.path.join(out_dir, name)
            with open(path, "wb") as fo:
                fo.write(resp.content)
            return {"ok": True, "path": path, "bytes": len(resp.content), "mid": mid, "why": ""}
    return {"ok": False, "path": "", "bytes": 0, "mid": 0, "why": "get_msg/get_image 均未取到图片"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--cid", type=int, default=0, help="只采指定 candidate id")
    ap.add_argument("--config", default=os.path.join(ROOT, "config.yaml"))
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "shicurator.db"))
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "data", "published_high"))
    ap.add_argument("--out-meta", default=os.path.join(ROOT, "data", "published_high_meta.json"))
    ap.add_argument("--out-samples", default=os.path.join(ROOT, "data", "published_high_samples.json"))
    ap.add_argument("--delay", type=float, default=0.25)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    meta = {}
    if os.path.exists(args.out_meta):
        try:
            meta = json.load(open(args.out_meta, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            meta = {}

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    sql = ("SELECT id, category, score, reason, ocr_text, published_at, source_group, "
           "sent_message_id, sent_ids FROM candidate_pool "
           "WHERE status='published' AND score>=5 AND COALESCE(sensitive_kind,'')='' "
           "AND sent_message_id IS NOT NULL ")
    params: tuple = ()
    if args.cid:
        sql += "AND id=? "
        params = (args.cid,)
    sql += "ORDER BY id DESC"
    rows = conn.execute(sql, params).fetchall()
    pending = [r for r in rows if not (meta.get(str(r["id"]), {}).get("ok")
                                       and os.path.exists(meta[str(r["id"])]["path"]))]
    print(f"[fetch] 已发布高分共 {len(rows)} 条，已采 {len(rows) - len(pending)}，待采 {len(pending)}", flush=True)
    todo = pending[: args.limit] if args.limit else pending
    if args.dry_run:
        for r in todo[:20]:
            print("  ", r["id"], r["category"], r["score"], r["published_at"], r["reason"][:40] if r["reason"] else "")
        return

    ws_url, token = load_onebot(args.config)
    bot = Bot(ws_url, token)
    okn = 0
    t0 = time.time()
    try:
        for i, r in enumerate(todo, 1):
            res = fetch_one(bot, r, args.out_dir, delay=args.delay)
            rec = {
                "cid": int(r["id"]), "category": r["category"], "score": r["score"],
                "published_at": r["published_at"], "source_group": r["source_group"],
                "reason": r["reason"] or "", "ocr_text": r["ocr_text"] or "",
                **res, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            meta[str(r["id"])] = rec
            if res["ok"]:
                okn += 1
            if i % 10 == 0 or i == len(todo):
                with open(args.out_meta, "w", encoding="utf-8") as f:
                    json.dump(meta, f, ensure_ascii=False, indent=1)
                print(f"[fetch] {i}/{len(todo)} 成功 {okn} 失败 {i - okn} 用时 {time.time() - t0:.0f}s", flush=True)
    finally:
        with open(args.out_meta, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        bot.close()
        conn.close()

    # 生成 bench 可用的 high 层样本清单
    samples = []
    for k, m in sorted(meta.items(), key=lambda kv: int(kv[0])):
        if not m.get("ok") or not os.path.exists(m.get("path") or ""):
            continue
        samples.append({
            "id": int(m["cid"]), "status": "published", "category": m["category"], "score": m["score"],
            "ocr_text": m.get("ocr_text") or "", "sensitive_kind": "", "safety_role": "main",
            "created_at": m.get("published_at") or "", "engine": "cloud",
            "content_text": "", "image_path": m["path"], "image_paths": json.dumps([m["path"]], ensure_ascii=False),
            "rid": 0, "_img": m["path"], "_nimg": 1, "_group": "high", "_source": "published_qq",
            "reason": (m.get("reason") or "")[:120],
        })
    with open(args.out_samples, "w", encoding="utf-8") as f:
        json.dump(samples, f, ensure_ascii=False, indent=1)
    print(f"[fetch] 写入 {args.out_meta}；样本清单 {len(samples)} 条 → {args.out_samples}", flush=True)


if __name__ == "__main__":
    main()
