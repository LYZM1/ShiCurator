# -*- coding: utf-8 -*-
"""模型准确性测试：样本库 + 跑测任务（面板「模型准确性测试」页与 CLI 共用）。

用途：把「模型判错了 / 判对了」的候选内容存成样本（带期望：应转 / 不应转），
换模型、改提示词、调门槛之后用线上同一套判定口径重跑一遍，看误判有没有变好。
  · cloud = shicurator.llm_score(...)                  线上云端定稿链路
  · local = sc_local.joint_review(prompt_mode="lite")  本地 VLM 判定（多图逐张、代表分取过线最高张）
  · 判过线 = 分数达到当前配置的投放门槛（max(score_threshold, 分类 min_score)）且 worth≠false
  · 跑测线程内暂停 record_usage（不记 token 用量）、不写候选池、不发布
  · 样本只存 data/model_bench/（samples.json + samples/ 图），不进仓库/发布版
CLI 入口：tests/model_bench/run_bench.py（本模块的薄封装，结果与面板互通）。
"""
import json
import os
import shutil
import sqlite3
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_DIR = os.path.join(ROOT, "data", "model_bench")
BENCH_DIR = _DEFAULT_DIR
LEGACY_DIR = os.path.join(ROOT, "tests", "model_bench")
DB_FILE = os.path.join(ROOT, "data", "shicurator.db")

ENGINES = ("cloud", "local", "both")
ENGINE_LABELS = {"cloud": "云端模型", "local": "本地 VLM", "both": "两者对比"}

SAMPLES_DOC = ("模型准确性测试样本库（面板「模型准确性测试」页与 tests/model_bench/run_bench.py 共用）。"
               "expect.shareable=true 期望判转 / false 期望不判转；"
               "last_results 只留每个引擎最近一次跑测结果（prev 为上一次同引擎结果）。"
               "样本只在工作仓 data/model_bench/，不进仓库/发布版。")

_LOCK = threading.RLock()
_MIGRATED = False
_RUN_CFG = None
_RUN_S = None

_RUN = {
    "running": False, "engine": "", "total": 0, "done": 0, "passed": 0, "match": 0,
    "current_cid": None, "started_at": 0.0, "finished_at": 0.0, "error": "",
    "stop": False, "run_id": 0, "stopped": False, "model": "",
}


# ------------------------------------------------------------------ 路径与存取
def _samples_path() -> str:
    return os.path.join(BENCH_DIR, "samples.json")


def _img_dir() -> str:
    return os.path.join(BENCH_DIR, "samples")


def _history_path() -> str:
    return os.path.join(BENCH_DIR, "history.jsonl")


def _migrate_legacy() -> None:
    """第一次用新位置时，把旧 tests/model_bench 的样本库迁到 data/model_bench（只迁默认路径）。"""
    global _MIGRATED
    if _MIGRATED:
        return
    _MIGRATED = True
    if os.path.abspath(BENCH_DIR) != os.path.abspath(_DEFAULT_DIR):
        return
    old = os.path.join(LEGACY_DIR, "samples.json")
    if os.path.exists(_samples_path()) or not os.path.exists(old):
        return
    os.makedirs(BENCH_DIR, exist_ok=True)
    shutil.copy2(old, _samples_path())
    old_imgs = os.path.join(LEGACY_DIR, "samples")
    if os.path.isdir(old_imgs):
        shutil.copytree(old_imgs, _img_dir(), dirs_exist_ok=True)
    # 复制成功后再清旧位置，避免两处并存
    try:
        os.remove(old)
    except OSError:
        pass
    try:
        shutil.rmtree(old_imgs)
    except OSError:
        pass


def _load() -> list:
    _migrate_legacy()
    p = _samples_path()
    if not os.path.exists(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        return data.get("samples") or []
    return data if isinstance(data, list) else []


def _save(samples: list) -> None:
    os.makedirs(_img_dir(), exist_ok=True)
    p = _samples_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"_说明": SAMPLES_DOC, "samples": samples}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _history_lines() -> list:
    p = _history_path()
    if not os.path.exists(p):
        return []
    out = []
    try:
        with open(p, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def _append_history(rec: dict) -> None:
    with _LOCK:
        lines = _history_lines()
        lines.append(rec)
        lines = lines[-50:]
        os.makedirs(BENCH_DIR, exist_ok=True)
        p = _history_path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            for x in lines:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
        os.replace(tmp, p)


# ------------------------------------------------------------------ 门槛与期望
def gate_of(cfg: dict, cat: str) -> float:
    """投放门槛：max(全局 score_threshold, 分类 min_score)，与 shicurator.effective_floor 同口径。"""
    try:
        import sc_config
        cat = sc_config.canonical_cat(cat or "")
    except Exception:  # noqa: BLE001
        cat = str(cat or "")
    cfg = cfg or {}
    if cat == "关键词":
        return 0.0
    base = float(cfg.get("score_threshold", 5) or 5)
    rules = cfg.get("categories") or {}
    if cat == "影视截图" and cat not in rules:
        ms = 7
    else:
        r = rules.get(cat) or rules.get("_default") or {}
        ms = r.get("min_score") if isinstance(r, dict) else None
    return base if ms is None else max(base, float(ms))


def is_pass(out: dict, cfg: dict) -> bool:
    """判过线：没有错误、worth 不为 false、分数达到该分类当前投放门槛。"""
    if not isinstance(out, dict) or out.get("error"):
        return False
    if out.get("worth") is False:
        return False
    try:
        score = float(out.get("score"))
    except (TypeError, ValueError):
        return False
    return score >= gate_of(cfg, out.get("category") or "")


def _expect_of(s: dict) -> bool:
    e = s.get("expect")
    if isinstance(e, dict):
        return bool(e.get("shareable", True))
    if isinstance(e, bool):
        return e
    return True


def _score_of(out: dict) -> float:
    try:
        return float(out.get("score") or 0)
    except (TypeError, ValueError):
        return 0.0


def _split_imgs(r) -> list:
    out = []
    if r is not None:
        try:
            v = json.loads(r["image_paths"] or "[]")
            if isinstance(v, list):
                out = [str(x) for x in v if x]
        except (ValueError, TypeError):
            out = []
        if not out and r["image_path"]:
            out = [str(r["image_path"])]
    return out


def _norm_result(raw: dict, engine: str, cfg: dict, model: str) -> dict:
    raw = raw or {}
    cat = str(raw.get("category") or "")[:30]
    score = raw.get("score")
    try:
        score = None if score is None else int(round(float(score)))
    except (TypeError, ValueError):
        score = None
    worth = raw.get("worth")
    worth = None if worth is None else bool(worth)
    out = {
        "engine": engine, "model": model, "category": cat, "score": score, "worth": worth,
        "reason": str(raw.get("reason") or raw.get("why") or raw.get("why_share") or "")[:300],
        "error": str(raw.get("error") or "")[:200],
        "elapsed_ms": int(raw.get("elapsed_ms") or 0),
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "floor": round(gate_of(cfg, cat), 2) if cat else None,
    }
    out["passed"] = False if out["error"] else is_pass(
        {"category": cat, "score": score, "worth": worth}, cfg)
    return out


# ------------------------------------------------------------------ 引擎调用
def _run_cloud(S, s: dict, cfg: dict, model: str) -> dict:
    files = [os.path.join(_img_dir(), str(f)) for f in (s.get("images") or [])]
    files = [p for p in files if os.path.isfile(p)]
    try:
        out = dict(S.llm_score(s.get("text") or "", files, has_images=bool(files)) or {})
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    return out


def _run_local(S, s: dict, cfg: dict, cats, rules, model: str) -> dict:
    import sc_local
    files = [os.path.join(_img_dir(), str(f)) for f in (s.get("images") or [])]
    files = [p for p in files if os.path.isfile(p)]
    if not files:
        return {"error": "这条没有图，本地 VLM 判不了（纯文字只能用云端模型测）"}
    text = s.get("text") or ""
    ocr = s.get("ocr_text") or ""
    best = None
    best_pass = False
    best_model = model
    errs = []
    for p in files:
        try:
            jm = sc_local.joint_review(p, text, ocr, [], cfg=cfg, rules=rules, cats=cats,
                                       prompt_mode="lite")
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{type(exc).__name__}: {str(exc)[:80]}")
            continue
        if not jm.get("ok") or not isinstance(jm.get("judge"), dict) or not jm.get("judge"):
            errs.append(str(jm.get("error") or jm.get("skipped") or "无结论")[:100])
            continue
        jd = jm["judge"]
        cand = {"category": jd.get("category"), "score": jd.get("score"), "worth": jd.get("worth"),
                "reason": jd.get("why") or jd.get("reason") or jd.get("why_share") or ""}
        if jm.get("model"):
            best_model = str(jm.get("model"))
        cpass = is_pass(cand, cfg)
        # 代表分取过线最高张（D-011 成套不拆口径）
        if best is None or (cpass and not best_pass) or (cpass == best_pass and _score_of(cand) > _score_of(best)):
            best, best_pass = cand, cpass
    if best is None:
        return {"error": "; ".join(errs)[:180] or "本地 VLM 无结论"}
    best["model"] = best_model
    return best


def _current_cfg():
    """面板进程内直接拿内存里的现役配置；CLI 独立进程读 config.yaml。"""
    try:
        import shicurator as S
        cfg = getattr(S, "_cfg", None)
        if cfg:
            return S, cfg
        return S, S.load_config()
    except Exception:  # noqa: BLE001
        import sc_config
        return None, sc_config.load()


def _preflight(engine: str, cfg: dict):
    """跑测前确认引擎可用，避免每条样本都白等超时。返回 (ok, msg, {engine: model_label})。"""
    labels = {}
    if engine in ("cloud", "both"):
        try:
            import sc_vlmapi
            items = sc_vlmapi.call_order(cfg)
        except Exception as exc:  # noqa: BLE001
            return False, f"读取云端 API 配置失败：{exc}", {}
        items = [x for x in (items or []) if isinstance(x, dict)]
        if not items:
            return False, "未配置云端 API：先在「Token消耗配置项汇总」里配好云端 API（云端跑测会消耗 API 配额）", {}
        it0 = items[0]
        labels["cloud"] = f"{it0.get('name') or '?'}/{it0.get('model') or '自动选择'}"
    if engine in ("local", "both"):
        try:
            import sc_models
            pr = sc_models.probe_running(cfg) or {}
        except Exception as exc:  # noqa: BLE001
            return False, f"探测本地 VLM 失败：{exc}", {}
        if not pr.get("ok"):
            return False, "本地 VLM 没在运行：先在「本地模型」页载入模型，或改用云端模型跑", {}
        if engine == "local":
            labels["local"] = str(pr.get("model") or "本地 VLM")
    return True, "", labels


def _prepare(engine: str, cids=None, only_failed: bool = False) -> dict:
    global _RUN_CFG, _RUN_S
    S, cfg = _current_cfg()
    ok, msg, labels = _preflight(engine, cfg)
    if not ok:
        return {"ok": False, "error": msg}
    samples = _load()
    if not samples:
        return {"ok": False, "error": "样本库为空：先在「候选队列」或「隔离区」的卡片上点「加入跑测」，或从别处收录 cid"}
    if cids:
        want = set()
        for x in cids:
            try:
                want.add(int(x))
            except (TypeError, ValueError):
                pass
        samples = [s for s in samples if int(s.get("cid") or 0) in want]
        if not samples:
            return {"ok": False, "error": "指定的 cid 不在样本库"}
    elif only_failed:
        engs = ["cloud", "local"] if engine == "both" else [engine]

        def _need(s):
            lr = s.get("last_results") or {}
            for e in engs:
                r = lr.get(e)
                if not isinstance(r, dict) or not r:
                    return True     # 没测过的也算进来
                if r.get("error") or bool(r.get("passed")) != _expect_of(s):
                    return True
            return False

        samples = [s for s in samples if _need(s)]
        if not samples:
            return {"ok": False, "error": "没有要重跑的样本：这个引擎上次跑过的都符合期望"}
    run_cids = [int(s["cid"]) for s in samples]
    _RUN_CFG = cfg
    _RUN_S = S
    return {"ok": True, "run_cids": run_cids, "labels": labels,
            "message": f"{ENGINE_LABELS[engine]} · {len(run_cids)} 条"}


def _mark_started(engine: str, run_cids: list, labels: dict) -> None:
    _RUN.update({
        "running": True, "engine": engine, "total": len(run_cids), "done": 0,
        "passed": 0, "match": 0, "current_cid": None, "started_at": time.time(),
        "finished_at": 0.0, "error": "", "stop": False, "stopped": False,
        "run_id": int(_RUN.get("run_id") or 0) + 1,
        "model": " + ".join(str(v) for v in (labels or {}).values() if v),
    })


def _execute(engine: str, run_cids: list, labels: dict = None, cfg: dict = None, S=None) -> dict:
    S = S or _RUN_S
    if S is None:
        import shicurator as S
    cfg = cfg or _RUN_CFG or getattr(S, "_cfg", None) or S.load_config()
    labels = labels or {}
    engs = ["cloud", "local"] if engine == "both" else [engine]
    cats = rules = None
    if "local" in engs:
        cats = S.prompt_categories(has_images=True)
        rules = S.cat_rules_map(cats)
    items = []
    for cid in run_cids:
        with _LOCK:
            if _RUN.get("stop"):
                _RUN["stopped"] = True
                break
            _RUN["current_cid"] = cid
        s = next((x for x in _load() if int(x.get("cid") or 0) == int(cid)), None)
        if s is None:
            with _LOCK:
                _RUN["done"] += 1
            continue
        row = {"cid": cid}
        for e in engs:
            muted = getattr(S, "usage_muted", None)
            if muted:
                muted(True)
            try:
                if e == "cloud":
                    res = _run_cloud(S, s, cfg, labels.get("cloud") or "")
                else:
                    res = _run_local(S, s, cfg, cats, rules, labels.get("local") or "")
            finally:
                if muted:
                    muted(False)
            with _LOCK:
                cur = _load()
                cs = next((x for x in cur if int(x.get("cid") or 0) == int(cid)), None)
                if cs is None:
                    continue
                exp = _expect_of(cs)
                out = _norm_result(res, e, cfg, labels.get(e) or res.get("model") or "")
                lr = cs.setdefault("last_results", {})
                prev = lr.get(e) if isinstance(lr.get(e), dict) else None
                if prev:
                    out["prev"] = {"passed": prev.get("passed"), "score": prev.get("score"),
                                   "at": prev.get("at") or "", "error": prev.get("error") or ""}
                lr[e] = out
                _save(cur)
                _RUN["passed"] += 1 if out.get("passed") else 0
                _RUN["match"] += 1 if (not out.get("error") and bool(out.get("passed")) == exp) else 0
                row[e] = {"passed": bool(out.get("passed")),
                          "match": (None if out.get("error") else (bool(out.get("passed")) == exp)),
                          "score": out.get("score"), "category": out.get("category"),
                          "error": out.get("error") or "", "elapsed_ms": out.get("elapsed_ms")}
        with _LOCK:
            _RUN["done"] += 1
        items.append(row)
    elapsed = round(time.time() - float(_RUN.get("started_at") or time.time()), 1)
    summary = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "engine": engine,
               "model": _RUN.get("model") or "", "total": len(run_cids), "done": len(items),
               "passed": int(_RUN.get("passed") or 0), "match": int(_RUN.get("match") or 0),
               "stopped": bool(_RUN.get("stopped")), "error": "", "elapsed_s": elapsed,
               "items": items}
    _append_history(summary)
    return summary


def _thread_main(engine: str, run_cids: list, labels: dict = None):
    summary = None
    try:
        summary = _execute(engine, run_cids, labels=labels, cfg=_RUN_CFG, S=_RUN_S)
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            _RUN["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        try:
            _append_history({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "engine": engine,
                             "model": _RUN.get("model") or "", "total": len(run_cids),
                             "done": int(_RUN.get("done") or 0),
                             "passed": int(_RUN.get("passed") or 0),
                             "match": int(_RUN.get("match") or 0),
                             "stopped": bool(_RUN.get("stopped")),
                             "error": _RUN["error"], "items": []})
        except Exception:  # noqa: BLE001
            pass
    finally:
        with _LOCK:
            _RUN["running"] = False
            _RUN["finished_at"] = time.time()
            _RUN["current_cid"] = None
    return summary


# ------------------------------------------------------------------ 对外：状态 / 任务
def state() -> dict:
    with _LOCK:
        d = dict(_RUN)
    now = time.time()
    if d.get("running") and d.get("started_at"):
        d["elapsed_s"] = round(now - float(d["started_at"]), 1)
    elif d.get("started_at") and d.get("finished_at"):
        d["elapsed_s"] = round(float(d["finished_at"]) - float(d["started_at"]), 1)
    else:
        d["elapsed_s"] = 0
    return d


def _view(s: dict) -> dict:
    exp = _expect_of(s)
    lr = {}
    for eng in ("cloud", "local"):
        r = (s.get("last_results") or {}).get(eng)
        if isinstance(r, dict) and r:
            r2 = dict(r)
            r2["match"] = None if r2.get("error") else (bool(r2.get("passed")) == exp)
            lr[eng] = r2
    en = ""
    if isinstance(s.get("expect"), dict):
        en = str(s["expect"].get("note") or "")
    return {
        "cid": s.get("cid"), "expect": bool(exp), "note": s.get("note") or "",
        "expect_note": en, "added_at": s.get("added_at") or "",
        "text": s.get("text") or "", "forward_summary": s.get("forward_summary") or "",
        "ocr_text": s.get("ocr_text") or "",
        "images": [{"i": i, "name": n} for i, n in enumerate(s.get("images") or [])],
        "current_model_verdict": s.get("current_model_verdict") or {},
        "last_results": lr,
    }


def payload() -> dict:
    """面板 GET /api/bench 的数据：样本 + 计数 + 任务进度 + 最近历史。"""
    views = [_view(s) for s in _load()]
    yes = sum(1 for v in views if v["expect"])
    hist = _history_lines()[-20:]
    last_by_engine = {}
    for h in reversed(hist):
        e = str(h.get("engine") or "")
        if e and e not in last_by_engine:
            last_by_engine[e] = h
    return {
        "samples": views,
        "counts": {"total": len(views), "yes": yes, "no": len(views) - yes,
                   "cloud": sum(1 for v in views if "cloud" in v["last_results"]),
                   "local": sum(1 for v in views if "local" in v["last_results"])},
        "state": state(),
        "history": hist,
        "last_runs": last_by_engine,
        "engines": [{"key": k, "label": ENGINE_LABELS[k]} for k in ENGINES],
    }


def start_run(engine: str = "cloud", cids=None, only_failed: bool = False) -> dict:
    engine = str(engine or "cloud").strip().lower()
    if engine not in ENGINES:
        return {"ok": False, "error": f"未知引擎 {engine}，可选：{', '.join(ENGINES)}"}
    with _LOCK:
        if _RUN.get("running"):
            return {"ok": False, "error": "已有一轮跑测在进行中，等它结束或先点「停止」"}
    p = _prepare(engine, cids, only_failed)
    if not p.get("ok"):
        return p
    with _LOCK:
        if _RUN.get("running"):
            return {"ok": False, "error": "已有一轮跑测在进行中"}
        _mark_started(engine, p["run_cids"], p["labels"])
    t = threading.Thread(target=_thread_main, args=(engine, p["run_cids"], p["labels"]),
                         name="bench-run", daemon=True)
    t.start()
    return {"ok": True, "message": "已开始：" + p["message"], "state": state()}


def run_blocking(engine: str = "cloud", cids=None, only_failed: bool = False) -> dict:
    """CLI 用：不开线程，直接跑完返回。"""
    engine = str(engine or "cloud").strip().lower()
    if engine not in ENGINES:
        return {"ok": False, "error": f"未知引擎 {engine}，可选：{', '.join(ENGINES)}"}
    with _LOCK:
        if _RUN.get("running"):
            return {"ok": False, "error": "已有一轮跑测在进行中"}
    p = _prepare(engine, cids, only_failed)
    if not p.get("ok"):
        return p
    with _LOCK:
        _mark_started(engine, p["run_cids"], p["labels"])
    summary = _thread_main(engine, p["run_cids"], p["labels"])
    err = state().get("error") or ""
    if err:
        return {"ok": False, "error": err, "run_cids": p["run_cids"], "summary": summary}
    return {"ok": True, "message": p["message"], "state": state(),
            "run_cids": p["run_cids"], "summary": summary}


def stop_run() -> dict:
    with _LOCK:
        if not _RUN.get("running"):
            return {"ok": False, "error": "当前没有跑测在进行"}
        _RUN["stop"] = True
        return {"ok": True, "message": "会在当前这条跑完后停止"}


# ------------------------------------------------------------------ 对外：样本维护
def add_samples(cids, expect: bool = True, note: str = "") -> dict:
    ids = []
    for x in (cids or []):
        try:
            int(x)
        except (TypeError, ValueError):
            continue
        ids.append(int(x))
    if not ids:
        return {"ok": False, "error": "没有提供候选编号 cid"}
    expect = bool(expect)
    label = "应转" if expect else "不应转"
    if not os.path.exists(DB_FILE):
        return {"ok": False, "error": f"未找到数据库：{DB_FILE}（先启动过搬屎、有了候选池再收录）"}
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    added, updated, skipped = [], [], []
    try:
        with _LOCK:
            samples = _load()
            by_cid = {int(s.get("cid") or 0): s for s in samples}
            os.makedirs(_img_dir(), exist_ok=True)
            for cid in ids:
                if cid in by_cid:
                    s = by_cid[cid]
                    e = s.get("expect") if isinstance(s.get("expect"), dict) else {"shareable": _expect_of(s)}
                    e["shareable"] = expect
                    e["note"] = f"用户标注：{label}"
                    s["expect"] = e
                    updated.append(cid)
                    continue
                c = con.execute("select * from candidate_pool where id=?", (cid,)).fetchone()
                if not c:
                    skipped.append({"cid": cid, "reason": "候选池里没有这个编号（可能已过期清理）"})
                    continue
                if str(c["status"] or "") == "blocked":
                    skipped.append({"cid": cid, "reason": "已拦截条目只留脱敏记录，没有原文和图，不能当样本"})
                    continue
                r = con.execute(
                    "select image_paths, image_path, content_text, forward_summary "
                    "from raw_messages where id=?", (c["raw_message_id"],)).fetchone()
                imgs = _split_imgs(r)
                saved = []
                for p in imgs:
                    if not os.path.isfile(p):
                        continue
                    try:
                        shutil.copy2(p, os.path.join(_img_dir(), f"{cid}_{os.path.basename(p)}"))
                        saved.append(f"{cid}_{os.path.basename(p)}")
                    except OSError:
                        pass
                text = (r["content_text"] if r else "") or ""
                if not saved and not text.strip():
                    skipped.append({"cid": cid, "reason": "这条既没有图也没有原文（图可能已被清理），没法当样本"})
                    continue
                sample = {
                    "cid": cid, "added_at": time.strftime("%Y-%m-%d"),
                    "images": saved, "text": text,
                    "forward_summary": (r["forward_summary"] if r else "") or "",
                    "ocr_text": (c["ocr_text"] or "")[:400],
                    "expect": {"shareable": expect, "note": f"用户标注：{label}"},
                    "note": note or "",
                    "current_model_verdict": {
                        "category": c["category"], "score": c["score"], "reason": c["reason"],
                        "engine": c["engine"], "route": c["route"], "status": c["status"],
                        "judged_at": c["created_at"],
                    },
                    "last_results": {},
                }
                samples.append(sample)
                by_cid[cid] = sample
                added.append(cid)
            if added or updated:
                _save(samples)
    finally:
        con.close()
    msg = f"新增 {len(added)} 条，更新期望 {len(updated)} 条"
    if skipped:
        msg += f"，跳过 {len(skipped)} 条"
    return {"ok": True, "added": added, "updated": updated, "skipped": skipped, "message": msg}


def delete_samples(cids) -> dict:
    ids = set()
    for x in (cids or []):
        try:
            ids.add(int(x))
        except (TypeError, ValueError):
            pass
    if not ids:
        return {"ok": False, "error": "没选中样本"}
    with _LOCK:
        samples = _load()
        keep, removed = [], []
        for s in samples:
            if int(s.get("cid") or 0) in ids:
                removed.append(s)
            else:
                keep.append(s)
        for s in removed:
            for f in s.get("images") or []:
                p = os.path.join(_img_dir(), os.path.basename(str(f)))
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except OSError:
                    pass
        if removed:
            _save(keep)
    return {"ok": True, "removed": [s.get("cid") for s in removed],
            "message": f"已删除 {len(removed)} 条样本（连同样本库里的图片副本）"}


def set_expect(cid, expect: bool) -> dict:
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "cid 无效"}
    expect = bool(expect)
    label = "应转" if expect else "不应转"
    with _LOCK:
        samples = _load()
        for s in samples:
            if int(s.get("cid") or 0) == cid:
                e = s.get("expect") if isinstance(s.get("expect"), dict) else {}
                e["shareable"] = expect
                e["note"] = f"用户标注：{label}"
                s["expect"] = e
                _save(samples)
                return {"ok": True, "message": f"#{cid} 期望已改为「{label}」"}
    return {"ok": False, "error": f"样本库里没有 #{cid}"}


def image_path(cid, idx) -> str:
    """样本图路径（只认样本库登记过的文件名，不接任意路径）。"""
    try:
        cid, idx = int(cid), int(idx)
    except (TypeError, ValueError):
        return ""
    s = next((x for x in _load() if int(x.get("cid") or 0) == cid), None)
    if not s:
        return ""
    imgs = s.get("images") or []
    if idx < 0 or idx >= len(imgs):
        return ""
    p = os.path.join(_img_dir(), os.path.basename(str(imgs[idx])))
    return p if os.path.isfile(p) else ""
