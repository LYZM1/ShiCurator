# -*- coding: utf-8 -*-
"""2026-12-20：链接审查漏斗（黑名单/白名单/短链/本地预筛/兜底）+ 查真假发布前闸门。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S
import sc_config
import sc_local
import sc_linkfetch as LF


class _StubLocal:
    """把本地模型替换成可控桩：judge_prompts 记录收到的判定请求。"""
    ok = True
    model = "stub:7b"
    replies = []          # 依次弹出；空则默认 {"risk":"low","why":"stub"}
    prompts = []

    @classmethod
    def status_cached(cls, cfg=None, **kw):
        return {"ok": cls.ok, "base": "http://127.0.0.1:9999", "backend": "openai",
                "models": [cls.model]} if cls.ok else {"ok": False, "models": []}

    @classmethod
    def resolve_roles(cls, cfg=None, live=None, **kw):
        return {"judge": cls.model if cls.ok else ""}

    @classmethod
    def _chat_raw(cls, prompt, lm, system="", json_mode=True, max_tokens=300):
        cls.prompts.append({"system": system, "prompt": prompt})
        r = cls.replies.pop(0) if cls.replies else '{"risk":"low","why":"stub safe"}'
        return r


def main():
    old_cfg = S._cfg
    import sc_linkfetch as _lf
    old_fetch, old_expand = _lf.fetch, _lf.expand_short
    old_sc = (sc_local.status_cached, sc_local.resolve_roles, sc_local._chat_raw)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = sc_config.normalize(sc_config.defaults())
            cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                        "log_file": os.path.join(tmp, "t.log")})
            S._cfg = cfg
            S.init_db()

            def set_link_cfg(**kw):
                lp = {"unknown_action": "review", "local_review_enabled": True,
                      "cloud_review_enabled": False, "expand_short_links": True}
                lp.update(kw)
                cfg["link_policy"] = lp
                cfg["image_link_gate"] = {"mode": "risky", "unknown_risky": True}

            # ---------- 域名规范化与后缀边界 ----------
            assert LF.norm_host("https://www.Example.com:8080/a?b=1") == "example.com"
            assert LF.norm_host("https://B站.example.cn").startswith("xn--")
            assert LF.host_match("a.example.com", {"example.com"})
            assert LF.host_match("example.com", {"example.com"})
            assert not LF.host_match("evil-example.com", {"example.com"})
            assert not LF.host_match("notexample.com", {"example.com"})
            print("  ok 域名规范化 + 后缀边界（evil-example.com 不冒充 example.com）")

            # ---------- 黑名单一票否决（内置 + 用户追加 + 路径前缀） ----------
            set_link_cfg(blacklist=[] if False else None)
            cfg["link_policy"]["blacklist"] = ["evil-club.com", "bad.com/swap"]
            g = S._link_gate_run(["https://t.me/somechannel"], body="", ocr_all="")
            assert g["action"] == "block" and "引流域名" in g["why"], g  # 风险特征 → 直接拦截跳过
            g = S._link_gate_run(["https://www.evil-club.com/post/1"], body="", ocr_all="")
            assert g["action"] == "veto", g
            g = S._link_gate_run(["http://bad.com/swap/xxx"], body="", ocr_all="")
            assert g["action"] == "veto", g           # 路径前缀
            g = S._link_gate_run(["http://bad.com/other"], body="", ocr_all="")
            assert g["action"] != "veto", g           # 非该路径不否决
            print("  ok 黑名单一票否决（内置引流域名 / 用户追加 / 路径前缀）")

            # ---------- 白名单豁免 ----------
            cfg["link_policy"]["whitelist"] = ["myforum.example"]
            g = S._link_gate_run(["https://myforum.example/thread/9"], body="", ocr_all="")
            assert g["action"] == "pass" and "豁免" in g["why"], g
            g = S._link_gate_run(["https://www.bilibili.com/video/BV1xx"], body="", ocr_all="")
            assert g["action"] == "pass", g
            print("  ok 白名单/常见网站豁免链接检查")

            # ---------- 风险特征直接拦截跳过（不转审、不推审核群） ----------
            g = S._link_gate_run(["https://t.me/joinchat/abc"], body="加群", ocr_all="赌博 开票")
            assert g["action"] == "block" and "风险特征" in g["why"], g
            print("  ok 风险特征（引流域名/风险词）直接拦截跳过")

            # ---------- 陌生链接兜底：本地不可用 → 默认 review ----------
            set_link_cfg()
            # 抓取桩：假装陌生链接都抓得到正文（不真发网络请求）
            _lf.fetch = lambda u, **kw: {"status": "ok", "reason": "stub",
                                         "content": f"测试页正文 {u}：这是一段普通文章，讲的是做菜。",
                                         "final_url": u}
            # 本地模型桩：直接接到 sc_local 模块上（补丁内部用 import sc_local）
            sc_local.status_cached = lambda cfg=None, **kw: _StubLocal.status_cached(cfg=cfg, **kw)
            sc_local.resolve_roles = lambda cfg=None, live=None, **kw: _StubLocal.resolve_roles(cfg=cfg, live=live, **kw)
            sc_local._chat_raw = lambda prompt, lm, system="", json_mode=True, max_tokens=300: \
                _StubLocal._chat_raw(prompt, lm, system=system, json_mode=json_mode, max_tokens=max_tokens)
            _StubLocal.ok = False
            g = S._link_gate_run(["https://some-strange-site.example/page"], body="", ocr_all="")
            assert g["action"] == "review", g         # 默认安全第一，绝不放行
            print("  ok 陌生链接本地预筛不可用 → 默认转审核群（不放行）")

            # ---------- 陌生链接：本地预筛判高风险 → block；低风险 → review；无风险 → pass ----------
            _StubLocal.ok = True
            _StubLocal.replies = ['{"risk":"high","why":"血腥内容站"}']
            g = S._link_gate_run(["https://gore-strange.example/x"], body="", ocr_all="")
            assert g["action"] == "block" and "血腥" in g["why"], g
            assert _StubLocal.prompts and "链接安全审查员" in _StubLocal.prompts[-1]["system"]
            print("  ok 本地 VLM 预筛判高风险 → 直接拦截跳过（不推审）")

            # 低风险：可疑但不实锤 → 转审核群（旧版是直接放行，用户嫌一律转审改成分级）
            _StubLocal.replies = ['{"risk":"low","why":"看着像软广"}']
            g = S._link_gate_run(["https://soft-ad-strange.example/"], body="", ocr_all="")
            assert g["action"] == "review" and "低风险" in g["why"], g
            print("  ok 本地 VLM 预筛判低风险 → 转审核群人工复核")

            # 无风险（none / 兼容老字段 safe）→ 放行去判分，够格直发
            for _r in ('{"risk":"none","why":"普通博客"}', '{"risk":"safe","why":"普通博客"}'):
                _StubLocal.replies = [_r]
                g = S._link_gate_run(["https://blog-strange.example/post"], body="", ocr_all="")
                assert g["action"] == "pass" and "无风险" in g["why"], (g, _r)
            print("  ok 本地 VLM 预筛判无风险 → 放行去判分（够门槛直发，0 云端 token）")

            # 本地模型总闸关（local_model.enabled=false）→ 本地层直接跳过，不白等 → 默认兜底转审
            cfg["local_model"]["enabled"] = False
            _StubLocal.replies = ['{"risk":"none","why":"不应该被调用"}']
            _n0 = len(_StubLocal.prompts)
            g = S._link_gate_run(["https://off-strange.example/"], body="", ocr_all="")
            assert g["action"] == "review", g
            assert len(_StubLocal.prompts) == _n0, "总闸关了还调用本地模型"
            cfg["local_model"]["enabled"] = True
            print("  ok local_model.enabled=false → 跳过本地预筛（不看 link_policy 单开关），兜底转审")

            # ---------- 陌生链接：模型说 uncertain → 兜底 review ----------
            _StubLocal.replies = ['{"risk":"uncertain","why":"看不出"}']
            g = S._link_gate_run(["https://meh-strange.example/"], body="", ocr_all="")
            assert g["action"] == "review", g
            print("  ok 预筛判不确定 → 兜底转审（不自动放行）")

            # ---------- 兜底放行（显式配置）+ 抓不到仍转审 ----------
            cfg["link_policy"]["unknown_action"] = "publish"
            _StubLocal.ok = False
            g = S._link_gate_run(["https://ok-strange.example/"], body="", ocr_all="")
            assert g["action"] == "pass", g
            cfg["link_policy"]["on_unreachable"] = "review"
            g = S._link_gate_run(["https://ok-strange2.example/"], body="", ocr_all="")
            # 本地不可用 → 没抓取过 → unreachable 为空 → 按 publish 放行
            assert g["action"] == "pass", g
            cfg["link_policy"]["unknown_action"] = "review"
            print("  ok 兜底 unknown_action 显式 publish 时放行（默认 review 不放行）")

            # ---------- 短链展开后命中黑名单 ----------
            cfg["link_policy"]["blacklist"] = ["evil-club.com", "bad.com/swap"]  # set_link_cfg 会重置，补回来
            _lf.expand_short = lambda u, timeout=5: ("https://www.evil-club.com/final", True)
            g = S._link_gate_run(["https://t.cn/AbCdEf"], body="", ocr_all="")
            assert g["action"] == "veto" and "展开" in g["why"], g
            print("  ok 短链展开后按最终域名判黑名单")

            # ---------- mode=off / all ----------
            cfg["image_link_gate"]["mode"] = "off"
            g = S._link_gate_run(["https://t.me/x"], body="", ocr_all="")
            assert g["action"] == "pass", g
            cfg["image_link_gate"]["mode"] = "all"
            # all = 连白名单也过模型复核，但按四级判定分级，不是一律转审
            _StubLocal.ok = True
            _StubLocal.replies = ['{"risk":"none","why":"正常视频页"}']
            g = S._link_gate_run(["https://www.bilibili.com/x"], body="", ocr_all="")
            assert g["action"] == "pass" and "无风险" in g["why"], g
            _StubLocal.replies = ['{"risk":"low","why":"可疑跳转"}']
            g = S._link_gate_run(["https://www.bilibili.com/x"], body="", ocr_all="")
            assert g["action"] == "review", g
            _StubLocal.replies = ['{"risk":"high","why":"赌博页"}']
            g = S._link_gate_run(["https://www.bilibili.com/x"], body="", ocr_all="")
            assert g["action"] == "block", g
            cfg["image_link_gate"]["mode"] = "risky"
            print("  ok mode=off 彻底关；mode=all 白名单也过模型但仍分级（none→pass / low→review / high→block）")

            # ---------- 查真假闸门 ----------
            cfg["fact_check"] = {"enabled": False, "mode": "local"}
            row = {"category": "见闻", "content_text": "某地今天发布了新规，周一 bắt đầu 实施",
                   "score": 7, "source_group": 1, "image_paths": "[]", "image_path": "", "extra": ""}
            r = S._fact_gate_run(row)
            assert r["verdict"] == "disabled", r
            cfg["fact_check"] = {"enabled": True, "mode": "local",
                                 "local_search": True, "search_timeout_seconds": 3}
            row["category"] = "搞笑"
            assert S._fact_gate_run(row)["verdict"] == "disabled"
            row["category"] = "见闻"
            row["content_text"] = "短"
            assert S._fact_gate_run(row)["verdict"] == "skip"
            print("  ok 查真假闸门：总开关 / 固定见闻知识范围 / 太短不查")

            # 判存疑（新流程：先抽主张/子问题，再按子问题检索，最后模型判定）
            _StubLocal.ok = True  # 上面的兜底测试把本地模型关了，这里重新打开
            row["content_text"] = "据传某市下周起限行所有燃油车，已内部发文"
            _lf.search_web = lambda q, **kw: [{"title": "官方辟谣", "snippet": "该市否认限行传闻",
                                               "url": "https://gov.example/news/2026/notice.html"}]
            _EXTRACT = ('{"checkable":true,"claim":"某市下周起限行所有燃油车",'
                        '"claim_type":"政策","key_entities":["某市","燃油车"],'
                        '"query_goals":["某市是否发布限行燃油车规定"],'
                        '"queries":[{"goal":"某市是否发布限行燃油车规定","query":"某市 限行 燃油车"}]}')
            _StubLocal.replies = [_EXTRACT,
                                  '{"verdict":"存疑","supported_parts":[],"unsupported_parts":["限行传闻"],'
                                  '"reason":"官方已辟谣，与搜索结果矛盾","unsupported_links":["1"]}']
            r = S._fact_gate_run(row)
            assert r["verdict"] == "存疑" and "辟谣" in str(r.get("basis") or r.get("why")), r
            print("  ok 查真假：按子问题检索 + 模型判存疑 → 只作旁证/辟谣，不拦发布")

            # 判真
            _StubLocal.replies = [_EXTRACT,
                                  '{"verdict":"真","supported_parts":["限行规定"],'
                                  '"reason":"多家媒体一致","supported_links":["1"]}']
            r = S._fact_gate_run(row)
            assert r["verdict"] == "真", r
            print("  ok 查真假：判真 → 照常投放流程")

            # 搜索全挂 + 本地模型也不在 → unavailable（照常投+标注未核验）
            _lf.search_web = lambda q, **kw: []
            _StubLocal.ok = False
            r = S._fact_gate_run(row)
            assert r["verdict"] == "unavailable", r
            print("  ok 查真假：搜索全败/模型不在 → unavailable（发布后标注未核验，不假装核验过）")

            # 未核验的引用回复文案
            fq = S._fact_quote_text({"verdict": "未核验", "basis": "查真假未完成：搜索全败"})
            assert "查真假未完成" in fq and "AI 查真假" not in fq, fq
            print("  ok 未核验标注：目标群引用回复明示「查真假未完成」")

        print("ALL LINK/FACT TESTS PASSED")
    finally:
        S._cfg = old_cfg
        sc_local.status_cached, sc_local.resolve_roles, sc_local._chat_raw = old_sc
        import sc_linkfetch as _lf2
        _lf2.fetch, _lf2.expand_short = old_fetch, old_expand


if __name__ == "__main__":
    main()
