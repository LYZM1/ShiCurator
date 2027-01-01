# -*- coding: utf-8 -*-
"""模型能力测试样本库（tests/model_bench/samples.json + samples/）

用户认定的「能判转发」样本：当时被模型误压低分（rejected_low）。
用途：换模型 / 调提示词后，把样本重新过一遍判定链路，看误判是否解决。
样本数据属于个人测试数据，仓库/发行包不附带；首次用 add 从本机候选池收录后生成 samples.json 与 samples/。

用法（在工作仓根目录跑）：
  python tests/model_bench/run_bench.py run                    # 全部样本，云端模型（默认）
  python tests/model_bench/run_bench.py run --engine local     # 全部样本，本地 VLM
  python tests/model_bench/run_bench.py run --engine both      # 同一批样本，云端 + 本地 VLM 对比
  python tests/model_bench/run_bench.py run --engine local 2817 2792
  python tests/model_bench/run_bench.py add <cid> ...          # 从 candidate_pool 收录新样本
  python tests/model_bench/run_bench.py list                   # 列出样本

判过标准：score >= 6.0 且 worth=true（即能过门槛判转发）。
引擎口径：
  cloud = S.llm_score(...)，线上云端定稿链路；
  local = sc_local.joint_review(..., prompt_mode="lite")，本地 VLM 判定口径（与 tools/bench_prescreen.py 一致）；
          单条多图逐张判、代表分取过线最高张（与 D-011 成套不拆一致）。
只有 run 需要服务在跑；add/list 不用。run 会 noop 掉用量记账，不写库不发布。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

SAMPLES = os.path.join(HERE, "samples.json")
SAMPLES_DIR = os.path.join(HERE, "samples")
GATE = 6.0  # 与 share.appeal_min_score / 投放门槛一致
ENGINES = ("cloud", "local", "both")


def _load():
    if not os.path.exists(SAMPLES):
        return []
    try:
        with open(SAMPLES, encoding="utf-8") as f:
            return json.load(f).get("samples") or []
    except (OSError, ValueError) as exc:
        print(f"读取样本库失败（{SAMPLES}）：{exc}")
        return []


def _save(samples):
    os.makedirs(SAMPLES_DIR, exist_ok=True)
    with open(SAMPLES, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"_说明": SAMPLES_DOC, "samples": samples}, f, ensure_ascii=False, indent=2)


SAMPLES_DOC = ("模型能力测试样本库：expect.shareable=true 表示「应该能判转发」。"
               "当前模型判不出 → 模型能力问题。新增样本：python tests/model_bench/run_bench.py add <cid>；"
               "跑测：run_bench.py run [--engine cloud|local|both] [cid ...]")


def cmd_list():
    samples = _load()
    if not samples:
        print("样本库为空：先收录样本（run_bench.py add <cid>），cid 即本机候选队列里的 #cid。")
        return
    for s in samples:
        cur = s.get("current_model_verdict") or {}
        note = s.get("note") or ""
        print(f"cid {s['cid']} | {len(s['images'])} 图 | 当时: {cur.get('category')} "
              f"{cur.get('score')}分 {cur.get('status')}" + (f" | {note[:40]}" if note else ""))


def cmd_add(cids):
    import shutil
    import sqlite3
    import time
    if not cids:
        print("请提供要收录的 cid，例如：python tests/model_bench/run_bench.py add 2817")
        return
    db = os.path.join(ROOT, "data", "shicurator.db")
    if not os.path.exists(db):
        print(f"未找到数据库：{db}（请先启动过搬屎，产生候选池后再收录）")
        return
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    os.makedirs(SAMPLES_DIR, exist_ok=True)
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
            shutil.copy2(p, os.path.join(SAMPLES_DIR, name))
            saved.append(name)
        samples.append({
            "cid": cid, "added_at": time.strftime("%Y-%m-%d"),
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


def _passed(out: dict) -> bool:
    try:
        score = float(out.get("score"))
    except (TypeError, ValueError):
        return False
    return score >= GATE and out.get("worth") is not False


def _mark(out: dict) -> str:
    if out.get("error"):
        return "⚠ 不可用"
    return "✅ 通过" if _passed(out) else "❌ 仍误压"


def _imgs_of(s: dict) -> list:
    return [os.path.join(HERE, "samples", f) for f in s["images"]]


def _run_cloud(S, s: dict) -> dict:
    imgs = _imgs_of(s)
    try:
        out = dict(S.llm_score(s.get("text") or "", imgs, has_images=bool(imgs)) or {})
    except Exception as exc:  # noqa: BLE001
        return {"category": "", "score": None, "worth": None, "why": "",
                "error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    out["engine"] = "cloud"
    return out


def _run_local(S, s: dict, cfg: dict, cats: list, rules: dict) -> dict:
    import sc_local
    imgs = _imgs_of(s)
    text = s.get("text") or ""
    ocr = s.get("ocr_text") or ""
    best = {}
    errs = []
    for p in imgs:
        if not os.path.exists(p):
            errs.append("图片缺失")
            continue
        try:
            jm = sc_local.joint_review(p, text, ocr, [], cfg=cfg,
                                       rules=rules, cats=cats, prompt_mode="lite")
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{type(exc).__name__}: {str(exc)[:60]}")
            continue
        if not jm.get("ok") or not isinstance(jm.get("judge"), dict) or not jm["judge"]:
            errs.append(str(jm.get("error") or jm.get("skipped") or "无结论")[:80])
            continue
        jd = jm["judge"]
        # 代表分取过线最高张（D-011 成套不拆口径）
        if not best or (_passed(jd) and not _passed(best)):
            best = jd
        elif _passed(jd) == _passed(best):
            try:
                if float(jd.get("score") or 0) > float(best.get("score") or 0):
                    best = jd
            except (TypeError, ValueError):
                pass
    if not best:
        return {"category": "", "score": None, "worth": None, "why": "",
                "error": "; ".join(errs)[:120] or "本地 VLM 无响应", "engine": "local"}
    out = dict(best)
    out["engine"] = "local"
    return out


def _cell(out: dict) -> str:
    if out.get("error"):
        return f"ERR {(out['error'] or '')[:28]}"
    return f"{str(out.get('category') or '?'):<6} {str(out.get('score')):>4} {'✓' if _passed(out) else '✗'} {(out.get('why') or '')[:26]}"


def cmd_run(only, engine: str = "cloud"):
    if engine not in ENGINES:
        raise SystemExit(f"未知引擎 {engine}，可选：{', '.join(ENGINES)}")
    samples = _load()
    if not samples:
        print("样本库为空：先收录样本（run_bench.py add <cid>），再跑测。")
        return
    if only:
        samples = [s for s in samples if s["cid"] in {int(x) for x in only}]
        if not samples:
            print(f"未找到这些 cid 对应的样本：{' '.join(str(x) for x in only)}")
            return
    import shicurator as S
    S._cfg = S.load_config()
    S.record_usage = lambda *a, **k: None  # 跑测不记账
    cfg, cats, rules = S._cfg, None, None
    if engine in ("local", "both"):
        # 独立跑测进程：先接管正在服役的本地服务（不重拉、不杀主进程用的 llama-server），
        # 否则 sc_local.detect 会以「检测到本机有服务但还没接管」拒绝调用。
        import sc_models
        try:
            pr = sc_models.probe_running(cfg) or {}
            if pr.get("ok"):
                sc_models.manager(cfg).attach(pr)
        except Exception as exc:  # noqa: BLE001
            print(f"[本地 VLM] 接管探测失败：{exc}")
        cats = S.prompt_categories(has_images=True)
        rules = S.cat_rules_map(cats)
    label = {"cloud": "云端模型（线上定稿）", "local": "本地 VLM",
             "both": "云端 + 本地 VLM 对比"}[engine]
    print(f"=== 跑测引擎：{label} | 样本 {len(samples)} 条 | 判过线 {GATE} 分且 worth ===")
    ok_c = ok_l = 0
    if engine == "both":
        print(f"{'cid':>6}  {'云端模型':<44}  {'本地 VLM':<44}  一致性")
        print("-" * 108)
    else:
        print(f"{'cid':>6}  {'分类':<6} {'分数':>4}  worth  结果")
    for s in samples:
        c = _run_cloud(S, s) if engine in ("cloud", "both") else None
        l = _run_local(S, s, cfg, cats, rules) if engine in ("local", "both") else None
        if c is not None:
            ok_c += _passed(c)
        if l is not None:
            ok_l += _passed(l)
        if engine == "both":
            same = "一致" if _passed(c) == _passed(l) else "分歧"
            print(f"{s['cid']:>6}  {_cell(c):<44}  {_cell(l):<44}  {same}")
        else:
            out = c if engine == "cloud" else l
            print(f"{s['cid']:>6}  {str(out.get('category') or '?'):<6} {str(out.get('score')):>4}  "
                  f"{str(out.get('worth')):<5}  {_mark(out)}  | {(out.get('reason') or out.get('why') or '')[:56]}"
                  + (f"  [{out['error']}]" if out.get("error") else ""))
    if engine == "both":
        print(f"--- 云端通过 {ok_c}/{len(samples)} | 本地 VLM 通过 {ok_l}/{len(samples)}")
    else:
        print(f"--- 通过 {(ok_c if engine == 'cloud' else ok_l)}/{len(samples)}"
              f"（判过线 {GATE} 分且 worth；引擎：{label}）")


def _parse_run_args(args):
    engine = "cloud"
    cids = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--engine" and i + 1 < len(args):
            engine = args[i + 1].strip().lower()
            i += 2
        elif a.startswith("--engine="):
            engine = a.split("=", 1)[1].strip().lower()
            i += 1
        else:
            cids.append(a)
            i += 1
    return cids, engine


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    args = sys.argv[2:]
    if cmd == "list":
        cmd_list()
    elif cmd == "add":
        cmd_add(args)
    elif cmd == "run":
        cids, engine = _parse_run_args(args)
        cmd_run(cids, engine)
    else:
        print(__doc__)
