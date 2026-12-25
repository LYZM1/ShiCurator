# -*- coding: utf-8 -*-
"""2026-12-26 第九轮：连发原子性 + 聚合内嵌套记录不连坐 + 只发原内容开关并入默认模式块。

真实案例（旺仔码头 02:32:40）：
  [split] 连发 2 条 / 8 张图 → 不同史 3 组：1 张 / 5 张 / 2 张
  其中一条「单条消息含 7 张图」被从中间切开（5+2），违反单条消息原子性。
另：02:27:52 连发聚合里夹着嵌套聊天记录卡 → 整包进 compress_forward 崩了，连同梭子 10 张图一起丢。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sc_config
import sc_aggregate
import shicurator as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def chk(ok, msg):
    print(("  [ OK ] " if ok else "  [FAIL] ") + msg)
    if not ok:
        FAILS.append(msg)


def _read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


def main():
    print("=== 1. 单元边界（按原始每条消息） ===")
    # 8 张图：第 1 条消息 1 张；第 2 条消息 7 张（内部 5 张二次元美图带字 + 2 张搞笑带字）
    segs = [{"type": "image", "data": {"file": f"f{i}.jpg"}} for i in range(8)]
    evt = {"message": segs,
           "_agg": {"parts": 2, "images": 8, "texts": 0, "unit_counts": [1, 7]}}
    us = S._agg_seg_units(evt)
    chk([len(u) for u in us] == [1, 7], "_agg_seg_units 按 unit_counts 切回 1+7 两条原消息")
    iu = S._agg_img_units(evt)
    chk(iu == [[0], [1, 2, 3, 4, 5, 6, 7]], "_agg_img_units：第1条占图0，第2条占图1-7")
    chk(S._agg_seg_units({"message": segs, "_agg": {"parts": 2}}) == [],
        "没有 unit_counts（老事件）时返回 []")

    print("=== 2. _burst_split_groups 以消息为最小单位 ===")
    kinds = (["二次元图"] + ["二次元美图"] * 5 + ["搞笑"] * 2)
    judges = [{"category": c, "score": 8.0, "score_kind": "model"} for c in kinds]
    ocr = ["带字说明很长很长很长" * 3] * 8
    g = S._burst_split_groups(judges, ocr, [[0], [1, 2, 3, 4, 5, 6, 7]])
    chk(g == [[0], [1, 2, 3, 4, 5, 6, 7]],
        "2 条消息（1 张 / 7 张混型）按消息分组 → [[0],[1..7]]，不再切成 1/5/2")
    chk(S._burst_split_groups(judges, ocr, [list(range(8))]) == [],
        "单条消息 8 张混型图 → 保持原子性，不拆")
    _j2 = [{"category": "二次元美图", "score": 8.0, "score_kind": "model"},
           {"category": "搞笑", "score": 8.0, "score_kind": "model"},
           {"category": "二次元美图", "score": 8.0, "score_kind": "model"},
           {"category": "搞笑", "score": 8.0, "score_kind": "model"}]
    chk(S._burst_split_groups(_j2, ocr[:4], [[0, 1], [2, 3]]) == [],
        "两条消息且内部史组成完全相同（都是美图+搞笑混型）→ 不拆（保守整包）")

    print("=== 3. _maybe_split_burst 真实回归（1 条 1 图 + 1 条 7 图混型） ===")
    old_cfg = S._cfg
    old_jr, old_recon, old_pse = S.sc_local.joint_review, S.sc_ocr.recon, S.process_source_event
    got = []
    try:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg["local_model"]["enabled"] = True
        cfg["ocr"]["enabled"] = True
        S._cfg = cfg
        S.process_source_event = lambda e: got.append(e)
        S.sc_ocr.recon = lambda p, cfg=None: {"text": "带字说明很长很长很长" * 3}
        _jm = {}
        for i, c in enumerate(kinds):
            _jm[f"p{i}"] = {"category": c, "score": 8.0, "score_kind": "model"}
        S.sc_local.joint_review = lambda p, *a, **k: {
            "ok": True, "judge": dict(_jm[p]), "safety": {"verdict": "ok"}}
        evt2 = {"post_type": "message", "message_type": "group", "group_id": 1, "user_id": 2,
                "self_id": 9, "message": list(segs), "sender": {"nickname": "PHOENIX"},
                "_agg": {"parts": 2, "images": 8, "texts": 0, "has_text": False,
                         "unit_counts": [1, 7], "forward": False, "context": []}}
        res = S._maybe_split_burst(evt2, [f"p{i}" for i in range(8)], evt2["message"], 1, "群1", "", None)
        chk(res is True and len(got) == 2, "拆成 2 个子事件（按原消息 2 条），不是 3 组")
        chk([len(e["message"]) for e in got] == [1, 7]
            and [len(e.get("_pre_images") or []) for e in got] == [1, 7],
            "第1组 1 张、第2组 7 张（7 张完整保留在同一子事件里）")
        chk([e["_agg"]["batch"] for e in got] == [{"of": 1, "total": 2}, {"of": 2, "total": 2}],
            "batch 提示按 2 组编号")

        # 单条消息混型（即使 parts 伪造成 2）→ 也不拆，且不调模型
        called = []
        old_jr2 = S.sc_local.joint_review
        S.sc_local.joint_review = lambda *a, **k: (called.append(1), {"ok": True})[1]
        got.clear()
        evt3 = dict(evt2)
        evt3["_agg"] = {"parts": 2, "images": 8, "texts": 0, "has_text": False,
                        "unit_counts": [8], "forward": False, "context": []}
        res3 = S._maybe_split_burst(evt3, [f"p{i}" for i in range(8)], evt3["message"], 1, "群1", "", None)
        S.sc_local.joint_review = old_jr2
        chk(res3 is False and not got and not called,
            "单条消息 8 张图（unit_counts=[8]）→ 直接判为原子，不拆也不白跑模型")
    finally:
        S._cfg = old_cfg
        S.sc_local.joint_review, S.sc_ocr.recon = old_jr, old_recon
        S.process_source_event = old_pse

    print("=== 4. 聚合器写入 unit_counts ===")
    cfg = sc_config.normalize(sc_config.defaults())
    cfg["aggregate"]["enabled"] = True
    agg = sc_aggregate.Aggregator(lambda: cfg)

    def msg(segs):
        return {"post_type": "message", "message_type": "group", "group_id": 77, "user_id": 5,
                "self_id": 9, "message": segs, "sender": {"nickname": "甲"}}
    im = lambda n: [{"type": "image", "data": {"file": f"{n}.jpg"}} for _ in range(1)]
    agg.feed(msg(im(1) + im(2)))   # 第 1 条 2 张图
    agg.feed(msg(im(3)))           # 第 2 条 1 张图
    buf = agg._bufs[(77, 5)]
    buf["last_ts"] = time.time() - 60
    out = agg.tick()
    chk(len(out) == 1 and out[0]["_agg"]["parts"] == 2
        and out[0]["_agg"]["unit_counts"] == [2, 1],
        "聚合 flush 带 unit_counts=[2,1]（原消息段数边界不丢）")

    print("=== 5. 连发里夹合并记录/嵌套记录：按原消息拆开，不连坐 ===")
    XML = ("<?xml version='1.0' encoding='UTF-8' standalone=\"yes\"?> "
           '<msg serviceID="35" templateID="1" action="viewMultiMsg" brief="[聊天记录]" '
           'm_fileName="abc" m_resid="" tSum="3" flag="3">'
           '<item layout="1"><title color="#000000" size="34">群聊的聊天记录</title>'
           '<title color="#777777" size="26">群友1: [图片]</title><hr></hr>'
           '<summary color="#808080">查看3条转发消息</summary></item></msg>')
    old_cfg2, old_ob = S._cfg, S.OB
    cap = []
    try:
        cfg2 = sc_config.normalize(sc_config.defaults())
        cfg2["source_groups"] = [1]
        S._cfg = cfg2
        S.OB = None
        _orig = S.process_source_event
        S.process_source_event = lambda e: cap.append(e)
        # 用原始函数主动跑一次（内部递归调用被上面的 lambda 拦截）
        import types
        # 取未打补丁的原函数：直接用模块里保存的引用
        _real = ORIG_PSE
        ev = {"post_type": "message", "message_type": "group", "group_id": 1, "user_id": 2,
              "self_id": 9, "message_id": 12345, "time": int(time.time()),
              "sender": {"nickname": "甲"},
              "message": [{"type": "xml", "data": {"data": XML}},
                          {"type": "image", "data": {"file": "a.jpg"}},
                          {"type": "image", "data": {"file": "b.jpg"}}],
              "_agg": {"parts": 2, "images": 2, "texts": 0, "has_text": False,
                       "unit_counts": [1, 2], "span": 5.0, "why": "纯图静默 10s",
                       "forward": False, "context": []}}
        _real(ev)
        chk(len(cap) == 2, "连发 2 条里第 1 条是嵌套记录卡 → 按原消息拆成 2 个子事件处理")
        if len(cap) == 2:
            chk(any(isinstance(s, dict) and s.get("type") == "xml" for s in cap[0]["message"])
                and len(cap[0]["message"]) == 1 and cap[0]["_agg"]["forward"] is True,
                "第 1 条（嵌套记录卡）单独一条子事件，标记 forward=True")
            chk(len(cap[1]["message"]) == 2
                and all(s.get("type") == "image" for s in cap[1]["message"])
                and cap[1]["_agg"]["images"] == 2 and cap[1]["_agg"]["forward"] is False,
                "第 2 条（2 张普通图）照常进判定流程，不被合并记录连坐")
            chk([e["_agg"]["batch"] for e in cap] == [{"of": 1, "total": 2}, {"of": 2, "total": 2}],
                "子事件带 of/total 批次提示")
    finally:
        S._cfg, S.OB = old_cfg2, old_ob
        S.process_source_event = ORIG_PSE

    print("=== 6. 面板：只发原内容开关并入默认模式块 + 默认模式块移到卡片上面 ===")
    appjs = _read("web/app.js")
    css = _read("web/style.css")
    chk("function reviewContentOnlyCtl(" in appjs
        and "reviewContentOnlyCtl(draw)" in appjs and "reviewContentOnlyCtl()" in appjs
        and "_syncContentOnlyChk" in appjs and ".rm-co {" in css,
        "新增只发原内容开关控件（复选框 + 说明折叠），左栏卡片与审核页共用")
    chk("const defBlock = el(\"div\", \"rm-defblock\")" in appjs
        and "defBlock.appendChild(defRow)" in appjs
        and "defBlock.appendChild(coCtl)" in appjs
        and "c[0].appendChild(defRow)" not in appjs,
        "左栏卡片：开关并入默认模式块（defBlock）；审核页三栏卡片不再重复默认模式")
    _i_aud = appjs.find("function renderAuditPage()")
    _i_def = appjs.find("host.appendChild(defWrap)", _i_aud)
    _i_rm = appjs.find("host.appendChild(rmWrap)", _i_aud)
    _i_grp = appjs.find('_sumSection("audit"', _i_aud)
    chk(0 < _i_aud < _i_def < _i_rm < _i_grp,
        "审核汇总页顺序：审核群通知默认模式块（含只发原内容开关）→ 审核通知模式卡片 → 5 组配置")
    chk('_fieldDef("review.default_mode")' in appjs and ".audit-def" in css,
        "审核页默认模式块用 schema 字段渲染，样式已加")
    _ap = [f["path"] for g in sc_config.audit_schema() for f in g["fields"]]
    chk("review.group_content_only" not in _ap and "review.default_mode" not in _ap,
        "这两个字段不再作为普通配置行出现在 5 组里（已挪到顶部默认模式块）")
    _fields = {f["path"]: f for _, f in sc_config.all_fields()}
    chk(_fields["review.group_content_only"].get("hidden") is True,
        "group_content_only 设 hidden（由自定义控件渲染，不重复露脸）")

    print()
    if FAILS:
        print("FAILS:", len(FAILS))
        for x in FAILS:
            print(" -", x)
        sys.exit(1)
    print("test_20261226_round9 ALL OK")


if __name__ == "__main__":
    ORIG_PSE = S.process_source_event
    main()
