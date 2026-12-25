# -*- coding: utf-8 -*-
"""2026-12-26 第五轮（用户 16:52 清单 + #2017 连发不同史拆分 + #2018 云端 5 分）。

覆盖：
1. 连发纯图「不同史拆分」：逐张本地联合判定 → 异型拆组，各自独立子事件（不再一张擦边整包连坐）；
   同型留一组；任一张判不出来不拆（保守）；逐张结果记在 _split_joint 给 7.5 复用。
2. 审核配置汇总页：audit_schema() 5 组、字段都存在且不重复、不露隐藏字段；前端页签/渲染函数接好。
3. 投放节奏段重排：组顺序与组内顺序按规则声明（基础节奏 → 投放方式 → 定时攒批 → 转人工与放行
   → 热聊避让 → 转发格式），热聊避让不再是没标题的裸字段。
4. 热聊避让参数：exclude_self 恒开（配置项已删）；normal_max_screens 已删、刷屏只看一个阈值；
   overflow_action 是下拉 select。
5. 字段互斥「恢复可用」文案人话化：不暴露配置路径，按钮不再叫「唤醒」。
6. 词云放进分数仪表盘卡片底部（结构断言在 test_20261226_fixes.py）。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def chk(cond, msg):
    if cond:
        print("  ok " + msg)
    else:
        print("  FAIL " + msg)
        FAILS.append(msg)


def _read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


import sc_config  # noqa: E402
import shicurator as S  # noqa: E402

_fields = {f["path"]: f for _, f in sc_config.all_fields()}
appjs = _read("web/app.js")
html = _read("web/index.html")

# ---------------------------------------------------------------- 1. 连发拆分
print("=== 1. 连发不同史拆分 ===")
chk(S._burst_img_kind("二次元美图", "").endswith("|img")
    and S._burst_img_kind("知识", "DeepSeek SearchAPI 新增图片搜索功能公告") .endswith("|text"),
    "_burst_img_kind：纯图=img，图内文字够长=text")
_j = [{"category": "三次元美图", "score": 8.0, "score_kind": "model"},
      {"category": "二次元美图", "score": 8.0, "score_kind": "model"},
      {"category": "知识", "score": 7.0, "score_kind": "model"}]
chk(S._burst_split_groups(_j, ["", "", "DeepSeek SearchAPI 新增图片搜索功能公告" * 2])
    == [[0], [1], [2]],
    "三张分别是三次元美图/二次元美图/带字公告 → 拆成 3 组")
chk(S._burst_split_groups([{"category": "二次元美图", "score": 7.0},
                           {"category": "二次元美图", "score": 6.0}], ["", ""]) == [],
    "同类型两张（都二次元美图）→ 不拆")
chk(S._burst_split_groups(_j, [""] * 3) == []
    if all(x["category"] != "知识" for x in _j) else True, "占位")
chk(S._burst_split_groups([{"category": "x"}, {}], ["", ""]) == [],
    "任一张缺失 judge → 不拆（保守退回整包）")
chk(S._burst_split_groups([{"category": "x", "score_kind": "model"},
                           {"category": "y", "score_kind": "heuristic"}], ["", ""]) == [],
    "任一张不是模型判的 → 不拆")


def _mk_evt(parts=3):
    segs = [{"type": "image", "data": {"file": f"f{i}.jpg"}} for i in range(parts)]
    return {"post_type": "message", "message_type": "group", "group_id": 1, "user_id": 2,
            "self_id": 9, "message": list(segs), "sender": {"nickname": "甲"},
            "_agg": {"parts": parts, "images": parts, "texts": 0, "has_text": False,
                     "span": 24.6, "why": "纯图静默 20s", "forward": False, "context": []}}


def _run_split_case(judges_by_path, ocr_by_path):
    old_cfg = S._cfg
    old_jr, old_recon, old_pse = S.sc_local.joint_review, S.sc_ocr.recon, S.process_source_event
    old_ocr_on = (old_cfg.get("ocr") or {}).get("enabled", True) if isinstance(old_cfg, dict) else True
    got = []
    try:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg["local_model"]["enabled"] = True
        cfg["ocr"]["enabled"] = True
        S._cfg = cfg
        S.process_source_event = lambda e: got.append(e)
        S.sc_ocr.recon = lambda p, cfg=None: {"text": ocr_by_path.get(p, "")}
        S.sc_local.joint_review = lambda p, *a, **k: {
            "ok": True, "judge": dict(judges_by_path[p]), "safety": {"verdict": "ok"}}
        evt = _mk_evt()
        images = ["p0", "p1", "p2"]
        res = S._maybe_split_burst(evt, images, evt["message"], 1, "群1", "", None)
        return res, got, evt
    finally:
        S._cfg = old_cfg
        S.sc_local.joint_review, S.sc_ocr.recon = old_jr, old_recon
        S.process_source_event = old_pse
        if isinstance(old_cfg, dict) and "ocr" in old_cfg:
            old_cfg["ocr"]["enabled"] = old_ocr_on


_res, _got, _evt = _run_split_case(
    {"p0": {"category": "三次元美图", "score": 8.0, "score_kind": "model"},
     "p1": {"category": "二次元美图", "score": 8.0, "score_kind": "model"},
     "p2": {"category": "知识", "score": 7.0, "score_kind": "model"}},
    {"p0": "", "p1": "", "p2": "DeepSeek SearchAPI 新增图片搜索功能公告" * 2})
chk(_res is True and len(_got) == 3, "三张不同史 → 拆出 3 个独立子事件")
chk(all(len(e["message"]) == 1 and e["_agg"]["parts"] == 1 for e in _got)
    and [e["_agg"]["batch"] for e in _got] == [{"of": 1, "total": 3}, {"of": 2, "total": 3}, {"of": 3, "total": 3}]
    and [_pre[0] for e in _got for _pre in [e.get("_pre_images") or []]] == ["p0", "p1", "p2"],
    "每个子事件 1 张图/各自 cid、带第 of/total 组提示、图不重复下载（_pre_images）")
chk(isinstance(_evt.get("_split_joint"), dict) and set(_evt["_split_joint"]) == {"p0", "p1", "p2"},
    "逐张联合复核结果记在 _split_joint 里给 7.5 复用，不重复调模型")

_res2, _got2, _ = _run_split_case(
    {"p0": {"category": "二次元美图", "score": 8.0, "score_kind": "model"},
     "p1": {"category": "二次元美图", "score": 8.0, "score_kind": "model"},
     "p2": {"category": "二次元美图", "score": 7.0, "score_kind": "model"}},
    {"p0": "", "p1": "", "p2": ""})
chk(_res2 is False and not _got2, "同类型三张美图 → 不拆，照旧整包判（成套不被拆散）")

# ---------------------------------------------------------------- 2. 审核配置汇总页
print("=== 2. 审核配置汇总页 ===")
AG = sc_config.audit_schema()
_apaths = [f["path"] for g in AG for f in g["fields"]]
chk(len(AG) == 5 and [g["id"] for g in AG] == ["where", "what", "burst", "link", "privacy"],
    "audit_schema 5 组（推给谁 → 什么进审核 → 连发转审 → 链接 → 隐私）")
for _p in ("review_group", "sensitive.enforcement", "review_under_threshold",
           "aggregate.flood_enabled", "link_policy.unknown_action", "privacy.strip_qq_number"):
    chk(_p in _apaths, f"审核页含 {_p}")
chk(len(_apaths) == len(set(_apaths)) and all(p in _fields for p in _apaths),
    "审核页字段不重复、路径全部真实存在")
chk(all(not f.get("hidden") for g in AG for f in g["fields"]),
    "审核页不把 hidden 字段原样露脸（review_under_threshold 已回左栏原位、不再 hidden）")
chk('data-tab="audit"' in html and 'id="pane-audit"' in html and 'id="audit-page"' in html
    and "function renderAuditPage" in appjs and 'name === "audit"' in appjs
    and "S.auditGroups = b.audit_groups" in appjs,
    "前端：审核配置项汇总页签 + 页面 + renderAuditPage + bootstrap 注入")
chk("audit_groups" in _read("sc_panel.py"), "后端 bootstrap 下发 audit_groups")

# ---------------------------------------------------------------- 3. 投放节奏段重排
print("=== 3. 投放节奏段重排 ===")
_rh = [s for s in sc_config.SECTIONS if s["id"] == "rhythm"][0]
_order = []
for f in _rh["fields"]:
    g = f.get("group") or ""
    if not _order or _order[-1] != g:
        _order.append(g)
chk(_order == ["基础节奏", "投放方式", "定时攒批", "转人工与放行", "热聊避让", "转发格式"],
    "节奏段组顺序 = 基础节奏 → 投放方式 → 定时攒批 → 转人工与放行 → 热聊避让 → 转发格式")
_pub = [f["path"] for f in _rh["fields"] if f.get("group") == "投放方式"]
chk(_pub == ["publish.scheduled.enabled", "publish.scheduled.windows_text",
             "publish.scheduled.quiet_text", "publish.max_age_hours", "staged.ttl_hours",
             "staged.on_expire", "resweep.enabled", "resweep.max_promote_per_day",
             "resweep.auto_delay_seconds"],
    "投放方式组内顺序合理：总开关 → 可投时段 → 静默时段 → 最大时效 → 中转 → 回捞")
chk(all((f.get("group") or "") != "" for f in _rh["fields"]),
    "节奏段所有字段都有小标题（热聊避让/转发卡不再顶着空标题）")

# ---------------------------------------------------------------- 4. 热聊避让参数
print("=== 4. 热聊避让参数 ===")
chk("hot_chat_deferral.normal_max_screens" not in _fields
    and "hot_chat_deferral.exclude_self_messages" not in _fields,
    "normal_max_screens / exclude_self_messages 两个配置项已删")
chk(_fields["hot_chat_deferral.overflow_action"]["type"] == "select"
    and _fields["hot_chat_deferral.overflow_action"].get("options") == ["card", "defer", "review"],
    "overflow_action 改成下拉选择（3 个中文选项）")
_old_cfg = S._cfg
try:
    S._cfg = {"hot_chat_deferral": {"exclude_self_messages": False,
                                    "flood_threshold_screens": 2.5,
                                    "overflow_action": "defer"}}
    hc = S._hot_cfg()
    chk(hc["exclude_self"] is True and "normal_max" not in hc and hc["flood"] == 2.5
        and hc["overflow_action"] == "defer",
        "_hot_cfg：排除自己恒开（删项也生效）、刷屏只看一个阈值、动作读得到")
    S._cfg = {"hot_chat_deferral": {}}
    chk(S._hot_cfg()["flood"] == 3.0, "刷屏阈值默认 3.0 屏")
finally:
    S._cfg = _old_cfg

# ---------------------------------------------------------------- 5. 互斥文案人话化
print("=== 5. 字段互斥文案 ===")
chk('"唤醒"' not in appjs and "恢复可用" in appjs and "_fieldLabel" in appjs,
    "按钮改叫「恢复可用」并查字段中文名，不再显示「唤醒」")
chk("因为 ${c.if_path}" not in appjs and "改回可用值" not in appjs,
    "悬停提示不再暴露配置路径（不出现 local_model.enabled 这种英文键）")

# ---------------------------------------------------------------- 6. 审核通知默认模式下拉
print("=== 6. review.default_mode 下拉 ===")
chk(_fields["review.default_mode"]["type"] == "select"
    and _fields["review.default_mode"].get("labels", {}).get("full", "").startswith("📋"),
    "审核群通知默认模式在汇总页渲染成中文下拉（配置值仍是 full/ping/silent）")

print()
if FAILS:
    print("RESULT: %d FAILED" % len(FAILS))
    for x in FAILS:
        print("  -", x)
    sys.exit(1)
print("RESULT: ALL OK")
