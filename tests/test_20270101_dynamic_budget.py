# -*- coding: utf-8 -*-
"""2027-01-01：喂模型的字数/证据预算动态化 + 抓正文并行 + 查真假惰性两遍。

用户三问：
1) 「最大字数 1200 写死」→ local_model.max_chars=0 变自动：按模型剩余上下文
   （llama-server /props 的 n_ctx）动态算，手动档也不会超过剩余上下文。
2) 查真假判定证据预算 1900 写死（ctx=4096 时代口粮）→ _fact_evidence_budget 动态：
   本地按 ctx-2500 夹在 [1900, 6000]，云端按质量上限 6000。
3) 抓正文预算 3→5 还是治标 → 不再按条数限：抓是本地 HTTP 不烧 token，全部证据都抓；
   并行且按机器压力自动降档（CPU>85%/内存<1.5G → 顺序，>60%/<3G → 2 路）；
   判定侧惰性两遍——第一遍只喂标题+摘要，判「真/半真半假」才补喂正文重判。
   锚定闸「已读正文」改按「实际投喂进 prompt 的正文」算（抓到没喂=没读）。
"""
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S
import sc_local as SL

CLAIM = "某教授在某论坛发表了某言论"


# ---------------------------------------------------- 工具

def _with_cfg(caller):
    old = S._cfg
    S._cfg = {"search": {"caller": caller}}
    return old


def _ev(n=3, body_len=1000, body_ids=(1, 2, 3)):
    out = []
    for i in range(1, n + 1):
        out.append({"id": i, "goal": CLAIM, "title": f"报道{i}", "snippet": "摘要",
                    "url": f"https://news.example/{i}.html", "date_hint": "",
                    "body": ("实况细节。" * 300) if i in body_ids else "",
                    "mode": "API 搜索", "via_name": "Keenable"})
    return out


def _model_out():
    return {"verdict": "真", "supported_parts": [CLAIM], "unsupported_parts": [],
            "reason": "多家媒体均报道",
            "supported_links": ["1", "3"], "unsupported_links": [],
            "credibility": {"source_type": "权威媒体首发", "first_hand": True,
                            "read_full": True},
            "link_matches": [{"id": "1", "match": "支持", "level": "高", "scope": "核心",
                              "part": CLAIM}]}


def _judge(model_out, evidence, with_bodies):
    cap = {}
    old_fm, old_bg = S._fact_model, S._fact_evidence_budget
    S._fact_evidence_budget = lambda: 6000  # 固定宽预算，测试不依赖 ctx 探测

    def fake_fm(prompt, system, max_tokens=420, timeout=20.0):
        cap["prompt"] = prompt
        return dict(model_out), "cloud"

    S._fact_model = fake_fm
    try:
        jd = S._fact_judge_with(CLAIM, evidence, [CLAIM], splittable=False,
                                claim_type="言论", with_bodies=with_bodies)
    finally:
        S._fact_model, S._fact_evidence_budget = old_fm, old_bg
    return jd, cap["prompt"]


# ---------------------------------------------------- ctx 探测

def test_ctx_tokens_probe_and_cache():
    old_st, old_ur = SL.status_cached, urllib.request.urlopen

    def fake_st(probe=False, cfg=None, auto=False):
        return {"ok": True, "base": "http://127.0.0.1:1234"}

    class _R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return b'{"default_generation_settings": {"n_ctx": 14336}}'

    seq = {"n": 0}

    def fake_ur(url, timeout=1.0):
        seq["n"] += 1
        return _R()

    SL.status_cached = fake_st
    urllib.request.urlopen = fake_ur
    SL._CTX_CACHE.update({"at": 0.0, "base": "", "n": None})
    try:
        assert SL.ctx_tokens() == 14336, SL.ctx_tokens()
        assert seq["n"] == 1
        SL._CTX_CACHE["n"] = 9999  # 缓存期内不再探测
        assert SL.ctx_tokens() == 9999 and seq["n"] == 1
    finally:
        SL.status_cached = old_st
        urllib.request.urlopen = old_ur
        SL._CTX_CACHE.update({"at": 0.0, "base": "", "n": None})
    print("[OK] /props 探测 n_ctx 生效且 60s 缓存不再重复探测")


def test_ctx_tokens_fail_returns_none():
    old_st, old_ur = SL.status_cached, urllib.request.urlopen

    def fake_st(probe=False, cfg=None, auto=False):
        return {"ok": True, "base": "http://127.0.0.1:9"}

    def boom(url, timeout=1.0):
        raise OSError("refused")

    SL.status_cached = fake_st
    urllib.request.urlopen = boom
    try:
        assert SL.ctx_tokens() is None, SL.ctx_tokens()
    finally:
        SL.status_cached = old_st
        urllib.request.urlopen = old_ur
        SL._CTX_CACHE.update({"at": 0.0, "base": "", "n": None})
    print("[OK] 探测失败返回 None（调用方退保守值），不抛异常")


# ---------------------------------------------------- 正文/OCR 字数预算

def test_text_budget_auto_and_manual():
    old = SL.ctx_tokens
    try:
        # 自动档：ctx 14336 → min(4000, 14336-2600)
        SL.ctx_tokens = lambda cfg=None, st=None: 14336
        got = SL.text_budget_chars(cfg={"local_model": {"max_chars": 0}})
        assert got == 4000, got
        # 自动档 + 小 ctx：4096-2600=1496
        SL.ctx_tokens = lambda cfg=None, st=None: 4096
        assert SL.text_budget_chars(cfg={"local_model": {"max_chars": 0}}) == 1496
        # 手动档填太大也被夹住（不超剩余上下文）
        assert SL.text_budget_chars(cfg={"local_model": {"max_chars": 8000}}) == 1496
        # 手动档正常值照旧
        SL.ctx_tokens = lambda cfg=None, st=None: 14336
        assert SL.text_budget_chars(cfg={"local_model": {"max_chars": 900}}) == 900
        # 探测不到 + 自动档 → 老默认 1200
        SL.ctx_tokens = lambda cfg=None, st=None: None
        assert SL.text_budget_chars(cfg={"local_model": {"max_chars": 0}}) == 1200
        # 探测不到 + 手动档 → 手动值
        assert SL.text_budget_chars(cfg={"local_model": {"max_chars": 1100}}) == 1100
    finally:
        SL.ctx_tokens = old
    print("[OK] max_chars 0=自动按剩余上下文、手动档不超上下文、探测不到退 1200")


# ---------------------------------------------------- 查真假证据预算

def test_fact_evidence_budget():
    old_cfg, old_ctx = _with_cfg("cloud"), SL.ctx_tokens
    try:
        assert S._fact_evidence_budget() == 6000  # 云端：质量上限
        old = _with_cfg("local")
        try:
            SL.ctx_tokens = lambda cfg=None: 14336
            assert S._fact_evidence_budget() == min(6000, 14336 - 2500)  # 6000
            SL.ctx_tokens = lambda cfg=None: 8000
            assert S._fact_evidence_budget() == 5500, S._fact_evidence_budget()
            SL.ctx_tokens = lambda cfg=None: None
            assert S._fact_evidence_budget() == 1900  # 本地探测不到 → 老口粮
        finally:
            S._cfg = old_cfg
    finally:
        S._cfg = old_cfg
        SL.ctx_tokens = old_ctx
    print("[OK] 证据预算动态：本地 ctx-2500 夹 [1900,6000]、云端 6000、探测不到 1900")


# ---------------------------------------------------- 惰性两遍：喂/不喂正文

def test_judge_without_bodies_flag():
    jd, prompt = _judge(_model_out(), _ev(), with_bodies=False)
    assert "正文节选" not in prompt and "本遍只喂标题与摘要" in prompt, prompt[:200]
    assert jd["fed_body_ids"] == [] and len(jd["fed_ids"]) == 3, jd
    print("[OK] with_bodies=False：prompt 只有标题+摘要，fed_body_ids 为空")


def test_judge_with_bodies_clamped():
    jd, prompt = _judge(_model_out(), _ev(), with_bodies=True)
    assert "正文节选" in prompt and "本遍只喂标题与摘要" not in prompt
    assert sorted(jd["fed_body_ids"]) == ["1", "2", "3"], jd
    # 每条正文 ≤ 分摊上限（3 条证据、预算 6000 → 上限 800）
    import re as _re
    for seg in _re.findall(r"正文节选：(.{0,900})", prompt):
        assert len(seg) <= 800, len(seg)
    print("[OK] with_bodies=True：正文按分摊上限投喂（≤800 字/条）")


def test_anchor_gate_uses_fed_not_fetched():
    # 正文抓到了（body_ids=(1,)）但本遍没喂（with_bodies=False）→ 判「真」必须降存疑：
    # 「已读正文」按投喂算，模型没看过就不能当已读（D-020 口径在惰性两遍下不放松）。
    jd, _ = _judge(_model_out(), _ev(body_ids=(1,)), with_bodies=False)
    assert jd["verdict"] == "存疑", jd
    assert any("支持链接都没读到正文" in x for x in jd["unsupported_parts"]), jd
    print("[OK] 抓到但没喂=没读：锚定闸照样拦（惰性第一遍判真必降级）")

    # 同一份证据喂了正文 → 判「真」保留
    jd2, _ = _judge(_model_out(), _ev(body_ids=(1,)), with_bodies=True)
    assert jd2["verdict"] == "真", jd2
    print("[OK] 喂了正文 → 判「真」保留（惰性第二遍的口径）")


# ---------------------------------------------------- 抓正文：全部抓 + 压力降档

def test_fetch_bodies_parallel_all():
    old_fb, old_wk = S._fact_fetch_body, S._fact_fetch_workers
    S._fact_fetch_workers = lambda: 4
    calls = []

    def fake_fb(url, timeout=5.0, max_chars=1200):
        calls.append(url)
        return f"正文-{url}"

    S._fact_fetch_body = fake_fb
    ev = _ev(body_ids=())  # 全部没有正文 → 全都该被抓
    try:
        S._fact_fetch_bodies_parallel(ev)
        assert all(str(it["body"]) for it in ev), ev
        assert len(calls) == 3, calls  # 全部证据都抓，不再限 5 条
    finally:
        S._fact_fetch_body, S._fact_fetch_workers = old_fb, old_wk
    print("[OK] 全部证据都抓正文（不再按条数限预算）")


def test_fetch_bodies_degrades_and_skips_filled():
    old_fb, old_wk = S._fact_fetch_body, S._fact_fetch_workers
    S._fact_fetch_workers = lambda: 1  # 机器忙 → 顺序
    calls = []

    def fake_fb(url, timeout=5.0, max_chars=1200):
        calls.append(url)
        return ""

    S._fact_fetch_body = fake_fb
    ev = _ev(body_ids=())
    ev[0]["body"] = "已有正文"  # 已有正文的不再抓
    try:
        S._fact_fetch_bodies_parallel(ev)
        assert ev[0]["body"] == "已有正文", ev[0]
        assert len(calls) == 2, calls  # 只抓缺正文的
    finally:
        S._fact_fetch_body, S._fact_fetch_workers = old_fb, old_wk
    print("[OK] 已有正文的不重抓；并发数 1（机器忙）走顺序路径照样全部补齐")


def test_fetch_workers_range():
    w = S._fact_fetch_workers()
    assert w in (1, 2, 4), w
    print(f"[OK] _fact_fetch_workers 按整机压力落在 1/2/4（本机此刻={w}）")


if __name__ == "__main__":
    test_ctx_tokens_probe_and_cache()
    test_ctx_tokens_fail_returns_none()
    test_text_budget_auto_and_manual()
    test_fact_evidence_budget()
    test_judge_without_bodies_flag()
    test_judge_with_bodies_clamped()
    test_anchor_gate_uses_fed_not_fetched()
    test_fetch_bodies_parallel_all()
    test_fetch_bodies_degrades_and_skips_filled()
    test_fetch_workers_range()
    print("PASS 10 项")
