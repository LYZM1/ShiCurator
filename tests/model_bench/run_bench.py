# -*- coding: utf-8 -*-
"""模型能力测试样本库（tests/model_bench/samples.json + samples/）

用户认定的「能判转发」样本：当时被模型误压低分（rejected_low）。
用途：换模型 / 调提示词后，把样本重新过一遍当前判定链路，看误判是否解决。

用法（在工作仓根目录跑）：
  python tests/model_bench/run_bench.py run              # 全部样本过判定
  python tests/model_bench/run_bench.py run 2817 2792    # 只跑指定 cid
  python tests/model_bench/run_bench.py add <cid> ...    # 从 candidate_pool 收录新样本
  python tests/model_bench/run_bench.py list             # 列出样本

判过标准：score >= 6.0 且 worth=true（即能过门槛判转发）。
只有 run 需要服务在跑（用当前配置的本地/云端判定模型）；add/list 不用。
run 会 noop 掉用量记账，不写库不发布。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

SAMPLES = os.path.join(HERE, "samples.json")
GATE = 6.0  # 与 share.appeal_min_score / 投放门槛一致


def _load():
    with open(SAMPLES, encoding="utf-8") as f:
        return json.load(f)["samples"]


def _save(samples):
    with open(SAMPLES, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"_说明": SAMPLES_DOC, "samples": samples}, f, ensure_ascii=False, indent=2)


SAMPLES_DOC = ("模型能力测试样本库：expect.shareable=true 表示「应该能判转发」。"
               "当前模型判不出 → 模型能力问题。新增样本：python tests/model_bench/run_bench.py add <cid>；"
               "跑测：run_bench.py run [cid ...]")


def cmd_list():
    for s in _load():
        cur = s.get("current_model_verdict") or {}
        note = s.get("note") or ""
        print(f"cid {s['cid']} | {len(s['images'])} 图 | 当时: {cur.get('category')} "
              f"{cur.get('score')}分 {cur.get('status')}" + (f" | {note[:40]}" if note else ""))


def cmd_add(cids):
    import sqlite3
    db = os.path.join(ROOT, "data", "shicurator.db")
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    samples = _load()
    have = {s["cid"] for s in samples}
    added = 0
    for cid in cids:
        cid = int(cid)
        if cid in have:
            print(f"cid {cid} 已在库，跳过")
            continue
        c = con.execute("select * from candidate_pool where id=?", (cid,)).fetchone()
        if not c:
            print(f"cid {cid} 不在 candidate_pool，跳过")
            continue
        r = con.execute("select image_paths, content_text, forward_summary from raw_messages where id=?",
                        (c["raw_message_id"],)).fetchone()
        imgs = json.loads(r["image_paths"] or "[]")
        saved = []
        for p in imgs:
            if not os.path.exists(p):
                print(f"cid {cid} 图片缺失，跳过该图：{p}")
                continue
            name = f"{cid}_{os.path.basename(p)}"
            import shutil
            shutil.copy2(p, os.path.join(HERE, "samples", name))
            saved.append(name)
        samples.append({
            "cid": cid, "added_at": __import__("time").strftime("%Y-%m-%d"),
            "images": saved, "text": r["content_text"] or "",
            "forward_summary": r["forward_summary"] or "",
            "ocr_text": (c["ocr_text"] or "")[:400],
            "expect": {"shareable": True,
                       "note": "用户认定：有明确分享点，能判转发；当前模型误压低分"},
            "note": "",
            "current_model_verdict": {
                "category": c["category"], "score": c["score"], "reason": c["reason"],
                "engine": c["engine"], "route": c["route"], "status": c["status"],
                "judged_at": c["created_at"],
            },
        })
        added += 1
        print(f"cid {cid} 已收录（{len(saved)} 图）")
    _save(samples)
    print(f"共新增 {added} 条，库内 {len(samples)} 条")


def cmd_run(only):
    import shicurator as S
    S._cfg = S.load_config()
    S.record_usage = lambda *a, **k: None  # 跑测不记账
    samples = _load()
    if only:
        samples = [s for s in samples if s["cid"] in {int(x) for x in only}]
    ok = 0
    print(f"{'cid':>6}  {'分类':<6} {'分数':>4}  worth  结果")
    for s in samples:
        imgs = [os.path.join(HERE, "samples", f) for f in s["images"]]
        try:
            out = S.llm_score(s["text"], imgs, has_images=bool(imgs))
        except Exception as exc:  # noqa: BLE001
            print(f"{s['cid']:>6}  判定异常：{exc}")
            continue
        score = out.get("score")
        worth = out.get("worth")
        passed = isinstance(score, (int, float)) and score >= GATE and worth is not False
        ok += passed
        mark = "✅ 通过" if passed else "❌ 仍误压"
        print(f"{s['cid']:>6}  {str(out.get('category') or '?'):<6} {str(score):>4}  "
              f"{str(worth):<5}  {mark}  | {(out.get('reason') or '')[:56]}")
    print(f"--- 通过 {ok}/{len(samples)}（判过线 {GATE} 分且 worth）")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    args = sys.argv[2:]
    if cmd == "list":
        cmd_list()
    elif cmd == "add":
        cmd_add(args)
    elif cmd == "run":
        cmd_run(args)
    else:
        print(__doc__)
