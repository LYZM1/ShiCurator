# -*- coding: utf-8 -*-
"""2026-12-20 收尾：
  [1] /恢复（_resume_business）后立刻后台补采——不然只接得到今后的 WS 事件，
      暂停/急停那段时间源群的消息永远漏掉（用户现象：不搬史了、像不监听群聊）。
  [2] 本地裁判回退文案：失败的是谁就写谁，回退成功且同名不再出现「X 太慢或报错，已改用 X」。
"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_local
import shicurator as S


def _wait(cond, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.01)
    return False


def case_resume_backfill():
    old_paused, old_stop, old_ob = S._PAUSED, S._STOP, S.OB
    old_flag, old_bf = S._PAUSE_FLAG, S.backfill_sources
    calls = []
    with tempfile.TemporaryDirectory() as tmp:
        try:
            S._PAUSE_FLAG = os.path.join(tmp, "emergency_stop.flag")
            with open(S._PAUSE_FLAG, "w", encoding="utf-8") as f:
                f.write("test")
            S._PAUSED.set()
            S._STOP.clear()
            S.OB = object()
            S.backfill_sources = lambda reason="": calls.append(reason)
            S._resume_business()
            assert not S._PAUSED.is_set(), "恢复后 _PAUSED 应清除"
            assert not os.path.exists(S._PAUSE_FLAG), "恢复后急停标记应删除"
            assert _wait(lambda: len(calls) == 1), f"恢复后没启动补采：{calls}"
            assert calls == ["恢复"], calls
            print("  ok /恢复 后清急停标记 + 后台补采（reason=恢复）")
            # 没处于暂停时再调一次不应重复补采
            S._resume_business()
            time.sleep(0.05)
            assert calls == ["恢复"], f"非暂停状态不应重复补采：{calls}"
            print("  ok 非暂停状态 /恢复 不重复补采")
        finally:
            S._PAUSED, S._STOP, S.OB = old_paused, old_stop, old_ob
            S._PAUSE_FLAG, S.backfill_sources = old_flag, old_bf
            S._PAUSED.clear()


def case_engine_wording():
    old_detect, old_cands, old_chat = sc_local.detect, sc_local._judge_candidates, sc_local._chat_raw
    old_rt = dict(sc_local._RUNTIME_JUDGE)
    cfg = {"local_model": {"enabled": True, "model": "A", "base": "http://127.0.0.1:9999"},
           "categories": {"搞笑": {"enabled": True}}}
    seen = []

    def fake_chat(prompt, lm, system="", **kw):
        seen.append(lm.get("model"))
        if lm.get("model") == "A" and len(seen) == 1:
            raise TimeoutError("slow A")
        return '{"score":6,"why":"有梗","category":"搞笑"}'

    try:
        sc_local._RUNTIME_JUDGE.clear()
        sc_local._CACHE.clear()
        sc_local.detect = lambda cfg=None, **kw: {"ok": True, "base": "http://127.0.0.1:9999"}
        sc_local._judge_candidates = lambda st, want, base="": ["A", "B"]
        sc_local._chat_raw = fake_chat
        out = sc_local.judge("测试正文甲乙丙丁", "", [], "搞笑", cfg)
        assert out["engine"] == "local:B", out["engine"]
        note = out.get("engine_note") or ""
        assert "A 太慢或报错，已改用 B" in note, note
        print("  ok 切换成功：engine 保持干净 local:B，说明单独放 engine_note（写明失败的是 A）")
        # 同名重试：候选都是 A（第一次超时，第二次成功）→ 不写「已改用 A」
        sc_local._RUNTIME_JUDGE.clear()
        sc_local._CACHE.clear()
        seen.clear()
        sc_local._judge_candidates = lambda st, want, base="": ["A", "A"]
        out = sc_local.judge("测试正文戊己庚辛壬", "", [], "搞笑", cfg)
        assert out["engine"] == "local:A", out["engine"]
        assert "已改用" not in (out["engine"] or "") + (out.get("engine_note") or ""), out
        print("  ok 同名重试成功：不再出现「已改用自己」，engine 字段也不再带长说明")
    finally:
        sc_local.detect, sc_local._judge_candidates, sc_local._chat_raw = old_detect, old_cands, old_chat
        sc_local._RUNTIME_JUDGE.clear()
        sc_local._RUNTIME_JUDGE.update(old_rt)


def main():
    case_resume_backfill()
    case_engine_wording()
    print("全部通过")


if __name__ == "__main__":
    main()
