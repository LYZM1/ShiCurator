# -*- coding: utf-8 -*-
"""2026-12-26 离线实例测试（不联网、不调真实模型、不向任何群发消息）：

  A. 链接审查：真实形态 URL + 桩本地模型，逐案例给出 action / why；
  B. 查真假：用本机历史里真实出过问题的条目（#1784/#1863/#1858/#1873/#1922）的原文或主张，
     配桩搜索 + 桩模型，打印抽取、检索、最终 verdict/basis/links；
  C. 目标群语义规则：模拟给一个目标群配 5 条语义规则，配真实历史消息，打印 LLM 命中、
     字面回退、allow_if_independent、boost 等判定结果（只判不投，没碰真实目标群/真实配置）。

用法： PYTHONUTF8=1 python tests/demo_20261226_mock.py
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S
import sc_config
import sc_local
import sc_linkfetch as LF


def hr(t):
    print("\n" + "=" * 78)
    print(t)
    print("=" * 78)


# ---------------------------------------------------------------- A. 链接审查
def part_a():
    hr("A. 链接审查（真实形态链接；本地模型/抓取用桩，不发网络请求）")
    old_cfg = S._cfg
    old_fetch, old_expand = LF.fetch, LF.expand_short
    old_sc = (sc_local.status_cached, sc_local.resolve_roles, sc_local._chat_raw)
    class Stub:
        ok = False
        replies = []
        prompts = []
        @classmethod
        def _chat_raw(cls, prompt, lm, system="", json_mode=True, max_tokens=300):
            cls.prompts.append(system)
            return cls.replies.pop(0) if cls.replies else '{"risk":"low","why":"stub"}'
    try:
        tmp = tempfile.mkdtemp(prefix="sc_demo_link_")
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log")})
        S._cfg = cfg
        S.init_db()
        cfg["image_link_gate"] = {"mode": "risky", "unknown_risky": True}
        cfg["link_policy"] = {
            "blacklist": ["evil-club.com", "bad.com/swap"],
            "whitelist": ["myforum.example"],
            "unknown_action": "review", "on_unreachable": "review",
            "local_review_enabled": True, "cloud_review_enabled": False,
            "expand_short_links": True,
        }
        LF.fetch = lambda u, **kw: {"status": "ok", "reason": "stub",
                                    "content": f"测试页正文 {u}：普通文章，讲的是做菜。",
                                    "final_url": u}
        LF.expand_short = lambda u, **kw: (("https://www.evil-club.com/landing", True) if "t.cn" in str(u) else ("", False))
        sc_local.status_cached = staticmethod(lambda *a, **k: {"ok": True, "models": ["stub"]})
        sc_local.resolve_roles = staticmethod(lambda *a, **k: {"judge": "stub"})
        sc_local._chat_raw = staticmethod(Stub._chat_raw)

        def run(name, links, body="", ocr="", ok=True, reply=None):
            Stub.ok = ok
            Stub.replies = [reply] if reply else []
            cfg["link_policy"]["local_review_enabled"] = ok
            g = S._link_gate_run(links, body=body, ocr_all=ocr)
            print(f"  例：{name}")
            print(f"    链接：{links[0]}  正文/OCR：{(body or ocr or '（空）')[:26]}")
            print(f"    模型判定桩：{('本地模型不可用' if not ok else (reply or '（未调用）'))}")
            print(f"    → action={g.get('action')} | why={g.get('why')}")
            return g

        run("常见网站（B站视频）→ 白名单/常见站点豁免", ["https://www.bilibili.com/video/BV1xx"],
            body="搬运视频")
        run("用户黑名单域名 → 直接否决（不转审、不投放）", ["https://www.evil-club.com/post/1"],
            body="看看这个")
        run("黑名单路径前缀 → 只有该路径否决", ["http://bad.com/swap/xxx"], body="资源")
        run("黑名单域名别的路径 → 不误杀", ["http://bad.com/other"], body="普通文章")
        run("内置黑名单（血腥/邪教类）→ 一票否决（不打印域名）", ["https://t.me/somechannel"],
            body="进群领福利", ocr="赌博 开票")
        run("用户白名单域名 → 豁免", ["https://myforum.example/thread/9"], body="论坛帖")
        run("本地模型判高风险 → 直接拦截跳过", ["https://gore-strange.example/x"],
            ok=True, reply='{"risk":"high","why":"血腥内容站"}')
        run("本地模型判低风险 → 转审核群（不直接放行）", ["https://soft-ad-strange.example/"],
            ok=True, reply='{"risk":"low","why":"看着像软广/引流"}')
        run("本地模型判无风险 → 放行", ["https://ordinary-blog.example/p/1"],
            ok=True, reply='{"risk":"none","why":"普通博客文章"}')
        run("本地模型不可用 → 兜底 review（安全第一）", ["https://some-strange-site.example/page"],
            ok=False)
        run("短链（t.cn）展开后命中黑名单 → 否决", ["https://t.cn/A6abcXYZ"], body="点开")
    finally:
        S._cfg = old_cfg
        LF.fetch, LF.expand_short = old_fetch, old_expand
        (sc_local.status_cached, sc_local.resolve_roles, sc_local._chat_raw) = old_sc


# ---------------------------------------------------------------- B. 查真假
def part_b():
    hr("B. 查真假：历史出过问题的真实条目重测（桩搜索 + 桩模型，不联网不花 token）")
    old_cfg = S._cfg
    old_search = LF.search_web
    old_fetch = S._fact_fetch_body
    old_loc = (sc_local.status_cached, sc_local.resolve_roles, sc_local._chat_raw)
    S._fact_fetch_body = lambda *a, **k: ""
    try:
        tmp = tempfile.mkdtemp(prefix="sc_demo_fact_")
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log")})
        S._cfg = cfg
        S.init_db()
        cfg["fact_check"] = {"enabled": True, "mode": "local", "local_search": True,
                             "search_timeout_seconds": 3}
        replies, search_results = [], []

        def chat_raw(prompt, lm, system="", json_mode=True, max_tokens=300):
            return replies.pop(0) if replies else '{"verdict":"无法判断"}'

        sc_local.status_cached = staticmethod(lambda *a, **k: {"ok": True, "models": ["stub"]})
        sc_local.resolve_roles = staticmethod(lambda *a, **k: {"judge": "stub"})
        sc_local._chat_raw = staticmethod(chat_raw)
        LF.search_web = lambda q, **kw: list(search_results)

        def case(tag, hist, text, cat, model_replies, searches):
            print("\n  ── " + tag)
            print(f"     历史记录：{hist}")
            print(f"     原文/主张：{text[:78]}{'…' if len(text) > 78 else ''}")
            replies[:] = list(model_replies)
            search_results[:] = list(searches)
            row = {"category": cat, "score": 7, "source_group": 1, "image_paths": "[]",
                   "image_path": "", "extra": "", "content_text": text, "tags": ""}
            r = S._fact_gate_run(row)
            ent = S._fact_entry_from_gate(r)
            print(f"     抽取：checkable={r.get('checkable')} claim={str(r.get('claim') or '—')[:52]}"
                  f" queries={r.get('queries') or []}")
            print(f"     检索：{len(r.get('links') or [])} 条链接  "
                  f"{[u for u in (r.get('links') or [])][:2]}")
            print(f"     最终：{ent.get('verdict')} | basis={str(ent.get('basis') or '')[:130]}")
            return ent

        E_FALSE = '{"checkable":false,"claim":"","claim_type":"","key_entities":[],"query_goals":[],"queries":[]}'
        r1 = case("#1784（12-23 20:10 判成「真」：把「群」字送去查词典）",
                  "辩论/聊天记录截图，正文里出现「群」字；旧版搜到「群是汉语常用字」后判真",
                  "聊天记录：邻居屡偷鞋，群里互诉+骂战截图，有细节但二手转述",
                  "见闻", [E_FALSE], [])
        print(f"     → 与旧版对比：{'不再判真；直接不适用，未检索、未编造链接' if r1.get('verdict') == '不适用' else '仍有问题'}")
        print(f"     规则兜底校验：只含「群」字时 _fact_claim('群里') = {S._fact_claim('群里')!r}")

        r2 = case("#1863（12-24 09:31 未核验：拿「5」去搜，搜出央视 5 套/硼的原子序数）",
                  "游戏机制讨论（流萤/击破/终末dot），旧版把「5.0」拆成数字 5 去搜百科",
                  "5.0大版本就抽一个队就行，因为流萤还是走击破，需要老队员，终末dot有可能有新队",
                  "知识", [E_FALSE], [])
        print(f"     → 与旧版对比：{'按游戏机制/圈内黑话判不适用，不再拿「5」去乱搜' if r2.get('verdict') == '不适用' else '仍有问题'}")

        EX_1858 = ('{"checkable":true,"claim":"2026年12月23日22时10分山西新绛经开区德鑫化工发生爆炸，'
                   '5名工人失联、1名轻伤","claim_type":"突发事件","key_entities":["山西新绛","德鑫化工","爆炸"],'
                   '"query_goals":["新绛经开区德鑫化工是否发生爆炸及伤亡情况"],'
                   '"queries":[{"goal":"新绛经开区德鑫化工是否发生爆炸及伤亡情况","query":"新绛 德鑫化工 爆炸 5人失联"}]}')
        J_UNCERTAIN = ('{"verdict":"无法判断","supported_parts":[],"unsupported_parts":[],'
                       '"reason":"只搜到百科「记者」词条和 2023 年旧闻，没有该起事故的通报或报道"}')
        print("\n  ── #1858 情形1：搜索结果与事件无关（旧版同样判不出，但旧版只写「模型判不出结论」）")
        print("     历史记录：12-24 08:58 山西新绛化工爆炸，旧结果=未核验")
        replies2 = [EX_1858, J_UNCERTAIN]
        old_replies, old_results = replies[:], search_results[:]
        replies[:] = replies2
        search_results[:] = [
            {"title": "记者 - 百度百科", "snippet": "记者是从事新闻采访报道的职业...", "url": "https://baike.baidu.com/item/记者/16260911"},
            {"title": "新闻记者证查询", "snippet": "国家新闻出版署记者证查询", "url": "https://press.nppa.gov.cn/"},
        ]
        row = {"category": "见闻", "score": 8, "source_group": 1, "image_paths": "[]",
               "image_path": "", "extra": "", "content_text": "记者从现场救援指挥部了解到，2026年12月23日22时10分左右，山西省新绛经济技术开发区德鑫化工有限公司发生爆炸，造成5名工人失联、1名工人轻伤",
               "tags": ""}
        g = S._fact_gate_run(row)
        ent = S._fact_entry_from_gate(g)
        print(f"     抽取：claim={str(g.get('claim') or '—')[:60]} 子问题={g.get('query_goals')}")
        print(f"     检索 2 条无关 → 模型判「无法判断」")
        print(f"     最终：{ent.get('verdict')} | basis={str(ent.get('basis') or '')[:150]}")
        print("     结论：证据不足时固定「未核验」，不会假装搜到过；也不会附会成「真」")

        replies[:] = [EX_1858, '{"verdict":"真","supported_parts":["12月23日22时10分山西新绛经开区德鑫化工发生爆炸，5名工人失联、1人轻伤"],'
                              '"unsupported_parts":[],"reason":"新绛县政府情况通报与央视报道均证实该起事故",'
                              '"supported_links":["1"]}']
        search_results[:] = [
            {"title": "山西新绛一化工企业发生爆炸 5人失联", "snippet": "新绛县政府通报：12月23日22时10分，德鑫化工发生爆炸...", "url": "https://www.news.example/xinjiang/20261224"},
        ]
        print("\n  ── #1858 情形2：搜到官方通报（桩）")
        g2 = S._fact_gate_run(row)
        ent2 = S._fact_entry_from_gate(g2)
        print(f"     检索 1 条官方通报 → 模型判「真」")
        print(f"     最终：{ent2.get('verdict')} | basis={str(ent2.get('basis') or '')[:110]}")
        print(f"     辅证链接：{ent2.get('links') or ent2.get('source')}")
        replies[:], search_results[:] = old_replies, old_results

        EX_BEAR = ('{"checkable":true,"claim":"熊冬眠结束后第一坨屎因脱水很硬、排便痛苦",'
                   '"claim_type":"科普","key_entities":["熊","冬眠"],'
                   '"query_goals":["熊冬眠后粪便是否变硬"],'
                   '"queries":[{"goal":"熊冬眠后粪便是否变硬","query":"熊 冬眠 屎 变硬"}]}')
        J_BEAR = ('{"verdict":"无法判断","supported_parts":[],"unsupported_parts":[],'
                  '"reason":"检索结果只证明「熊科动物存在」，没有任何资料提到冬眠后排便硬度/痛苦"}')
        replies[:] = [EX_BEAR, J_BEAR]
        search_results[:] = [
            {"title": "熊科 - 百度百科", "snippet": "熊科是食肉目下的一个科...", "url": "https://baike.baidu.com/item/熊科"},
        ]
        row_b = {"category": "知识", "score": 7, "source_group": 1, "image_paths": "[]",
                 "image_path": "", "extra": "", "tags": "",
                 "content_text": "熊在冬眠结束了以后就会拉它在冬眠之后的第一坨屎，但是因为它一整个冬天都没有拉屎，它的屎在体内的水分已经被吸干了，所以它冬眠之后拉的这一坨屎其实是一坨很大很多很硬的屎块，也就是说它在拉屎的时候会很痛苦"}
        gb = S._fact_gate_run(row_b)
        entb = S._fact_entry_from_gate(gb)
        print("\n  ── #1873（12-24 11:02 旧版判「真」：只凭「熊科存在 + 像常识」就给真）")
        print("     原文：熊在冬眠结束后拉的第一坨屎因脱水很硬、排便痛苦（真实历史主张）")
        print(f"     检索 1 条「熊科-百度百科」→ 模型判「无法判断」")
        print(f"     最终：{entb.get('verdict')} | basis={str(entb.get('basis') or '')[:150]}")
        print("     → 与旧版对比：只证明「熊存在」不再算支持该主张，证据不足固定标未核验")

        rb = case("#1922（12-24 16:44 不适用：终末机制/游戏讨论，旧版未检索）",
                  "终末机制说明；旧结果=不适用查真假",
                  "终末机制触发后全队伤害提升；这套配队 0+1 就能过深渊",
                  "知识", [E_FALSE], [])
    finally:
        S._cfg = old_cfg
        LF.search_web = old_search
        S._fact_fetch_body = old_fetch
        (sc_local.status_cached, sc_local.resolve_roles, sc_local._chat_raw) = old_loc


# ---------------------------------------------------------------- C. 语义规则
def part_c():
    hr("C. 目标群语义规则模拟（给「模拟目标群:100001」配 5 条规则；只判不投，没碰真实配置）")
    old_cfg = S._cfg
    old_fn = S._policy_llm_hits
    saved = dict(S._POLICY_LLM_CACHE)
    NL = chr(10)
    POL = ("100001:" + NL + "  min_score: 6" + NL + "  semantic_rules:" + NL
           + "    - text: 引战对喷互骂" + NL + "      action: review" + NL
           + "    - text: 求资源" + NL + "      action: deny" + NL + "      mode: literal" + NL
           + "    - text: 锐评游戏机制" + NL + "      action: boost" + NL
           + "    - text: 无意义水梗" + NL + "      action: deny" + NL + "      allow_if_independent: true" + NL
           + "    - text: magnet" + NL + "      action: deny" + NL + "      mode: literal" + NL)
    try:
        S._cfg = {"target_policy": POL, "categories": {}, "score_threshold": 5}
        S._TP_DOC_CACHE.clear()
        S._POLICY_LLM_CACHE.clear()
        docs, errs = sc_config.parse_target_policy(POL)
        print(f"  规则 YAML 校验：{'通过' if not errs else errs}")
        print("  模拟规则：0 引战对喷互骂→review(LLM语义) | 1 求资源→deny(字面) | 2 锐评游戏机制→boost |"
              " 3 无意义水梗→deny(allow_if_independent) | 4 magnet→deny(字面)")

        # 桩：按文本模拟本地 VLM 语义判定命中（真实环境由 _policy_llm_hits 调模型）
        def fake_hits(label, rules, text):
            if "修复" in text or "机制" in text:
                return {2}
            if "对喷" in text or "互骂" in text:
                return {0}
            if "水梗" in text:
                return {3}
            return set()
        S._policy_llm_hits = fake_hits

        def run(name, text, score, llm_note="桩：按关键词模拟模型语义判定（命中对应规则）"):
            ev = S.target_policy_eval("group:100001", {"category": "综合", "score": score,
                                                       "content_text": text})
            print(f"\n  例：{name}")
            print(f"     输入：{text[:66]}{'…' if len(text) > 66 else ''}（分 {score}，最低分 6）")
            print(f"     模型桩：{llm_note}")
            print(f"     → decision={ev['decision']} | score_delta={ev.get('score_delta')} | "
                  f"why={ev.get('why')}")
            if ev.get("notes"):
                print(f"       notes={ev['notes']}")
            return ev

        e1 = run("历史 #2377 原文（锐评游戏机制）", "终于修复了难道说我们某群友真是好游戏。这两个机制真的跟狗屎一样，这回当bug修复了。",
                 5.2)
        assert e1["decision"] == "allow" and abs(float(e1["score_delta"]) - 1.0) < 1e-6
        e2 = run("模拟：群友引战对喷", "两个群友为了动画角色互骂对喷起来了", 7)
        assert e2["decision"] == "review"
        e3 = run("历史 #2350 原文（周深下架讨论；不命中任何规则）", "周深还把这首歌给下了，是没版权了还是下架了", 7,
                 llm_note="桩：模型未命中任何规则")
        assert e3["decision"] == "allow"
        S._policy_llm_hits = lambda label, rules, text: None       # 模拟模型不可用 → 字面回退
        e4 = run("模拟：求资源（模型不可用，字面回退命中规则 1）", "求资源 大佬带带这个番", 8,
                 llm_note="桩：模型不可用 → 回退字面匹配")
        assert e4["decision"] == "deny"
        e5 = run("历史 #2346 原文（magnet 磁力链，字面命中规则 4）", "magnet:?xt=urn:btih:777af86cf90fe229e537dbc40f2b5dfd",
                 8, llm_note="桩：模型不可用 → 回退字面匹配")
        assert e5["decision"] == "deny"
        S._policy_llm_hits = fake_hits
        e6 = run("模拟：无意义水梗 + 高分（allow_if_independent 生效）", "无意义水梗 但是确实好笑的离谱", 8)
        assert e6["decision"] == "allow"
        e7 = run("模拟：无意义水梗 + 低分（无独立看点）", "无意义水梗 水水水", 5)
        assert e7["decision"] == "deny"
    finally:
        S._cfg = old_cfg
        S._policy_llm_hits = old_fn
        S._POLICY_LLM_CACHE.clear()
        S._POLICY_LLM_CACHE.update(saved)
        S._TP_DOC_CACHE.clear()


if __name__ == "__main__":
    part_a()
    part_b()
    part_c()
    print("\nDEMO DONE（全部离线，没有向任何真实群发送消息、没有调用真实搜索/真实模型）")
