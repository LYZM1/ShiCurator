# -*- coding: utf-8 -*-
"""2027-01-01 回看绑定（aggregate.text_recall）：纯文字先发被当场放行、图后到 → 并回新窗当配文。

案例：#2811（纯文字观点 18:34:35，当场放行判 4 分）+ #2812（同一人图文 18:34:58，隔 23s）。
旧规则「纯文字不自己开窗」两头都不接：图先发→文字当配文；文字先发→各自单独判。

覆盖：
  1. 窗口内（30s）文字先发 + 图后到 → 并回新窗一起判（merged 含文字与图）。
  2. 超窗（45s > 30s）→ 不回看，图独立成窗。
  3. text_recall=0 → 关闭，行为与旧版一致。
  4. 回看后 recent 清空：同一文字不会被并两次。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_aggregate as A

CFG = {"aggregate": {"enabled": True, "gap_done": 8, "image_wait_gap": 10,
                     "join_gap": 90, "text_recall": 30,
                     "same_sender_only": True, "context_enabled": False,
                     "persist": False}}
CFG_OFF = {"aggregate": {"enabled": True, "gap_done": 8, "image_wait_gap": 10,
                         "join_gap": 90, "text_recall": 0,
                         "same_sender_only": True, "context_enabled": False,
                         "persist": False}}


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


def case_within_window():
    print("\n[1] 文字先发（放行）→ 23s 后图文同窗回看绑定")
    a = A.Aggregator(lambda: CFG)
    out = a.feed(mk(7, "今年票房挺有意思，前面一路哑火，年底忽然卷出几部猛片"), ts=1000.0)
    assert len(out) == 1, "纯文字无窗应当场放行"
    out2 = a.feed(mk(7, "说的就是这部", nimg=1), ts=1023.0)
    assert out2 == [], "应起缓冲不判"
    evs = a.flush_all()
    assert len(evs) == 1, evs
    ev = evs[0]
    assert "票房" in _texts(ev) and "说的就是这部" in _texts(ev), _texts(ev)
    assert len(_imgs(ev)) == 1
    assert ev["_agg"]["parts"] == 2, ev["_agg"]
    print("    OK：文字并回图窗，parts=2")


def case_beyond_window():
    print("\n[2] 超窗（45s > 30s）→ 不回看")
    a = A.Aggregator(lambda: CFG)
    out = a.feed(mk(7, "一句很远之前的观点"), ts=2000.0)
    assert len(out) == 1
    out2 = a.feed(mk(7, "", nimg=1), ts=2045.0)
    assert out2 == []
    evs = a.flush_all()
    assert len(evs) == 1
    assert "很远之前" not in _texts(evs[0]), _texts(evs[0])
    print("    OK：超窗不并，图独立成窗")


def case_disabled():
    print("\n[3] text_recall=0 → 关闭")
    a = A.Aggregator(lambda: CFG_OFF)
    a.feed(mk(7, "一个观点"), ts=3000.0)
    a.feed(mk(7, "", nimg=1), ts=3010.0)
    evs = a.flush_all()
    assert len(evs) == 1 and "一个观点" not in _texts(evs[0]), evs
    print("    OK：关闭时不并")


def case_no_double_bind():
    print("\n[4] 回看过的一次文字不会被并两次")
    a = A.Aggregator(lambda: CFG)
    a.feed(mk(7, "第一条观点"), ts=4000.0)
    a.feed(mk(7, "", nimg=1), ts=4010.0)      # 回看绑定 1
    a.feed(mk(7, "", nimg=1), ts=4020.0)      # 并入同窗（不消耗 recent）
    a.feed(mk(7, "另一件事", nimg=1), ts=4060.0)  # 超 join_gap？gap=40s<90s → 同窗；但 recent 已清
    evs = a.flush_all()
    txt = " ".join(_texts(e) for e in evs)
    assert txt.count("第一条观点") == 1, txt
    print("    OK：只绑一次")


if __name__ == "__main__":
    case_within_window()
    case_beyond_window()
    case_disabled()
    case_no_double_bind()
    print("\n全部 4 项通过")
