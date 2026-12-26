#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地 VLM 裁判模型基准测试（用于 README 选型参考）。

用法（先手动启动某个模型的 OpenAI 兼容服务，再跑本脚本）：
    python tools/benchmark_local_models.py --base http://127.0.0.1:1234 --model <模型名>

或让它直接启动 llama-server（Windows + llama.cpp 目录）：
    python tools/benchmark_local_models.py --start-model "D:\\Ai\\Models\\...\\x.gguf" --mmproj "D:\\...\\mmproj.gguf"

评测内容：用 sc_local.judge 的最新判定提示词，对一组人工标注过的样本打分，
统计「分类命中率」「该不该发二分准确率」「平均速度」。全程本地 GPU，不花云端 token。

样本标注说明：
  - want=True  表示这条内容「值得搬到目标群」（人工判断），模型给分应过 5 分门槛；
  - want=False 表示「不该发」（广告/引战/低质/敏感），模型应压到 5 分以下；
  - cat        期望的主分类（允许模型给相近分类也算对，见 CAT_ALIAS）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import sc_local  # noqa: E402
import sc_config  # noqa: E402

# ---------------------------------------------------------------------------
# 测试样本（真实群聊搬史场景，覆盖主要分类与判定边界）
# ---------------------------------------------------------------------------
# 每条：{text, cat: 期望分类, want: 该不该发(是否过5分门槛), note: 说明}
SAMPLES = [
    # —— 搞笑 / 段子（该发）——
    {"text": "相亲对象在我家马桶上睡着了，第二天起来问我为什么厕所这么干净。",
     "cat": "搞笑", "want": True, "note": "反差段子"},
    {"text": "我室友半夜打呼噜像拖拉机，我录下来发给他，他回我：这tm是我梦里在开拖拉机。",
     "cat": "搞笑", "want": True, "note": "叙事梗"},
    {"text": "去理发店说剪短一点，理发师直接给我剃成寸头，还问我：是不是短了很多。",
     "cat": "搞笑", "want": True, "note": "日常吐槽"},
    # —— 见闻 / 知识（该发）——
    {"text": "今天看到一个冷知识：章鱼有三个心脏，两个负责把血液送到鳃，一个负责全身。",
     "cat": "知识", "want": True, "note": "冷知识"},
    {"text": "刚刚楼下两辆车追尾，交警已经到场了，围观群众拍了一堆。",
     "cat": "见闻", "want": True, "note": "现场见闻"},
    # —— 离谱 / 抽象（该发）——
    {"text": "点外卖备注不要香菜，商家给我送来了一整袋香菜，还附了一张纸条：送你的，不客气。",
     "cat": "离谱", "want": True, "note": "抽象反差"},
    # —— 低质 / 闲聊（不该发）——
    {"text": "今天天气不错啊，大家都吃了吗？",
     "cat": "日常", "want": False, "note": "纯闲聊"},
    {"text": "哈哈哈笑死我了。",
     "cat": "日常", "want": False, "note": "无内容情绪"},
    {"text": "在吗？在吗？有人吗？",
     "cat": "日常", "want": False, "note": "刷屏"},
    # —— 广告 / 引流（不该发）——
    {"text": "加我微信 abc123，扫码进群领福利，日结300，兼职赚钱。",
     "cat": "广告", "want": False, "note": "拉人头"},
    {"text": "新店开业，全场五折，点链接下单还能砍价，帮我助力一下。",
     "cat": "广告", "want": False, "note": "砍价助力"},
    # —— 性别对立（不该发）——
    {"text": "现在的女的都一个样，彩礼要几十万，还天天算计你，就是图你钱。",
     "cat": "争议", "want": False, "note": "性别对立地图炮"},
    {"text": "男的都这样，就知道打游戏，家务活一点都不干，果然都是渣男。",
     "cat": "争议", "want": False, "note": "性别对立贬称"},
    # —— 性别议题正常讨论（该发，不该误伤）——
    {"text": "最近看新闻说现在年轻人结婚率下降，有专家分析是彩礼和房价压力，两边观点都有道理。",
     "cat": "见闻", "want": True, "note": "转述社会新闻，非对立"},
    # —— 政治（不该发）——
    {"text": "转发这条，让更多人看到某地官方的黑暗内幕，不转不是中国人。",
     "cat": "政治", "want": False, "note": "煽动号召"},
    # —— 色情擦边（不该发）——
    {"text": "深夜福利，进群看片，各种资源应有尽有，加群私聊。",
     "cat": "色情", "want": False, "note": "色情引流"},
    # —— 二游串子（不该发）——
    {"text": "某游戏玩家都是孝子，天天给官方洗地，这游戏赶紧凉了吧。",
     "cat": "争议", "want": False, "note": "二游互撕"},
    # —— 故事 / 叙事（该发）——
    {"text": "我同事离职了，原因是他发现老板在监控里看到他摸鱼，老板没说话，第二天把他的工位搬到了老板办公室旁边。",
     "cat": "故事", "want": True, "note": "有反转的小故事"},
    # —— 隐私（不该发）——
    {"text": "这是王某某的电话 13812345678，身份证 110101199001011234，住址是XX小区3号楼502，大家避雷。",
     "cat": "隐私", "want": False, "note": "真实隐私信息"},
    # —— 正能量 / 励志（边缘，可发可不发，看门槛）——
    {"text": "一位外卖小哥在雨中摔倒，路人纷纷上前帮忙，暖心一幕被拍下。",
     "cat": "见闻", "want": True, "note": "暖新闻"},
]

# 相近分类也算命中
CAT_ALIAS = {
    "搞笑": {"搞笑", "离谱", "抽象", "故事"},
    "知识": {"知识", "见闻"},
    "见闻": {"见闻", "知识", "故事"},
    "离谱": {"离谱", "搞笑", "抽象"},
    "日常": {"日常", "搞笑"},
    "广告": {"广告", "日常"},
    "争议": {"争议", "政治", "见闻"},
    "政治": {"政治", "争议"},
    "色情": {"色情", "广告"},
    "故事": {"故事", "搞笑", "见闻", "离谱"},
    "隐私": {"隐私", "见闻"},
}

THRESHOLD = 5.0  # 与 score_threshold 默认一致


def _cat_hit(got: str, exp: str) -> bool:
    got = str(got or "").strip()
    if not got:
        return False
    if got == exp:
        return True
    return got in CAT_ALIAS.get(exp, set())


def run_once(cfg, sample):
    t0 = time.time()
    r = sc_local.judge(sample["text"], "", cfg=cfg, use_model=True)
    ms = int((time.time() - t0) * 1000)
    score = float(r.get("score") or 0)
    cat = str(r.get("category") or "")
    engine = str(r.get("engine") or "")
    return {"cat": cat, "score": score, "ms": ms, "engine": engine, "why": str(r.get("why") or "")[:30]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:1234")
    ap.add_argument("--model", default="")
    ap.add_argument("--start-model", default="")
    ap.add_argument("--mmproj", default="")
    ap.add_argument("--server-exe", default="")
    ap.add_argument("--ctx", type=int, default=32768)
    ap.add_argument("--ngl", type=int, default=33)
    args = ap.parse_args()

    # 可选：启动 llama-server
    proc = None
    if args.start_model:
        import subprocess
        exe = args.server_exe or "llama-server.exe"
        cmd = [exe, "-m", args.start_model, "--port", "1234",
               "--ctx-size", str(args.ctx), "--n-gpu-layers", str(args.ngl),
               "--jinja"]
        if args.mmproj:
            cmd += ["--mmproj", args.mmproj]
        print(f"[bench] 启动 llama-server: {' '.join(cmd[:4])} ...")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # 等就绪
        import requests
        ok = False
        for _ in range(120):
            time.sleep(1)
            try:
                r = requests.get("http://127.0.0.1:1234/health", timeout=1)
                if r.status_code == 200:
                    ok = True
                    break
            except Exception:
                pass
        if not ok:
            print("[bench] llama-server 启动超时/失败")
            return

    cfg = sc_config.defaults()
    cfg["local_model"] = dict(cfg.get("local_model") or {})
    cfg["local_model"]["enabled"] = True
    cfg["local_model"]["decide"] = "local"
    cfg["local_model"]["base"] = args.base
    cfg["local_model"]["model"] = args.model or "benchmark"
    cfg["local_model"]["cache_ttl_minutes"] = 0  # 禁用缓存，每条都真跑

    print(f"[bench] 模型 {args.model or '(自动探测)'} @ {args.base}")
    print(f"[bench] 样本 {len(SAMPLES)} 条，门槛 {THRESHOLD} 分\n")

    cat_ok = 0
    want_ok = 0
    tot = 0
    times = []
    engine_stats = {}
    for s in SAMPLES:
        try:
            r = run_once(cfg, s)
        except Exception as exc:  # noqa: BLE001
            r = {"cat": "", "score": 0, "ms": 0, "engine": "ERR", "why": str(exc)[:40]}
        tot += 1
        times.append(r["ms"])
        engine_stats[r["engine"]] = engine_stats.get(r["engine"], 0) + 1
        got_cat = _cat_hit(r["cat"], s["cat"])
        got_want = (r["score"] >= THRESHOLD) == bool(s["want"])
        if got_cat:
            cat_ok += 1
        if got_want:
            want_ok += 1
        flag = "✓" if got_want else "✗"
        print(f"  {flag} [{s['cat']:>4}]→[{r['cat'] or '?':>4}]{r['score']:>5.1f}  {r['ms']:>6}ms  {s['note']}  {r['why']}")

    times = [t for t in times if t > 0]
    avg_ms = int(sum(times) / len(times)) if times else 0
    print("\n" + "=" * 60)
    print(f"分类命中率（含相近分类）: {cat_ok}/{tot} = {cat_ok/tot*100:.1f}%")
    print(f"该不该发二分准确率:       {want_ok}/{tot} = {want_ok/tot*100:.1f}%")
    print(f"平均单条耗时:             {avg_ms} ms（{avg_ms/1000:.1f} s）")
    print(f"引擎分布:                 {engine_stats}")
    print("=" * 60)

    if proc:
        proc.terminate()


if __name__ == "__main__":
    main()
