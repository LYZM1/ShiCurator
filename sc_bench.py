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
import re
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
               "model_results 按「引擎|模型名」分别存每个模型最近一次跑测结果（prev 为同一模型上一次的结果），"
               "换模型 / 重跑不会覆盖其它模型；last_results 只是兼容旧版的每引擎最近一条。"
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
        samples = data.get("samples") or []
    else:
        samples = data if isinstance(data, list) else []
    if isinstance(samples, list):
        # 旧版只有 last_results（按引擎一条）：读进内存时顺手补成按模型的 model_results，下次保存落盘
        for s in samples:
            if isinstance(s, dict) and not isinstance(s.get("model_results"), dict):
                s["model_results"] = _model_results(s)
    return samples


def _mkey(engine: str, model: str) -> str:
    """结果存档键：引擎|模型名（同一引擎换模型 → 各自一份结果，互不覆盖）。"""
    return f"{engine}|{str(model or '').strip() or '未记录模型'}"


def _model_results(s: dict) -> dict:
    """每条样本按「引擎|模型」分开存的跑测结果；旧字段 last_results 自动迁移成内存里的 model_results。"""
    mr = s.get("model_results") if isinstance(s, dict) else None
    if isinstance(mr, dict) and mr:
        return mr
    out = {}
    lr = (s.get("last_results") or {}) if isinstance(s, dict) else {}
    for eng in ("cloud", "local"):
        r = lr.get(eng) if isinstance(lr, dict) else None
        if isinstance(r, dict) and r:
            r2 = dict(r)
            r2.setdefault("engine", eng)
            out[_mkey(eng, str(r2.get("model") or ""))] = r2
    return out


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
        cfg = S.load_config()
        # 独立进程（CLI 跑测）：shicurator._cfg 导入时是空 dict，必须把读到的配置
        # 塞回模块全局——prompt_categories / cat_rules_map / llm_score 等一大片函数
        # 读的都是 _cfg 全局而不是传入的 cfg；不塞回去，分类枚举会塌缩成
        # ALWAYS_VISIBLE_CATS（只剩「影视截图」），模型被迫全判这一个分类。
        try:
            S._cfg = cfg
        except Exception:  # noqa: BLE001
            pass
        return S, cfg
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
        keys = {e: _mkey(e, labels.get(e) or "") for e in engs}

        def _need(s):
            mr = _model_results(s)
            for e in engs:
                r = mr.get(keys[e])
                if not isinstance(r, dict) or not r:
                    return True     # 这个模型没测过（或没测过这条）也算进来
                if r.get("error") or bool(r.get("passed")) != _expect_of(s):
                    return True
            return False

        samples = [s for s in samples if _need(s)]
        if not samples:
            return {"ok": False, "error": "没有要重跑的样本：这个模型上次跑过的都符合期望"}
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
    keys = {e: _mkey(e, labels.get(e) or "") for e in engs}
    cats = rules = None
    if "local" in engs:
        # 显式传 cfg：prompt_categories 不传 cfg 时读 S._cfg 全局，独立进程里是空的
        # （会塌缩成只剩「影视截图」一个分类）。双保险——_current_cfg 已把 cfg 塞回 _cfg。
        cats = S.prompt_categories(cfg=cfg, has_images=True)
        rules = S.cat_rules_map(cats, cfg=cfg)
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
                # 整条多图样本且用户标了期望相关/不相关 → 顺手跑一次整组相关性探针
                _res_rel = None
                if e == "local" and _rel_of(s) is not None and len(s.get("images") or []) >= 2:
                    _res_rel = _rel_probe_local(s, cfg)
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
                # 用户更正过期望分类 → 过线按更正后分类的门槛重算，并给结果标「改判」，
                # 让「模型把它归进高门槛分类逃过线」这种偏差直接暴露在结果里。
                _exp_cat = str((cs.get("expect") or {}).get("category") or "") \
                    if isinstance(cs.get("expect"), dict) else ""
                if _exp_cat and not out.get("error"):
                    out["cat_user"] = _exp_cat
                    if str(out.get("category") or "") != _exp_cat:
                        out["cat_fixed"] = True
                    out["floor"] = round(gate_of(cfg, _exp_cat), 2)
                    out["passed"] = is_pass({"category": _exp_cat, "score": out.get("score"),
                                             "worth": out.get("worth")}, cfg)
                # 按「引擎|模型名」存档：换模型跑不会覆盖别的模型；同模型重跑才覆盖并留 prev
                mr = cs.get("model_results")
                if not isinstance(mr, dict):
                    mr = _model_results(cs)
                    cs["model_results"] = mr
                mk = _mkey(e, out.get("model") or labels.get(e) or "")
                prev = mr.get(mk) if isinstance(mr.get(mk), dict) else None
                if prev:
                    out["prev"] = {"passed": prev.get("passed"), "score": prev.get("score"),
                                   "at": prev.get("at") or "", "error": prev.get("error") or ""}
                mr[mk] = out
                if _res_rel is not None:
                    out["rel"] = _res_rel
                lr = cs.setdefault("last_results", {})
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
               "model": _RUN.get("model") or "", "keys": keys,
               "total": len(run_cids), "done": len(items),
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
    mr = {}
    for k, r in _model_results(s).items():
        if isinstance(r, dict) and r:
            r2 = dict(r)
            r2["match"] = None if r2.get("error") else (bool(r2.get("passed")) == exp)
            r2["key"] = k
            mr[k] = r2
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
        "expect_note": en,
        "expect_category": str((s.get("expect") or {}).get("category") or "")
        if isinstance(s.get("expect"), dict) else "",
        "expect_rel": _rel_of(s),
        "src": s.get("src") or {},
        "added_at": s.get("added_at") or "",
        "text": s.get("text") or "", "forward_summary": s.get("forward_summary") or "",
        "ocr_text": s.get("ocr_text") or "",
        "images": [{"i": i, "name": n} for i, n in enumerate(s.get("images") or [])],
        "current_model_verdict": s.get("current_model_verdict") or {},
        "model_results": mr,
        "last_results": lr,
    }


def _models_index(samples: list) -> list:
    """已跑过的模型存档列表（按最近跑测时间倒序）：每个模型记录引擎、模型名、覆盖样本数与最近时间。"""
    seen = {}
    for s in samples:
        for k, r in _model_results(s).items():
            if not isinstance(r, dict) or not r:
                continue
            engine = str(r.get("engine") or k.split("|", 1)[0])
            m = seen.setdefault(k, {
                "key": k, "engine": engine, "engine_label": ENGINE_LABELS.get(engine, engine),
                "model": str(r.get("model") or ""), "n": 0, "errors": 0, "last_at": "",
            })
            m["n"] += 1
            if r.get("error"):
                m["errors"] += 1
            at = str(r.get("at") or "")
            if at > m["last_at"]:
                m["last_at"] = at
    return sorted(seen.values(), key=lambda x: (x["last_at"], x["key"]), reverse=True)


def payload() -> dict:
    """面板 GET /api/bench 的数据：样本 + 计数 + 模型存档列表 + 任务进度 + 最近历史。"""
    samples = _load()
    views = [_view(s) for s in samples]
    yes = sum(1 for v in views if v["expect"])
    lc = {"应当转": 0, "不应转": 0, "不应隔离": 0, "应当隔离": 0}
    for s in samples:
        e = s.get("expect") if isinstance(s.get("expect"), dict) else {}
        lab = str(e.get("label") or "") or ("应当转" if _expect_of(s) else "不应转")
        if lab in lc:
            lc[lab] += 1
    hist = _history_lines()[-20:]
    cats = []
    try:
        _ps, _pcfg = _current_cfg()
        if _ps is not None:
            cats = list(_ps.prompt_categories(cfg=_pcfg, has_images=True) or [])
    except Exception:  # noqa: BLE001
        cats = []
    last_by_engine = {}
    for h in reversed(hist):
        e = str(h.get("engine") or "")
        if e and e not in last_by_engine:
            last_by_engine[e] = h
    return {
        "samples": views,
        "models": _models_index(samples),
        "rel_groups": rel_groups_view(),
        "categories": cats,
        "counts": {"total": len(views), "yes": yes, "no": len(views) - yes,
                   "labels": lc,
                   "cloud": sum(1 for v in views if "cloud" in v["last_results"]),
                   "local": sum(1 for v in views if "local" in v["last_results"])},
        "state": state(),
        "history": hist,
        "last_runs": last_by_engine,
        "engines": [{"key": k, "label": ENGINE_LABELS[k]} for k in ENGINES],
    }


def samples_page(q: str = "", src: str = "all", page: int = 0, size: int = 30) -> dict:
    """样本列表分页 + 搜索 + 来源筛选（2027-01-02）：跑测页滚动触底动态载入下一批。

    q：空格分词多词 AND，匹配样本全部可读字段（编号/文字/OCR/备注/期望/分类/模型名…）。
    src：all / panel（候选或隔离区收录）/ qq（QQ 指令导入）/ raw（原始消息导入）/ image（图片导入）。
    """
    samples = _load()

    def _hay(s: dict) -> str:
        e = s.get("expect") if isinstance(s.get("expect"), dict) else {}
        v = s.get("current_model_verdict") or {}
        parts = [s.get("cid"), s.get("text"), s.get("forward_summary"), s.get("ocr_text"),
                 s.get("note"), s.get("added_at"), e.get("label"), e.get("note"),
                 e.get("category"), v.get("category"), v.get("reason"),
                 ("" if v.get("score") is None else v.get("score")),
                 (s.get("src") or {}).get("kind")]
        for r in (s.get("model_results") or {}).values():
            if isinstance(r, dict):
                parts += [r.get("model"), r.get("category"), r.get("reason")]
        return " ".join(str(x) for x in parts if x is not None).lower()

    terms = [t.lower() for t in str(q or "").split() if t.strip()]
    rows = [s for s in samples if all(t in _hay(s) for t in terms)]
    if src and str(src) != "all":
        want = str(src)
        rows = [s for s in rows
                if str((s.get("src") or {}).get("kind") or "panel") == want]
    page = max(0, int(page or 0))
    size = max(1, min(200, int(size or 30)))
    start = page * size
    chunk = rows[start:start + size]
    return {"ok": True, "rows": [_view(s) for s in chunk], "total": len(rows),
            "page": page, "size": size, "has_more": start + len(chunk) < len(rows)}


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
EXPECT_LABELS = ("应当转", "不应转", "应当隔离", "不应隔离")


def _norm_label(label, expect: bool) -> str:
    """期望来源标签：候选区标「应当转/不应转」，隔离区标「应当隔离/不应隔离」。
    传了不认识的值按 expect 兜底。"""
    s = str(label or "").strip()
    return s if s in EXPECT_LABELS else ("应当转" if expect else "不应转")


def add_samples(cids, expect: bool = True, note: str = "", label: str = "") -> dict:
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
    lab = _norm_label(label, expect)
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
                    e["label"] = lab
                    e["note"] = f"用户标注：{lab}"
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
                    "expect": {"shareable": expect, "label": lab, "note": f"用户标注：{lab}"},
                    "note": note or "",
                    "current_model_verdict": {
                        "category": c["category"], "score": c["score"], "reason": c["reason"],
                        "engine": c["engine"], "route": c["route"], "status": c["status"],
                        "judged_at": c["created_at"],
                    },
                    "last_results": {},
                    "model_results": {},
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


def delete_model(key: str) -> dict:
    """删除某个模型在所有样本上存档的跑测结果（样本本身与其它模型的结果不受影响）。"""
    key = str(key or "").strip()
    if not key:
        return {"ok": False, "error": "没指定要删除的模型存档（key）"}
    eng = key.split("|", 1)[0]
    with _LOCK:
        samples = _load()
        removed = 0
        for s in samples:
            mr = s.get("model_results") if isinstance(s.get("model_results"), dict) else None
            if mr and key in mr:
                mr.pop(key, None)
                removed += 1
                # 兼容字段 last_results[引擎] 指向剩下最新的那个模型
                lr = s.setdefault("last_results", {})
                best = None
                for k2, r2 in mr.items():
                    if not isinstance(r2, dict):
                        continue
                    e2 = str(r2.get("engine") or k2.split("|", 1)[0])
                    if e2 == eng and (best is None or str(r2.get("at") or "") > str(best.get("at") or "")):
                        best = r2
                if best is not None:
                    lr[eng] = best
                else:
                    lr.pop(eng, None)
        if removed:
            _save(samples)
    if not removed:
        return {"ok": False, "error": "样本库里没有这个模型的跑测结果（可能已经删过）"}
    return {"ok": True, "removed": removed,
            "message": f"已删除该模型在 {removed} 条样本上的跑测结果（样本和其它模型的结果都还在）"}


def set_expect(cid, expect: bool, label: str = "") -> dict:
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "cid 无效"}
    expect = bool(expect)
    label = str(label or "").strip()
    if label not in ("应当转", "不应转", "应当隔离", "不应隔离"):
        label = ""
    with _LOCK:
        samples = _load()
        for s in samples:
            if int(s.get("cid") or 0) == cid:
                e = s.get("expect") if isinstance(s.get("expect"), dict) else {}
                if label:
                    # 显式指定标签（批量操作用）：直接落，转发/隔离语义都允许；
                    # shareable 由标签本身推导（应当转 / 不应隔离 = 能发）
                    lab = label
                    e["shareable"] = lab in ("应当转", "不应隔离")
                else:
                    # 原来标的是隔离区语义（应当隔离/不应隔离）→ 切期望时保持隔离语义；
                    # 否则按候选语义（应当转/不应转）
                    old = str(e.get("label") or "")
                    lab = ("不应隔离" if expect else "应当隔离") if old in ("应当隔离", "不应隔离") \
                        else ("应当转" if expect else "不应转")
                    e["shareable"] = expect
                e["label"] = lab
                e["note"] = f"用户标注：{lab}"
                s["expect"] = e
                _save(samples)
                return {"ok": True, "message": f"#{cid} 期望已改为「{lab}」"}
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


# ------------------------------------------------------------------ 期望分类 / 相关性期望
def set_category(cid, cat: str) -> dict:
    """更正样本的期望分类：已有结果与新跑测都按更正后分类的门槛判过线，
    模型判成别的分类会在结果上标「改判」（把「归进高门槛分类逃过线」暴露出来）。"""
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "cid 无效"}
    cat = str(cat or "").strip()[:30]
    S, cfg = _current_cfg()
    if cat:
        try:
            cats = S.prompt_categories(cfg=cfg, has_images=True) if S else []
        except Exception:  # noqa: BLE001
            cats = []
        if cats and cat not in cats:
            return {"ok": False, "error": f"「{cat}」不在分类枚举里（当前共 {len(cats)} 个分类）"}
    if cfg is None:
        try:
            import sc_config
            cfg = sc_config.load()
        except Exception:  # noqa: BLE001
            cfg = {}
    with _LOCK:
        samples = _load()
        for s in samples:
            if int(s.get("cid") or 0) == cid:
                e = s.get("expect") if isinstance(s.get("expect"), dict) else {"shareable": _expect_of(s)}
                e["category"] = cat
                s["expect"] = e
                # 已有结果按新分类门槛重算过线（分数没变，不用重跑模型）
                n = 0
                mr = s.get("model_results")
                if not isinstance(mr, dict):
                    mr = _model_results(s)
                    s["model_results"] = mr
                for _k, r0 in mr.items():
                    if isinstance(r0, dict) and not r0.get("error") and r0.get("score") is not None:
                        c0 = cat or str(r0.get("category") or "")
                        r0["cat_user"] = cat
                        r0["cat_fixed"] = bool(cat) and str(r0.get("category") or "") != cat
                        r0["floor"] = round(gate_of(cfg, c0), 2)
                        r0["passed"] = is_pass({"category": c0, "score": r0.get("score"),
                                                "worth": r0.get("worth")}, cfg)
                        n += 1
                _save(samples)
                return {"ok": True, "reevaluated": n,
                        "message": f"#{cid} 期望分类已{'清空' if not cat else '设为「' + cat + '」'}"
                                   f"（已有结果重算过线 {n} 条）"}
    return {"ok": False, "error": f"样本库里没有 #{cid}"}


def set_rel(cid, rel) -> dict:
    """标注样本的期望相关性：True=应当判相关/成套，False=应当判不相关，None/清除=不测。
    只对 ≥2 张图的样本有意义；跑测时（本地引擎）会用相关性探针实测并比对。"""
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "cid 无效"}
    if rel is None or str(rel).strip().lower() in ("", "none", "null", "清除", "clear"):
        val = None
    elif rel is True or str(rel).strip() in ("true", "1", "True", "相关", "应当相关", "成套"):
        val = True
    elif rel is False or str(rel).strip() in ("false", "0", "False", "不相关", "应当不相关"):
        val = False
    else:
        return {"ok": False, "error": "rel 取值：相关 / 不相关 / 清除"}
    with _LOCK:
        samples = _load()
        for s in samples:
            if int(s.get("cid") or 0) == cid:
                if val is not None and len(s.get("images") or []) < 2:
                    return {"ok": False, "error": "相关性期望只对 ≥2 张图的样本有意义（单图没有可判的相关性）"}
                e = s.get("expect") if isinstance(s.get("expect"), dict) else {"shareable": _expect_of(s)}
                if val is None:
                    e.pop("rel", None)
                else:
                    e["rel"] = val
                s["expect"] = e
                _save(samples)
                return {"ok": True,
                        "message": f"#{cid} 相关性期望已{'清除' if val is None else ('设为「相关/成套」' if val else '设为「不相关」')}；跑测时用本地 VLM 相关性探针实测"}
    return {"ok": False, "error": f"样本库里没有 #{cid}"}


def _rel_of(s: dict):
    """样本的期望相关性：True/False/None（没标）。"""
    e = s.get("expect")
    if isinstance(e, dict) and isinstance(e.get("rel"), bool):
        return e["rel"]
    return None


# ------------------------------------------------------------------ 相关性探针（跑测专用）
_REL_PROMPT = ("下面按顺序给你 {n} 张图{txt}。判断它们是否「相关」：相关 = 成套/同一事件/"
               "同一主题的连续内容/对比递进；不相关 = 各自独立、硬凑不到一起"
               "（不要因为都是表情包或都是二次元就算相关）。"
               "只回一个 JSON：{{\"related\": true 或 false, \"why\": \"一句话依据\"}}")


def _rel_probe_local(s: dict, cfg: dict) -> dict:
    """跑测专用相关性探针：把样本的多张图放进同一次请求发给本地 VLM，问「是否相关/成套」。

    线上没有独立的相关性判定输出（它藏在打分提示词的方法论里），所以用同一个模型、
    同一个端口单独测它的相关性判断力；结果存进该模型存档的 rel 字段，
    与 expect.rel 比对出「误合 / 误拆」。只支持 OpenAI 兼容后端（llama-server）。
    """
    import requests as _rq
    import sc_local
    files = [os.path.join(_img_dir(), str(f)) for f in (s.get("images") or [])]
    files = [p for p in files if os.path.isfile(p)][:4]
    rec = {"verdict": None, "why": "", "error": "", "n_imgs": len(files),
           "at": time.strftime("%Y-%m-%d %H:%M:%S"), "elapsed_ms": 0}
    if len(files) < 2:
        rec["error"] = "可用图不足 2 张，没法测相关性"
        return rec
    t0 = time.time()
    try:
        st = sc_local.status_cached(auto=True, cfg=cfg)
        if not st.get("ok"):
            rec["error"] = st.get("error") or "本地 VLM 未运行"
            return rec
        if st.get("backend") == "ollama":
            rec["error"] = "ollama 后端不支持多图请求，相关性探针只在 llama-server / OpenAI 兼容端口可用"
            return rec
        vm = (st.get("roles") or {}).get("judge") \
            or (st.get("roles") or {}).get("ocr_fallback") or st.get("vision_model") or ""
        if not vm:
            rec["error"] = "没有可用的本地视觉模型（没指派裁判/图文兜底角色）"
            return rec
        _txt = str(s.get("text") or "").strip()
        prompt = _REL_PROMPT.format(n=len(files), txt=("；配文：" + _txt[:200]) if _txt else "")
        content = [{"type": "text", "text": prompt}]
        for p in files:
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{sc_local._img_b64(p, 896)}"}})
        lm = cfg.get("local_model") or {}
        base = str(st.get("base") or "").rstrip("/")
        payload = {"model": vm, "temperature": 0.3, "max_tokens": 220,
                   "messages": [{"role": "user", "content": content}], **sc_local._no_think(base)}
        if lm.get("no_prompt_cache"):
            payload["cache_prompt"] = False
        r = _rq.post(f"{base}/v1/chat/completions", json=payload,
                     timeout=float(lm.get("timeout", 25)) * 4)
        r.raise_for_status()
        raw = sc_local._msg_of(r.json())[0]
        m = re.search(r'"related"\s*[:：]\s*(true|false)', str(raw), re.IGNORECASE)
        if not m:
            rec["error"] = f"模型没回相关性的 JSON：{str(raw)[:80]}"
            return rec
        rec["verdict"] = m.group(1).lower() == "true"
        m2 = re.search(r'"why"\s*[:：]\s*"([^"]{0,200})"', str(raw))
        rec["why"] = (m2.group(1) if m2 else str(raw).strip()[:120])
    except Exception as exc:  # noqa: BLE001
        rec["error"] = f"{type(exc).__name__}: {str(exc)[:140]}"
    rec["elapsed_ms"] = int((time.time() - t0) * 1000)
    return rec


# ------------------------------------------------------------------ 批量导入
IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
IMPORT_ID_BASE = 10_000_000     # 导入样本的合成编号从 1000 万起，不与候选池自增 id 相撞
IMPORT_MAX_FILES = 30
IMPORT_MAX_MSGS = 50


def _next_import_id(samples) -> int:
    top = IMPORT_ID_BASE - 1
    for s in samples:
        try:
            v = int(s.get("cid") or 0)
        except (TypeError, ValueError):
            continue
        if v >= IMPORT_ID_BASE and v > top:
            top = v
    return top + 1


def _import_sample(sid, images_saved, text, fwd, ocr, note, src, verdict) -> dict:
    return {
        "cid": sid, "added_at": time.strftime("%Y-%m-%d"),
        "images": images_saved, "text": text, "forward_summary": fwd, "ocr_text": ocr,
        "expect": {"shareable": True, "label": "应当转", "note": note or "批量导入，默认应当转（可逐条改）"},
        "note": note or "", "src": src, "current_model_verdict": verdict,
        "last_results": {}, "model_results": {},
    }


def _copy_bench_img(src_path: str, sid: int) -> str:
    base = os.path.basename(src_path)
    dst = os.path.join(_img_dir(), f"{sid}_{base}")
    shutil.copy2(src_path, dst)
    return f"{sid}_{base}"


def _prejudge_store(sid: int, engine: str, model: str, out: dict) -> None:
    """初判结果写进该样本的模型存档（local/cloud 各自独立 key）。"""
    with _LOCK:
        cur = _load()
        cs = next((x for x in cur if int(x.get("cid") or 0) == int(sid)), None)
        if cs is not None:
            mr = cs.get("model_results")
            if not isinstance(mr, dict):
                mr = _model_results(cs)
                cs["model_results"] = mr
            mk = _mkey(engine, out.get("model") or model)
            mr[mk] = out
            cs.setdefault("last_results", {})[engine] = out
            _save(cur)


def _prejudge(samples_new: list) -> dict:
    """导入后初跑一遍（分类/判分，与跑测同一口径）：结果进模型存档，
    用户照着结果改期望 / 更正分类即可。不写候选池、不计用量。

    2027-01-02：本地 VLM 没载入 → 自动用云端代劳初判（QQ 指令导入与批量导入同逻辑，
    用户要求）。返回里带 engine 字段让调用方提示「本地初判 / 云端代劳」。
    """
    if not samples_new:
        return {"ok": True, "engine": "local", "done": 0, "failed": 0}
    S, cfg = _current_cfg()
    if S is None:
        return {"ok": False, "error": "引擎模块没就绪，没法初判", "skipped": len(samples_new)}
    model = ""
    try:
        import sc_models
        pr = sc_models.probe_running(cfg) or {}
        if pr.get("ok"):
            model = os.path.basename(str(pr.get("model") or ""))
            try:
                sc_models.manager(cfg).attach(pr)   # 独立进程里先接管现役 llama-server
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        model = ""
    if not model:
        # 本地 VLM 没在跑 → 云端代劳（不再直接放弃初判）
        return _prejudge_cloud(samples_new)
    try:
        cats = S.prompt_categories(cfg=cfg, has_images=True)
        rules = S.cat_rules_map(cats, cfg=cfg)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"分类枚举拿不到：{exc}", "skipped": len(samples_new)}
    muted = getattr(S, "usage_muted", None)
    done = failed = 0
    for s in samples_new:
        if muted:
            muted(True)
        try:
            res = _run_local(S, s, cfg, cats, rules, model)
        finally:
            if muted:
                muted(False)
        out = _norm_result(res, "local", cfg, model)
        _prejudge_store(int(s.get("cid") or 0), "local", model, out)
        if out.get("error"):
            failed += 1
        else:
            done += 1
    return {"ok": True, "engine": "local", "model": model, "done": done, "failed": failed}


def _prejudge_cloud(samples_new: list) -> dict:
    """本地 VLM 不在线时的云端代劳初判（跑测口径、usage_muted 不计线上用量）。"""
    S, cfg = _current_cfg()
    if S is None:
        return {"ok": False, "error": "引擎模块没就绪，没法初判", "skipped": len(samples_new)}
    try:
        import sc_vlmapi
        order = [x for x in (sc_vlmapi.call_order(cfg) or []) if isinstance(x, dict)]
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读取云端 API 配置失败：{exc}", "skipped": len(samples_new)}
    if not order:
        return {"ok": False, "error": "本地 VLM 不在线且未配置云端 API：初判没法代劳"
                                      "（样本已入库，稍后载入模型或配上 API 再手动跑测）",
                "skipped": len(samples_new)}
    it0 = order[0]
    model = f"{it0.get('name') or '?'}/{it0.get('model') or '自动选择'}"
    muted = getattr(S, "usage_muted", None)
    done = failed = 0
    for s in samples_new:
        if muted:
            muted(True)
        try:
            res = _run_cloud(S, s, cfg, model)
        finally:
            if muted:
                muted(False)
        out = _norm_result(res, "cloud", cfg, model)
        _prejudge_store(int(s.get("cid") or 0), "cloud", model, out)
        if out.get("error"):
            failed += 1
        else:
            done += 1
    return {"ok": True, "engine": "cloud", "model": model, "done": done, "failed": failed}


def import_images(paths, prejudge: bool = True, note: str = "") -> dict:
    """批量导入本地图片当样本：每张一条（编号从 1000 万起的合成编号）。
    prejudge=True 时导入后立刻用本地 VLM 初判一遍（分类/判分进模型存档）。"""
    if isinstance(paths, str):
        paths = [paths]
    files = []
    for p in (paths or []):
        p = str(p or "")
        if not p or not os.path.isfile(p):
            continue
        if os.path.splitext(p)[1].lower() not in IMG_EXTS:
            continue
        try:
            if os.path.getsize(p) <= 0:
                continue
        except OSError:
            continue
        files.append(p)
    files = files[:IMPORT_MAX_FILES]
    if not files:
        return {"ok": False,
                "error": "没有可导入的图片（支持 png/jpg/jpeg/gif/webp/bmp，单批最多 30 张）"}
    added = []
    with _LOCK:
        samples = _load()
        os.makedirs(_img_dir(), exist_ok=True)
        for p in files:
            sid = _next_import_id(samples)
            try:
                saved = [_copy_bench_img(p, sid)]
            except OSError:
                continue
            samples.append(_import_sample(sid, saved, "", "", "", note,
                                          {"kind": "image", "origin": os.path.basename(p)}, {}))
            added.append(sid)
        if added:
            _save(samples)
    if not added:
        return {"ok": False, "error": "图片都没能复制进样本库（磁盘或权限问题）"}
    msg = f"导入 {len(added)} 张图片样本（{'#'+str(added[0])+'~#'+str(added[-1]) if len(added) > 1 else '#'+str(added[0])}）"
    r = {"ok": True, "added": added, "message": msg}
    if prejudge:
        with _LOCK:
            cur = _load()
            new = [x for x in cur if int(x.get("cid") or 0) in set(added)]
        pj = _prejudge(new)
        r["prejudge"] = pj
        r["message"] = msg + (f"，本地 VLM 初判完成 {pj.get('done', 0)} 条（失败 {pj.get('failed', 0)}）"
                              if pj.get("ok") else f"；初判没跑成：{pj.get('error') or '未知原因'}")
    return r


def import_messages(id_text, split_multi: bool = True, prejudge: bool = True, note: str = "") -> dict:
    """从原始消息批量导入样本：按消息号（raw_messages.id 或协议 source_msg_id）取原文原图。

    · 合并转发卡 → 整卡一条样本；单条多图在 split_multi=True 时每张图拆一条（配文挂第一张，
      便于逐条测「应当转」），False 时整条一条（多图同存，可标相关/不相关测相关性探针）。
    · 纯文字消息也能导（本地 VLM 判不了纯文字，只能用云端模型测）。
    · 每个拆分单元带 src 记录来源，重复导入同一消息同一单元会跳过。
    """
    import re as _re
    ids = []
    for t in _re.findall(r"\d+", str(id_text or "")):
        v = int(t)
        if v not in ids:
            ids.append(v)
    ids = ids[:IMPORT_MAX_MSGS]
    if not ids:
        return {"ok": False, "error": "没解析到消息号（把消息 ID 粘进来，多个用空格/逗号/换行分隔）"}
    if not os.path.exists(DB_FILE):
        return {"ok": False, "error": f"未找到数据库：{DB_FILE}（先启动过搬屎再导）"}
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    added, skipped, missing = [], [], []
    try:
        with _LOCK:
            samples = _load()
            by_src = set()
            for s in samples:
                src = s.get("src") or {}
                if src.get("kind") == "raw":
                    by_src.add((int(src.get("raw_id") or -1), int(src.get("unit") or 0)))
            os.makedirs(_img_dir(), exist_ok=True)
            for v in ids:
                row = con.execute("select * from raw_messages where id=?", (v,)).fetchone()
                if row is None:
                    row = con.execute("select * from raw_messages where source_msg_id=? "
                                      "order by id desc limit 1", (v,)).fetchone()
                if row is None:
                    missing.append(v)
                    continue
                if str(row["status"] or "") == "blocked":
                    skipped.append({"id": v, "reason": "已拦截条目只留脱敏记录，没有原文和图，不能当样本"})
                    continue
                imgs = _split_imgs(row)
                text = str(row["content_text"] or "")
                fwd = str(row["forward_summary"] or "")
                if not imgs and not text.strip() and not fwd.strip():
                    skipped.append({"id": v, "reason": "这条既没有图也没有文字（图可能已被清理）"})
                    continue
                cand = con.execute("select * from candidate_pool where raw_message_id=? "
                                   "order by id desc limit 1", (int(row["id"]),)).fetchone()
                if fwd.strip():
                    units = [(imgs, text, fwd)]
                elif len(imgs) > 1 and split_multi:
                    units = [([imgs[0]], text, "")] + [([p], "", "") for p in imgs[1:]]
                else:
                    units = [(imgs, text, "")]
                new_units = 0
                for ui, (uimgs, utext, ufwd) in enumerate(units):
                    if (int(row["id"]), ui) in by_src:
                        continue
                    sid = _next_import_id(samples)
                    saved = []
                    for p in uimgs:
                        if not os.path.isfile(p):
                            continue
                        try:
                            saved.append(_copy_bench_img(p, sid))
                        except OSError:
                            pass
                    if not saved and not utext.strip():
                        continue
                    verdict = {}
                    if cand is not None:
                        verdict = {"category": cand["category"], "score": cand["score"],
                                   "reason": cand["reason"], "engine": cand["engine"],
                                   "route": "", "status": cand["status"],
                                   "judged_at": cand["created_at"]}
                    samples.append(_import_sample(
                        sid, saved, utext, ufwd,
                        ((cand["ocr_text"] if cand is not None else "") or "")[:400],
                        note, {"kind": "raw", "raw_id": int(row["id"]), "unit": ui,
                               "source_msg_id": int(row["source_msg_id"] or 0)}, verdict))
                    added.append(sid)
                    new_units += 1
                if not new_units:
                    skipped.append({"id": v, "reason": "这条（或它的全部拆分单元）之前已经导入过，跳过"})
            if added:
                _save(samples)
    finally:
        con.close()
    msg = f"导入 {len(added)} 条样本"
    if skipped:
        msg += f"，跳过 {len(skipped)} 条"
    if missing:
        msg += f"，{len(missing)} 个消息号没找到"
    r = {"ok": bool(added), "added": added, "skipped": skipped, "missing": missing, "message": msg}
    if not added:
        r["error"] = msg
    elif prejudge:
        with _LOCK:
            cur = _load()
            new = [x for x in cur if int(x.get("cid") or 0) in set(added)]
        pj = _prejudge(new)
        r["prejudge"] = pj
        r["message"] = msg + (f"，本地 VLM 初判完成 {pj.get('done', 0)} 条（失败 {pj.get('failed', 0)}）"
                              if pj.get("ok") else f"；初判没跑成：{pj.get('error') or '未知原因'}")
    return r


# ------------------------------------------------------------------ QQ 指令导入（/加 选项）
QQ_OPT_LABELS = {0: "应当转", 1: "不应转", 2: "不应隔离", 3: "应当隔离"}
QQ_REL_GROUP_NAME = "QQ导入"


def _qq_rel_group_ensure(sid: int, belong: bool) -> int:
    """把样本归入常驻「QQ导入」相关性组（没有就建，单成员也允许）。

    rel_group_add 面板入口要求 ≥2 条，但 QQ 端是一条一条加的——这里直接维护组文件，
    opt=4 → 相关（expect_rel=True），opt=5 → 混入（False）。已在组内的只更新期望。
    """
    with _LOCK:
        groups = _groups_load()
        g = next((x for x in groups if str(x.get("name") or "") == QQ_REL_GROUP_NAME), None)
        if g is None:
            gid = max([int(x.get("gid") or 0) for x in groups] or [0]) + 1
            g = {"gid": gid, "name": QQ_REL_GROUP_NAME,
                 "note": "QQ 指令导入的相关性测试组（/加 4 相关 · /加 5 混入）",
                 "added_at": time.strftime("%Y-%m-%d %H:%M"),
                 "members": [], "results": {}}
            groups.append(g)
        gid = int(g.get("gid") or 0)
        members = g.setdefault("members", [])
        hit = next((m for m in members if int(m.get("cid") or 0) == int(sid)), None)
        if hit is not None:
            hit["expect_rel"] = belong
        else:
            members.append({"cid": int(sid), "expect_rel": bool(belong)})
        _groups_save(groups)
        return gid


def add_from_qq(text: str, img_paths: list, ocr_text: str = "", opt: int = 0,
                message_id: int = 0, note: str = "") -> dict:
    """QQ 端「/加 选项」导入：把引用的一条消息存成样本（2027-01-02）。

    opt：0 应当转 / 1 不应转 / 2 不应隔离 / 3 应当隔离 / 4 相关（进「QQ导入」相关性组·属于）/
    5 混入（同组·混入）。4/5 的主期望仍记「应当转」（相关性是另一条轴，不占转发期望）。
    初判引擎自动选：本地 VLM 在线用本地；不在线用云端代劳（usage_muted 不计线上用量）。
    同一条 QQ 消息（message_id）重复导入 = 更新期望，不重复建样本。
    """
    text = str(text or "").strip()
    img_paths = [p for p in (img_paths or []) if p and os.path.isfile(p)][:IMPORT_MAX_FILES]
    if not text and not img_paths:
        return {"ok": False, "error": "这条消息既没有可存的文字也没有可下载的图"}
    try:
        opt = int(opt)
    except (TypeError, ValueError):
        opt = 0
    if opt not in (0, 1, 2, 3, 4, 5):
        return {"ok": False, "error": "选项取值 0~5（0.应当转 1.不应转 2.不应隔离 3.应当隔离 4.相关 5.混入）"}
    shareable = opt in (0, 2, 4, 5)
    # 4/5：主期望仍记「应当转」（相关性是另一条轴，不占转发期望）
    label = QQ_OPT_LABELS.get(opt, "应当转")
    with _LOCK:
        samples = _load()
        # 同一条 QQ 消息重复加 → 更新期望
        existing = None
        if message_id:
            for s in samples:
                src = s.get("src") or {}
                if src.get("kind") == "qq" and int(src.get("message_id") or 0) == int(message_id):
                    existing = s
                    break
        if existing is not None:
            e = existing.get("expect") if isinstance(existing.get("expect"), dict) else {}
            e["shareable"] = shareable
            e["label"] = label
            e["note"] = note or f"QQ 指令导入：{label}"
            existing["expect"] = e
            sid = int(existing.get("cid") or 0)
            _save(samples)
            r = {"ok": True, "cid": sid, "label": label, "updated": True}
        else:
            sid = _next_import_id(samples)
            os.makedirs(_img_dir(), exist_ok=True)
            saved = []
            for p in img_paths:
                try:
                    saved.append(_copy_bench_img(p, sid))
                except OSError:
                    pass
            if not saved and not text.strip():
                return {"ok": False, "error": "图片都没保存下来，没法当样本"}
            s = _import_sample(sid, saved, text, "", (ocr_text or "")[:400], note,
                               {"kind": "qq", "message_id": int(message_id or 0), "opt": opt}, {})
            s["expect"] = {"shareable": shareable, "label": label,
                           "note": note or f"QQ 指令导入：{label}"}
            samples.append(s)
            _save(samples)
            r = {"ok": True, "cid": sid, "label": label, "updated": False}
    # 4/5：相关性轴 → 归入常驻「QQ导入」相关性组（相关/混入），≥2 图顺带标整组 rel 期望
    if opt in (4, 5):
        gid = _qq_rel_group_ensure(sid, belong=(opt == 4))
        r["rel"] = {"gid": gid, "expect_rel": (opt == 4), "name": QQ_REL_GROUP_NAME}
        with _LOCK:
            _n_imgs = len(next((x.get("images") or [] for x in _load()
                                if int(x.get("cid") or 0) == sid), []) or [])
        if _n_imgs >= 2:
            set_rel(sid, opt == 4)
    # 初判：传入真实样本（_run_local/_run_cloud 要读 images/text）
    with _LOCK:
        _cur = _load()
        _s_now = next((x for x in _cur if int(x.get("cid") or 0) == sid), None)
    r["prejudge"] = _prejudge([_s_now] if _s_now else [])
    return r


# ------------------------------------------------------------------ 相关性组（拆开 + 混入不相关内容，逐条判准）
REL_GROUP_MAX_MEMBERS = 8

_REL_GROUP_PROMPT = (
    "下面是同一个人连发的 {n} 条内容（按顺序编号 1~{n}），其中可能混入了不属于这组的不相关内容。"
    "逐条判断：该条与这组其它内容是否相关（成套/同一事件/同一主题连续/对比递进）；"
    "不相关 = 独立的另一回事、硬凑不到一起（不要因为都是表情包或都是二次元就算相关）。"
    "只回一个 JSON：{{\"verdicts\": {{\"1\": true 或 false, \"2\": …}}, \"why\": \"一句话依据\"}}，"
    "verdicts 必须包含全部 {n} 条的判断。"
)


def _groups_path() -> str:
    return os.path.join(BENCH_DIR, "rel_groups.json")


def _groups_load() -> list:
    p = _groups_path()
    if not os.path.isfile(p):
        return []
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        gs = d.get("groups") if isinstance(d, dict) else d
        return gs if isinstance(gs, list) else []
    except (ValueError, TypeError, OSError):
        return []


def _groups_save(groups: list) -> None:
    os.makedirs(BENCH_DIR, exist_ok=True)
    p = _groups_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"_说明": "相关性测试组：members 逐条标 expect_rel（True=相关·本组内容 / False=混入·不相关诱饵），"
                            "results 按「引擎|模型名」存探针判定（verdicts 按成员 cid）。",
                   "groups": groups}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _sample_brief(s: dict) -> dict:
    imgs = s.get("images") or []
    return {"cid": s.get("cid"), "n_imgs": len(imgs),
            "text": (str(s.get("text") or "") or str(s.get("forward_summary") or "")
                     or ("OCR：" + str(s.get("ocr_text") or "") if s.get("ocr_text") else "")).strip()[:80]}


def rel_group_add(cids, name: str = "", note: str = "") -> dict:
    """把几条样本建成一个相关性测试组：全部成员默认标「相关」，之后逐条把诱饵改标「混入」。"""
    ids = []
    for x in (cids or []):
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v not in ids:
            ids.append(v)
    ids = ids[:REL_GROUP_MAX_MEMBERS]
    if len(ids) < 2:
        return {"ok": False, "error": f"至少要 2 条样本才能建组（单组最多 {REL_GROUP_MAX_MEMBERS} 条）"}
    with _LOCK:
        samples = _load()
        known = {int(s.get("cid") or 0) for s in samples}
        members = [c for c in ids if c in known]
        if len(members) < 2:
            return {"ok": False, "error": "选中的编号里在样本库找不到 2 条以上（先加入跑测样本库）"}
        groups = _groups_load()
        gid = max([int(g.get("gid") or 0) for g in groups] or [0]) + 1
        groups.append({"gid": gid, "name": str(name or "").strip()[:40] or f"相关性组 #{gid}",
                       "note": str(note or "").strip()[:200],
                       "added_at": time.strftime("%Y-%m-%d %H:%M"),
                       "members": [{"cid": c, "expect_rel": True} for c in members],
                       "results": {}})
        _groups_save(groups)
    return {"ok": True, "gid": gid, "members": members,
            "message": f"已建「组 #{gid}」：{len(members)} 名成员默认都标「相关」，把要当诱饵的改标「混入」后再跑探针"}


def rel_group_set(gid, cid, expect_rel) -> dict:
    """改组内某个成员的期望：True=相关（本组内容） / False=混入（故意塞进来的不相关诱饵）。"""
    try:
        gid, cid = int(gid), int(cid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "gid/cid 无效"}
    val = True if expect_rel in (True, "true", "1", "属于", "相关", "成套") else \
        False if expect_rel in (False, "false", "0", "混入", "不相关") else None
    if val is None:
        return {"ok": False, "error": "expect_rel 取值：相关 / 混入"}
    with _LOCK:
        groups = _groups_load()
        for g in groups:
            if int(g.get("gid") or 0) == gid:
                for m in g.get("members") or []:
                    if int(m.get("cid") or 0) == cid:
                        m["expect_rel"] = val
                        _groups_save(groups)
                        return {"ok": True, "message": f"组 #{gid} 成员 #{cid} 已标「{'相关' if val else '混入'}」"}
                return {"ok": False, "error": f"组 #{gid} 里没有成员 #{cid}"}
    return {"ok": False, "error": f"没有相关性组 #{gid}"}


def rel_group_members(gid, add_cids=None, remove_cid=None, expect_rel=False) -> dict:
    """往组里加成员或移除成员；后加进来的默认标「混入」诱饵，expect_rel=True 则标「相关」。"""
    try:
        gid = int(gid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "gid 无效"}
    add_val = expect_rel in (True, "true", "1", "相关", "属于")
    with _LOCK:
        groups = _groups_load()
        g = next((x for x in groups if int(x.get("gid") or 0) == gid), None)
        if g is None:
            return {"ok": False, "error": f"没有相关性组 #{gid}"}
        samples = _load()
        known = {int(s.get("cid") or 0) for s in samples}
        members = g.setdefault("members", [])
        if add_cids is not None:
            for x in (add_cids or []):
                try:
                    c = int(x)
                except (TypeError, ValueError):
                    continue
                if c not in known:
                    continue
                if any(int(m.get("cid") or 0) == c for m in members):
                    continue
                if len(members) >= REL_GROUP_MAX_MEMBERS:
                    return {"ok": False, "error": f"一组最多 {REL_GROUP_MAX_MEMBERS} 名成员"}
                members.append({"cid": c, "expect_rel": add_val})
        if remove_cid is not None:
            try:
                rc = int(remove_cid)
                members[:] = [m for m in members if int(m.get("cid") or 0) != rc]
            except (TypeError, ValueError):
                pass
        _groups_save(groups)
        return {"ok": True, "message": f"组 #{gid} 现有 {len(members)} 名成员"}


def rel_group_delete(gid) -> dict:
    try:
        gid = int(gid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "gid 无效"}
    with _LOCK:
        groups = _groups_load()
        n = len(groups)
        groups = [g for g in groups if int(g.get("gid") or 0) != gid]
        if len(groups) == n:
            return {"ok": False, "error": f"没有相关性组 #{gid}"}
        _groups_save(groups)
    return {"ok": True, "message": f"已删除相关性组 #{gid}（成员样本不受影响）"}


def rel_group_run(gid) -> dict:
    """跑一次相关性探针：把组内成员一起发给本地 VLM，逐条判「属于/混入」，按成员期望算准确率。"""
    try:
        gid = int(gid)
    except (TypeError, ValueError):
        return {"ok": False, "error": "gid 无效"}
    _, cfg = _current_cfg()
    if cfg is None:
        try:
            import sc_config
            cfg = sc_config.load()
        except Exception:  # noqa: BLE001
            cfg = {}
    with _LOCK:
        groups = _groups_load()
        g = next((x for x in groups if int(x.get("gid") or 0) == gid), None)
    if g is None:
        return {"ok": False, "error": f"没有相关性组 #{gid}"}
    members = [m for m in (g.get("members") or [])][:REL_GROUP_MAX_MEMBERS]
    if len(members) < 2:
        return {"ok": False, "error": "组内成员不足 2 条"}
    rec = _rel_group_probe(g, members, cfg)
    key = _mkey("local", rec.pop("model", "") or "未记录模型")
    with _LOCK:
        groups = _groups_load()
        g = next((x for x in groups if int(x.get("gid") or 0) == gid), None)
        if g is not None:
            g.setdefault("results", {})[key] = rec
            g["last_rel_at"] = rec.get("at") or ""
            _groups_save(groups)
    if rec.get("error"):
        return {"ok": False, "error": rec["error"], "gid": gid}
    okn = sum(1 for m in members
              if rec.get("verdicts", {}).get(str(m.get("cid"))) is bool(m.get("expect_rel")))
    return {"ok": True, "gid": gid, "key": key, "rec": rec, "members": members,
            "message": f"组 #{gid} 相关性探针完成：逐条判准 {okn}/{len(members)}"}


def _rel_group_probe(group: dict, members: list, cfg: dict) -> dict:
    """把组内成员（各取首图 + 配文）放进同一次请求，让模型逐条判「属于这组 / 不相关」。

    与线上口径的关系：线上连发聚合的相关性藏在打分提示词的方法论里、没有独立输出，
    这个探针用同一个模型单独压测它的逐条相关性判断力（拆开 + 混入场景）。
    """
    import requests as _rq
    import sc_local
    rec = {"verdicts": {}, "why": "", "error": "", "n_members": len(members),
           "at": time.strftime("%Y-%m-%d %H:%M:%S"), "elapsed_ms": 0, "model": ""}
    files = []
    for m in members:
        s = next((x for x in _load() if int(x.get("cid") or 0) == int(m.get("cid") or 0)), None)
        if s is None:
            rec["error"] = f"成员 #{m.get('cid')} 不在样本库里（可能已删）"
            return rec
        p = ""
        for f in (s.get("images") or []):
            fp = os.path.join(_img_dir(), os.path.basename(str(f)))
            if os.path.isfile(fp):
                p = fp
                break
        files.append((m, s, p))
    t0 = time.time()
    try:
        st = sc_local.status_cached(auto=True, cfg=cfg)
        if not st.get("ok"):
            rec["error"] = st.get("error") or "本地 VLM 未运行"
            return rec
        if st.get("backend") == "ollama":
            rec["error"] = "ollama 后端不支持多图请求，相关性探针只在 llama-server / OpenAI 兼容端口可用"
            return rec
        vm = (st.get("roles") or {}).get("judge") \
            or (st.get("roles") or {}).get("ocr_fallback") or st.get("vision_model") or ""
        if not vm:
            rec["error"] = "没有可用的本地视觉模型（没指派裁判/图文兜底角色）"
            return rec
        rec["model"] = vm
        content = [{"type": "text", "text": _REL_GROUP_PROMPT.format(n=len(files))}]
        for i, (m, s, p) in enumerate(files, 1):
            t = (str(s.get("text") or "") or str(s.get("forward_summary") or "")
                 or str(s.get("ocr_text") or "")).strip()[:120]
            content.append({"type": "text",
                            "text": f"【第 {i} 条】（样本 #{m.get('cid')}）{('配文：' + t) if t else '（无配文）'}"})
            if p:
                content.append({"type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{sc_local._img_b64(p, 896)}"}})
        lm = cfg.get("local_model") or {}
        base = str(st.get("base") or "").rstrip("/")
        payload = {"model": vm, "temperature": 0.3, "max_tokens": 400,
                   "messages": [{"role": "user", "content": content}], **sc_local._no_think(base)}
        if lm.get("no_prompt_cache"):
            payload["cache_prompt"] = False
        r = _rq.post(f"{base}/v1/chat/completions", json=payload,
                     timeout=float(lm.get("timeout", 25)) * 6)
        r.raise_for_status()
        raw = str(sc_local._msg_of(r.json())[0] or "")
        n_ok = 0
        for i, (m, _s, _p) in enumerate(files, 1):
            mm = re.search(f'"{i}"\\s*[:：]\\s*(true|false)', raw, re.IGNORECASE)
            if mm:
                rec["verdicts"][str(m.get("cid"))] = mm.group(1).lower() == "true"
                n_ok += 1
        if n_ok < len(files):
            rec["error"] = f"模型只回了 {n_ok}/{len(files)} 条判断（原文：{raw[:120]}）"
        m2 = re.search(r'"why"\s*[:：]\s*"([^"]{0,200})"', raw)
        rec["why"] = m2.group(1) if m2 else ""
    except Exception as exc:  # noqa: BLE001
        rec["error"] = f"{type(exc).__name__}: {str(exc)[:140]}"
    rec["elapsed_ms"] = int((time.time() - t0) * 1000)
    return rec


def rel_groups_view() -> list:
    """面板展示用：组列表 + 成员简况 + 各模型探针结果与准确率。"""
    samples = {int(s.get("cid") or 0): s for s in _load()}
    out = []
    for g in _groups_load():
        members = []
        for m in (g.get("members") or []):
            c = int(m.get("cid") or 0)
            b = _sample_brief(samples.get(c) or {})
            members.append({"cid": c, "expect_rel": bool(m.get("expect_rel")),
                            "n_imgs": b.get("n_imgs", 0), "text": b.get("text", "")})
        results = {}
        for k, r in (g.get("results") or {}).items():
            if not isinstance(r, dict):
                continue
            vd = r.get("verdicts") or {}
            n = sum(1 for m in members if str(m["cid"]) in vd)
            ok = sum(1 for m in members
                     if vd.get(str(m["cid"])) is not None
                     and vd.get(str(m["cid"])) is bool(m.get("expect_rel")))
            results[k] = {"verdicts": vd, "why": r.get("why") or "", "error": r.get("error") or "",
                          "at": r.get("at") or "", "elapsed_ms": r.get("elapsed_ms") or 0,
                          "n": n, "ok": ok,
                          "rate": round(ok / n, 3) if n else None}
        out.append({"gid": g.get("gid"), "name": g.get("name") or "", "note": g.get("note") or "",
                    "added_at": g.get("added_at") or "", "members": members, "results": results,
                    "last_rel_at": g.get("last_rel_at") or ""})
    return out
