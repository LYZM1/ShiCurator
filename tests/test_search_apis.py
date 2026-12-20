# -*- coding: utf-8 -*-
"""2026-12-20 第 1 条：搜索 API 通用化（博查/Tavily/Serper/Brave/Bing/SearXNG）。

- parse_search_apis 认 `地址|key`、`名称|地址|key`、空格写法，并按服务补全端点
- _ws_call 按服务类型发请求并归一化成 [{"title","snippet","url"}]
- search_web 先按「搜索 API 列表」（可带旧博查 key）顺序试，全失败再走免费链
- 搜索是程序直调接口，不依赖模型工具调用，因此提示词不变
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_linkfetch as LF


def check_parse():
    rows = LF.parse_search_apis([
        "https://api.bochaai.com/v1/web-search | sk-bocha",
        "博查 | https://api.bochaai.com | bk2",
        "Tavily | https://api.tavily.com | tv-1",
        "serper | https://google.serper.dev/search | sp-1",
        "Brave | https://api.search.brave.com/res/v1/web/search | br-1",
        "Bing | https://api.bing.microsoft.com | bg-1",
        "我的搜 | https://sx.example.com | sx-key",
        "https://sx2.example.com/search sk-free",
        "Tavily | https://api.tavily.com |  | ",
        "# 注释行",
        "",
    ])
    assert len(rows) == 9, len(rows)
    a = rows[0]
    assert (a["provider"], a["name"], a["key"]) == ("bocha", "博查", "sk-bocha"), a
    assert a["url"] == "https://api.bochaai.com/v1/web-search", a
    b = rows[1]
    assert b["provider"] == "bocha" and b["url"] == "https://api.bochaai.com/v1/web-search", b
    assert b["key"] == "bk2", b
    c = rows[2]
    assert c["provider"] == "tavily" and c["name"] == "Tavily", c
    assert c["url"] == "https://api.tavily.com/search" and c["key"] == "tv-1", c
    d = rows[3]
    assert d["provider"] == "serper" and d["url"] == "https://google.serper.dev/search", d
    e = rows[4]
    assert e["provider"] == "brave" and e["url"].endswith("/web/search"), e
    f = rows[5]
    assert f["provider"] == "bing" and f["url"] == "https://api.bing.microsoft.com/v7.0/search", f
    g = rows[6]
    assert g["provider"] == "searxng" and g["name"] == "我的搜", g
    assert g["url"] == "https://sx.example.com/search", g
    h = rows[7]
    assert h["provider"] == "searxng" and h["key"] == "sk-free", h
    assert h["url"].endswith("/search"), h
    i = rows[8]
    assert i["key"] == "" and i["provider"] == "tavily", i
    print("  ok parse_search_apis：各写法与端点补全")


class _Resp:
    def __init__(self, data, status=200):
        self.status_code = status
        self._data = data
        self.text = str(data)

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def _with_http(post=None, get=None, fn=None):
    op, og = LF.requests.post, LF.requests.get
    LF.requests.post = post
    LF.requests.get = get
    try:
        return fn()
    finally:
        LF.requests.post, LF.requests.get = op, og


def check_ws_call():
    seen = {}

    def post_bocha(url, json=None, headers=None, timeout=None):
        seen.update(url=url, json=json, headers=headers)
        return _Resp({"data": {"webPages": {"value": [
            {"name": "标题A", "summary": "摘要A", "url": "https://a.example/1"},
            {"name": "标题B", "snippet": "摘要B", "url": "https://b.example/2"},
        ]}}})

    r = _with_http(post=post_bocha, fn=lambda: LF._ws_call(
        {"provider": "bocha", "url": "https://api.bochaai.com/v1/web-search", "key": "bk"},
        "测试问题", 3, 5))
    assert seen["headers"]["Authorization"] == "Bearer bk", seen
    assert seen["json"]["query"] == "测试问题" and seen["json"]["summary"] is True, seen
    assert [x["title"] for x in r] == ["标题A", "标题B"], r
    assert r[0] == {"title": "标题A", "snippet": "摘要A", "url": "https://a.example/1"}, r

    def post_tavily(url, json=None, headers=None, timeout=None):
        seen.clear(); seen.update(url=url, json=json, headers=headers)
        return _Resp({"results": [{"title": "T", "content": "C", "url": "https://t.example"}]})

    r = _with_http(post=post_tavily, fn=lambda: LF._ws_call(
        {"provider": "tavily", "url": "https://api.tavily.com/search", "key": "tv"}, "q", 3, 5))
    assert seen["json"]["api_key"] == "tv" and seen["headers"]["Authorization"] == "Bearer tv", seen
    assert r == [{"title": "T", "snippet": "C", "url": "https://t.example"}], r

    def post_serper(url, json=None, headers=None, timeout=None):
        seen.clear(); seen.update(url=url, json=json, headers=headers)
        return _Resp({"organic": [{"title": "S", "snippet": "SN", "link": "https://s.example"}]})

    r = _with_http(post=post_serper, fn=lambda: LF._ws_call(
        {"provider": "serper", "url": "https://google.serper.dev/search", "key": "sp"}, "q", 3, 5))
    assert seen["headers"]["X-API-KEY"] == "sp", seen
    assert r[0]["url"] == "https://s.example" and r[0]["snippet"] == "SN", r

    def get_brave(url, params=None, headers=None, timeout=None):
        seen.clear(); seen.update(url=url, params=params, headers=headers)
        return _Resp({"web": {"results": [{"title": "B", "description": "BD", "url": "https://b.example"}]}})

    r = _with_http(get=get_brave, fn=lambda: LF._ws_call(
        {"provider": "brave", "url": "https://api.search.brave.com/res/v1/web/search", "key": "br"},
        "q", 3, 5))
    assert seen["headers"]["X-Subscription-Token"] == "br", seen
    assert r[0]["snippet"] == "BD", r

    def get_bing(url, params=None, headers=None, timeout=None):
        seen.clear(); seen.update(url=url, params=params, headers=headers)
        return _Resp({"webPages": {"value": [
            {"name": "BG", "snippet": "BS", "url": "https://bg.example"}]}})

    r = _with_http(get=get_bing, fn=lambda: LF._ws_call(
        {"provider": "bing", "url": "https://api.bing.microsoft.com/v7.0/search", "key": "bg"},
        "q", 3, 5))
    assert seen["headers"]["Ocp-Apim-Subscription-Key"] == "bg", seen
    assert r[0] == {"title": "BG", "snippet": "BS", "url": "https://bg.example"}, r

    def get_sx(url, params=None, headers=None, timeout=None):
        seen.clear(); seen.update(url=url, params=params, headers=headers)
        return _Resp({"results": [
            {"title": "X1", "content": "XC1", "url": "https://x1.example"},
            {"title": "X2", "content": "XC2", "url": "https://x2.example"},
            {"title": "X3", "content": "XC3", "url": "https://x3.example"},
        ]})

    r = _with_http(get=get_sx, fn=lambda: LF._ws_call(
        {"provider": "searxng", "url": "https://sx.example.com/search", "key": "k"}, "q", 3, 2))
    assert seen["params"] == {"q": "q", "format": "json"}, seen
    assert len(r) == 2 and r[0]["snippet"] == "XC1", r

    r = _with_http(get=lambda *a, **k: _Resp({}, 500), fn=lambda: LF._ws_call(
        {"provider": "searxng", "url": "https://sx.example.com/search", "key": ""}, "q", 3, 2))
    assert r == [], r
    print("  ok _ws_call：6 家服务请求格式与结果归一化")


def check_search_web():
    calls = []
    orig_call = LF._ws_call

    def fake_call(api, q, timeout, n):
        calls.append((api.get("provider"), api.get("key")))
        return [{"title": "命中", "snippet": api.get("key"), "url": "https://hit.example"}] \
            if api.get("key") == "good" else []

    LF._ws_call = fake_call
    try:
        apis = LF.parse_search_apis(["A | https://a.example | bad", "B | https://b.example | good"])
        r = LF.search_web("问题", apis=apis, bocha_key="first")
        assert r and r[0]["snippet"] == "good", r
        assert calls == [("bocha", "first"), ("searxng", "bad"), ("searxng", "good")], calls

        # 全部 API 失败 → 回退免费链
        calls.clear()
        chain_calls = []
        ob, o3, obd = LF._search_bing, LF._search_360, LF._search_baidu
        LF._search_bing = lambda q, t, n: (chain_calls.append("bing"), [])[1]
        LF._search_360 = lambda q, t, n: (chain_calls.append("360"), [{"title": "360", "snippet": "s", "url": "u"}])[1]
        LF._search_baidu = lambda q, t, n: (chain_calls.append("baidu"), [{"title": "b", "snippet": "s", "url": "u"}])[1]
        try:
            r = LF.search_web("问题", apis=LF.parse_search_apis(["A | https://a.example | bad"]))
            assert r and r[0]["title"] == "360", r
            assert chain_calls == ["bing", "360"], chain_calls
        finally:
            LF._search_bing, LF._search_360, LF._search_baidu = ob, o3, obd
        # 空查询不搜
        calls.clear()
        assert LF.search_web("  ", apis=apis) == []
        assert calls == []
    finally:
        LF._ws_call = orig_call
    print("  ok search_web：配置 API 优先 + 失败回退免费链 + 空查询")


def check_search_not_model_tool():
    # 云端提示词不依赖工具调用：DEFAULT_FACT_BLOCK 不应出现「搜索工具 / tool」的要求
    import shicurator as S
    txt = str(getattr(S, "DEFAULT_FACT_BLOCK", ""))
    assert txt.strip(), "查真假提示词段不应为空"
    assert "tool" not in txt.lower() and "工具调用" not in txt, "提示词不应要求模型自己调搜索工具"
    print("  ok 搜索为程序直调，提示词未要求模型调工具")


def main():
    check_parse()
    check_ws_call()
    check_search_web()
    check_search_not_model_tool()
    print("全部通过")


if __name__ == "__main__":
    main()
