#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测黄图 —— 单独跑风格 + 器官检测，看一张图到底被判成什么。

不连协议端、不写数据库、不发消息，只读本地图片文件。
用法（在搬屎目录下）：

    py -3 tools/测黄图.py 某张图.jpg
    py -3 tools/测黄图.py 某个文件夹
    py -3 tools/测黄图.py 图1.jpg 图2.png --nude-only
    py -3 tools/测黄图.py data/images --csv 结果.csv --limit 50

输出的是「真实链路里那两层」的原始结论：
  ① 风格（anime / real / rendered）——决定器官检测走哪条轨
  ② 器官检测（部位框：胸 / 生殖器 / 肛门 / 臀）——过阈值才叫「黄」
以及 judge_one 最终给的 action（block / none）。
（原「图库 23 类分类模型」（SigLIP）已在分发版弃用，本工具只测前两层。）

注意三件事，否则会误读结果：
  · 2026-12-12 起整图的 i3（porn/hentai 五分类）已删除。83 张样本上它对二次元
    「多抓 0 张、多冤枉 0 张」，对真人 19 张露点只抓到 3 张。现在裸露检测只有
    器官检测这一条；「没露点但明显是性行为」交给本地 VLM 的安全预筛
    （sc_local.SAFETY_PROMPT），不在这个工具里。
  · 露臀默认不算违规（organ_block_buttocks=false）：泳装、丁字裤、健身照都长那样，
    实测误报全部来自这一个标签。它会出现在部位里留痕，但不参与定罪。
  · 器官检测报「疑似」时本地不定罪，结论是 none 并带 nude_hint，交云端连图带文字判；
    只有明确暴露（explicit）才是 block，或没配 key + 纯图 + 框够大时的兜底 block。
"""
from __future__ import annotations

import argparse
import csv
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import sc_config  # noqa: E402
import sc_organ  # noqa: E402
import sc_vision  # noqa: E402

EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")


def collect(args: list) -> list:
    out: list = []
    for a in args:
        if os.path.isdir(a):
            for base, _dirs, files in os.walk(a):
                for f in sorted(files):
                    if f.lower().endswith(EXTS):
                        out.append(os.path.join(base, f))
        elif os.path.isfile(a):
            out.append(a)
        else:
            print(f"[跳过] 找不到：{a}")
    return out


def fmt_pct(v) -> str:
    try:
        return f"{float(v):.1%}"
    except Exception:  # noqa: BLE001
        return "—"


def track_of(st: dict) -> str:
    """风格 → 走哪条轨。没跑风格时按 real 走。"""
    label = str((st or {}).get("label") or "")
    return "anime" if label in ("anime", "rendered") else "real"


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True, description="单独测裸露检测 / 风格")
    ap.add_argument("paths", nargs="+", help="图片文件或目录")
    ap.add_argument("--nude-only", "--nsfw-only", dest="nude_only", action="store_true",
                    help="只跑裸检，不跑风格（约 60ms，用来选轨道）")
    ap.add_argument("--limit", type=int, default=0, help="最多测几张（0 = 全部）")
    ap.add_argument("--csv", default="", help="把结果写成 CSV，方便自己标误判")
    args = ap.parse_args()

    cfg = sc_config.load()
    o = sc_vision.opts(cfg)
    org = sc_organ.opts(cfg)
    files = collect(args.paths)
    if args.limit:
        files = files[: args.limit]
    if not files:
        print("没有可测的图片。")
        return 1

    rows = []
    n_block = 0
    n_suspect = 0

    print(f"共 {len(files)} 张｜器官检测 {'开' if org['enabled'] else '关'}"
          f"｜真人阈值 {org['real_block']:.0%} / 二次元阈值 {org['anime_block']:.0%}"
          f" / 疑似线 {org['suspect']:.0%}"
          f"｜露臀{'算' if org['block_buttocks'] else '不算'}")
    print("=" * 78)

    for p in files:
        name = os.path.basename(p)
        print(f"\n== {name}")
        print(f"   路径 {p}")

        st = {"ok": False, "label": "", "conf": 0.0}
        if o["style"] and not args.nude_only:
            st = sc_vision._style(p, cfg)
            print(f"   风格  {st.get('label') or '没跑'} {fmt_pct(st.get('conf') or 0)}")
        track = track_of(st)
        og = sc_organ.detect(p, cfg, track)
        if not og.get("ok"):
            print(f"   裸检  跑不了：{og.get('error') or '未知错误'}")
            rows.append({"file": p, "error": og.get("error") or "organ failed"})
            continue

        parts = og.get("parts") or []
        top = "｜".join(f"{x.get('cls')} {float(x.get('score') or 0):.0%}"
                        for x in parts[:4]) or "无"
        trim = og.get("trim") or 0
        print(f"   裸检  {og.get('level')} {float(og.get('score') or 0):.2f}"
              f"（{og.get('model')}·{track}轨，{og.get('ms')}ms"
              f"{'，裁边 ' + str(trim) if trim else ''}）")
        print(f"   部位  {top}")
        if og.get("butt"):
            print(f"   臀部  {float(og['butt']):.2f}"
                  f"（{'参与定罪' if org['block_buttocks'] else '只留痕，不定罪'}）")

        one = sc_vision.judge_one(st, {"ok": True, "organ": og}, cfg)
        act = one.get("action")
        if act == "block":
            if og.get("level") == "explicit":
                n_block += 1
            else:
                n_suspect += 1
        print(f"   结论  {act}"
              + (f" — {one.get('why')}" if one.get("why") else "")
              + (f"｜提示 {one.get('nude_hint')}" if one.get("nude_hint") else ""))
        rows.append({
            "file": p, "style": st.get("label"), "style_conf": st.get("conf"),
            "track": track, "organ": og.get("level"), "organ_score": og.get("score"),
            "organ_model": og.get("model"), "butt": og.get("butt"),
            "parts": top, "trim": trim,
            "action": act, "why": one.get("why"), "nude_hint": one.get("nude_hint"),
        })

    print("\n" + "=" * 78)
    tested = len([r for r in rows if "error" not in r])
    print(f"测了 {tested} 张：明确露点 {n_block} 张，疑似（转人看）{n_suspect} 张。")
    if args.nude_only:
        print("（--nude-only：没跑风格，器官检测按真人轨走。）")

    if args.csv:
        cols = ["file", "style", "style_conf", "track", "organ", "organ_score",
                "organ_model", "butt", "parts", "trim",
                "action", "why", "nude_hint", "error"]
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow(r)
        print(f"CSV 已写：{args.csv}")

    try:
        sc_vision.release_all()
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
