#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测黄图 —— 单独跑裸露检测 + 风格 + 图库，看一张图到底被判成什么。

不连协议端、不写数据库、不发消息，只读本地图片文件。
用法（在搬屎目录下）：

    py -3 tools/测黄图.py 某张图.jpg
    py -3 tools/测黄图.py 某个文件夹
    py -3 tools/测黄图.py 图1.jpg 图2.png --nude-only
    py -3 tools/测黄图.py data/images --csv 结果.csv --limit 50

输出的是「真实链路里那三层」的原始结论：
  ① 风格（anime / real / rendered）——决定器官检测走哪条轨
  ② 器官检测（部位框：胸 / 生殖器 / 肛门 / 臀）——过阈值才叫「黄」
  ③ 图库 23 类（栏目名 + 置信度）
以及 judge_one 最终给的 action（block / drop / figure / none）。

注意三件事，否则会误读结果：
  · 2026-12-12 起整图的 i3（porn/hentai 五分类）已删除。83 张样本上它对二次元
    「多抓 0 张、多冤枉 0 张」，对真人 19 张露点只抓到 3 张。现在裸露检测只有
    器官检测这一条；「没露点但明显是性行为」交给本地 VLM 的安全预筛
    （sc_local.SAFETY_PROMPT），不在这个工具里。
  · 露臀默认不算违规（organ_block_buttocks=false）：泳装、丁字裤、健身照都长那样，
    实测误报全部来自这一个标签。它会出现在部位里留痕，但不参与定罪。
  · 图库 23 类是「收藏夹栏目名」，不是内容分类；softmax 永远会给一个 top1，
    所以「不符合 23 类」不存在，只有「置信度不够、不采信」。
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
    ap = argparse.ArgumentParser(add_help=True, description="单独测裸露检测 / 风格 / 图库")
    ap.add_argument("paths", nargs="+", help="图片文件或目录")
    ap.add_argument("--nude-only", "--nsfw-only", dest="nude_only", action="store_true",
                    help="只跑裸检，不跑图库（风格仍要跑，约 60ms，用来选轨道）")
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
        if o["style"]:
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

        gal = {"ok": False, "label": "", "conf": 0.0, "top": []}
        if not args.nude_only and o["gallery"]:
            real_photo = (str(st.get("label")) == "real" and st.get("ok")
                          and float(st.get("conf") or 0) >= 0.6)
            if not real_photo or o["gallery_on_real"]:
                gal = sc_vision._gallery(p, cfg)
                if gal.get("ok"):
                    t3 = "｜".join(f"{t['label']} {t['p']:.0%}"
                                   for t in (gal.get("top") or [])[:3])
                    print(f"   图库  {gal['label']} {gal['conf']:.0%}（top3：{t3}）")
                else:
                    print(f"   图库  没跑：{gal.get('error') or '未配置'}")

        one = sc_vision.judge_one(st, gal, {"organ": og}, cfg)
        act = one.get("action")
        if act == "block":
            if og.get("level") == "explicit":
                n_block += 1
            else:
                n_suspect += 1
        print(f"   结论  {act}"
              + (f"（分类 {one.get('category')}）" if one.get("category") else "")
              + (f" — {one.get('why') or one.get('gallery_note')}"
                 if (one.get("why") or one.get("gallery_note")) else ""))
        rows.append({
            "file": p, "style": st.get("label"), "style_conf": st.get("conf"),
            "track": track, "organ": og.get("level"), "organ_score": og.get("score"),
            "organ_model": og.get("model"), "butt": og.get("butt"),
            "parts": top, "trim": trim,
            "gallery": gal.get("label"), "gallery_conf": gal.get("conf"),
            "action": act, "why": one.get("why"), "gallery_note": one.get("gallery_note"),
        })

    print("\n" + "=" * 78)
    tested = len([r for r in rows if "error" not in r])
    print(f"测了 {tested} 张：明确露点 {n_block} 张，疑似（转人看）{n_suspect} 张。")
    if args.nude_only:
        print("（--nude-only：没跑图库，所以 action 只由裸检决定。）")

    if args.csv:
        cols = ["file", "style", "style_conf", "track", "organ", "organ_score",
                "organ_model", "butt", "parts", "trim", "gallery", "gallery_conf",
                "action", "why", "gallery_note", "error"]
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
