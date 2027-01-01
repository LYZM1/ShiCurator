# -*- coding: utf-8 -*-
"""2027-01-01 第四例：查真假辅证「事件锚定」——判「真」至少要有一条支持链接读到过正文。

用户案例：核心事件「家长用AI技术生成视频，让已去世的儿子在视频里为自己道歉」判「真」，
3 条支持链接（新浪看点/凤凰/财富中文网）全是同类技术/现象报道，锚不到这次具体事件；
模型自填 credibility=权威媒体首发/first_hand=true，但 read_full 纠正后是 false——
即支持链接一条正文都没抓到，纯凭标题/摘要判的支持。
修复：
1) 提示词「事件锚定」口径：只讲同类技术/现象、没提这次事件的 match=无关/scope=主题，
   part 必须写网页里实际看到的细节，不许照抄核心事件原文。
2) 代码硬闸：判「真」且支持链接全都没读到正文（无 body）→ 降为存疑。
3) not_applicable 结论带 checked_at（顺带修 300s 缓存对不适用永不生效的隐患）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S

CLAIM = "家长用AI技术生成视频，让已去世的儿子在视频里为自己道歉"


def _ev(body_ids=()):
    out = []
    for i in (1, 2, 3):
        out.append({"id": i, "goal": CLAIM, "title": f"AI 复活逝者技术报道{i}", "snippet": "摘要",
                    "url": f"https://news.example/{i}.html", "date_hint": "",
                    "body": ("正文内容" * 20) if i in body_ids else "",
                    "mode": "API 搜索", "via_name": "Keenable"})
    return out


def _judge(model_out, claim=CLAIM, evidence=None):
    cap = {}
    old = S._fact_model

    def fake_fm(prompt, system, max_tokens=420, timeout=20.0):
        cap["prompt"] = prompt
        cap["system"] = system
        return dict(model_out), "local"

    S._fact_model = fake_fm
    try:
        return S._fact_judge_with(claim, evidence if evidence is not None else _ev(),
                                  [claim], splittable=False, claim_type="事件")
    finally:
        S._fact_model = old


def _out():
    return {"verdict": "真", "supported_parts": [CLAIM],
            "unsupported_parts": [], "reason": "多家权威媒体都报道了该事件",
            "supported_links": ["1", "3"], "unsupported_links": [],
            "credibility": {"source_type": "权威媒体首发", "first_hand": True,
                            "multi_source": True, "read_full": True,
                            "contradicted": False, "time_ctx": "明确"},
            "link_matches": [{"id": "1", "match": "支持", "level": "高", "scope": "核心", "part": CLAIM},
                             {"id": "3", "match": "支持", "level": "高", "scope": "核心", "part": CLAIM}]}


def test_true_without_any_body_downgraded():
    jd = _judge(_out(), evidence=_ev())  # 三条支持链接都没抓到正文
    assert jd["verdict"] == "存疑", jd
    assert jd["supported_parts"] == [] and jd["supported_ids"] == [], jd
    assert any("支持链接都没读到正文" in x for x in jd["unsupported_parts"]), jd
    assert "锚不到事件本身" in jd["reason"], jd["reason"]
    # 模型自己谎报的「权威媒体首发/已读正文」被压掉：read_full 纠正为 False
    assert jd["credibility"].get("read_full") is False, jd["credibility"]
    print("[OK] 判真但支持链接全没读到正文（只凭标题/摘要）→ 降为存疑")


def test_true_with_read_body_kept():
    jd = _judge(_out(), evidence=_ev(body_ids=(1,)))  # id 1 真抓到了正文
    assert jd["verdict"] == "真", jd
    assert jd["supported_parts"] and "1" in jd["supported_ids"], jd
    print("[OK] 至少一条支持链接读到正文 → 判真保留")


def test_doubt_untouched():
    out = dict(_out(), verdict="存疑", supported_links=[], link_matches=[
        {"id": "1", "match": "无关", "level": "低", "scope": "主题", "part": "只讲同类技术"}])
    jd = _judge(out, evidence=_ev())
    assert jd["verdict"] == "存疑", jd
    print("[OK] 本来就存疑的结论不被锚定闸影响")


def test_not_applicable_entry_has_checked_at():
    ent = S._fact_entry_from_gate({"verdict": "not_applicable"})
    assert ent.get("verdict") == "不适用" and isinstance(ent.get("checked_at"), float) \
        and ent["checked_at"] > 0, ent
    print("[OK] not_applicable 结论带 checked_at（300s 缓存可生效）")


if __name__ == "__main__":
    test_true_without_any_body_downgraded()
    test_true_with_read_body_kept()
    test_doubt_untouched()
    test_not_applicable_entry_has_checked_at()
    print("PASS 4 项")
