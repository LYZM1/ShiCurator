# -*- coding: utf-8 -*-
"""2027-01-01 第三例：查真假「断言性引语」必须有一步出处才能判真。

用户案例：本地 VLM 判「樊纲教授表示财富分配应以老百姓不造反为底线」→ 属实；
但支持的 5 条链接全是门户/自媒体/论坛/博客的二手转述（互相抄同一句话），没有原视频/原节目/原话记录。
本次修复：
1) 判定提示词：口径里的「真」明确要过引语门槛；门户/自媒体互相转载不算多源。
2) 代码兜底：引语类主张判「真/半真半假/半真半存疑」且模型自填 credibility 未到一手/权威门槛 → 降为存疑。
3) 「已读正文」按实际抓到正文的支持链接纠正（模型常虚高）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S

QUOTE = "樊纲教授表示财富分配应以老百姓不造反为底线"


def _ev(body_ids=()):
    out = []
    for i in (1, 2, 3):
        out.append({"id": i, "goal": QUOTE, "title": f"标题{i}", "snippet": "摘要",
                    "url": f"https://news.example/{i}.html", "date_hint": "",
                    "body": ("正文内容" * 20) if i in body_ids else "",
                    "mode": "API 搜索", "via_name": "Keenable"})
    return out


def _judge(model_out, claim=QUOTE, evidence=None, claim_type="人物"):
    cap = {}
    old = S._fact_model

    def fake_fm(prompt, system, max_tokens=420, timeout=20.0):
        cap["prompt"] = prompt
        cap["system"] = system
        return dict(model_out), "local"

    S._fact_model = fake_fm
    try:
        return S._fact_judge_with(claim, evidence if evidence is not None else _ev(),
                                  [claim], splittable=False, claim_type=claim_type)
    finally:
        S._fact_model = old


def test_quote_claim_detect():
    assert S._fact_is_quote_claim(QUOTE) is True
    assert S._fact_is_quote_claim("樊纲在演播室表示：财富分配，老百姓不造反就行。") is True
    assert S._fact_is_quote_claim("某专家声称吃XX能治百病") is True
    assert S._fact_is_quote_claim("艺人斋藤飞鸟于 2027 年 1 月 1 日结婚。") is False
    assert S._fact_is_quote_claim("今日北京暴雨导致地铁多条线路停运") is False
    print("[OK] 引语/表态类主张识别")


def test_true_with_only_secondhand_downgraded():
    out = {"verdict": "真", "supported_parts": ["樊纲教授表示财富分配应以老百姓不造反为底线"],
           "unsupported_parts": [], "reason": "多条来源直接引用该言论", "supported_links": ["1", "2"],
           "unsupported_links": [],
           "credibility": {"first_hand": False, "multi_source": True, "read_full": True,
                           "contradicted": False, "time_ctx": "旧闻新炒"},
           "link_matches": [{"id": str(i), "match": "支持", "level": "高", "scope": "核心",
                             "part": "该言论"} for i in (1, 2)]}
    # 2027-01-01 锚定闸：判真需要读到正文 → 证据 1、2 给正文，让引语闸（非锚定闸）来触发降级
    jd = _judge(out, evidence=_ev(body_ids=(1, 2)))
    assert jd["verdict"] == "存疑", jd
    assert jd["supported_parts"] == [] and jd["supported_ids"] == [], jd
    assert any("未核验" in x for x in jd["unsupported_parts"]), jd
    assert any("缺原始出处" in x for x in jd["unsupported_parts"]), jd
    assert "未找到原始出处" in jd["reason"], jd["reason"]
    print("[OK] 判真但仅二手转述（first_hand=false）→ 降为存疑")


def test_half_with_only_secondhand_downgraded():
    out = {"verdict": "半真半存疑", "supported_parts": ["樊纲曾公开说过类似观点"],
           "unsupported_parts": ["该言论发生在 2026-12-27（时效不符）"], "reason": "旧闻新炒",
           "supported_links": ["1"], "unsupported_links": [],
           "credibility": {"source_type": "二手转载", "first_hand": False, "multi_source": False},
           "link_matches": [{"id": "1", "match": "支持", "level": "中", "scope": "核心", "part": "言论"}]}
    jd = _judge(out)
    assert jd["verdict"] == "存疑", jd
    assert jd["supported_parts"] == [], jd
    assert any("樊纲曾公开说过类似观点" in x for x in jd["unsupported_parts"]), jd
    print("[OK] 半真半存疑的成立部分也须过一手门槛 → 整体存疑")


def test_true_with_trusted_source_kept():
    for cred in (
        {"source_type": "权威媒体首发", "first_hand": False, "multi_source": False},
        {"source_type": "个人一手公开", "first_hand": True},
        {"source_type": "官方一手发布", "first_hand": True},
    ):
        out = {"verdict": "真", "supported_parts": ["樊纲教授表示该言论"], "unsupported_parts": [],
               "reason": "有原节目实录", "supported_links": ["1"], "unsupported_links": [],
               "credibility": cred,
               "link_matches": [{"id": "1", "match": "支持", "level": "高", "scope": "核心", "part": "言论"}]}
        # 2027-01-01 锚定闸：判真需要读到正文 → 证据 id 1 给正文
        jd = _judge(out, evidence=_ev(body_ids=(1,)))
        assert jd["verdict"] == "真", (cred, jd)
        assert jd["supported_parts"], (cred, jd)
    print("[OK] 一手/权威首发来源判真不降级")


def test_true_without_credibility_kept():
    out = {"verdict": "真", "supported_parts": ["樊纲教授表示该言论"], "unsupported_parts": [],
           "reason": "有原视频", "supported_links": ["1"], "unsupported_links": [],
           "link_matches": [{"id": "1", "match": "支持", "level": "高", "scope": "核心", "part": "言论"}]}
    # 2027-01-01 锚定闸：判真需要读到正文 → 证据 id 1 给正文
    jd = _judge(out, evidence=_ev(body_ids=(1,)))
    assert jd["verdict"] == "真", jd
    print("[OK] 模型没给 credibility（旧输出）不降级")


def test_non_quote_claim_untouched():
    claim = "艺人斋藤飞鸟于 2027 年 1 月 1 日结婚。"
    ev = _ev((1, 2))
    ev = [dict(x, goal=claim) for x in ev]
    out = {"verdict": "真", "supported_parts": ["艺人斋藤飞鸟于2027年1月1日结婚"],
           "unsupported_parts": [], "reason": "多家媒体报道", "supported_links": ["1", "2"],
           "unsupported_links": [],
           "credibility": {"source_type": "一般媒体", "first_hand": False, "multi_source": True},
           "link_matches": [{"id": "1", "match": "支持", "level": "高", "scope": "核心", "part": "结婚"},
                            {"id": "2", "match": "支持", "level": "高", "scope": "核心", "part": "结婚"}]}
    jd = _judge(out, claim=claim, evidence=ev, claim_type="事件")
    assert jd["verdict"] == "真", jd
    print("[OK] 非引语类主张不受引语门槛影响")


def test_read_full_recomputed_from_bodies():
    base = {"verdict": "存疑", "supported_parts": [], "unsupported_parts": ["未核验：缺一手出处"],
            "reason": "缺原始出处", "supported_links": [], "unsupported_links": [],
            "credibility": {"read_full": True},
            "link_matches": []}
    # 证据只有 1 条抓到正文，支持链接含 1、2 → 不能算「已读正文」
    out = dict(base, verdict="真", supported_parts=["x"], supported_links=["1", "2"],
               link_matches=[{"id": "1", "match": "支持", "level": "高", "scope": "核心", "part": "x"},
                             {"id": "2", "match": "支持", "level": "高", "scope": "核心", "part": "x"}])
    jd = _judge(out, evidence=_ev((1,)), claim="今日北京暴雨导致地铁多条线路停运", claim_type="事件")
    assert jd["credibility"].get("read_full") is False, jd["credibility"]
    # 支持链接都抓到正文 → 已读正文
    jd2 = _judge(out, evidence=_ev((1, 2)), claim="今日北京暴雨导致地铁多条线路停运", claim_type="事件")
    assert jd2["credibility"].get("read_full") is True, jd2["credibility"]
    # 一条正文都没抓到 → 模型自填 true 也纠正为 false
    base2 = dict(base, credibility={"read_full": True})
    jd3 = _judge(base2, evidence=_ev(()), claim="今日北京暴雨导致地铁多条线路停运", claim_type="事件")
    assert jd3["credibility"].get("read_full") is False, jd3["credibility"]
    print("[OK] 已读正文按实际抓到的正文纠正")


def test_prompt_has_quote_gate():
    cap = {}
    old = S._fact_model

    def fake_fm(prompt, system, max_tokens=420, timeout=20.0):
        cap["prompt"] = prompt
        cap["system"] = system
        return {"verdict": "无法判断"}, "local"

    S._fact_model = fake_fm
    try:
        S._fact_judge_with(QUOTE, _ev(()), [QUOTE], splittable=False, claim_type="人物")
    finally:
        S._fact_model = old
    sysp = cap["system"]
    assert "原始出处" in sysp and "不算多源" in sysp, sysp[:200]
    assert "断言性引语/表态类还须满足上面的原始出处门槛" in sysp
    assert "没有一手出处就判存疑，不能判真" in sysp
    print("[OK] 判定提示词口径含引语一手出处门槛")


if __name__ == "__main__":
    test_quote_claim_detect()
    test_true_with_only_secondhand_downgraded()
    test_half_with_only_secondhand_downgraded()
    test_true_with_trusted_source_kept()
    test_true_without_credibility_kept()
    test_non_quote_claim_untouched()
    test_read_full_recomputed_from_bodies()
    test_prompt_has_quote_gate()
    print("ALL PASS")
