# -*- coding: utf-8 -*-
"""免费视觉 API 池 —— 解析 / 探活 / 分类 / 缓存（2026-12-11）。

不依赖真实 key：用 127.0.0.1:9（必然拒连）验证「不通也要给出人话原因」，
用构造的 HTTPError 验证 401/404/429 的提示。
"""
import os
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_vlmapi as A


def ok(msg):
    print(f"    [OK] {msg}")


def cfg(items, **kw):
    v = {"enabled": True, "items": items, "timeout_s": 1.0, "auto_fallback": True}
    v.update(kw)
    return {"vlm_api": v}


def case_parse():
    print("[1] 一行一条解析：4 段 / 3 段 / 2 段 / 坏行")
    rows = A.parse(cfg([
        "智谱 | https://open.bigmodel.cn/api/paas/v4 | glm-4v-flash | sk-a",
        "https://api.siliconflow.cn/v1 | Qwen/Qwen2-VL-7B-Instruct | sk-b",
        "   # 注释行",
        "只有两段 | https://x.com/v1",
        "这不是地址 | foo",
        "",
    ]))
    # 2 段「名字 | 地址」是合法写法：模型名和 key 留空（模型名运行时问服务要列表）；
    # 地址不是 http 开头的那行才是坏行。
    assert len(rows) == 3, rows
    assert rows[0]["name"] == "智谱" and rows[0]["key"] == "sk-a"
    # 3 段时名字自动取域名
    assert rows[1]["name"] == "api.siliconflow.cn", rows[1]
    assert rows[1]["key"] == "sk-b"
    assert rows[2]["name"] == "只有两段" and rows[2]["base"] == "https://x.com/v1", rows[2]
    assert rows[2]["model"] == "" and rows[2]["key"] == "", rows[2]
    ok("4 段带名字、3 段自动命名、2 段留空、注释与坏行跳过")

    # 只粘「地址 | key」也能认：第二段长得像 key 就不会被当成模型名
    r2 = A.parse(cfg(["https://api.example.com/v1 | sk-abcdef123456"]))
    assert r2 and r2[0]["base"] == "https://api.example.com/v1", r2
    assert r2[0]["key"] == "sk-abcdef123456" and r2[0]["model"] == "", r2
    ok("地址 | key 两段：key 认出来了，模型名留给运行时补")


def case_no_hidden_fallback():
    print("[2] 通用 key / 默认模型名两个冗余字段已删：行内没写就是空，不再吃隐藏兜底")
    rows = A.parse(cfg(["X | https://a.example/v1 | m1"], key_fallback="sk-global",
                       default_model="dm"))
    assert rows[0]["key"] == "" and rows[0]["model"] == "m1", rows
    rows2 = A.parse(cfg(["X | https://a.example/v1"], key_fallback="sk-global",
                        default_model="dm"))
    assert rows2[0]["key"] == "" and rows2[0]["model"] == "", rows2
    ok("不再有隐藏兜底字段：key / 模型名只认行内写的")


def case_classify():
    print("[3] 错误翻成人话：401 / 404 / 429 / 超时")
    def h(code):
        return urllib.error.HTTPError("u", code, "x", {}, None)
    cases = [(h(401), "鉴权"), (h(403), "鉴权"), (h(404), "路径"),
             (h(429), "限流"), (h(503), "服务端")]
    for exc, want in cases:
        s = A._classify(exc)
        assert want in s, (want, s)
    assert "超时" in A._classify(TimeoutError())
    ok("5 种 HTTP + 超时都有可读提示")


def case_no_key():
    print("[4] 没填 key → 直接报「没填 key」，不去打接口")
    r = A.probe_one({"name": "x", "base": "http://127.0.0.1:9", "model": "m", "key": ""},
                    cfg([]))
    assert r["ok"] is False and "key" in r["error"], r
    ok("省掉一次无意义的连接")


def case_refused():
    print("[5] 连不上 → ok=False，原因可读（不是抛异常）")
    r = A.probe_one({"name": "dead", "base": "http://127.0.0.1:9", "model": "m", "key": "k"},
                    cfg([]))
    assert r["ok"] is False, r
    assert r["error"], r
    assert ("连不上" in r["error"] or "超时" in r["error"]), r["error"]
    ok(f"拒连 → {r['error'][:40]}")


def case_disabled_and_empty():
    print("[6] 关着 / 没填 都不报错，给一句 why")
    c = cfg([]); c["vlm_api"]["enabled"] = False
    p = A.probe_all(c, force=True)
    assert p.get("disabled") and p.get("alive") == 0, p
    p2 = A.probe_all(cfg([]), force=True)
    assert p2.get("alive") == 0 and p2.get("why"), p2
    ok("关着=disabled；空表=给 why")


def case_cache():
    print("[7] 60 秒缓存：第二次不重复打接口")
    c = cfg(["dead | http://127.0.0.1:9 | m | k"])
    a = A.probe_all(c, force=True)
    b = A.probe_all(c)
    assert a.get("cached") is False and b.get("cached") is True, (a.get("cached"), b.get("cached"))
    ok("缓存生效（面板反复刷新不会刷爆额度）")


def case_fixed_reply_opts():
    print("[8] 看图回复参数写死：旧 config 的 auto_fallback / max_tokens / detail 不再生效")
    o = A.opts({"vlm_api": {"enabled": True, "items": [],
                            "auto_fallback": False, "max_tokens": 800, "detail": "high"}})
    assert o["auto_fallback"] is True and o["max_tokens"] == 220 and o["detail"] == "low", o
    ok("sc_vlmapi.opts 固定为 auto_fallback=True / max_tokens=220 / detail=low")
    # 配置 schema 里也不再有这三个字段（面板不再展示）；旧 config 的残留键 normalize 时被丢掉
    import sc_config
    paths = {f["path"] for _, f in sc_config.all_fields()}
    for gone in ("vlm_api.auto_fallback", "vlm_api.max_tokens", "vlm_api.detail"):
        assert gone not in paths, gone
    c = sc_config.normalize({"vlm_api": {"enabled": False, "items": [],
                                         "auto_fallback": False, "max_tokens": 900, "detail": "high"}})
    assert c["vlm_api"] == {"enabled": False, "items": [], "timeout_s": 3.0}, c["vlm_api"]
    ok("schema / normalize 已删除这三个字段，旧键被忽略")


def main():
    case_parse()
    case_no_hidden_fallback()
    case_classify()
    case_no_key()
    case_refused()
    case_disabled_and_empty()
    case_cache()
    case_fixed_reply_opts()
    print("\n全部通过")


if __name__ == "__main__":
    main()
