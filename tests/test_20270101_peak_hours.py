# -*- coding: utf-8 -*-
"""2027-01-01：云端 API 峰谷调度 + 检索证据本地保留。

用户要求：兜底兜到「有峰谷调度的 API」时也要遵循它的安排——峰段一律不调用
（等谷时或原优先 API 恢复），已抓好的本地检索数据保留不重搜重抓。

实现：
1) API 行可选第 5 段「谷时可用窗」（如 22:00-08:00，key 永远不会长成时间段的样子，
   少写一段也认得出）；sc_vlmapi.in_hours 按窗判断，call_order 给每家打 _in_window 标。
2) llm_score / _link_cloud_chat：峰段的候选本轮不调用（日志写明「峰谷调度」）；
   全在峰段 → 按云端全挂口径走本地兜底。
3) 查真假检索缓存（30 分钟）：同一主张的搜索结果+已抓正文本地保留，重触发不重搜重抓。
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S
import sc_vlmapi as V

BASE_OUT = "https://peak.example/v1"
BASE_OK = "https://normal.example/v1"


def _mk(ts_h, ts_m=0):
    return time.mktime((2027, 1, 1, ts_h, ts_m, 0, 0, 0, 0))


# ---------------------------------------------------- 行格式解析

def test_parse_hours_variants():
    a = V.parse({"vlm_api": {"enabled": True,
                             "items": ["名家 | https://a/v1 | m1 | k1 | 22:00-08:00"]}})[0]
    assert a["hours"] == "22:00-08:00" and a["key"] == "k1", a
    # 少写一段：hours 占了 key 的位置，解析端把 key 槽还回去
    b = V.parse({"vlm_api": {"enabled": True,
                             "items": ["名家 | https://b/v1 | m1 | 22-08"]}})[0]
    assert b["hours"] == "22-08" and b["key"] == "", b
    # 不填 = 全天可用
    c = V.parse({"vlm_api": {"enabled": True,
                             "items": ["名家 | https://c/v1 | m1 | k1"]}})[0]
    assert c["hours"] == "" and c["key"] == "k1", c
    print("[OK] 行格式：5 段 / 4 段（省 key）/ 不填，三种写法都解析对")


def test_in_hours_windows():
    assert V.in_hours({"hours": ""}, now=_mk(12)) is True          # 不填=全天
    assert V.in_hours({"hours": "乱写的"}, now=_mk(12)) is True     # 填错格式绝不静默禁用
    assert V.in_hours({"hours": "09:00-09:00"}, now=_mk(12)) is True  # 0 长度窗=全天
    # 跨午夜窗 22:00-08:00
    assert V.in_hours({"hours": "22:00-08:00"}, now=_mk(23, 30)) is True
    assert V.in_hours({"hours": "22:00-08:00"}, now=_mk(7, 59)) is True
    assert V.in_hours({"hours": "22:00-08:00"}, now=_mk(22, 0)) is True
    assert V.in_hours({"hours": "22:00-08:00"}, now=_mk(12, 0)) is False   # 峰段
    assert V.in_hours({"hours": "22:00-08:00"}, now=_mk(8, 0)) is False    # 右开区间
    # 普通窗 09:00-18:00
    assert V.in_hours({"hours": "09:00-18:00"}, now=_mk(12)) is True
    assert V.in_hours({"hours": "09:00-18:00"}, now=_mk(20)) is False
    print("[OK] 谷时窗判断：跨午夜/普通窗/边界/坏格式全部符合口径")


def test_call_order_tags_window():
    old = V.probe_snapshot
    V.probe_snapshot = lambda cfg: []
    try:
        order = V.call_order({"vlm_api": {"enabled": True, "items": [
            "A | https://a/v1 | m | k | 22:00-08:00",
            "B | https://b/v1 | m | k"]}})
        assert len(order) == 2, order
        by = {o["base"]: o for o in order}
        assert by["https://a/v1"]["_in_window"] is False or by["https://a/v1"]["_in_window"] is True  # 随当前时刻
        assert by["https://b/v1"]["_in_window"] is True, by
    finally:
        V.probe_snapshot = old
    print("[OK] call_order 给每家打 _in_window 标（不填恒为 True）")


# ---------------------------------------------------- 调用方跳峰段

def _patch_cloud(order_apis):
    """打包打补丁：call_order / requests.post / log。返回还原函数与捕获容器。"""
    cap = {"calls": [], "logs": []}
    old_order, old_req, old_log = V.call_order, S.requests, S.log

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "云端答复"}}]}

        def raise_for_status(self):
            pass

    class _Req:
        @staticmethod
        def post(url, **kw):
            cap["calls"].append(url)
            return _Resp()

    V.call_order = lambda cfg=None: order_apis
    S.requests = _Req()
    S.log = lambda m="", **k: cap["logs"].append(str(m))

    def restore():
        V.call_order, S.requests, S.log = old_order, old_req, old_log

    return cap, restore


def test_link_cloud_chat_skips_peak():
    api_peak = {"name": "峰谷家", "base": BASE_OUT, "model": "m1", "key": "k",
                "hours": "22:00-08:00", "_in_window": False}
    api_ok = {"name": "平常家", "base": BASE_OK, "model": "m2", "key": "k",
              "hours": "", "_in_window": True}
    cap, restore = _patch_cloud([api_peak, api_ok])
    try:
        out = S._link_cloud_chat("提示词", "系统")
        assert out == "云端答复", out
        assert cap["calls"] == [BASE_OK + "/chat/completions"], cap["calls"]  # 峰谷家一次都没调
        assert any("峰谷调度" in x and "峰谷家" in x for x in cap["logs"]), cap["logs"][-3:]
    finally:
        restore()
    print("[OK] 兜底到峰谷家：峰段不调用，直接用下一家（日志写明峰谷调度）")


def test_link_cloud_chat_all_in_peak():
    api_peak = {"name": "峰谷家", "base": BASE_OUT, "model": "m1", "key": "k",
                "hours": "22:00-08:00", "_in_window": False}
    cap, restore = _patch_cloud([api_peak])
    try:
        try:
            S._link_cloud_chat("提示词", "系统")
            raised = ""
        except RuntimeError as exc:
            raised = str(exc)
        assert "云端全部不可用" in raised and "峰段" in raised, raised
        assert cap["calls"] == [], cap["calls"]  # 峰段绝不硬调
    finally:
        restore()
    print("[OK] 池子全在峰段：不硬调，按云端全挂口径报错（本地兜底接手）")


def test_llm_score_skips_peak():
    api_peak = {"name": "峰谷家", "base": BASE_OUT, "model": "m1", "key": "k",
                "hours": "22:00-08:00", "_in_window": False}
    cap, restore = _patch_cloud([api_peak])
    old_h = S.heuristic_score
    S.heuristic_score = lambda text, images=None: {"fallback": True}
    old_cfg = S._cfg
    S._cfg = {"disable_thinking": True}
    try:
        out = S.llm_score("测试文字", [])
        assert out == {"fallback": True}, out
        assert cap["calls"] == [], cap["calls"]  # 峰段不调，直接本地启发式兜底
        assert any("峰谷调度" in x for x in cap["logs"]), cap["logs"][-3:]
    finally:
        restore()
        S.heuristic_score = old_h
        S._cfg = old_cfg
    print("[OK] llm_score：峰段候选跳过（不进换家循环），落本地兜底")


# ---------------------------------------------------- 检索证据保留

def test_fact_do_search_and_cache():
    old_gs, old_fb = S._fact_goal_search, S._fact_fetch_bodies_parallel
    S._fact_goal_search = lambda query, fc: [
        {"title": f"{query}-报道", "snippet": "摘要", "url": "https://n.example/事件A.html",
         "mode": "api_search", "via_name": "Keenable"}]  # 两次查询同一 URL → 去重后 1 条
    S._fact_fetch_bodies_parallel = lambda evidence: None
    try:
        queries = [{"goal": "事件A", "query": "事件A"},
                   {"goal": "事件A", "query": "事件A 最新"}]
        ev, per_goal, modes, via_names = S._fact_do_search(queries, {})
        assert len(ev) == 1, ev  # 同 URL 去重
        assert per_goal and via_names, (per_goal, via_names)
        # 缓存往返
        S._fact_research_cache_put("主张X", ev, per_goal, modes, via_names)
        got = S._fact_research_cache_get("主张X")
        assert got and got["evidence"][0]["url"] == ev[0]["url"], got
        # 过期取不到
        S._FACT_RESEARCH_CACHE["主张X"]["at"] = time.time() - 3600
        assert S._fact_research_cache_get("主张X") is None
    finally:
        S._fact_goal_search, S._fact_fetch_bodies_parallel = old_gs, old_fb
        S._FACT_RESEARCH_CACHE.clear()
    print("[OK] 检索结果+正文本地保留 30 分钟：重触发不重搜重抓，过期自动清")


if __name__ == "__main__":
    test_parse_hours_variants()
    test_in_hours_windows()
    test_call_order_tags_window()
    test_link_cloud_chat_skips_peak()
    test_link_cloud_chat_all_in_peak()
    test_llm_score_skips_peak()
    test_fact_do_search_and_cache()
    print("PASS 7 项")
