# -*- coding: utf-8 -*-
"""2027-01-01 第二批三项回归（D-028）：
  1) sc_linkfetch 编码探测：HTTP 头没写 charset 时不再用 requests 默认 latin-1，
     GBK 页面不再乱码；meta charset / 候选编码逐个严格解码择优；
  2) 谷时补判队列：峰段 defer 的查真假未核验带 peak_defer 标记并入队，
     同一条去重、判出正式结论后补发引用回复、已有结论不出队重发；
  3) 面板停止强制兜底（I-018）静态口径 + 概览区折叠 DOM/CSS/JS 存在性。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S
import sc_linkfetch as LF

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_decode_html_bytes():
    # GBK 页面 + HTTP 头没写 charset（requests 会默认 latin-1 → 乱码的旧案）
    gbk_text = "<html><head><title>财富</title></head><body>财经新闻正文：明日大盘走势分析</body></html>"
    raw = gbk_text.encode("gbk")
    text, cs = LF._decode_html_bytes(raw, "")
    assert "财经新闻正文" in text and "明日大盘走势" in text, text
    assert cs in ("gbk", "gb18030"), cs

    # meta charset=gb2312 且无 HTTP 头声明 → 归一化成 gbk 命中
    meta_html = '<html><head><meta charset="gb2312"></head><body>中文内容没问题</body></html>'
    text2, cs2 = LF._decode_html_bytes(meta_html.encode("gbk"), "")
    assert "中文内容没问题" in text2, text2

    # latin-1 伪声明必须被忽略（用 latin-1 解 GBK 必乱码且永不解码失败）
    text3, cs3 = LF._decode_html_bytes(raw, "iso-8859-1")
    assert "财经新闻正文" in text3, (text3, cs3)

    # utf-8 页面照常
    utf_html = "<html><body>统一编码：直接成功</body></html>"
    text4, cs4 = LF._decode_html_bytes(utf_html.encode("utf-8"), "utf-8")
    assert "统一编码" in text4 and cs4 == "utf-8", (text4, cs4)

    # 全候选都失败的字节流：按替换字符最少的那档宽松解码，不抛异常
    bad = b"\xff\xfe<\xa8"
    text5, _ = LF._decode_html_bytes(bad, "")
    assert isinstance(text5, str) and "\x00" not in text5
    print("[1] 网页编码探测：GBK/GB2312/meta/latin-1 伪声明/utf-8/坏流 全口径 OK")


def _cfg():
    return {"fact_check": {"enabled": True}, "search": {"caller": "cloud", "mode": "hybrid"},
            "offpeak": {"enabled": False}, "local_model": {"decide": "auto"},
            "vlm_api": {"enabled": True, "items": ["x | http://127.0.0.1:9/v1 | m | sk-test"]}}


def test_fact_peak_defer_queue():
    # ① unavailable 的落库结构带 peak_defer + checked_at（之前 unavailable 漏 checked_at）
    fgv = {"verdict": "unavailable", "why": "已检索到 3 条参考网页，但判定模型不可用",
           "peak_defer": True, "claim": "某人发布了新规", "mode": "", "via_name": "",
           "links": [], "content_links": []}
    ent = S._fact_entry_from_gate(fgv)
    assert ent.get("verdict") == "未核验" and ent.get("peak_defer") is True, ent
    assert ent.get("checked_at"), "unavailable 也必须带 checked_at，否则 300s 缓存短路失效"
    row_info = S._fact_row_info({"extra": __import__("json").dumps({"fact": ent}, ensure_ascii=False)})
    assert row_info.get("peak_defer") is True, row_info
    # 非 peak 的未核验不带标记
    ent2 = S._fact_entry_from_gate({"verdict": "unavailable", "why": "免费搜索与搜索 API 均未找到结果",
                                    "peak_defer": False, "claim": "", "mode": "", "via_name": "",
                                    "links": [], "content_links": []})
    assert ent2.get("peak_defer") is False, ent2

    # ② 入队去重：同一条 (cid, gid) 只排一次；缺 source_mid 不入队
    old_q = dict(S._FACT_RETRY_Q)
    old_cfg = S._cfg
    try:
        S._cfg = _cfg()
        S._fact_retry_enqueue(501, 777, 9001, why="峰段")
        S._fact_retry_enqueue(501, 777, 9001, why="峰段")  # 重复不入队
        assert len(S._FACT_RETRY_Q) == 1 and "501:777" in S._FACT_RETRY_Q
        before = len(S._FACT_RETRY_Q)
        S._fact_retry_enqueue(502, 777, 0)  # 缺 source_mid 不入队
        assert len(S._FACT_RETRY_Q) == before

        # ③ 队列上限丢最老
        S._FACT_RETRY_MAX = 3
        for i in range(5):
            S._fact_retry_enqueue(600 + i, 777, 8000 + i)
        assert len(S._FACT_RETRY_Q) <= 3
        assert "600:777" not in S._FACT_RETRY_Q and "604:777" in S._FACT_RETRY_Q
        S._FACT_RETRY_MAX = 60

        # ④ 已有正式结论 → 出队不重发（回复去重）
        key = "501:777"
        ent_real = {"verdict": "存疑", "basis": "现有证据不足以判断", "links": [],
                    "claim": "某人发布了新规", "mode": "免费搜索", "via": "", "silent": False}
        # 先清掉 ④ 用不到的旧项，只留目标
        S._FACT_RETRY_Q.clear()
        S._fact_retry_enqueue(501, 777, 9001)
        row = {"id": 501, "category": "见闻", "tags": "见闻", "ocr_text": "", "reason": "",
               "content_text": "某人发布了新规",
               "extra": __import__("json").dumps({"fact": ent_real}, ensure_ascii=False)}
        old_db, old_gate, old_apply = S.db, S._fact_gate_run, S._fact_apply_gate
        try:
            import contextlib as _ctx

            @_ctx.contextmanager
            def fake_db():
                class FakeConn:
                    def execute(self, sql, args=()):
                        class R:
                            def fetchone(self):
                                return row
                        return R()
                    def __enter__(self):
                        return self
                    def __exit__(self, *a):
                        return False
                yield FakeConn()
            S.db = fake_db
            S._fact_gate_run = lambda r, force=False: (_ for _ in ()).throw(
                AssertionError("已有正式结论时不应再调判定"))
            S._fact_retry_process(key, S._FACT_RETRY_Q[key])
            assert key not in S._FACT_RETRY_Q, "已有正式结论的项应出队"
        finally:
            S.db, S._fact_gate_run, S._fact_apply_gate = old_db, old_gate, old_apply

        # ⑤ 判出正式结论 → 落库并补发引用（_quote_fact_to_target 成功 → 出队）
        S._FACT_RETRY_Q.clear()
        S._fact_retry_enqueue(503, 777, 9003)
        fgv_ok = {"verdict": "真", "basis": "权威媒体报道了该事件", "reason": "官方通报",
                  "claim": "某人发布了新规", "core_event": "某人发布了新规",
                  "splittable": False, "split_note": "", "claim_type": "政策",
                  "key_entities": [], "query_goals": [], "queries": [], "per_goal": {},
                  "links": ["https://example.com/a"], "results": 1,
                  "mode": "API 搜索", "via_name": "博查", "silent": False,
                  "supported_parts": ["官方通报"], "unsupported_parts": [],
                  "supported_links": ["https://example.com/a"], "unsupported_links": [],
                  "credibility": {"first_hand": True}, "content_links": [],
                  "peak_defer": False}
        quotes = []
        try:
            import contextlib as _ctx2

            row2 = {"id": 503, "category": "见闻", "tags": "见闻", "ocr_text": "", "reason": "",
                    "content_text": "某人发布了新规", "extra": "{}"}

            @_ctx2.contextmanager
            def fake_db2():
                class FakeConn:
                    def execute(self, sql, args=()):
                        class R:
                            def fetchone(self):
                                return row2
                        return R()
                    def __enter__(self):
                        return self
                    def __exit__(self, *a):
                        return False
                yield FakeConn()
            S.db = fake_db2
            S._fact_gate_run = lambda r, force=False: fgv_ok
            applied = {}
            S._fact_apply_gate = lambda r, g, tag="": applied.setdefault("tag", tag) or r
            S._quote_fact_to_target = lambda r, label, mid, in_card=False: quotes.append((label, mid)) or True
            S._fact_retry_process("503:777", S._FACT_RETRY_Q["503:777"])
            assert "503:777" not in S._FACT_RETRY_Q, "补发成功后应出队"
            assert quotes and quotes[0] == ("group:777", 9003), quotes
            assert applied.get("tag") == "谷时补判·", applied
        finally:
            S.db = old_db
            S._fact_gate_run = old_gate
            S._fact_apply_gate = old_apply
    finally:
        S._FACT_RETRY_Q.clear()
        S._FACT_RETRY_Q.update(old_q)
        S._cfg = old_cfg
    print("[2] 谷时补判队列：peak_defer 标记/入队去重/上限丢最老/已有结论出队/补发出队 OK")


def test_stop_enforcer_and_fold_ui():
    # ① I-018：停止强制兜底挂接 + 正常收尾撤销
    src = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
    assert "_stop_enforcer" in src and "def _stop_enforcer" in src
    assert "_EXIT_ENFORCER_ARMED" in src and "_EXIT_DONE.set()" in src
    assert "os._exit(1)" in src and "sys._current_frames" in src
    assert "_fact_retry_loop" in src, "谷时补判守护线程应随主进程启动"

    # ② 概览折叠：DOM / CSS / JS 三处齐备
    html = open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
    assert 'class="ov" id="ov"' in html and 'id="ov-fold"' in html
    assert "ov-body" in html and "ov-inner" in html
    assert 'id="kpis"' in html and 'id="hist"' in html  # 概览区整体仍在
    css = open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8").read()
    assert ".ov.collapsed .ov-body" in css and "rotateX(180deg)" in css
    assert ".ov-quiet .ov-fold" in css and "prefers-reduced-motion" in css
    js = open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read()
    assert 'getElementById("ov-fold")' in js and "ov-collapsed" in js
    assert "ov-quiet" in js and "ov-noanim" in js
    print("[3] 停止强制兜底挂接 + 概览折叠三件套 OK")


if __name__ == "__main__":
    test_decode_html_bytes()
    test_fact_peak_defer_queue()
    test_stop_enforcer_and_fold_ui()
    print("ALL OK")
