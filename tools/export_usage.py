# -*- coding: utf-8 -*-
"""导出用量周报数据（上传 GitHub 给用户做 token 消耗参考）。

Python 用法（在 ShiCurator 目录下）：
    python tools/export_usage.py --days 30 --out docs/usage

产出（只含聚合数字，不含群号/昵称/原文）：
    docs/usage/daily_usage.csv    每日：API 调用、谷时调用、输入/输出/总 token、云端解析图片数、
                                  云端解析文字条数/字数、输出字数、本地省下 token、投放/候选数
    docs/usage/weekly_usage.json  按周聚合 + 合计 + 每日明细
    docs/usage/README.md          Markdown 周报表，可直接贴 GitHub
也支持命令行直接跑 sc_usage：python sc_usage.py --export docs/usage --days 30
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import sc_config  # noqa: E402
import sc_usage  # noqa: E402

if __name__ == "__main__":
    cfg = sc_config.load()
    args = sys.argv[1:]
    days = 30
    out = os.path.join(ROOT, "docs", "usage")
    i = 0
    while i < len(args):
        if args[i] == "--days" and i + 1 < len(args):
            days = int(args[i + 1]); i += 2; continue
        if args[i] == "--out" and i + 1 < len(args):
            out = args[i + 1]; i += 2; continue
        i += 1
    sc_usage.snapshot_range(days=days, cfg=cfg)
    res = sc_usage.export_usage(out, days=days, cfg=cfg)
    print("已导出用量周报：", res)
