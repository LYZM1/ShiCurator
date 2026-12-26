# -*- coding: utf-8 -*-
"""2026-12-26 第十七轮：need_image 信号 —— 省云端 token 又不漏判。

  需求：本地 VLM 裁判顺带输出 need_image（文字够→false 不传图省 token；
  看点藏在画面→true 必传图兜底）；_cloud_images 用它做第一优先判断，
  缺省回落旧启发式。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import sc_local as L  # noqa: E402
import shicurator as S  # noqa: E402

ok_n = 0


def chk(cond, msg):
    global ok_n
    if cond:
        ok_n += 1
        print("  [ OK ]", msg)
    else:
        print("  [FAIL]", msg)


print("== 1. _parse_need_image 归一化 ==")
chk(L._parse_need_image(True) is True, "bool True → True")
chk(L._parse_need_image(False) is False, "bool False → False")
chk(L._parse_need_image("false") is False, "str 'false' → False")
chk(L._parse_need_image("不用看图") is False, "str '不用看图' → False")
chk(L._parse_need_image("true") is True, "str 'true' → True")
chk(L._parse_need_image("需要") is True, "str '需要' → True")
chk(L._parse_need_image(None) is None, "None → None")
chk(L._parse_need_image("") is None, "空串 → None")
chk(L._parse_need_image("也许") is None, "认不出 → None")

print("== 2. _cloud_images 的 need_image 第一优先 ==")
S._cfg = {"vision": {"policy": "auto", "max_images": 1}}
_img = ["a.png"]
# 无图 / known 直接空
chk(S._cloud_images([], {"ok": False}, False, False) == [], "无图 → 空")
chk(S._cloud_images(_img, {"ok": False}, False, False, known=True) == [], "known → 空")

# need_image=False：即使 recon 没 ok、正文短，也明确不传
chk(S._cloud_images(_img, {"ok": False, "text": ""}, False, False,
                    need_image=False) == [], "need_image=False → 不传图")
# need_image=True：即使 recon ok、ocr 很长，也强制传
chk(S._cloud_images(_img, {"ok": True, "text": "很长的文字" * 10}, True, True,
                    need_image=True) == _img, "need_image=True → 必传图")

print("== 3. need_image 缺省回落旧启发式 ==")
# ocr 成功且 >=12 字 → 不传（旧逻辑）
chk(S._cloud_images(_img, {"ok": True, "text": "一二三四五六七八九十十一十二"},
                    False, False) == [], "缺省+OCR≥12字 → 不传")
# 本地视觉 ok → 不传
chk(S._cloud_images(_img, {"ok": False, "text": ""}, True, False) == [],
    "缺省+本地视觉ok → 不传")
# 正文够长 → 不传（旧逻辑：has_body 且 ocr_len>40）
chk(S._cloud_images(_img, {"ok": False, "text": "x" * 41}, False, True) == [],
    "缺省+正文够长 → 不传")
# 全都不行 → 传
chk(S._cloud_images(_img, {"ok": False, "text": ""}, False, False) == _img,
    "缺省+全都不懂 → 传图")

print(f"\n通过 {ok_n} / 17")
sys.exit(0 if ok_n == 17 else 1)
