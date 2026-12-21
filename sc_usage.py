# -*- coding: utf-8 -*-
"""sc_usage —— 每日 token / API / 云端解析用量快照与周报导出。

2026-12-21 第 5 条：从今天起做「每日 token 消耗、API 调用、云端解析图片数、
文字字数、输出字数」的周报分析；先做好数据准备，导出成可上传 GitHub 的
聚合数据（不含群号/昵称/原文，只有数字）。

数据来源（全部本地 SQL，0 token）：
  · api_logs            每次云端调用的 prompt/completion/cache token、输出字数、是否谷时
  · candidate_pool      候选路由、token_saved、每日投放/拦截/候选数
  · raw_messages        当日新消息数、OCR 字数
  · day_counters        表情包/器官/敏感等计数器（可选）

用法：
  from sc_usage import snapshot, snapshot_range, weekly_report, export_usage
  python sc_usage.py --export docs/usage --days 30
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))

USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_daily (
  day TEXT PRIMARY KEY,
  api_calls INTEGER DEFAULT 0,
  offpeak_calls INTEGER DEFAULT 0,
  offpeak_unknown_calls INTEGER DEFAULT 0,
  prompt_tokens INTEGER DEFAULT 0,
  completion_tokens INTEGER DEFAULT 0,
  total_tokens INTEGER DEFAULT 0,
  cache_hit_tokens INTEGER DEFAULT 0,
  cache_miss_tokens INTEGER DEFAULT 0,
  output_chars INTEGER DEFAULT 0,
  cloud_images INTEGER DEFAULT 0,
  cloud_image_msgs INTEGER DEFAULT 0,
  cloud_texts INTEGER DEFAULT 0,
  cloud_text_chars INTEGER DEFAULT 0,
  token_saved INTEGER DEFAULT 0,
  published INTEGER DEFAULT 0,
  candidates INTEGER DEFAULT 0,
  raw_new INTEGER DEFAULT 0,
  skipped INTEGER DEFAULT 0,
  meme_skipped INTEGER DEFAULT 0,
  generated_at TEXT
);
"""


def _conn(cfg: dict | None = None):
    cfg = cfg or {}
    dbp = cfg.get("db_path") or os.path.join(ROOT, "data", "shicurator.db")
    c = sqlite3.connect(dbp, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def ensure_schema(conn) -> None:
    conn.executescript(USAGE_SCHEMA)
    # 老库补列：offpeak_unknown_calls（2026-12-21 谷时口径细分）
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_daily)")}
        if "offpeak_unknown_calls" not in cols:
            conn.execute("ALTER TABLE usage_daily ADD COLUMN offpeak_unknown_calls INTEGER DEFAULT 0")
    except Exception:  # noqa: BLE001
        pass


def _one(conn, sql: str, args=()) -> tuple:
    try:
        r = conn.execute(sql, args).fetchone()
        return tuple(r) if r is not None else ()
    except Exception:  # noqa: BLE001
        return ()


def compute_day(conn, day: str) -> dict:
    """从业务表实时算某一天（YYYY-MM-DD）的用量，不依赖快照是否存在。"""
    d = str(day or datetime.now().strftime("%Y-%m-%d"))[:10]
    # 谷时调用只算「真正按分时计价、且在谷时窗口」的接口调用：
    # 2026-12-21 新记录用 billing='offpeak'（record_usage 已按 offpeak.providers_text 判定）；
    # 老库没有 billing 列时退回旧口径（phase='offpeak'），并单列「未识别接口的谷时调用」。
    _acols = set()
    try:
        _acols = {r[1] for r in conn.execute("PRAGMA table_info(api_logs)")}
    except Exception:  # noqa: BLE001
        pass
    if "billing" in _acols:
        _off_expr = "SUM(CASE WHEN billing='offpeak' THEN 1 ELSE 0 END)"
        _unk_expr = "SUM(CASE WHEN (billing IS NULL OR billing='') AND phase='offpeak' THEN 1 ELSE 0 END)"
    else:
        _off_expr = "SUM(CASE WHEN phase='offpeak' THEN 1 ELSE 0 END)"
        _unk_expr = "0"
    api = _one(conn,
               "SELECT COUNT(*), " + _off_expr + ", "
               "COALESCE(SUM(COALESCE(prompt_tokens,0)),0), "
               "COALESCE(SUM(COALESCE(completion_tokens,0)),0), "
               "COALESCE(SUM(COALESCE(cache_hit_tokens,0)),0), "
               "COALESCE(SUM(COALESCE(cache_miss_tokens,0)),0), "
               "COALESCE(SUM(COALESCE(completion_chars,0)),0), "
               "COALESCE(" + _unk_expr + ",0) "
               "FROM api_logs WHERE date(created_at)=?", (d,))
    # candidates 的列因版本而异：用 try 兜底
    cands = _one(conn,
                 "SELECT COUNT(*), COALESCE(SUM(COALESCE(token_saved,0)),0), "
                 "SUM(CASE WHEN status='published' AND date(published_at)=? THEN 1 ELSE 0 END) "
                 "FROM candidate_pool WHERE date(created_at)=?", (d, d))
    images = 0
    image_msgs = 0
    cloud_texts = 0
    cloud_text_chars = 0
    try:
        for r in conn.execute(
                "SELECT p.route AS route, "
                "r.image_paths AS ips, r.image_path AS ip1, r.content_text AS rct "
                "FROM candidate_pool p LEFT JOIN raw_messages r ON r.id = p.raw_message_id "
                "WHERE date(p.created_at)=? AND lower(COALESCE(p.route,'')) IN ('cloud','api')",
                (d,)):
            try:
                arr = json.loads(r["ips"] or "[]")
            except Exception:  # noqa: BLE001
                arr = []
            if not arr and r["ip1"]:
                arr = [r["ip1"]]
            if arr:
                images += len(arr)
                image_msgs += 1
            else:
                cloud_texts += 1
                cloud_text_chars += len((r["rct"] or "").strip())
    except Exception:  # noqa: BLE001
        pass
    raw = _one(conn, "SELECT COUNT(*) FROM raw_messages WHERE date(created_at)=?", (d,))
    skip = _one(conn, "SELECT COUNT(*) FROM raw_messages WHERE date(created_at)=? "
                      "AND status LIKE 'skipped%'", (d,))
    meme = _one(conn, "SELECT COALESCE(SUM(n),0) FROM day_counters WHERE day=? AND k='meme'", (d,))
    row = {
        "day": d,
        "api_calls": int(api[0] or 0) if len(api) > 1 else 0,
        "offpeak_calls": int(api[1] or 0) if len(api) > 1 else 0,
        "offpeak_unknown_calls": int(api[7] or 0) if len(api) > 7 else 0,
        "prompt_tokens": int(api[2] or 0) if len(api) > 1 else 0,
        "completion_tokens": int(api[3] or 0) if len(api) > 1 else 0,
        "cache_hit_tokens": int(api[4] or 0) if len(api) > 1 else 0,
        "cache_miss_tokens": int(api[5] or 0) if len(api) > 1 else 0,
        "output_chars": int(api[6] or 0) if len(api) > 1 else 0,
        "cloud_images": int(images),
        "cloud_image_msgs": int(image_msgs),
        "cloud_texts": int(cloud_texts),
        "cloud_text_chars": int(cloud_text_chars),
        "token_saved": int(cands[1] or 0) if len(cands) > 1 else 0,
        "published": int(cands[2] or 0) if len(cands) > 2 else 0,
        "candidates": int(cands[0] or 0) if len(cands) > 0 else 0,
        "raw_new": int(raw[0] or 0) if raw else 0,
        "skipped": int(skip[0] or 0) if skip else 0,
        "meme_skipped": int(meme[0] or 0) if meme else 0,
    }
    row["total_tokens"] = row["prompt_tokens"] + row["completion_tokens"]
    row["generated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return row


def snapshot(day: str = "", cfg: dict | None = None) -> dict:
    """算某一天并 upsert 进 usage_daily。幂等，可反复调用/回填。"""
    with _conn(cfg) as conn:
        ensure_schema(conn)
        row = compute_day(conn, day or datetime.now().strftime("%Y-%m-%d"))
        cols = [k for k in row.keys()]
        conn.execute(
            "INSERT OR REPLACE INTO usage_daily (%s) VALUES (%s)"
            % (",".join(cols), ",".join("?" * len(cols))),
            tuple(row[c] for c in cols))
        conn.commit()
    return row


def snapshot_range(days: int = 14, cfg: dict | None = None,
                   end_day: str = "") -> list:
    """回填最近 days 天（含今天）的快照；没有数据的日期也会写 0 行（方便画周报）。"""
    end = datetime.strptime(end_day, "%Y-%m-%d") if end_day else datetime.now()
    out = []
    for i in range(max(1, int(days)) - 1, -1, -1):
        d = (end - timedelta(days=i)).strftime("%Y-%m-%d")
        out.append(snapshot(d, cfg))
    return out


def _latest_snapshot(conn) -> int:
    try:
        r = conn.execute("SELECT MAX(day) m FROM usage_daily").fetchone()
        return r["m"] or ""
    except Exception:  # noqa: BLE001
        return ""


def _table_exists(conn, name: str) -> bool:
    try:
        return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                 (name,)).fetchone())
    except Exception:  # noqa: BLE001
        return False


def weekly_report(cfg: dict | None = None, days: int = 90) -> dict:
    """读 usage_daily，按自然周（周一起）聚合，返回周报表格（JSON 友好）。"""
    try:
        with _conn(cfg) as conn:
            ensure_schema(conn)
            if _latest_snapshot(conn):
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM usage_daily ORDER BY day DESC LIMIT ?", (int(days),))]
            else:
                rows = [compute_day(conn, (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d"))
                        for i in range(int(days))]
    except Exception:  # noqa: BLE001
        rows = []
    rows.sort(key=lambda r: r["day"])
    weeks: dict = {}
    for r in rows:
        try:
            dt = datetime.strptime(r["day"], "%Y-%m-%d")
        except Exception:  # noqa: BLE001
            continue
        monday = (dt - timedelta(days=dt.weekday())).strftime("%Y-%m-%d")
        w = weeks.setdefault(monday, {
            "week_start": monday, "days": 0, "api_calls": 0, "offpeak_calls": 0,
            "offpeak_unknown_calls": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "cache_hit_tokens": 0, "cache_miss_tokens": 0, "output_chars": 0,
            "cloud_images": 0, "cloud_image_msgs": 0, "cloud_texts": 0,
            "cloud_text_chars": 0, "token_saved": 0, "published": 0,
            "candidates": 0, "raw_new": 0, "skipped": 0})
        w["days"] += 1
        for k in ("api_calls", "offpeak_calls", "offpeak_unknown_calls", "prompt_tokens", "completion_tokens",
                  "total_tokens", "cache_hit_tokens", "cache_miss_tokens", "output_chars",
                  "cloud_images", "cloud_image_msgs", "cloud_texts", "cloud_text_chars",
                  "token_saved", "published", "candidates", "raw_new", "skipped"):
            w[k] += int(r.get(k) or 0)
    wl = [weeks[k] for k in sorted(weeks.keys())]
    tot = {k: sum(int(w.get(k) or 0) for w in wl) for k in (
        "api_calls", "offpeak_calls", "offpeak_unknown_calls", "prompt_tokens", "completion_tokens",
        "total_tokens", "output_chars", "cloud_images", "cloud_texts", "cloud_text_chars",
        "token_saved", "published", "candidates", "raw_new", "skipped")}
    return {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": "每日/每周 Token 与云端解析用量（聚合数字，不含群号与原文）；"
                    "Token 为 API 返回的 usage，仅供参考；不同模型单价请以官方账单为准。"
                    "「谷时调用」只统计当前接口命中「峰谷调度→只在这些接口上启用峰谷」且落在谷时窗口的调用；"
                    "只有 DeepSeek 这类分时计价接口才该计入，别家接口不按谷时算。"
                    "旧日志没有记录接口，单列为「未识别谷时」，不计入谷时调用。",
            "totals": tot, "weeks": wl, "daily": rows}


def export_usage(outdir: str = "", days: int = 90, cfg: dict | None = None) -> dict:
    """导出可上传 GitHub 的聚合 CSV/JSON + 一份 Markdown 周报。返回文件路径 dict。"""
    outdir = outdir or os.path.join(ROOT, "docs", "usage")
    os.makedirs(outdir, exist_ok=True)
    # 尽量用已有快照；若没有则临时算（不写库也不影响）
    rep = weekly_report(cfg, days=days)
    daily = rep["daily"]
    fields = ["day", "api_calls", "offpeak_calls", "offpeak_unknown_calls", "prompt_tokens", "completion_tokens",
              "total_tokens", "cache_hit_tokens", "cache_miss_tokens", "output_chars",
              "cloud_images", "cloud_image_msgs", "cloud_texts", "cloud_text_chars",
              "token_saved", "published", "candidates", "raw_new", "skipped"]
    csv_path = os.path.join(outdir, "daily_usage.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in daily:
            w.writerow({k: r.get(k, 0) for k in fields})
    json_path = os.path.join(outdir, "weekly_usage.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(rep, fh, ensure_ascii=False, indent=2)
    md_path = os.path.join(outdir, "README.md")
    lines = [
        "# 用量周报数据（Token / 云端解析）",
        "",
        f"生成时间：{rep['generated_at']}　统计天数：{len(daily)}",
        "",
        "> 只含聚合数字，不含群号、昵称、消息原文。Token 来自 API usage，不同模型价格以官方账单为准。",
        "",
        "## 周汇总",
        "",
        "| 周起始 | 天数 | API调用 | 谷时调用（分时计价接口） | 未识别接口的谷时 | 输入Token | 输出Token | 总Token | 云端解析图片 | 云端解析文字(条/字) | 输出字数 | 本地省下Token | 投放 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for w in rep["weeks"]:
        lines.append(
            f"| {w['week_start']} | {w['days']} | {w['api_calls']} | {w['offpeak_calls']} | "
            f"{w.get('offpeak_unknown_calls', 0)} | "
            f"{w['prompt_tokens']:,} | {w['completion_tokens']:,} | {w['total_tokens']:,} | "
            f"{w['cloud_images']} | {w['cloud_texts']} / {w['cloud_text_chars']:,} | "
            f"{w['output_chars']:,} | {w['token_saved']:,} | {w['published']} |")
    t = rep["totals"]
    lines += ["", f"**口径**：谷时调用只算命中「峰谷调度 → 只在这些接口上启用峰谷」的分时计价接口（默认只有 DeepSeek）"
                  f"且在谷时窗口的调用；其它接口即使在夜间也不计为谷时。旧日志未记接口，单列为「未识别接口的谷时」。",
              "每周按自然周（周一起）聚合，第一周若从周中开始则天数不足 7 天。",
              "",
              f"**合计**：API 调用 {t['api_calls']} 次（谷时 {t['offpeak_calls']}，未识别接口的谷时 {t.get('offpeak_unknown_calls', 0)}）· "
                  f"Token {t['total_tokens']:,}（输入 {t['prompt_tokens']:,} / 输出 {t['completion_tokens']:,}）· "
                  f"云端解析图片 {t['cloud_images']} 张 · 云端解析文字 {t['cloud_texts']} 条/{t['cloud_text_chars']:,} 字 · "
                  f"输出 {t['output_chars']:,} 字 · 本地省下约 {t['token_saved']:,} token", ""]
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return {"csv": csv_path, "json": json_path, "md": md_path, "days": len(daily)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="导出每日/每周 token 与云端解析用量")
    ap.add_argument("--export", default="", help="导出目录（默认 docs/usage）")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--snapshot-only", action="store_true")
    args = ap.parse_args(argv)
    import sc_config
    cfg = sc_config.load()
    rows = snapshot_range(days=max(1, args.days), cfg=cfg)
    print(f"已快照 {len(rows)} 天 → {cfg.get('db_path')}")
    if not args.snapshot_only:
        out = export_usage(args.export or os.path.join(ROOT, "docs", "usage"), days=args.days, cfg=cfg)
        print("已导出：", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
