# -*- coding: utf-8 -*-
"""2026-12-20 第 9/10 条：拉人头/活动助力硬闸（网易云邀请助力被本地定稿投放）
+ 本地定稿理由为空（只读 comment、没读模型写的 why）。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import sc_lex
import sc_local
import shicurator as S

NETEASE_BOOST = (
    "明镜979邀请你为TA助力（一起来解锁十周年音乐故事） "
    "https://y.music.163.com/ph/689CJetS-bass/radsjl/landing?full_screen=true&market=tab"
    "&nm_style=sbt&encodeInviterUserId=d2dc7e2024b274cb5835b5fd825edce3fdbab56a42ed4d6babf64"
    "dcdaaa58464&inviterNickname=%E6%98%8E%E9%95%9C979&invitePurpose=medal"
)


def main():
    old_cfg = S._cfg
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = sc_config.normalize(sc_config.defaults())
            cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                        "log_file": os.path.join(tmp, "t.log")})
            S._cfg = cfg
            S.init_db()
            cfg["link_policy"] = {"unknown_action": "review", "local_review_enabled": False,
                                  "cloud_review_enabled": False}
            cfg["image_link_gate"] = {"mode": "risky", "unknown_risky": True}

            # ---------- 拉人头/助力话术正例 ----------
            for t in (NETEASE_BOOST,
                      "https://y.music.163.com/ph/landing?inviteCode=abc123",
                      "帮我砍一刀，差 0.01 元",
                      "拼多多邀请码 123456，填我的码",
                      "给TA助力解锁新皮肤",
                      "来帮我投票，谢谢大家"):
                r = sc_lex.boost_hit(t)
                assert r["hit"], f"should hit: {t[:30]} -> {r}"
            print("  ok 助力/砍一刀/邀请码/投票 全部命中")

            # ---------- 日常话不算拉人头（不能误杀） ----------
            for t in ("为梦想助力，高考加油", "我邀请你一起吃饭", "邀请你参加我的婚礼",
                      "组队开黑吗，差一个人", "拼单买奶茶有吗",
                      "https://www.bilibili.com/video/BV1xx",
                      "https://y.music.163.com/m/song?id=12345"):
                r = sc_lex.boost_hit(t)
                assert not r["hit"], f"false positive: {t} -> {r}"
            print("  ok 日常话/普通链接不误杀")

            # ---------- 链接参数识别（白名单域名也要看参数） ----------
            assert sc_lex.boost_link_hit(NETEASE_BOOST)["hit"]
            assert sc_lex.boost_link_hit("https://x.example/a?inviterUserId=1")["hit"]
            assert not sc_lex.boost_link_hit("https://www.bilibili.com/x?a=1")["hit"]

            # ---------- 链接审查：白名单域名的邀请链接直接拦截跳过（不豁免、不转审） ----------
            g = S._link_gate_run(["https://y.music.163.com/ph/landing?inviteCode=abc&x=1"])
            assert g["action"] == "veto", g
            assert "邀请" in g["why"] and "直接拦截" in g["why"], g
            g = S._link_gate_run(["https://y.music.163.com/m/song?id=12345"])
            assert g["action"] == "pass", g
            g = S._link_gate_run(["https://www.bilibili.com/video/BV1xx"])
            assert g["action"] == "pass", g
            print("  ok 白名单 + 邀请参数 → 直接拦截跳过（不转审）；普通白名单链接照常放行")

            # ---------- 本地定稿理由：优先 why，再拼 comment ----------
            assert S._local_reason({"why": "分享十周年活动链接", "comment": ""}) == "分享十周年活动链接"
            assert S._local_reason({"why": "", "comment": "影视截图｜过场"}) == "影视截图｜过场"
            assert S._local_reason({"why": "够新鲜", "comment": "影视截图｜过场"}) == "影视截图｜过场｜够新鲜"
            assert S._local_reason({"why": "", "comment": ""}) == ""
            assert S._local_reason({"why": "a" * 100}) == "a" * 80
            print("  ok 本地定稿理由取 why（不再「无理由」）")

            # ---------- 本地裁判提示词里写明拉人头要低分 ----------
            sysp = sc_local._build_system(["见闻", "知识"], {})
            assert "拉人头" in sysp and "助力" in sysp
            print("  ok 本地裁判系统提示词含拉人头判广告低分规则")
            print("全部通过")
    finally:
        S._cfg = old_cfg


if __name__ == "__main__":
    main()
