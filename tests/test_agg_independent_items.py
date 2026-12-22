# -*- coding: utf-8 -*-
"""需求 7（2026-12-22）：连发聚合里 A/B/C 多条内容各自独立 cid、不连坐。

覆盖：
  1. 一包 = [图+长配文] + [独立长文字] + [图+长配文] → 拆成 3 条独立事件
     （C / B / C），每条只带自己的内容，batch.of/total = 1/3..3/3。
  2. 每条事件里不再塞同批其他条的文字/图片（_bundle_segs 只含自己）→
     任意一条被隔离推审核群时不会把无关的 A/B/C 一起带进卡。
  3. 短配文（哈哈哈）仍并进图里当 C，不误拆。
  4. 原有「九图拆 4/4/1」「五条完整图文各自独立」不回归。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_aggregate as A

AGG_CFG = {"aggregate": {"enabled": True, "gap_done": 8, "image_wait_gap": 10,
                         "join_gap": 90, "max_window": 180, "max_parts": 12,
                         "max_images": 4, "split_complete": True,
                         "split_text_chars": 12, "split_similar_max": 0.55,
                         "same_sender_only": True, "context_enabled": True,
                         "context_max_msgs": 6, "context_chars": 400}}


def mk(uid, text="", nimg=0):
    segs = []
    if text:
        segs.append({"type": "text", "data": {"text": text}})
    for i in range(nimg):
        segs.append({"type": "image", "data": {"url": f"http://x/{uid}-{i}.jpg"}})
    return {"post_type": "message", "message_type": "group", "group_id": 111,
            "user_id": uid, "sender": {"nickname": f"u{uid}"}, "message": segs}


def _texts(ev):
    return " ".join(str((s.get("data") or {}).get("text") or "")
                    for s in ev.get("message") or [] if s.get("type") == "text")


def _imgs(ev):
    return [str((s.get("data") or {}).get("url") or "")
            for s in ev.get("message") or [] if s.get("type") == "image"]


def case_abc_three_independent():
    print("\n[1] C(图+配文) + B(独立长文字) + C(图+配文) → 3 条独立事件")
    a = A.Aggregator(lambda: AGG_CFG)
    a.feed(mk(1, "小区门口那只橘猫蹲在快递柜上不肯走，保安拿零食哄了十分钟", 1))
    a.feed(mk(1, "食堂阿姨今天手抖得厉害，一勺土豆烧牛肉硬是舀出了三块肉"))
    a.feed(mk(1, "凌晨三点的评论区还有人在认真讨论这个游戏的伤害公式", 1))
    out = a.flush_all()
    print(f"    拆出 {len(out)} 条")
    for ev in out:
        print("      ", ev["_agg"].get("batch"), "imgs", len(_imgs(ev)),
              "texts", _texts(ev)[:24])
    assert len(out) == 3, f"应拆成 3 条独立内容，实际 {len(out)}"
    assert [e["_agg"]["batch"] for e in out] == [
        {"of": 1, "total": 3}, {"of": 2, "total": 3}, {"of": 3, "total": 3}]
    # 每条只带自己的内容
    assert _imgs(out[0]) == ["http://x/1-0.jpg"] and not _imgs(out[1]) and _imgs(out[2]) == ["http://x/1-0.jpg"]
    assert "橘猫" in _texts(out[0]) and "食堂阿姨" not in _texts(out[0])
    assert _texts(out[1]).startswith("食堂阿姨") and "橘猫" not in _texts(out[1])
    assert "伤害公式" in _texts(out[2]) and "食堂阿姨" not in _texts(out[2])
    # 每条内部 parts 是自己的（C 各 1 条消息），不拿整包条数冒充
    assert all(e["_agg"]["parts"] == 1 for e in out)
    # _bundle_segs 只含自己：一条出事推审核群不会连坐
    for ev in out:
        blob = str(ev.get("_bundle_segs"))
        other = [x for x in ("橘猫", "食堂阿姨", "伤害公式") if x not in _texts(ev)]
        for k in other:
            assert k not in blob, f"{k} 不该出现在别的 cid 的 _bundle_segs 里"
    print("    ✓ 3 条独立 cid，各自内容/parts/batch 正确，无跨条内容泄漏")


def case_short_caption_still_joins():
    print("\n[2] 图 + 短配文仍然是同一条 C，不误拆")
    a = A.Aggregator(lambda: AGG_CFG)
    a.feed(mk(2, "一张图", 1))
    a.feed(mk(2, "哈哈哈哈"))
    out = a.flush_all()
    print(f"    条数 {len(out)}｜texts={_texts(out[0]) if out else ''}")
    assert len(out) == 1, f"短配文应并进图里，实际 {len(out)} 条"
    assert "哈哈哈哈" in _texts(out[0]) and len(_imgs(out[0])) == 1
    print("    ✓ 单条 C")


def case_regression_nine_images():
    print("\n[3] 不回归：一条消息九张图 → 4/4/1")
    a = A.Aggregator(lambda: AGG_CFG)
    a.feed(mk(3, "九张一起发", 9))
    out = a.flush_all()
    assert [len(_imgs(e)) for e in out] == [4, 4, 1], [len(_imgs(e)) for e in out]
    # 每页只带自己那几张图的 _bundle_segs
    for ev in out:
        assert len(str(ev.get("_bundle_segs"))) < 400
    print("    ✓ 4/4/1，每组只带自己")


def case_regression_five_complete():
    print("\n[4] 不回归：五条「图+长配文」各自独立")
    a = A.Aggregator(lambda: AGG_CFG)
    caps = [
        "小区门口那只橘猫蹲在快递柜上不肯走，保安拿零食哄了十分钟",
        "食堂阿姨今天手抖得厉害，一勺土豆烧牛肉硬是舀出了三块肉",
        "凌晨三点的评论区还有人在认真讨论这个游戏的伤害公式",
        "我妈把我小时候的作文本当废纸卖了，里面有我写的第一首诗",
        "地铁上有人用外放看土味短剧，整节车厢都在憋笑",
    ]
    outs = []
    for c in caps:
        outs += a.feed(mk(4, c, 1))
    outs += a.flush_all()
    assert len(outs) == 5, len(outs)
    assert all(e["_agg"]["images"] == 1 for e in outs)
    print("    ✓ 5 条各 1 图")


def main():
    print("=== 需求 7：连发多条独立判定 ===")
    case_abc_three_independent()
    case_short_caption_still_joins()
    case_regression_nine_images()
    case_regression_five_complete()
    print("\n全部通过")


if __name__ == "__main__":
    main()
