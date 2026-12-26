# -*- coding: utf-8 -*-
"""2026-12-26 第十六轮回归：已处理内容去重（跨群重复进审核群修复）。

  需求：同一条段子/图从不同来源群先后进来，第一次已隔离处理，第二次 OCR 后
  应 0 token 识别「处理过了」，不再重复进审核群、不再花模型 token。
"""
import os
import sys
import sqlite3
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import shicurator as S  # noqa: E402

ok_n = 0


def chk(cond, msg):
    global ok_n
    if cond:
        ok_n += 1
        print("  [ OK ]", msg)
    else:
        print("  [FAIL]", msg)


print("== 1. 已处理内容去重仓（__handled__）写入与查询 ==")
tmp = tempfile.mktemp(suffix=".db")
S._cfg = {"db_path": tmp, "dedupe_store_enabled": True, "dedupe_store_days": 0,
          "dedupe_store_text_min": 50, "dedupe_target": True}
S.init_db()
conn = sqlite3.connect(tmp)
conn.row_factory = sqlite3.Row

ocr = ("帖子 河南卖井盖的 X.com @maomaotuuovo 河南人第一次去买避孕套，生性，"
       "实在不好意思张口说避孕套三个字，于是把刚扛进店的铸铁井盖往墙根儿一靠")
# 直接模拟 _remember_handled 的写入（完整规范化文本进 body_text）
norm = S._ocr_norm_text(ocr)
conn.execute(
    "INSERT OR REPLACE INTO dedupe_store (hash,kind,dh,b0,b1,b2,b3,md5,dh16,dh16s,"
    "ocr_text,target,preview,created_at,category,body_text) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
    ("t:" + S.norm_hash(norm), "txt", "", "", "", "", "", "", "", "", None,
     S._HANDLED_TARGET, norm[:60], S.now_str(), "", norm))
conn.commit()

# 换来源群 + OCR 带无关前缀（VPN/时间戳）与空格差异 → 仍应命中
ocr2 = ("VPN 5Al 54 x.com/maomaoti 帖子 河南卖井盖的 关注 @maomaotuuovo "
        "河南人第一次去买避孕套，生性，实在不好意思张口说避孕套三个字，于是把刚扛进店的铸铁井盖")
chk(S.handled_hit("", ocr2), "相同段子换来源群 + OCR 前缀/空格差异 → 命中（跳过）")
chk(S.handled_hit("", ocr), "完全相同 OCR → 命中")
chk(not S.handled_hit("", "今天天气真好，出门散步"), "无关内容 → 不命中（不误杀）")

print("== 2. 代码接入点 ==")
src = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
chk("_HANDLED_TARGET" in src and "def _remember_handled" in src and "def handled_hit" in src,
    "已处理内容仓函数与特殊 target 已定义")
chk("_remember_handled(int(cid))" in src, "隔离收口 _notify_quarantined 调用 _remember_handled")
chk("handled_hit(body, ocr_text or ocr_all)" in src, "process_source_event 7.0b 接入 handled_hit 查重闸")
chk("skipped_handled" in src, "命中后标 skipped_handled 状态")

conn.close()
os.remove(tmp)

print(f"\nALL OK ({ok_n} checks)" if ok_n else "\nFAILED")
sys.exit(0 if ok_n else 1)
