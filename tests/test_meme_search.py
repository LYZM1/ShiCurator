# -*- coding: utf-8 -*-
"""2026-12-20：梗图识别旁路（本地描述 → 免费搜索 → 再判）。

覆盖：
  [1] build_query：从描述/短配文抽 2–4 个实词，清掉编号与壳词，空内容返回空串
  [2] filter_hits：过滤字典类噪声 + 不含搜索词的无关结果
  [3] format_ref：拼成「[梗图检索]」参考段落，截断，空结果返回空串
  [4] lookup：有结果 ok=True；无结果/异常 ok=False 且不抛异常；注入 search_fn 可测
  [5] 默认只走免费链（逐引擎试、不带付费 apis）；显式 use_api=True 才走付费 API
  [6] sc_local.judge：meme_ref 拼进提示词，且进缓存键让搜没搜过不串结果
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_linkfetch
import sc_local as L
import sc_meme as M


def main():
    # [1] build_query
    q = M.build_query("1. 画面主体为一个奥特曼可动人偶（疑似迪迦或复合型），摆出双手叉腰姿势，"
                      "前方有透明塑料材质的“光线”特效件从胸口射出。2. 图中文字：警告", "", "")
    assert ("奥特曼" in q or "迪迦" in q) and "是什么梗" not in q, q
    q2 = M.build_query("画面是一名动漫角色", caption="我的首相这么可爱", ocr_text="伏见司")
    assert q2.startswith("我的首相这么可爱"), q2
    assert M.build_query("", "", "") == ""
    assert M.build_query("图片 画面 主体 人物 特写", "", "") == ""

    # [2] filter_hits
    hits = [
        {"title": "我（汉语汉字）_百度百科", "snippet": "我、吾都是第一人称代词"},        # 字典噪声
        {"title": "欢迎来到 Minecraft 官方网站", "snippet": "我的世界"},                  # 不含搜索词
        {"title": "迪迦奥特曼人偶 - 爱奇艺", "snippet": "迪迦奥特曼可动人偶展示"},
    ]
    fh = M.filter_hits("迪迦 奥特曼 人偶", hits)
    assert len(fh) == 1 and "迪迦" in fh[0]["title"], fh

    # [3] format_ref
    ref = M.format_ref("迪迦 奥特曼 人偶", fh)
    assert ref.startswith("[梗图检索]") and "1. 迪迦奥特曼人偶" in ref, ref
    assert len(ref) <= 480
    assert M.format_ref("x", []) == ""

    # [4] lookup：正常 / 无结果 / 异常 / 空描述
    good = [{"title": "迪迦奥特曼人偶 - 爱奇艺", "snippet": "迪迦奥特曼可动人偶展示"}]
    r = M.lookup("画面主体是一个奥特曼人偶，疑似迪迦", caption="", ocr_text="",
                 search_fn=lambda qq: good)
    assert r["ok"] and r["text"].startswith("[梗图检索]") and "迪迦" in r["query"], r
    r0 = M.lookup("一只戴墨镜的柴犬坐在键盘前", search_fn=lambda qq: [])
    assert not r0["ok"] and "无有效结果" in r0["why"] and r0["text"] == "", r0
    # 只有无关结果 → 过滤后算无结果
    r0b = M.lookup("一只戴墨镜的柴犬坐在键盘前",
                   search_fn=lambda qq: [{"title": "完全无关的网页", "snippet": "别的"}])
    assert not r0b["ok"], r0b
    def boom(qq):
        raise TimeoutError("t")
    r1 = M.lookup("一只戴墨镜的柴犬坐在键盘前", search_fn=boom)
    assert not r1["ok"] and "搜索失败" in r1["why"], r1
    r2 = M.lookup("", "", "")
    assert not r2["ok"] and r2["query"] == "", r2

    # [5] 默认免费链：优先 so360，不传付费参数；use_api=True 才用 apis
    calls = []
    good2 = [{"title": "迪迦奥特曼人偶", "snippet": "迪迦奥特曼可动人偶"}]
    old_sw, old_free, old_paid = sc_linkfetch.search_web, M._search_free, M._search_paid
    try:
        def fake_sw(query, **kw):
            calls.append(kw)
            return good2
        sc_linkfetch.search_web = fake_sw
        r = M.lookup("画面主体是奥特曼人偶迪迦", max_results=2)
        assert r["ok"], r
        assert calls and calls[0].get("chain") == ("so360",), calls
        assert "apis" not in calls[0] and "bocha_key" not in calls[0], calls
        calls.clear()
        r = M.lookup("画面主体是奥特曼人偶迪迦", max_results=2, use_api=True,
                     apis=[{"name": "tt", "provider": "tavily", "url": "https://x/search", "key": "k"}])
        assert r["ok"] and any("apis" in c for c in calls), calls
    finally:
        sc_linkfetch.search_web, M._search_free, M._search_paid = old_sw, old_free, old_paid

    # [6] judge 提示词带梗图参考 + 缓存按 meme_ref 区分
    old_detect, old_chat = L.detect, L._chat_raw
    cfg = {"local_model": {"enabled": True, "base": "http://127.0.0.1:1234", "model": "stub", "timeout": 5}}
    st = {"ok": True, "base": "http://127.0.0.1:1234", "model": "stub", "roles": {"judge": "stub"}}
    prompts = []
    try:
        L._CACHE.clear()
        L.detect = lambda *a, **k: st
        L.status_cached = lambda *a, **k: st
        def fake_chat(prompt, lm, system=None, **kw):
            prompts.append(prompt)
            return '{"score": 6.5, "category": "搞笑", "why": "图里是经典梗", "comment": "好梗"}'
        L._chat_raw = fake_chat
        o1 = L.judge("正文", "ocr", [], "疑似", cfg, None, True, {}, ["搞笑", "见闻"],
                     meme_ref="[梗图检索] 用「迪迦」搜到的参考")
        assert o1["score"] == 6.5 and any("【梗图检索参考】" in p for p in prompts), prompts
        o2 = L.judge("正文", "ocr", [], "疑似", cfg, None, True, {}, ["搞笑", "见闻"], meme_ref="")
        assert len(prompts) == 2 and "【梗图检索参考】" not in prompts[1], prompts
        assert o1["score"] == o2["score"]
    finally:
        L.detect, L._chat_raw = old_detect, old_chat
        L._CACHE.clear()

    print("  ok 查询词抽取/噪声过滤/免费链/付费可选/裁判提示词 全过")
    print("全部通过")


if __name__ == "__main__":
    main()
