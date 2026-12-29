# -*- coding: utf-8 -*-
"""本地模型实测对比：用最近带图且有云端定稿记录的样本，跑本地 VLM 定稿口径
（joint_review: 分类打分 + 安全四项），对比不同本地模型之间、以及本地 vs 云端定稿。

用法（服务需在运行，8765 端口）：
  python tools/bench_local_models.py --list-only        # 只看样本与模型
  python tools/bench_local_models.py --limit 24          # 实测并写 docs/2026-12-30-local-models-bench.md
  python tools/bench_local_models.py --models "A,B" --restore "Gemma-4-E4B-Uncensored-HauhauCS-Aggressive"
"""
from __future__ import annotations
import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import requests
import sc_config
import sc_models
import sc_local
import shicurator as S

API = "http://127.0.0.1:8765/api/action"
DEFAULT_MODELS = [
    "Qwen3-VL-4B-Instruct-Unredacted-MAX-GGUF",
    "Qwen3VL-8B-Uncensored-HauhauCS-Aggressive",
    "Gemma-4-E4B-Uncensored-HauhauCS-Aggressive",
]
DEFAULT_RESTORE = "Gemma-4-E4B-Uncensored-HauhauCS-Aggressive"


def api_action(action: str, payload: dict | None = None, timeout: float = 300.0) -> dict:
    try:
        r = requests.post(API, json={"action": action, "payload": payload or {}}, timeout=timeout)
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else {"ok": False, "error": r.text[:200]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def load_model(path: str, replace: bool = True) -> dict:
    t0 = time.time()
    for _ in range(40):
        r = api_action("model_load", {"path": path, "replace": replace})
        if r.get("ok"):
            r["_elapsed"] = round(time.time() - t0, 1)
            return r
        err = str(r.get("error") or "")
        if "正在载入" in err:
            time.sleep(5)
            continue
        r["_elapsed"] = round(time.time() - t0, 1)
        return r
    return {"ok": False, "error": "等待载入超时", "_elapsed": round(time.time() - t0, 1)}


def pick_samples(cfg: dict, limit: int = 24) -> list:
    dbp = cfg.get("db_path") or os.path.join(ROOT, "data", "shicurator.db")
    conn = sqlite3.connect(dbp)
    conn.row_factory = sqlite3.Row
    out, seen = [], set()

    def take(status: str, n: int):
        q = ("SELECT p.id, p.status, p.category, p.score, p.ocr_text, p.extra, p.sensitive_kind, "
             "p.safety_role, p.created_at, r.content_text, r.image_path, r.image_paths "
             "FROM candidate_pool p JOIN raw_messages r ON r.id=p.raw_message_id "
             "WHERE p.engine LIKE '%cloud%' AND r.image_path != '' AND r.image_path IS NOT NULL "
             "AND p.status=? ORDER BY p.id DESC")
        got = 0
        for x in conn.execute(q, (status,)).fetchall():
            p = x["image_path"]
            if p and os.path.exists(p) and x["id"] not in seen:
                out.append(dict(x))
                seen.add(x["id"])
                got += 1
                if got >= n:
                    break

    # 分层取样：隔离（安全相关）取一半、待投/过期/低分各取一部分，覆盖高分与低分
    # （按 limit 比例分配，小样本时也能四档都有）
    take("quarantined", max(4, limit // 2))
    take("pending", max(2, limit // 4))
    take("expired", max(2, limit // 6))
    take("rejected_low", max(2, limit - len(out)))
    return out[:limit]


def eval_one(row: dict, cfg2: dict, cats: list, rules: dict) -> dict:
    img = row["image_path"]
    text = row.get("content_text") or ""
    # 本地给模型的 OCR 一般来自候选行 ocr_text（已脱敏），这里用同一份
    ocr = row.get("ocr_text") or ""
    t0 = time.time()
    r = sc_local.joint_review(img, text, ocr, [], category_hint="", cfg=cfg2,
                              rules=rules, cats=cats, prompt_mode="full", meme_ref="")
    ms = int((time.time() - t0) * 1000)
    jd = r.get("judge") or {}
    sf = r.get("safety") or {}
    return {
        "cid": row["id"], "ok": bool(r.get("ok")), "error": r.get("error") or "",
        "ms": ms, "category": jd.get("category") or "", "score": jd.get("score"),
        "conf": jd.get("conf"), "why": (jd.get("why") or "")[:60],
        "safety_verdict": sf.get("verdict") or "",
        "safety_flags": [k for k in ("closeup", "suggestive", "minor_suspect", "gore") if sf.get(k)],
        "prompt_type": jd.get("prompt_type") or r.get("prompt_type") or "",
        "safety_ok": bool(sf.get("ok")),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default=",".join(DEFAULT_MODELS))
    ap.add_argument("--restore", default=DEFAULT_RESTORE)
    ap.add_argument("--limit", type=int, default=12)
    ap.add_argument("--list-only", action="store_true")
    ap.add_argument("--out-md", default=os.path.join(ROOT, "docs", "2026-12-30-local-models-bench.md"))
    ap.add_argument("--out-json", default=os.path.join(ROOT, "docs", "bench_20261230.json"))
    args = ap.parse_args()

    cfg = sc_config.load()
    S._cfg = cfg  # prompt_categories / cat_rules_map 读模块全局，独立进程要先注入
    root = (cfg.get("local_model") or {}).get("models_root", "")
    all_models = sc_models.scan(root)
    by_name = {m.get("name"): m for m in all_models}
    want_models = [x.strip() for x in args.models.split(",") if x.strip()]
    samples = pick_samples(cfg, args.limit)
    print(f"[bench] 样本 {len(samples)} 条：", {s["status"]: sum(1 for x in samples if x["status"] == s["status"]) for s in samples})
    for s in samples:
        print(f"  #{s['id']} {s['status']:<13} 云端 {s['category']}/{s['score']} 图 {os.path.basename(s['image_path'])}")
    for nm in want_models:
        m = by_name.get(nm)
        print(f"[bench] 模型 {nm}: {'找到 ' + str(m['path']) + f' ({m.get('size_gb')}G)' if m else '不在模型库里'}")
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
    cfg2["local_model"]["timeout"] = 60
    cfg2["local_model"]["decide"] = "local"

    report = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "samples": samples, "models": {}}
    for nm in want_models:
        m = by_name.get(nm)
        entry = {"name": nm, "path": (m or {}).get("path", ""), "size_gb": (m or {}).get("size_gb"),
                 "load": {}, "rows": []}
        report["models"][nm] = entry
        if not m:
            entry["load"] = {"ok": False, "error": "模型不在模型库"}
            print(f"[bench] 跳过 {nm}：不在模型库")
            continue
        print(f"[bench] === 载入 {nm} …")
        lr = load_model(m["path"], replace=True)
        entry["load"] = {k: v for k, v in lr.items() if k != "detail"}
        if lr.get("detail"):
            d = lr["detail"]
            entry["load"].update({k: d.get(k) for k in ("port", "ctx", "ngl", "est_vram", "error") if d.get(k) is not None})
        if not lr.get("ok"):
            print(f"[bench] 载入失败：{lr.get('error')}")
            continue
        print(f"[bench] 已载入（{lr.get('_elapsed')}s）：{lr.get('message')}")
        # 独立进程不做接管：直接按面板返回的端口构造「已载入」状态给 sc_local 用
        _port = int((lr.get("detail") or {}).get("port") or 1234)
        _mname = str((lr.get("detail") or {}).get("model") or m.get("name") or nm)
        _ST = {"ok": True, "backend": "openai", "base": f"http://127.0.0.1:{_port}",
               "model": _mname, "text_model": _mname, "vision_model": _mname,
               "loaded": [], "models": [_mname], "checked_at": time.time(),
               "roles": {"safety": _mname, "judge": _mname, "ocr_fallback": _mname}}
        sc_local.status_cached = lambda *a, _s=_ST, **k: dict(_s)  # noqa: E731
        entry["load"]["bench_base"] = _ST["base"]
        time.sleep(1.0)
        rows = entry["rows"]
        for i, s in enumerate(samples, 1):
            res = eval_one(s, cfg2, cats, rules)
            res["cloud"] = {"category": s["category"], "score": s["score"],
                            "status": s["status"], "sensitive_kind": s.get("sensitive_kind") or "",
                            "safety_role": s.get("safety_role") or ""}
            rows.append(res)
            print(f"  [{i}/{len(samples)}] #{s['id']} {'OK' if res['ok'] else 'ERR'} "
                  f"{res['category']}/{res['score']} vs 云端 {s['category']}/{s['score']} "
                  f"安全={res['safety_verdict'] or '-'}{res['safety_flags']} {res['ms']}ms {res['error'][:40]}")
        # 保存中间结果
        with open(args.out_json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)

    # 恢复原模型
    if args.restore and args.restore in by_name:
        print(f"[bench] 恢复模型 {args.restore} …")
        rr = load_model(by_name[args.restore]["path"], replace=True)
        report["restore"] = {k: v for k, v in rr.items() if k != "detail"}
        print(f"[bench] 恢复{'成功' if rr.get('ok') else '失败：' + str(rr.get('error'))}")

    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)

    # ---- markdown 汇总
    def stats(rows):
        ok = [r for r in rows if r.get("ok")]
        if not ok:
            return {"n": len(rows), "ok": 0}
        n = len(ok)
        cat_eq = sum(1 for r in ok if (r.get("cloud") or {}).get("category") == r.get("category"))
        diffs = [abs((r.get("score") or 0) - float((r.get("cloud") or {}).get("score") or 0)) for r in ok]
        bias = [((r.get("score") or 0) - float((r.get("cloud") or {}).get("score") or 0)) for r in ok]
        quar = [r for r in ok if (r.get("cloud") or {}).get("sensitive_kind")]
        quar_hit = sum(1 for r in quar if r.get("safety_flags") or r.get("safety_verdict") in ("确认", "疑似存疑", "无法判断"))
        return {"n": len(rows), "ok": n, "cat_match": round(cat_eq / n, 3),
                "score_mae": round(sum(diffs) / n, 2), "score_bias": round(sum(bias) / n, 2),
                "avg_ms": int(sum(r.get("ms") or 0 for r in ok) / n),
                "safety_flagged": sum(1 for r in ok if r.get("safety_flags")),
                "cloud_sensitive": len(quar), "cloud_sensitive_caught": quar_hit}

    lines = ["# 2026-12-30 本地模型实测对比（本地定稿口径 vs 云端定稿记录）", "",
             f"- 时间：{report['at']}　样本：{len(samples)} 条（均有图且云端定稿过："
             + "、".join(f"{k}×{v}" for k, v in sorted({s['status']: sum(1 for x in samples if x['status'] == s['status']) for s in samples}.items()))
             + "）",
             "- 口径：本地 `joint_review(prompt_mode=full)` 一次调用同时出分类/分数与安全四项；"
             "云端记录取 `candidate_pool` 里 `engine='cloud'` 的 category/score/sensitive_kind。",
             "- 样本局限：已发布（published）的条目原图按设定已删除，无法再喂给视觉模型；"
             "故用仍在库里的 pending / quarantined / expired / rejected_low 云端定稿样本。", "",
             "## 汇总", "",
             "| 模型 | 载入 | ok/总 | 分类一致率 | 分数MAE | 分数偏差(本地-云端) | 平均耗时 | 安全有标记数 | 云端敏感命中 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for nm, e in report["models"].items():
        st = stats(e.get("rows") or [])
        lk = "失败：" + str(e["load"].get("error") or "")[:40] if not e["load"].get("ok") else f"成功 {e['load'].get('_elapsed')}s ctx={e['load'].get('ctx')}"
        if st.get("ok"):
            lines.append(f"| {nm} | {lk} | {st['ok']}/{st['n']} | {st['cat_match']:.0%} | {st['score_mae']} | "
                         f"{st['score_bias']:+.2f} | {st['avg_ms']}ms | {st['safety_flagged']} | "
                         f"{st['cloud_sensitive_caught']}/{st['cloud_sensitive']} |")
        else:
            lines.append(f"| {nm} | {lk} | 0/{st.get('n', 0)} | — | — | — | — | — | — |")
    lines.append("")
    lines.append("## 逐条结果")
    for nm, e in report["models"].items():
        lines.append(f"### {nm}")
        if not e.get("rows"):
            lines.append(f"- 未测：{e.get('load', {}).get('error') or '载入失败'}")
            continue
        lines.append("| # | 状态 | 云端 分类/分/敏感 | 本地 分类/分 | 本地安全 | 耗时 | 备注 |")
        lines.append("|---|---|---|---|---|---|---|")
        for r in e["rows"]:
            c = r.get("cloud") or {}
            lines.append(f"| {r['cid']} | {c.get('status')} | {c.get('category')}/{c.get('score')}/{c.get('sensitive_kind') or '-'} | "
                         f"{r.get('category') or '-'}/{r.get('score') if r.get('score') is not None else '-'} | "
                         f"{r.get('safety_verdict') or '-'}{'/' + ','.join(r.get('safety_flags') or []) if r.get('safety_flags') else ''} | "
                         f"{r.get('ms')}ms | {('ERR:' + r.get('error', '')[:40]) if not r.get('ok') else ''} |")
    with open(args.out_md, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"[bench] 写入 {args.out_md} / {args.out_json}")


if __name__ == "__main__":
    main()
