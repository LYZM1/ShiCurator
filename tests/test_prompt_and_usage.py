# -*- coding: utf-8 -*-
"""2026-12-20 第 9/10 条：提示词区分随手拍/专门构图（别太长）+ 云端有效输出字数统计。

- build_system_prompt 含「随手拍和专门构图分开看」，带图提示词长度克制
- 始终思考模型（1210）记住后直接走「低思考」，不再只剩默认档把 token 全烧在思考上
- 解析失败只记 token、不计输出字数；解析成功才记 completion_chars
"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import shicurator as S


def test_prompts():
    old = S._cfg
    try:
        S._cfg = sc_config.normalize(sc_config.defaults())
        p_img = S.build_system_prompt("测试群", has_images=True)
        p_txt = S.build_system_prompt("测试群", has_images=False)
        assert "随手拍和专门构图分开看" in p_img
        assert "随手拍" in p_txt and "专门构图" in p_txt
        # 2026-12-30 第三轮：画面高分享点按整体版五段完整写入后放宽（与 test_20261224_fixes 同步 6900 上限）
        assert len(p_img) < 6900, len(p_img)
        assert len(p_txt) < 3500, len(p_txt)
        assert "随手拍" in S.CATEGORY_HELP["日常"] and "专门构图" in S.CATEGORY_HELP["日常"]
        assert "随手拍" in S.CATEGORY_RULES["日常"] and "专门构图" in S.CATEGORY_RULES["日常"]
        assert "专门摆拍" in S.CATEGORY_RULES["三次元图"]
        # 两档口径都在，且没有把提示词写爆
        assert "按梗和看点打分" in p_img and "≤4" in p_img
    finally:
        S._cfg = old
    print("  ok 提示词区分随手拍/专门构图，带图 %d 字、纯文 %d 字" % (len(p_img), len(p_txt)))


def test_strip_think_and_flags():
    assert S._strip_think("  <think>先想一堆</think>\n{\"a\":1} ") == '{"a":1}'
    assert S._strip_think("前文" + "<" + "/think>" + '{"a":2}') == '{"a":2}'
    assert S._strip_think("<THINKING>xx</THINKING>{\"a\":3}") == '{"a":3}'
    assert S._strip_think('{"a":4}') == '{"a":4}'
    assert S._strip_think("") == ""
    assert S._is_think_disabled_reject(400, '{"error":{"code":"1210","message":"该模型始终思考"}}')
    assert S._is_think_disabled_reject(400, "不支持关闭思考")
    assert not S._is_think_disabled_reject(200, "始终思考")
    assert not S._is_think_disabled_reject(400, "other error")
    print("  ok _strip_think + 1210 判定")


class _Resp:
    def __init__(self, status=200, data=None, text=""):
        self.status_code = status
        self._data = data or {}
        self.text = text or json.dumps(self._data, ensure_ascii=False)

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def _setup(tmp):
    cfg = sc_config.normalize(sc_config.defaults())
    cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                "log_file": os.path.join(tmp, "t.log")})
    (cfg.setdefault("offpeak", {}))["enabled"] = False  # 峰谷关着：llm_score 不做峰段跳过
    os.makedirs(cfg["image_dir"], exist_ok=True)
    S._cfg = cfg
    S.init_db()
    return cfg


def test_llm_score_usage_and_always_think():
    old_cfg = S._cfg
    old_post, old_sleep = S.requests.post, S.time.sleep
    old_order, old_models = S.sc_vlmapi.call_order, S.sc_vlmapi.resolve_models
    old_think = dict(S._ALWAYS_THINK)
    old_down = dict(S.sc_vlmapi._DOWN)
    payloads, replies = [], []

    def fake_post(url, headers=None, json=None, timeout=None):
        payloads.append(json)
        return replies.pop(0) if replies else _Resp(200)

    with tempfile.TemporaryDirectory() as tmp:
        _setup(tmp)
        api = [{"name": "桩", "base": "http://stub", "key": "sk-x", "model": ""}]
        S.sc_vlmapi.call_order = lambda cfg=None: api
        S.sc_vlmapi.resolve_models = lambda a, o, vision=False: ["m-stub"]
        S.requests.post = fake_post
        S.time.sleep = lambda *a, **k: None
        try:
            S._ALWAYS_THINK.clear()
            # ---- ① 已记住是「始终思考」模型：首发就直接低思考，不再走关思考 ----
            S._ALWAYS_THINK[("http://stub", "m-stub")] = time.time()
            clean = ('{"category":"日常","score":6,"reason":"有点意思",'
                     '"roast":"笑死","worth":true}')
            replies.append(_Resp(200, {"choices": [{"message": {
                "content": "<think>先长篇思考一段，不算输出。</think>\n" + clean}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 321}}))
            payloads.clear()
            out = S.llm_score("测试内容：一个有点好笑的日常")
            assert out.get("score") == 6 and out.get("category") == "日常", out
            assert len(payloads) == 1, payloads
            p = payloads[0]
            assert p.get("reasoning_effort") == "low" and "thinking" not in p, p
            assert p.get("max_tokens") == 900, p
            with S.db() as conn:
                r = conn.execute("SELECT completion_tokens,completion_chars FROM api_logs "
                                 "ORDER BY id DESC LIMIT 1").fetchone()
            assert r["completion_tokens"] == 321 and r["completion_chars"] == len(clean), (dict(r), len(clean))

            # ---- ② 解析失败（content 空 / 截断）：token 照记，输出字数记 0 ----
            S._ALWAYS_THINK.clear()
            replies.extend([
                _Resp(200, {"choices": [{"message": {"content": ""}}],
                            "usage": {"prompt_tokens": 90, "completion_tokens": 500}}),
                _Resp(200, {"choices": [{"message": {"content": "{\"category\":\"日"}}],
                            "usage": {"prompt_tokens": 90, "completion_tokens": 500}}),
            ])
            with S.db() as conn:
                before = conn.execute("SELECT count(*) FROM api_logs").fetchone()[0]
            out2 = S.llm_score("测试内容：模型把 token 全吃光")
            assert "启发式" in str(out2.get("reason")), out2
            with S.db() as conn:
                rows = conn.execute("SELECT completion_tokens,completion_chars FROM api_logs "
                                    "ORDER BY id DESC LIMIT 2").fetchall()
            assert len(rows) == 2 and all(r["completion_tokens"] == 500 and r["completion_chars"] == 0
                                          for r in rows), [dict(r) for r in rows]
            assert len(payloads) >= 2, "两个变体都该试过"

            # ---- ③ 1210 拒绝 → 自动改低思考重试并记住 1 小时 ----
            S._ALWAYS_THINK.clear()
            payloads.clear()
            replies.extend([
                _Resp(400, {"error": {"code": "1210", "message": "该模型始终思考，不支持关闭思考"}},
                      text='{"error":{"code":"1210","message":"该模型始终思考，不支持关闭思考"}}'),
                _Resp(200, {"choices": [{"message": {"content": clean}}],
                            "usage": {"prompt_tokens": 80, "completion_tokens": 200}}),
            ])
            out3 = S.llm_score("测试内容：1210 重试")
            assert out3.get("score") == 6, out3
            assert len(payloads) == 2, payloads
            assert payloads[1].get("reasoning_effort") == "low", payloads[1]
            assert S._always_think_recent("http://stub", "m-stub")
            # 记住之后下一次只打一次低思考
            payloads.clear()
            replies.append(_Resp(200, {"choices": [{"message": {"content": clean}}],
                                       "usage": {"prompt_tokens": 80, "completion_tokens": 200}}))
            S.llm_score("测试内容：下次直接低思考")
            assert len(payloads) == 1 and payloads[0].get("reasoning_effort") == "low", payloads
            # 记录一下从今天 0 的确认：③ 的解析成功应该有输出字数
            with S.db() as conn:
                r = conn.execute("SELECT completion_chars FROM api_logs ORDER BY id DESC LIMIT 1").fetchone()
            assert r["completion_chars"] == len(clean), r["completion_chars"]
            print("  ok 始终思考模型走低思考 + 解析失败只记 token 不计字数 + 成功后有效字数")
        finally:
            S._ALWAYS_THINK.clear(); S._ALWAYS_THINK.update(old_think)
            S.sc_vlmapi._DOWN.clear(); S.sc_vlmapi._DOWN.update(old_down)
            S.sc_vlmapi.call_order, S.sc_vlmapi.resolve_models = old_order, old_models
            S.requests.post, S.time.sleep = old_post, old_sleep
            S._cfg = old_cfg


def main():
    test_prompts()
    test_strip_think_and_flags()
    test_llm_score_usage_and_always_think()
    print("全部通过")


if __name__ == "__main__":
    main()
