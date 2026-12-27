# -*- coding: utf-8 -*-
"""2026-12-27 审核通知 / 敏感处置回归。

覆盖：
  1) 涉未成年：只有三次元性化才直接拦截；二次元/动漫画风走隔离区（保留原图，送审）；
  2) 云端高置信纯血腥（非虚构、主体即卖点）→ 直接拦截，只做消息通知；
  3) 原内容兜底：仅 blocked 才不发原图；隔离中的二次元涉未成年照常推原图；
  4) 连发单条遵守审核通知模式：content/direct 原消息直发（文字+图按原顺序），
     card 才拼合并卡；一条原消息一个节点、段顺序不拆散；
  5) 审核消息 / 重建消息带「敏感原因：…」，不再落成「隔离中」；
  6) 查真假「未核验原因：」不再重复两次。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import sc_safety
import shicurator as S

OK_N = 0


def chk(cond, msg):
    global OK_N
    if cond:
        OK_N += 1
        print("  [ OK ]", msg)
    else:
        print("  [FAIL]", msg)
        raise AssertionError(msg)


def main():
    old = S._cfg
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"),
                    "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log")})
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()

        # ---------- 1. 涉未成年：三次元才直拦，二次元走隔离 ----------
        print("== 1. 涉未成年处置口径 ==")
        d_anime = sc_safety.decide("色情", "main", False, cfg, codes=["minor"],
                                   minor=True, anime=True, minor_from_image=True,
                                   visual_sexual=True)
        chk(d_anime["status"] == "quarantined" and d_anime["code"] == "minor",
            f"二次元/动漫 + 涉未成年性化线索 → 隔离（不直拦）：{d_anime['status']}")
        d_3d = sc_safety.decide("色情", "main", False, cfg, codes=["minor"],
                                minor=True, anime=False, minor_from_image=True,
                                visual_sexual=True)
        chk(d_3d["status"] == "blocked" and d_3d["code"] == "minor",
            f"三次元 + 性化 + 涉未成年 → 直接拦截：{d_3d['status']}")
        d_3d_soft = sc_safety.decide("色情", "side", False, cfg, codes=["minor"],
                                     minor=True, anime=False, news=True)
        chk(d_3d_soft["status"] == "quarantined",
            "三次元报道体/非性化线索 → 隔离区人工确认（不直拦）")
        # 二次元只命中 minor，不因其它背景码被错杀成直拦
        d_anime2 = sc_safety.decide("色情", "main", False, cfg, codes=["minor"],
                                    minor=True, anime=True)
        chk(d_anime2["status"] == "quarantined", "二次元仅命中涉未成年 → 隔离")

        # ---------- 2. 云端高置信纯血腥 → 直接拦截 ----------
        print("== 2. 云端高置信纯血腥 ==")
        _cat_bak = cfg["categories"]["血腥"]["enabled"]
        cfg["categories"]["血腥"]["enabled"] = True   # 排除「分类已关=一刀切拦截」干扰
        g_off = sc_safety.decide("血腥", "main", False, cfg, codes=[])
        chk(g_off["status"] == "quarantined", f"普通血腥主体 → 隔离：{g_off['status']}")
        g_on = sc_safety.decide("血腥", "main", False, cfg, codes=[], cloud_gore_block=True)
        chk(g_on["status"] == "blocked" and g_on["code"] == "gore"
            and "只做消息通知" in g_on["why"],
            f"云端高置信纯血腥 → 直接拦截、只做消息通知：{g_on['status']} {g_on['why']}")
        g_fic = sc_safety.decide("血腥", "main", True, cfg, codes=[], cloud_gore_block=True)
        chk(g_fic["status"] != "blocked" and g_fic["code"] != "gore",
            f"虚构血腥不直拦（不进 gore 直拦分支）：{g_fic['status']}")
        g_side = sc_safety.decide("血腥", "side", False, cfg, codes=[], cloud_gore_block=True)
        chk(g_side["status"] == "quarantined", "血腥只是附带（side）→ 隔离，不直拦")
        cfg["categories"]["血腥"]["enabled"] = _cat_bak

        # ---------- 3. 原内容兜底：只有 blocked 才不发原图 ----------
        print("== 3. 原内容兜底只挡 blocked ==")

        def mk(status, cat, reason, **kw):
            return S.save_candidate(0, 100, category=cat, score=0, reason=reason,
                                    roast="", local={}, keywords=[], ocr_text="",
                                    route=status, engine="test", status=status, **kw)

        c_q2d = mk("quarantined", "二次元图", "疑似涉未成年（二次元）→ 隔离",
                   block_reason="minor", sensitive_kind="色情")
        chk(S._review_orig_block_reason(c_q2d) == "",
            "隔离中的二次元素涉未成年：原图照常推送审核群（人工要看图判断）")
        c_b3d = mk("blocked", "二次元图", "疑似涉未成年·三次元性化 → 拦截",
                   block_reason="minor", sensitive_kind="色情")
        _r3 = S._review_orig_block_reason(c_b3d)
        chk("涉未成年已拦截" in _r3 and "不外发" in _r3,
            f"三次元性化涉未成年已拦截：不发原图（{_r3}）")
        c_bg = mk("blocked", "血腥", "云端模型高置信确认纯血腥 → 直接拦截、只做消息通知",
                  block_reason="gore", sensitive_kind="血腥")
        chk("已拦截条目" in S._review_orig_block_reason(c_bg),
            "云端高置信纯血腥已拦截：只发审核消息，不发原图")
        c_qg = mk("quarantined", "血腥", "主体·血腥 → 隔离",
                  block_reason="gore", sensitive_kind="血腥")
        chk(S._review_orig_block_reason(c_qg) == "", "隔离中的血腥：原图照常推送审核群")

        # ---------- 4. 连发单条遵守审核通知模式 ----------
        print("== 4. 连发单条（文字+图）原格式 ==")
        calls = []
        _orig_nr, _orig_cat, _orig_bun = S.notify_review, S._cand_category, S._bundle_review_nodes
        try:
            S.notify_review = lambda *a, **k: (calls.append((a, k)) or True)
            S._cand_category = lambda cid: ""
            evt = {"message": [
                {"type": "text", "data": {"text": "美国AI已经失控 现在可以自己生孩子了 机器婴儿"}},
                {"type": "image", "data": {"file": "x.jpg"}}]}
            _base_rev = dict(cfg.get("review") or {})
            S._cfg = dict(cfg)
            S._cfg["review"] = dict(_base_rev, default_mode="content", modes={})
            S._notify_agg_bundle("审核消息", evt, [os.path.join(tmp, "img", "a.jpg")], cid=0)
            a, k = calls[-1]
            chk(k.get("nodes") is None,
                "content 模式：不打包成「群聊的聊天记录」合并卡")
            chk(k.get("orig_segments") == evt["message"]
                and "美国AI已经失控" in (k.get("orig_text") or ""),
                "content 模式：按原始段顺序直发（文字 + 图在同一条消息里）")
            calls.clear()
            S._cfg["review"] = dict(_base_rev, default_mode="direct", modes={})
            S._notify_agg_bundle("审核消息", evt, [os.path.join(tmp, "img", "a.jpg")], cid=0)
            a, k = calls[-1]
            chk(k.get("nodes") is None and k.get("orig_segments") == evt["message"],
                "direct 模式：审核消息 + 原消息直发，不打包卡片")
            calls.clear()
            S._cfg["review"] = dict(_base_rev, default_mode="card", modes={})
            S._bundle_review_nodes = lambda e, budget=200: [{"type": "node", "data": {}}]
            S._notify_agg_bundle("审核消息", evt, [], cid=0)
            a, k = calls[-1]
            chk(bool(k.get("nodes")), "card 模式：才拼合并卡（节点）")
        finally:
            S.notify_review, S._cand_category, S._bundle_review_nodes = _orig_nr, _orig_cat, _orig_bun
            S._cfg = cfg
        # 原消息一段图文 = 一个节点、段顺序保留（不拆成两个节点）
        from PIL import Image
        p1 = os.path.join(tmp, "img", "n1.png")
        Image.new("RGB", (40, 30), "red").save(p1)
        _orig_dl = S.download_images
        try:
            S.download_images = lambda segs, cap=200: [p1]
            _bsegs = {"message": [
                {"type": "text", "data": {"text": "图在上文字在下"}},
                {"type": "image", "data": {"file": "n1"}}]}
            _nodes = S._bundle_review_nodes(_bsegs)
            chk(len(_nodes) == 1, f"一条原消息（文字+图）= 1 个卡节点（实际 {len(_nodes)}）")
            _ct = (_nodes[0].get("data") or {}).get("content") or []
            chk([x.get("type") for x in _ct] == ["text", "image"],
                f"节点内段顺序保留 text→image：{[x.get('type') for x in _ct]}")
        finally:
            S.download_images = _orig_dl

        # ---------- 5. 敏感原因（审核消息 / 重建消息） ----------
        print("== 5. 敏感原因 ==")
        _t = S._review_text(None, category="敏感", score=None,
                            reason="图内文字命中敏感词：共产党（只提到「共产党」，没有攻击/煽动/宣扬/传播动作）",
                            group_name="g", group=100, nickname="n",
                            title="图内文字隔离", cid=0,
                            layer="本地词库规则（敏感词）",
                            rule="图内文字命中敏感词：共产党")
        chk("敏感原因：图内文字命中敏感词：共产党" in _t,
            "审核消息固定带「敏感原因：…」行")
        c_ocr = mk("quarantined", "敏感",
                   "图内文字命中敏感词：共产党（只提到「共产党」，没有攻击/煽动/宣扬/传播动作）"
                   "（只提到红线专名、没有攻击/煽动动作，先留档）")
        _rt = S._review_rebuild_text(c_ocr)
        chk("敏感原因：图内文字命中敏感词：共产党" in _rt,
            "重建审核消息从理由里恢复「敏感原因」")
        chk("敏感原因：隔离中" not in _rt, "不再拿状态词「隔离中」顶替敏感原因")

        # ---------- 6. 查真假未核验原因不重复 ----------
        print("== 6. 查真假未核验原因去重 ==")
        _fq = S._fact_quote_text({"verdict": "未核验",
                                  "basis": "未核验原因：已检索到 4 条结果，但判定模型不可用（超时）",
                                  "mode": "api", "links": []})
        chk(_fq.count("未核验原因：") == 1 and "未核验原因：未核验原因：" not in _fq,
            "引用查真假只出现一次「未核验原因：」")
        chk("来源类型：API 搜索" in _fq, "搜索来源类型显示为「API 搜索」")

        # ---------- 7. 连发「单图 + 单图」按原消息逐条直发 ----------
        print("== 7. 连发原消息逐条直发 ==")
        p2 = os.path.join(tmp, "img", "n2.png")
        Image.new("RGB", (36, 28), "blue").save(p2)
        _evt2 = {
            "message": [
                {"type": "image", "data": {"file": "a.jpg"}},
                {"type": "image", "data": {"file": "b.jpg"}},
            ],
            "_agg": {"parts": 2, "images": 2, "texts": 0, "has_text": False,
                     "unit_counts": [1, 1]},
            "_bundle_segs": [[{"type": "image", "data": {"file": "a.jpg"}}],
                             [{"type": "image", "data": {"file": "b.jpg"}}]],
        }
        _g = S._agg_orig_groups(_evt2)
        chk(len(_g) == 2 and len(_g[0]) == 1 and len(_g[1]) == 1,
            f"连发按原消息分出 2 组：{[len(x) for x in _g]}")
        _dl2 = S.download_images
        try:
            S.download_images = lambda segs, cap=200: (
                [p1] if segs and "a.jpg" in str(segs) else [p2])
            _n2 = S._bundle_review_nodes(_evt2)
            chk(len(_n2) == 2, f"卡片模式：一条原消息一个节点（实际 {len(_n2)}）")
        finally:
            S.download_images = _dl2

        # 真实走一遍 notify_review（content 模式）→ 审核群应收到 2 条消息，每条 1 张图
        sent_msgs = []

        class _FakeOB:
            @staticmethod
            def call(act, payload, timeout=30):
                sent_msgs.append((act, payload))
                return {"message_id": len(sent_msgs)}

        _orig_ob, _orig_cat2, _orig_block = S.OB, S._cand_category, S._review_orig_block_reason
        try:
            S.OB = _FakeOB
            S._cand_category = lambda cid: ""
            S._review_orig_block_reason = lambda cid: ""
            _c2 = dict(cfg)
            _c2["review"] = dict(_base_rev, default_mode="content", modes={})
            _c2["sensitive"] = dict(_c2.get("sensitive") or {}, staging_channel="group")
            _c2["review_group"] = 999001
            _c2["image_send_delay_ms"] = 0
            S._cfg = _c2
            ok7 = S.notify_review(
                "审核消息", [p1, p2],
                orig_text="", orig_segments=_evt2["message"],
                orig_groups=_g, cid=0)
            _gm = [pl["message"] for act, pl in sent_msgs if act == "send_group_msg"]
            chk(ok7 and len(_gm) == 2,
                f"content 模式：连发 2 条 → 审核群收到 2 条消息（实际 {len(_gm)}）")
            chk(all(len(m) == 1 and m[0].get("type") == "image" for m in _gm),
                "每条原消息只带自己那张图（不再一条消息塞两张）")
        finally:
            S.OB, S._cand_category, S._review_orig_block_reason = _orig_ob, _orig_cat2, _orig_block
            S._cfg = cfg

    S._cfg = old
    print(f"\n全部通过（{OK_N} 项）")


if __name__ == "__main__":
    main()
