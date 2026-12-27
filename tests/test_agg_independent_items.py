# -*- coding: utf-8 -*-
"""连发聚合（2026-12-26 起新口径）：整梭子合成一条内容、一个 cid，不再本地拆条。

2026-12-22 需求 7 原本要求「A/B/C 各自独立 cid」；2026-12-26 用户明确：本地没有视觉模型，
判不出相关性/成不成套，拆不拆交给判定端（本地 VLM / 云端）决定，聚合器只负责按时间窗
把同一个人的连发攒成一包、整组一个 cid（旧 max_images / split_* / same_* 参数已删）。

覆盖：
  1. C(图+配文) + B(独立长文字) + C(图+配文) → 1 条事件，内容完整不丢、无 batch 角标。
  2. 图 + 短配文仍是同一条。
  3. 一条消息九张图 → 不再 4/4/1 切分，整条 9 张一个 cid。
  4. 五条「图+长配文」→ 整梭子 1 条（同一 cid），交给判定端整体判。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_aggregate as A

AGG_CFG = {"aggregate": {"enabled": True, "gap_done": 8, "image_wait_gap": 10,
                         "join_gap": 90, "max_window": 180, "max_parts": 12,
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


def case_abc_one_cid():
    print("\n[1] C(图+配文) + B(独立长文字) + C(图+配文) → 整梭子 1 条（同一 cid）")
    a = A.Aggregator(lambda: AGG_CFG)
    a.feed(mk(1, "小区门口那只橘猫蹲在快递柜上不肯走，保安拿零食哄了十分钟", 1))
    a.feed(mk(1, "食堂阿姨今天手抖得厉害，一勺土豆烧牛肉硬是舀出了三块肉"))
    a.feed(mk(1, "凌晨三点的评论区还有人在认真讨论这个游戏的伤害公式", 1))
    out = a.flush_all()
    print(f"    拆出 {len(out)} 条")
    assert len(out) == 1, f"应整梭子 1 条，实际 {len(out)}"
    ev = out[0]
    txt = _texts(ev)
    assert "橘猫" in txt and "食堂阿姨" in txt and "伤害公式" in txt
    assert len(_imgs(ev)) == 2
    assert ev["_agg"]["parts"] == 3 and ev["_agg"]["images"] == 2 and ev["_agg"]["texts"] == 3
    assert "batch" not in ev["_agg"], "整组一个 cid，无 1/3 之类角标"
    # 2026-12-27：_bundle_segs 改成「一条原消息 = 一组原始段」（审核群要按原消息逐条直发，
    # 不能把多条连发拼成一条带两张图的消息）；3 条原消息 → 3 组，摊平后仍是全部 5 段。
    _bs = ev.get("_bundle_segs") or []
    assert len(_bs) == 3, f"3 条原消息应 3 组原始段，实际 {len(_bs)}"
    assert sum(len(g) for g in _bs) == 5, [len(g) for g in _bs]
    print("    ✓ 1 条内容完整（3 条消息 + 2 图），parts/texts/images 正确")


def case_short_caption_still_joins():
    print("\n[2] 图 + 短配文仍是同一条")
    a = A.Aggregator(lambda: AGG_CFG)
    a.feed(mk(2, "一张图", 1))
    a.feed(mk(2, "哈哈哈哈"))
    out = a.flush_all()
    print(f"    条数 {len(out)}｜texts={_texts(out[0]) if out else ''}")
    assert len(out) == 1
    assert "哈哈哈哈" in _texts(out[0]) and len(_imgs(out[0])) == 1
    print("    ✓ 单条")


def case_nine_images_not_split():
    print("\n[3] 一条消息九张图 → 不再 4/4/1 切分，整条 9 张一个 cid")
    a = A.Aggregator(lambda: AGG_CFG)
    a.feed(mk(3, "九张一起发", 9))
    out = a.flush_all()
    assert len(out) == 1 and len(_imgs(out[0])) == 9, [len(_imgs(e)) for e in out]
    print("    ✓ 9 张全在同一个 cid")


def case_five_complete_one_cid():
    print("\n[4] 五条「图+长配文」→ 整梭子 1 条（同一 cid）")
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
    assert len(outs) == 1 and outs[0]["_agg"]["parts"] == 5 and outs[0]["_agg"]["images"] == 5, len(outs)
    print("    ✓ 5 条 5 图合在同一个 cid，由判定端整体判")


def case_no_legacy_keys():
    print("\n[5] 旧本地拆包参数已删：只靠剩余字段仍能正常聚合")
    o = A._opts({"aggregate": {"max_images": 4, "same_enabled": True, "split_complete": True}})
    assert "max_images" not in o and "same_enabled" not in o and "split_complete" not in o
    assert not hasattr(A, "_series_same")
    print("    ✓ 旧参数被忽略，_series_same 已删")


def main():
    print("=== 连发聚合：整梭子一个 cid（2026-12-26）===")
    case_abc_one_cid()
    case_short_caption_still_joins()
    case_nine_images_not_split()
    case_five_complete_one_cid()
    case_no_legacy_keys()
    print("\n全部通过")


if __name__ == "__main__":
    main()
