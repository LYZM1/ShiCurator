# -*- coding: utf-8 -*-
"""2026-12-20 第 6/7 条：内置黑名单（编码分发/只读/隐藏域名）+ 白名单扩展 + 比对加速。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import sc_linkfetch as LF
import sc_linkguard as G
import shicurator as S


def main():
    old_cfg = S._cfg
    old_expand = LF.expand_short
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = sc_config.normalize(sc_config.defaults())
            cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                        "log_file": os.path.join(tmp, "t.log")})
            S._cfg = cfg

            # ---------- 内置黑名单：编码分发、只读、后缀边界 ----------
            bl = G.builtin_blacklist()
            assert isinstance(bl, frozenset) and len(bl) == 53, (type(bl), len(bl))
            try:
                bl.add("x.example")
                raise AssertionError("内置黑名单不该能改")
            except AttributeError:
                pass
            src = open(G.__file__, encoding="utf-8").read()
            assert "bestgore" not in src.lower() and "falundafa" not in src.lower(), "源码不应出现明文域名"
            assert G.is_builtin("www.bestgore.com") and G.is_builtin("bestgore.com")
            assert G.is_builtin("a.b.bestgore.com")
            assert not G.is_builtin("notbestgore.com") and not G.is_builtin("bestgore.com.evil.example")
            print("  ok 内置黑名单编码随仓库分发、只读、后缀边界")

            # ---------- 命中内置黑名单：一票否决，不暴露域名 ----------
            lp = cfg["link_policy"]
            lp.update({"unknown_action": "review", "local_review_enabled": False,
                       "cloud_review_enabled": False, "expand_short_links": False,
                       "blacklist": ["evil-club.example"], "whitelist": []})
            cfg["image_link_gate"] = {"mode": "risky", "unknown_risky": True}
            g = S._link_gate_run(["https://www.bestgore.com/v/1"], body="", ocr_all="")
            assert g["action"] == "veto" and g.get("hidden") is True and g["links"] == [], g
            assert "bestgore" not in g["why"].lower() and "内置黑名单" in g["why"], g
            g = S._link_gate_run(["https://bestgore.com"], body="", ocr_all="")
            assert g["action"] == "veto" and g.get("hidden") is True, g
            # 黑名单先于白名单：即使用户把内置域名加进白名单也豁免不了
            lp["whitelist"] = ["bestgore.com"]
            g = S._link_gate_run(["https://www.bestgore.com/x"], body="", ocr_all="")
            assert g["action"] == "veto" and g.get("hidden") is True, g
            lp["whitelist"] = []
            # 用户追加黑名单仍可用（且不能删内置项）
            g = S._link_gate_run(["https://sub.evil-club.example/x"], body="", ocr_all="")
            assert g["action"] == "veto" and not g.get("hidden"), g
            bl_pool, _ = S._lp_pool("blacklist")
            assert len(bl) == 53 and bl.issubset(bl_pool) and "evil-club.example" in bl_pool
            print("  ok 内置黑名单命中隐藏域名一票否决；用户白名单豁免不了；用户追加可用")

            # ---------- 短链展开后命中内置黑名单：同样隐藏 ----------
            lp["expand_short_links"] = True
            LF.expand_short = lambda u, timeout=8.0: ("https://www.bestgore.com/after", True)
            g = S._link_gate_run(["http://t.cn/abc"], body="", ocr_all="")
            assert g["action"] == "veto" and g.get("hidden") is True and g["links"] == [], g
            assert "bestgore" not in g["why"].lower() and "短链展开后" in g["why"], g
            LF.expand_short = old_expand
            lp["expand_short_links"] = False
            print("  ok 短链展开后命中内置黑名单 → 隐藏否决")

            # ---------- 白名单扩展：常见网站直接豁免；陌生站不豁免 ----------
            wl, _ = S._lp_pool("whitelist")
            assert len(wl) >= 400, len(wl)
            for u in ("https://www.zhihu.com/question/1", "https://v.douyin.com/abc",
                      "https://mp.weixin.qq.com/s/xyz", "https://www.bilibili.com/video/BV1",
                      "https://www.jd.com/item/1", "https://www.taobao.com/x",
                      "https://www.xiaohongshu.com/explore/1", "https://weibo.com/1/x"):
                g = S._link_gate_run([u], body="", ocr_all="")
                assert g["action"] == "pass" and "豁免" in g["why"], (u, g)
            g = S._link_gate_run(["https://some-strange-site.example/page"], body="", ocr_all="")
            assert g["action"] == "review", g
            g = S._link_gate_run(["https://t.me/somechannel"], body="", ocr_all="")
            assert g["action"] == "block" and "风险特征" in g["why"], g
            print("  ok 白名单扩展到 %d 主域；引流域名按风险特征直接拦截跳过" % len(wl))

            # ---------- host 后缀匹配：集合/列表口径一致，evil- 不冒充 ----------
            pool = {"example.com", "foo.example.org", "bilibili.com"}
            for h in ("example.com", "a.example.com", "a.b.example.org", "evil-example.com",
                      "notbilibili.com", "x.bilibili.com", "example.com.evil.org", ""):
                a = S._host_match(h, pool)
                b = LF.host_match(h, pool)
                c = S._host_match(h, list(pool))
                assert a == b == c, (h, a, b, c)

            # ---------- 风险词合并正则：一次扫描，去重、最多 3 个 ----------
            ws = S._risk_words_in("这里说赌博，还有开票和代开、发票，以及 porn 和 casino，再写一次赌博")
            assert len(ws) == 3 and len(set(ws)) == 3, ws
            assert ws[0] in ("赌", "赌博"), ws
            assert S._risk_words_in("普通聊天内容") == []
            print("  ok _host_match 快慢路径等价 + 风险词合并正则去重限 3")
    finally:
        S._cfg = old_cfg
        LF.expand_short = old_expand
    print("全部通过")


if __name__ == "__main__":
    main()
