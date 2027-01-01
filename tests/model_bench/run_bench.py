# -*- coding: utf-8 -*-
"""模型准确性测试 CLI（与面板「模型准确性测试」页共用同一套底层 sc_bench.py）。

样本库在 data/model_bench/（samples.json + samples/ 图），面板与 CLI 共用；
面板里也能做同样的事（看进度、云端/本地对比、改期望、删除、收录）。

用法（在工作仓根目录跑，Python 3.12）：
  python tests/model_bench/run_bench.py run                         # 云端模型（默认）跑全部样本
  python tests/model_bench/run_bench.py run --engine local          # 本地 VLM 跑全部样本
  python tests/model_bench/run_bench.py run --engine both           # 云端 + 本地 VLM 对比
  python tests/model_bench/run_bench.py run --engine local 2817 2792
  python tests/model_bench/run_bench.py run --only-failed           # 只重跑上次没达标的（没测过的也跑）
  python tests/model_bench/run_bench.py add 2817                    # 从候选池收录新样本（默认期望：应转）
  python tests/model_bench/run_bench.py add 2817 --expect no        # 收录为「不应转」样本
  python tests/model_bench/run_bench.py list                        # 列出样本与最近一次结果

判过标准：分数达到当前配置的投放门槛（max(全局 score_threshold, 分类 min_score)）且 worth≠false。
引擎口径：
  cloud = S.llm_score(...)，线上云端定稿链路；
  local = sc_local.joint_review(..., prompt_mode="lite")，本地 VLM 判定口径，
          多图逐张判、代表分取过线最高张（与 D-011 成套不拆一致）。
跑测线程内暂停 token 记账，不写候选池、不发布。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import sc_bench  # noqa: E402


def _fmt(r: dict) -> str:
    if not r:
        return "—"
    if r.get("error"):
        return "ERR " + str(r.get("error") or "")[:40]
    return (f"{str(r.get('category') or '?')} {r.get('score')}分 "
            f"{'✅通过' if r.get('passed') else '❌没过'} "
            f"{(r.get('reason') or '')[:34]}")


def cmd_list() -> None:
    samples = sc_bench._load()
    if not samples:
        print("样本库为空：在面板候选卡点「加入跑测」，或 run_bench.py add <cid> 收录。")
        return
    for s in samples:
        cur = s.get("current_model_verdict") or {}
        exp = "应转" if sc_bench._expect_of(s) else "不应转"
        mr = sc_bench._model_results(s)
        print(f"cid {s['cid']} | {len(s.get('images') or [])} 图 | 期望: {exp} | "
              f"当时: {cur.get('category')} {cur.get('score')}分 {cur.get('status')}")
        for k, r in mr.items():
            if r:
                lbl = sc_bench.ENGINE_LABELS.get(str(r.get("engine") or k.split("|", 1)[0]), "")
                print(f"    {lbl} · {r.get('model') or k.split('|', 1)[-1]}: {_fmt(r)}")


def cmd_add(args) -> None:
    ids, expect = [], True
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--expect" and i + 1 < len(args):
            expect = args[i + 1].strip().lower() not in ("no", "false", "0", "不应转", "不转")
            i += 2
        elif a.startswith("--expect="):
            expect = a.split("=", 1)[1].strip().lower() not in ("no", "false", "0", "不应转", "不转")
            i += 1
        else:
            ids.append(a)
            i += 1
    if not ids:
        print("请提供要收录的 cid，例如：python tests/model_bench/run_bench.py add 2817")
        return
    r = sc_bench.add_samples(ids, expect=expect)
    if not r.get("ok"):
        print("收录失败：" + str(r.get("error") or ""))
        return
    label = "应转" if expect else "不应转"
    for cid in r.get("added") or []:
        print(f"cid {cid} 已收录（期望：{label}）")
    for cid in r.get("updated") or []:
        print(f"cid {cid} 已在库，期望已更新为「{label}」")
    for sk in r.get("skipped") or []:
        print(f"cid {sk.get('cid')} 跳过：{sk.get('reason')}")
    print(r.get("message") or "")


def _parse_run_args(args):
    engine, cids, only_failed = "cloud", [], False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--engine" and i + 1 < len(args):
            engine = args[i + 1].strip().lower()
            i += 2
        elif a.startswith("--engine="):
            engine = a.split("=", 1)[1].strip().lower()
            i += 1
        elif a == "--only-failed":
            only_failed = True
            i += 1
        else:
            cids.append(a)
            i += 1
    return cids, engine, only_failed


def cmd_run(args) -> None:
    cids, engine, only_failed = _parse_run_args(args)
    r = sc_bench.run_blocking(engine, cids or None, only_failed)
    if not r.get("ok"):
        print(r.get("error") or "跑测失败")
        return
    ran = [int(x) for x in (r.get("run_cids") or [])]
    by_cid = {int(s.get("cid") or 0): s for s in sc_bench._load()}
    keys = (r.get("summary") or {}).get("keys") or {}
    label = sc_bench.ENGINE_LABELS.get(engine, engine)
    print(f"=== 跑测引擎：{label} | 样本 {len(ran)} 条 | 判过线=达当前配置投放门槛且 worth≠false ===")
    if engine == "both":
        print(f"{'cid':>6}  {'云端模型':<52}  {'本地 VLM':<52}  一致性")
        print("-" * 124)
    ok = {"cloud": 0, "local": 0}
    errs = 0
    for cid in ran:
        mr = sc_bench._model_results(by_cid.get(cid) or {})
        if engine == "both":
            c = mr.get(keys.get("cloud") or "") or {}
            l = mr.get(keys.get("local") or "") or {}
            ok["cloud"] += 1 if c.get("passed") else 0
            ok["local"] += 1 if l.get("passed") else 0
            same = "一致" if bool(c.get("passed")) == bool(l.get("passed")) else "分歧"
            print(f"{cid:>6}  {_fmt(c):<52}  {_fmt(l):<52}  {same}")
        else:
            out = mr.get(keys.get(engine) or "") or {}
            ok[engine] += 1 if out.get("passed") else 0
            if out.get("error"):
                errs += 1
            print(f"{cid:>6}  {_fmt(out)}")
    if engine == "both":
        print(f"--- 云端通过 {ok['cloud']}/{len(ran)} | 本地 VLM 通过 {ok['local']}/{len(ran)}")
    else:
        print(f"--- 通过 {ok[engine]}/{len(ran)}" + (f"（出错 {errs} 条）" if errs else "")
              + f"；引擎：{label}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    a = sys.argv[2:]
    if cmd == "list":
        cmd_list()
    elif cmd == "add":
        cmd_add(a)
    elif cmd == "run":
        cmd_run(a)
    else:
        print(__doc__)
