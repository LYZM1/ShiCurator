# -*- coding: utf-8 -*-
"""2027-01-01 三项回归：
  1) 云端知识不再做兜底：免费与搜索 API 都无结果 → _fact_gate_run 直接 unavailable，
     只回「【查真假未完成】未核验：简短原因」，不发详情卡（目标群引用 / /查真假 / /源群同步）；
  2) 面板模型上限 chip 不换行溢出（web/style.css 静态口径检查）；
  3) 原子内容「任一子图本地判隔离 → 整条本地隔离、不送云端」，相关性之外其它内容不受影响。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeOB:
    def __init__(self):
        self.calls = []

    def call(self, act, data, timeout=30):
        self.calls.append((act, data))
        return {"status": "ok", "data": {"message_id": 12345}}

    def get_group_name(self, gid):
        return "测试源群"


def _cfg():
    return {"fact_check": {"enabled": True}, "search": {"caller": "cloud", "mode": "hybrid"},
            "offpeak": {"enabled": False}, "local_model": {"decide": "auto"},
            "vlm_api": {"enabled": True, "items": ["x | http://127.0.0.1:9/v1 | m | sk-test"]}}


def test_no_cloud_knowledge_fallback():
    assert not hasattr(S, "_fact_cloud_fallback"), "云端知识兜底函数应已删除"
    assert not hasattr(S, "_fact_cloud_judge"), "云端知识判定函数应已删除"
    assert not hasattr(S, "_FACT_CLOUD_SYS"), "云端知识兜底提示词应已删除"
    assert S._fact_of({"fact": {"verdict": "半真半存疑", "basis": "凭记忆"}}, "见闻", 8) == {}, \
        "云端打分里的无检索 fact 不得再采纳"

    old_cfg = S._cfg
    old_extract, old_search, old_cloud = S._fact_extract, S._fact_goal_search, S._link_cloud_chat
    try:
        S._cfg = _cfg()
        S._fact_extract = lambda text, fc: {
            "checkable": True, "claim": "某人昨天发布了新规", "claim_type": "政策",
            "key_entities": ["某人"], "query_goals": ["某人是否发布新规"],
            "queries": [{"goal": "某人是否发布新规", "query": "某人 新规"}], "splittable": False}
        S._fact_goal_search = lambda q, fc: []
        S._link_cloud_chat = lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("无检索结果时不应再调用云端知识兜底"))
        fgv = S._fact_gate_run({"id": 1, "category": "见闻", "tags": "见闻",
                                "content_text": "某人昨天发布了新的交通规定"})
        assert fgv.get("verdict") == "unavailable", fgv
        assert "免费搜索与搜索 API 均未找到结果" in fgv.get("why", ""), fgv
        assert fgv.get("links") == [], fgv
        ent = S._fact_entry_from_gate(fgv)
        assert ent.get("verdict") == "未核验", ent
        short = S._fact_short_verdict(ent)
        assert short == "【查真假未完成】未核验：免费搜索与搜索 API 均未找到结果，未找到可验证依据", short
        assert "请自行判断" not in short and "未找到可验证链接" not in short, short

        # 仅 API / 仅免费 的简短原因也按对应档位写清
        for mode, want in (("api", "搜索 API 未找到结果"), ("free", "免费搜索链未找到结果")):
            c = _cfg()
            c["search"]["mode"] = mode
            S._cfg = c
            g = S._fact_gate_run({"id": 2, "category": "见闻", "tags": "",
                                  "content_text": "某人昨天发布了新的交通规定"})
            assert want in g.get("why", ""), (mode, g)
    finally:
        S._cfg, S._fact_extract, S._fact_goal_search, S._link_cloud_chat = \
            old_cfg, old_extract, old_search, old_cloud
    print("[1] 云端知识兜底已移除，无结果只出「未核验」+ 简短原因 OK")


def test_unverified_reply_no_card():
    old_ob = S.OB
    ob = FakeOB()
    S.OB = ob
    fact = {"verdict": "未核验", "basis": "未核验原因：免费搜索与搜索 API 均未找到结果",
            "silent": False, "links": []}
    try:
        assert S._fact_is_unverified(fact)
        # 目标群引用回复：只发一条短文本，不发详情合并卡
        ok = S._quote_fact_to_target({"id": 9, "extra": {"fact": fact}}, "group:777", 456)
        assert ok
        assert len(ob.calls) == 1 and ob.calls[0][0] == "send_group_msg", ob.calls
        txt = ob.calls[0][1]["message"][1]["data"]["text"]
        assert txt.startswith("【查真假未完成】未核验：") and "未找到结果" in txt, txt
        assert not any(c[0] == "send_forward_msg" for c in ob.calls)

        # 管理员 /查真假：同样只回一条引用短文本
        ob.calls.clear()
        old_gate = S._fact_gate_run
        S._fact_gate_run = lambda row, force=False: {
            "verdict": "unavailable", "why": "免费搜索与搜索 API 均未找到结果，未找到可验证依据"}
        try:
            S._fact_cmd_worker({"message_type": "group", "group_id": 777}, 456, "测试主张", 777)
        finally:
            S._fact_gate_run = old_gate
        assert len(ob.calls) == 1 and ob.calls[0][0] == "send_group_msg", ob.calls
        assert not any(c[0] == "send_forward_msg" for c in ob.calls)
    finally:
        S.OB = old_ob
    print("[2] 未核验回复单条文本、零详情卡 OK")


def test_css_chip_no_overflow():
    css = open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8").read()
    block = css.split(".chip {\n  height: auto;", 1)[1].split("}", 1)[0]
    assert "white-space: nowrap" in block and "min-height: 22px" in block, block
    assert ".model-row .mq .chip { flex: 0 0 auto; }" in css
    print("[3] ctx chip 固定高/换行溢出修复 OK")


def test_atomic_content_isolation():
    # 单个子图本地判隔离（疑似存疑性暗示 → 隔离待人工） + 另一张误判可能 → 整条隔离
    sf = {"layers": [
        {"img": 1, "isolated": True, "suspect_hits": ["nude"],
         "decision": "器官未命中但VLM疑似存疑性暗示 → 隔离待人工（不再只记录）"},
        {"img": 2, "isolated": False, "hits": [], "suspect_hits": [],
         "decision": "VLM四项判误判可能/无异常 → 转正常打分/门槛/目标群策略流程（不按安全项处置）"},
    ]}
    assert S._sf_isolated_images(sf) == [1]
    # 无 isolated 字段的旧数据靠决策文本兜底
    old_sf = {"layers": [{"img": 3, "decision": "器官未命中但VLM确认性暗示 → 隔离待人工"}]}
    assert S._sf_isolated_images(old_sf) == [3]
    # 全部误判可能/仅记录 → 不触发
    clean_sf = {"layers": [{"img": 1, "isolated": False,
                            "decision": "VLM四项判误判可能/无异常 → 转正常打分/门槛/目标群策略流程"},
                           {"img": 2, "decision": "VLM复核不可用 → 仅记录（不单独定罪）"}]}
    assert S._sf_isolated_images(clean_sf) == []

    # 路由层：即使本地分高过 api_floor、VLM 未载入（api）、或峰时 defer，一律压成 local
    for src in ({"route": "api", "reason": "本地 8 分过上云门槛"},
                {"route": "defer", "reason": "峰时先存"},
                {"route": "local", "reason": "本地定稿"}):
        r, imgs = S._atomic_iso_route(src, sf)
        assert imgs == [1] and r["route"] == "local" and "整条隔离" in r["reason"], (src, r)
        # 后续 9.-5 / 9.-6 不会把它翻回 api 或 defer
        r2, _ = S._local_decide_route(r, {"score_kind": "heuristic", "conf": 0.3}, _cfg())
        assert r2["route"] == "local", r2
        r3, held = S._only_offpeak_gate(r, _cfg())
        assert r3["route"] == "local" and not held, (r3, held)
    r_clean, imgs_clean = S._atomic_iso_route({"route": "api"}, clean_sf)
    assert imgs_clean == [] and r_clean == {"route": "api"}, (r_clean, imgs_clean)
    print("[4] 原子内容任一子图隔离 → 整条本地隔离、不送云端 OK")


if __name__ == "__main__":
    test_no_cloud_knowledge_fallback()
    test_unverified_reply_no_card()
    test_css_chip_no_overflow()
    test_atomic_content_isolation()
    print("ALL OK")
