# -*- coding: utf-8 -*-
"""2027-01-01：换家日志修复回归——429 break 路径必须如实记账。

线上实况（19:56 #2820 / 20:00 补番群）：glm-4.6v-flash 429 后换下一家成功，
但日志里既没有「→ 换下一家」也没有「改用 X 响应成功」——D-021 把记账块
缩进在变体循环里，429 的 break 直接把它跳过了。修复后挪到变体循环之外，
break 和变体耗尽两条路都打日志。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S
import sc_vlmapi as V

BASE_A = "https://failover-a.example/v1"
BASE_B = "https://failover-b.example/v1"

GOOD = json.dumps({"category": "日常", "score": 7, "reason": "测试通过",
                   "worth": True, "tags": [], "roast": ""}, ensure_ascii=False)


class _Resp:
    def __init__(self, code, good_json):
        self.status_code = code
        self.text = "失败原文" if code != 200 else ""
        self._good = good_json

    def json(self):
        if self._good:
            return {"choices": [{"message": {"content": GOOD}}], "usage": {}}
        return {"choices": [{"message": {"content": "这不是JSON"}}], "usage": {}}

    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError(self.status_code)


def _patch(seq_by_base):
    """seq_by_base: {base: [(code, good_json), ...]}——每次 post 按序弹一个。"""
    cap = {"calls": [], "logs": []}
    old_order, old_req, old_log = V.call_order, S.requests, S.log
    old_rm, old_ru, old_cfg = V.resolve_models, S.record_usage, S._cfg
    old_h = S.heuristic_score

    class _Req:
        @staticmethod
        def post(url, **kw):
            base = url.rsplit("/chat/completions", 1)[0]
            cap["calls"].append(base)
            code, good = seq_by_base[base].pop(0)
            return _Resp(code, good)

    V.call_order = lambda cfg=None: [
        {"name": "甲家", "base": BASE_A, "model": "m-a", "key": "k"},
        {"name": "乙家", "base": BASE_B, "model": "m-b", "key": "k"}]
    V.resolve_models = lambda api, o, vision=False: [api["model"]]
    S.requests = _Req()
    S.log = lambda m="", **k: cap["logs"].append(str(m))
    S.record_usage = lambda *a, **k: None
    S.heuristic_score = lambda text, images=None: {"fallback": True}
    # offpeak.enabled=False：峰谷调度关着（本机当前配置），换家循环不做峰段跳过
    S._cfg = {"disable_thinking": True, "llm": {}, "vision": {},
              "offpeak": {"enabled": False},
              "categories": {"日常": {"enabled": True}, "见闻": {"enabled": True}}}

    def restore():
        V.call_order, S.requests, S.log = old_order, old_req, old_log
        V.resolve_models, S.record_usage, S._cfg = old_rm, old_ru, old_cfg
        S.heuristic_score = old_h

    return cap, restore


def test_429_then_success_logs_failover():
    """甲家 429 → 换乙家成功：必须打「换下一家」+「改用 X 响应成功（已跳过 1 家）」。"""
    cap, restore = _patch({BASE_A: [(429, False)], BASE_B: [(200, True)]})
    try:
        out = S.llm_score("测试文字", [])
        assert out.get("category") == "日常", out
        assert cap["calls"] == [BASE_A, BASE_B], cap["calls"]
        logs = "\n".join(cap["logs"])
        assert "→ 换下一家：乙家" in logs and "甲家" in logs, logs[-5:]
        assert "改用 乙家" in logs and "已跳过 1 家" in logs, logs[-5:]
    finally:
        restore()
    print("[OK] 429 → 换家成功：下一家是谁、最终谁响应，两条日志都在")


def test_all_fail_logs_bottom_line():
    """两家全 429：必须打「云端 2 个候选全部失败 → 本地启发式兜底」。"""
    cap, restore = _patch({BASE_A: [(429, False)], BASE_B: [(429, False)]})
    try:
        out = S.llm_score("测试文字", [])
        assert out == {"fallback": True}, out
        logs = "\n".join(cap["logs"])
        assert "云端 2 个候选全部失败 → 本地启发式兜底" in logs, logs[-5:]
        assert "→ 换下一家：乙家" in logs, logs[-5:]  # 第一家挂了要报下一家是谁
    finally:
        restore()
    print("[OK] 全部失败：候选数 + 兜底去向一目了然")


def test_json_fail_then_success_counts_skip():
    """甲家两个变体都拿到坏 JSON（异常耗尽路径）→ 换乙家成功：同样如实记账。"""
    cap, restore = _patch({BASE_A: [(200, False), (200, False)], BASE_B: [(200, True)]})
    try:
        out = S.llm_score("测试文字", [])
        assert out.get("category") == "日常", out
        assert cap["calls"] == [BASE_A, BASE_A, BASE_B], cap["calls"]  # 甲家两个变体各一次
        logs = "\n".join(cap["logs"])
        assert "→ 换下一家：乙家" in logs and "改用 乙家" in logs, logs[-5:]
    finally:
        restore()
    print("[OK] 变体耗尽路径：整家失败后才记账，不提前报「换下一家」")


if __name__ == "__main__":
    test_429_then_success_logs_failover()
    test_all_fail_logs_bottom_line()
    test_json_fail_then_success_counts_skip()
    print("failover_log 回归全部通过")
