# -*- coding: utf-8 -*-
"""2026-12-20：连发里未达门槛的单条是否推审核群（默认不推，防刷屏；开关打开才推）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import shicurator as S


def main():
    # 1) 默认关闭：老配置没有这个键 => False；有配置不会被旧键迁移改掉
    cfg = sc_config.defaults()
    assert cfg["review_under_threshold"] is False, cfg["review_under_threshold"]
    n = sc_config.normalize({"review_group": 123})
    assert n["review_under_threshold"] is False
    n2 = sc_config.normalize({"review_under_threshold": True})
    assert n2["review_under_threshold"] is True

    agg = {"parts": 3, "images": 1}
    # 2) 默认/关闭：未达门槛连发单条不推审核群
    assert S._under_threshold_push({"review_under_threshold": False}, agg, False) is False
    assert S._under_threshold_push(cfg, agg, False) is False
    # 3) 打开开关、确属连发普通消息（非合并记录）→ 推
    assert S._under_threshold_push({"review_under_threshold": True}, agg, False) is True
    # 4) 单条消息 / 合并记录不归它管
    assert S._under_threshold_push({"review_under_threshold": True}, {"parts": 1}, False) is False
    assert S._under_threshold_push({"review_under_threshold": True}, agg, True) is False
    assert S._under_threshold_push({"review_under_threshold": True}, {}, False) is False
    # 5) 缺省 cfg 时走全局 _cfg
    old = S._cfg
    try:
        S._cfg = {"review_under_threshold": True}
        assert S._under_threshold_push(None, agg, False) is True
        S._cfg = {}
        assert S._under_threshold_push(None, agg, False) is False
    finally:
        S._cfg = old
    print("  ok 连发未达门槛推审核群：默认不推；开关打开才推；单条/合并记录不受影响")
    print("全部通过")


if __name__ == "__main__":
    main()
