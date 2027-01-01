# -*- coding: utf-8 -*-
"""2027-01-01：兜底 API 遵循「峰谷调度」既有配置 + 检索证据本地保留。

背景（D-024，回退 D-023 的第 5 段方案）：项目本来就有完整的峰谷调度配置
（offpeak.enabled / providers_text / cloud_policy / 谷时段列表，面板「峰谷调度」段），
不该在 API 行上重复造一套第 5 段「谷时可用窗」。现在兜底候选（llm_score /
_link_cloud_chat）在换家时直接问 sc_pricing：这家接口在峰谷清单里且当前是峰段
（cloud_timing == "defer"）→ 本轮不调用，日志写明；峰谷总开关关着 / anytime /
接口不在清单 → 行为与以前完全一致。

已抓好的本地检索数据保留 30 分钟（_FACT_RESEARCH_CACHE），谷时或原优先 API
恢复后重触发不重搜重抓。
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S
import sc_vlmapi as V
import sc_pricing as P

BASE_OUT = "https://peak.example/v1"
BASE_OK = "https://normal.example/v1"

_GOOD = json.dumps({"category": "日常", "score": 7, "reason": "测试通过",
                   "worth": True, "tags": [], "roast": ""}, ensure_ascii=False)


def _patch_cloud(order_apis, defer_kw, content="云端答复"):
    """打补丁：call_order / requests.post / log / sc_pricing.cloud_timing。

    defer_kw：provider 字符串里含这个关键词的接口 → cloud_timing 返回 defer（峰段）。
    返回 (捕获容器, 还原函数)。
    """
    cap = {"calls": [], "logs": []}
    old_order, old_req, old_log = V.call_order, S.requests, S.log
    old_ru = S.record_usage
    old_ct = P.cloud_timing
    old_h = S.heuristic_score
    old_cfg = S._cfg

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": content}}], "usage": {}}

        def raise_for_status(self):
            pass

    class _Req:
        @staticmethod
        def post(url, **kw):
            cap["calls"].append(url)
            return _Resp()

    def fake_timing(cfg=None, now=None, provider=""):
        return "defer" if defer_kw in str(provider or "").lower() else "now"

    V.call_order = lambda cfg=None: order_apis
    S.requests = _Req()
    S.log = lambda m="", **k: cap["logs"].append(str(m))
    S.record_usage = lambda *a, **k: None
    P.cloud_timing = fake_timing
    S.heuristic_score = lambda text, images=None: {"fallback": True}
    S._cfg = {"disable_thinking": True,
              "categories": {"日常": {"enabled": True}, "见闻": {"enabled": True}}}

    def restore():
        V.call_order, S.requests, S.log = old_order, old_req, old_log
        S.record_usage = old_ru
        P.cloud_timing, S.heuristic_score, S._cfg = old_ct, old_h, old_cfg

    return cap, restore


def test_llm_score_skips_peak_provider():
    """峰谷清单里的接口在峰段：llm_score 换家循环跳过它，不硬调。"""
    apis = [{"name": "深求家", "base": BASE_OUT, "model": "m1", "key": "k"},
            {"name": "平常家", "base": BASE_OK, "model": "m2", "key": "k"}]
    cap, restore = _patch_cloud(apis, "peak.example", content=_GOOD)
    try:
        out = S.llm_score("测试文字", [])
        assert out.get("category") == "日常", out  # 平常家正常出结果
        assert BASE_OK + "/chat/completions" in cap["calls"], cap["calls"]
        assert all(BASE_OUT not in c for c in cap["calls"]), cap["calls"]  # 峰谷家一次都没调
        assert any("峰谷调度" in x and "深求家" in x for x in cap["logs"]), cap["logs"][-4:]
    finally:
        restore()
    print("[OK] llm_score：峰谷清单接口在峰段被跳过（sc_pricing 判 defer），日志写明")


def test_llm_score_peak_off_no_skip():
    """峰谷关着（cloud_timing 恒 now）：所有候选照常按顺序调，行为与以前一致。"""
    apis = [{"name": "深求家", "base": BASE_OUT, "model": "m1", "key": "k"},
            {"name": "平常家", "base": BASE_OK, "model": "m2", "key": "k"}]
    cap, restore = _patch_cloud(apis, "不存在的关键词", content=_GOOD)  # 永远 now
    try:
        out = S.llm_score("测试文字", [])
        assert out.get("category") == "日常", out  # 第一家直接成功，根本不用换家
        assert cap["calls"] == [BASE_OUT + "/chat/completions"], cap["calls"]
        assert not any("峰谷调度" in x for x in cap["logs"]), cap["logs"][-4:]
    finally:
        restore()
    print("[OK] 峰谷关闭：两家都照常调用（不误伤）")


def test_link_cloud_chat_skips_peak():
    """查真假兜底同样遵循峰谷清单。"""
    apis = [{"name": "深求家", "base": BASE_OUT, "model": "m1", "key": "k"},
            {"name": "平常家", "base": BASE_OK, "model": "m2", "key": "k"}]
    cap, restore = _patch_cloud(apis, "peak.example")
    try:
        out = S._link_cloud_chat("提示词", "系统")
        assert out == "云端答复", out
        assert cap["calls"] == [BASE_OK + "/chat/completions"], cap["calls"]
        assert any("峰谷调度" in x and "深求家" in x for x in cap["logs"]), cap["logs"][-4:]
    finally:
        restore()
    print("[OK] _link_cloud_chat：峰段不调用峰谷清单接口，直接用下一家")


def test_link_cloud_chat_all_in_peak():
    """池子全在峰段：不硬调，按云端全挂口径报错（本地兜底接手）。"""
    apis = [{"name": "深求家", "base": BASE_OUT, "model": "m1", "key": "k"}]
    cap, restore = _patch_cloud(apis, "peak.example")
    try:
        try:
            S._link_cloud_chat("提示词", "系统")
            raised = ""
        except RuntimeError as exc:
            raised = str(exc)
        assert "云端全部不可用" in raised and "峰段" in raised, raised
        assert cap["calls"] == [], cap["calls"]
    finally:
        restore()
    print("[OK] 全在峰段：不硬调，按云端全挂口径报错")


def test_fact_research_cache_kept():
    """已抓好的检索证据保留 30 分钟：重触发不重搜重抓（峰段等待期的数据留存）。"""
    old_gs, old_fb = S._fact_goal_search, S._fact_fetch_bodies_parallel
    S._fact_goal_search = lambda query, fc: [
        {"title": f"{query}-报道", "snippet": "摘要", "url": "https://n.example/事件A.html",
         "mode": "api_search", "via_name": "Keenable"}]
    S._fact_fetch_bodies_parallel = lambda evidence: None
    try:
        queries = [{"goal": "事件A", "query": "事件A"},
                   {"goal": "事件A", "query": "事件A 最新"}]
        ev, per_goal, modes, via_names = S._fact_do_search(queries, {})
        assert len(ev) == 1, ev  # 同 URL 去重
        S._fact_research_cache_put("主张X", ev, per_goal, modes, via_names)
        got = S._fact_research_cache_get("主张X")
        assert got and got["evidence"][0]["url"] == ev[0]["url"], got
        S._FACT_RESEARCH_CACHE["主张X"]["at"] = time.time() - 3600
        assert S._fact_research_cache_get("主张X") is None
    finally:
        S._fact_goal_search, S._fact_fetch_bodies_parallel = old_gs, old_fb
        S._FACT_RESEARCH_CACHE.clear()
    print("[OK] 检索结果+正文本地保留 30 分钟，过期自动清")


if __name__ == "__main__":
    test_llm_score_skips_peak_provider()
    test_llm_score_peak_off_no_skip()
    test_link_cloud_chat_skips_peak()
    test_link_cloud_chat_all_in_peak()
    test_fact_research_cache_kept()
    print("peak_hours（offpeak 配置版）全部通过")
