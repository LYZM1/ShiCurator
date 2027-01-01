# -*- coding: utf-8 -*-
"""2026-12-20：_link_cloud_chat 走 API 池 dict、关思考/1210 降级、去思考前缀。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_vlmapi as V
import shicurator as S


class _Resp:
    def __init__(self, status, data=None, text=""):
        self.status_code = status
        self._data = data or {}
        self.text = text or str(data)

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def main():
    old_cfg, old_order = S._cfg, V.call_order
    old_post = S.requests.post
    old_ns, old_nf = V.note_success, V.note_failure
    old_down, old_think = dict(V._DOWN), dict(S._ALWAYS_THINK)
    calls, notes = [], []
    try:
        S._cfg = {"disable_thinking": True, "offpeak": {"enabled": False}}
        S._ALWAYS_THINK.clear(); V._DOWN.clear()
        V.call_order = lambda cfg=None: [
            {"name": "A", "base": "http://a.example", "model": "m-a", "key": "k1"},
            {"name": "B", "base": "http://b.example", "model": "m-b", "key": "k2"},
        ]
        V.note_success = lambda b: notes.append(("ok", b))
        V.note_failure = lambda b, sec=None: notes.append(("fail", b))

        # ① 首个端点关思考 400/1210 → 立刻改低思考并成功；去掉思考前缀
        seq = [
            _Resp(400, {"error": {"code": "1210", "message": "该模型始终思考，不支持关闭思考"}}),
            _Resp(200, {"choices": [{"message": {
                "content": "<" + "think>先想很久" + "<" + "/think>\n"
                           + '{"risk":"low","why":"正常页面"}'}}]}),
        ]

        def post(url, json=None, headers=None, timeout=None):
            calls.append((url, json, headers))
            return seq.pop(0)

        S.requests.post = post
        out = S._link_cloud_chat("正文", "系统提示", timeout=5)
        assert out == '{"risk":"low","why":"正常页面"}', out
        assert len(calls) == 2, calls
        assert calls[0][1]["thinking"] == {"type": "disabled"}, calls[0][1]
        assert calls[1][1]["reasoning_effort"] == "low" and "thinking" not in calls[1][1], calls[1][1]
        assert calls[0][2]["Authorization"] == "Bearer k1", calls[0][2]
        assert any(k == "ok" and b == "http://a.example" for k, b in notes), notes
        assert S._always_think_recent("http://a.example", "m-a"), "1210 应被记住"

        # ② 记住始终思考后：首个请求就带 reasoning_effort=low（不再先试关思考）
        calls.clear()
        seq.append(_Resp(200, {"choices": [{"message": {"content": '{"verdict":"trusted"}'}}]}))
        out2 = S._link_cloud_chat("正文2", "系统提示", timeout=5)
        assert out2 == '{"verdict":"trusted"}', out2
        assert len(calls) == 1 and calls[0][1].get("reasoning_effort") == "low", calls

        # ③ 首个端点网络异常 → 换池里下一家
        calls.clear(); notes.clear()

        def post2(url, json=None, headers=None, timeout=None):
            calls.append(url)
            if "a.example" in url:
                raise ConnectionError("boom")
            return _Resp(200, {"choices": [{"message": {"content": '{"risk":"high"}'}}]})

        S.requests.post = post2
        out3 = S._link_cloud_chat("正文3", "系统提示", timeout=5)
        assert out3 == '{"risk":"high"}', out3
        assert len(calls) == 2 and "b.example" in calls[1], calls
        assert ("ok", "http://b.example") in notes, notes
        print("  ok _link_cloud_chat：dict 池 / 关思考 / 1210 低思考 / 去思考前缀 / 故障切换")
    finally:
        S._cfg, V.call_order = old_cfg, old_order
        S.requests.post = old_post
        V.note_success, V.note_failure = old_ns, old_nf
        V._DOWN.clear(); V._DOWN.update(old_down)
        S._ALWAYS_THINK.clear(); S._ALWAYS_THINK.update(old_think)
    print("全部通过")


if __name__ == "__main__":
    main()
