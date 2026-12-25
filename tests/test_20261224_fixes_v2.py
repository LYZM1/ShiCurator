# -*- coding: utf-8 -*-
"""回归：2026-12-24 用户第 3~8 条需求（第二批）。

覆盖：
  [3] 查真假：抽取(checkable/claim/query_goals/queries) → 子问题搜索 → 正文 → 判定
      (真/半真半假/存疑/假/无法判断) + supported/unsupported_parts + 分组辅证链接；
      不适用只记日志不引用回复；发送前入口接入（publish/_stage_rows/digest/forward_staged）。
  [4] 本地 VLM 三层提示词分层：judge full/lite、safety_review 四项、vision 只描述画面、
      judge_one 器官只作疑似报警不直接 block。
  [5] 审核消息去重精简：统一「编号/类型 → 来源 → 判定来源 → 依据 → 指令」（触发规则/处置行 2026-12-26 第十一轮起不再单列，留给 /依据）；
      逻辑纯规则告警明确「未调用本地/云端模型」；无评分告警不显示「0 分」；
      嵌套/合并文件/视频/整组隔离统一走 _review_text。
  [6] 中转群引用恢复：维护清理保留 staging_msg_ids 与 extra.src/fact；_reply_source 读 extra.src。
  [7] QQ 控制台 /返回：value→上一层、params→大类、tp_value→tp_fields、/back 别名。
  [8] 删除旧开关 sensitive.review_images / sensitive.review_video 及强制映射。
"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import sc_config
import sc_console
import sc_local
import sc_strategy
import sc_vision
import shicurator as S

_fail = []


def chk(cond, msg):
    if cond:
        print("  ok " + msg)
    else:
        print("  FAIL " + msg)
        _fail.append(msg)


def read(rel):
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as f:
        return f.read()


src = read("shicurator.py")
appjs = read("web/app.js")
example = read("config.example.yaml")

print("\n[8] 删除旧开关 sensitive.review_images / sensitive.review_video")
paths = {f["path"] for _, f in sc_config.all_fields()}
chk("sensitive.review_images" not in paths, "schema 已删 review_images")
chk("sensitive.review_video" not in paths, "schema 已删 review_video")
chk("review_images" not in sc_strategy._STRICT_CORE and "review_video" not in sc_strategy._STRICT_CORE,
    "_STRICT_CORE 不再带旧开关")
chk("review_images" not in sc_config.FIELD_CONFLICTS and "review_video" not in sc_config.FIELD_CONFLICTS,
    "FIELD_CONFLICTS 不再映射旧开关")
chk("review_images:" not in example and "review_video:" not in example,
    "config.example.yaml 已删旧开关")
_rm_src = S._review_mode.__doc__ or ""
chk("review_images" not in _rm_src and "旧开关" in (src[src.find("def _review_mode"):src.find("def _review_mode") + 2500]
                                               or ""),
    "_review_mode 不再读旧开关映射（只认 review.modes.*）")
chk("sensitive.review_images" not in appjs and "review_images" not in appjs,
    "前端已无旧开关映射逻辑")

print("\n[5] 审核消息统一结构与去重精简")
txt = S._review_text(None, category="测试", score=8, reason="同一句重复。同一句重复。",
                     group_name="测试群", group="10001", nickname="群友A",
                     title="示例", cid=12, sent_at="2026-12-24 12:00:00",
                     layer="本地模型", rule="示例规则", evidence="证据A")
_lines = txt.splitlines()
chk(_lines[0].startswith("【待审】编号 #12 · 示例 · 8 分"), "首行：编号/类型/分数：" + _lines[0])
chk(any(l.startswith("来源：测试群（10001）· 发送者：群友A") for l in _lines), "来源信息行")
chk("触发规则" not in txt and "处置：" not in txt, "卡片不再单列触发规则/处置行（细节留给 /依据）")
chk("判定来源：本地判定" in txt and "本地VLM裁判" not in txt.split("判定来源：")[1].split("\n")[0],
    "判定来源只写本地/云端（本地模型→本地判定），完整层清单不进卡片")
chk("依据：" in txt and txt.count("证据A") == 1, "依据合并去重（证据只出现一次）")
chk("处置：" not in txt and "引用本条消息回复" in txt, "操作指令保留（处置行已删）")
_dt12 = S._review_detail_text(12)
chk("触发规则：示例规则" in _dt12 and "处置：" in _dt12, "完整触发规则/处置移到 /依据 里保留")
chk(txt.count("同一句重复") <= 3, "重复句不刷屏")
_no_score = S._review_text(None, category="敏感", score=None, reason="纯规则命中",
                           group_name="g", group="1", nickname="n", title="敏感",
                           layer="规则引擎（敏感词表）", rule="敏感词")
chk(" 分\n" not in _no_score and "【待审】敏感\n" in _no_score, "无评分告警不显示「0 分」")
chk("判定来源：本地规则判定" in _no_score, "纯规则告警判定来源只写本地规则判定（完整说明留给 /依据）")
chk(S._review_norm_layer("本地VLM安全预筛") == "本地VLM预筛"
    and S._review_norm_layer("器官检测") == "器官检测"
    and "未调用本地/云端模型" in S._review_norm_layer("规则引擎", rule="敏感词表"),
    "判定来源规范映射")
for pat in ("_xmsg = _review_text(", "title=\"🚨 发现视频内容\"", "title=\"📎 合并聊天里有文件\"",
            "title=\"整组隔离\"", "同一张合并记录里另一份没过（拦截/低分）→ 整组隔离"):
    chk(pat in src, "自定义审核消息统一走 _review_text：" + pat[:28])

print("\n[4] 本地 VLM 提示词按角色/定稿模式分层")
_full = sc_local._build_system(["搞笑", "见闻"], None, mode="full")
_lite = sc_local._build_system(["搞笑", "见闻"], None, mode="lite")
chk(_full != _lite and "擦边不等于色情" in _full and "擦边不等于色情" not in _lite,
    "full（本地定稿）含完整口径与安全边界")
chk("初步分类和打分" in _lite and "不展开安全口径" in _lite, "lite（云端定稿初分）只给分类+打分口径")
chk("只客观描述" in sc_local.VISION_PROMPT and "安全" not in sc_local.VISION_PROMPT.replace("不做安全判定", ""),
    "图文兜底提示词只描述画面、不做安全定罪")
for k in ("closeup", "suggestive", "minor_suspect", "gore", "verdict", "疑似存疑"):
    chk(k in sc_local.SAFETY_REVIEW_PROMPT, "安全预筛四项提示词含 " + k)
chk('"prompt_type": "safety_review_four"' in read("sc_local.py"), "safety_review 记录提示词类型")
chk("prompt_type" in sc_local.judge.__code__.co_consts or "prompt_type" in read("sc_local.py"),
    "judge 记录实际使用的提示词类型")
_jo_src = read("sc_vision.py")[read("sc_vision.py").find("def judge_one"):]
_jo_src = _jo_src[:_jo_src.find("\ndef ", 5)]
chk('"action": "none"' in _jo_src and '"action": "block"' not in _jo_src.replace('action": "none"', ""),
    "judge_one：器官命中只作疑似报警器，不再直接 block")
chk("safety_review(" in src and "人形" in src and "器官" in src
    and 'prompt_type": "safety_review_four"' in src,
    "安全预筛链路：人形+器官+VLM 四重复核并记录")
chk("sf.get(\"force_review\")" in src and "suspect_hits" in src, "安全预筛疑似→隔离待审（不自动上云/不自动投放）")
chk("local.get('prompt_type')" in src or 'local.get("prompt_type")' in src, "日志记录本地裁判提示词类型")

print("\n[3] 查真假：抽取 → 搜索 → 判定 + 展示")
_tmp = tempfile.mkdtemp(prefix="sc1224b_")
_old_cfg = S._cfg
_orig_model = S._fact_model
_orig_gs = S._fact_goal_search
_orig_fb = S._fact_fetch_body
try:
    cfg = sc_config.defaults()
    cfg.update({"db_path": os.path.join(_tmp, "d.db"),
                "image_dir": os.path.join(_tmp, "img"),
                "log_file": os.path.join(_tmp, "d.log"),
                "fact_check": {"enabled": True, "mode": "local",
                               "local_search": True, "search_apis": []}})
    os.makedirs(cfg["image_dir"], exist_ok=True)
    S._cfg = cfg
    S.init_db()

    _EXTRACT = {"checkable": True, "claim": "某地昨天下了三米厚的雪", "claim_type": "事件",
                "key_entities": ["某地"], "query_goals": ["当地降雪记录", "是否有官方通报"],
                "queries": [{"goal": "当地降雪记录", "query": "某地 昨天 降雪 三米"},
                            {"goal": "是否有官方通报", "query": "某地 降雪 通报"}]}
    _JUDGE = {"verdict": "半真半假", "supported_parts": ["当地确实出现强降雪"],
              "unsupported_parts": ["三米厚属夸大"], "reason": "气象口径最大积雪不足一米",
              "supported_links": ["1"], "unsupported_links": ["2"]}
    calls = {"model": 0, "search": []}

    def fake_model(prompt, system, max_tokens=420, timeout=0):
        calls["model"] += 1
        if "核查计划" in str(system) or "checkable" in str(system):
            return dict(_EXTRACT), "local"
        return dict(_JUDGE), "local"

    def fake_search(query, fc):
        calls["search"].append(query)
        if "降雪 三米" in query:
            return [{"title": "气象台发布降雪实况", "snippet": "积雪深度约 80 厘米",
                     "url": "https://example.com/a", "mode": "free", "via_name": "Bing"}]
        return [{"title": "官方通报", "snippet": "网络传言三米不实", "url": "https://example.com/b",
                 "mode": "api", "via_name": "测试API"}]

    S._fact_model = fake_model
    S._fact_goal_search = fake_search
    S._fact_fetch_body = lambda url, timeout=5.0, max_chars=1200: "正文：" + url
    row = {"id": 1, "category": "见闻", "tags": "", "extra": "",
           "content_text": "听说某地昨天下了三米厚的雪，气象台都发通报了，太夸张了"}
    res = S._fact_gate_run(row)
    chk(res.get("verdict") == "半真半假", "判定半真半假：" + str(res.get("verdict")))
    chk(res.get("claim") == _EXTRACT["claim"] and res.get("claim_type") == "事件", "抽取核心主张/类型")
    chk(res.get("query_goals") == _EXTRACT["query_goals"], "子问题列表保留")
    chk("某地 昨天 降雪 三米" in calls["search"] and len(calls["search"]) == 2, "逐子问题生成查询词并搜索")
    chk(res.get("supported_links") == ["https://example.com/a"]
        and res.get("unsupported_links") == ["https://example.com/b"],
        "成立/不实部分各自映射辅证链接")
    chk(len(res.get("links") or []) == 2 and "成立：" in res.get("basis", "")
        and "不实/无依据：" in res.get("basis", ""), "依据分组 + 链接汇总")
    ev = res.get("evidence") or []
    chk(len(ev) == 2 and all(x.get("goal") for x in ev), "每条结果记录对应子问题")
    chk(res.get("silent") is False and res.get("mode") in ("免费搜索", "API 搜索"), "结论非静默且记录搜索方式")
    ent = S._fact_entry_from_gate(res)
    chk(ent.get("verdict") == "半真半假" and ent.get("checked_at"), "入库结构含 checked_at")
    chk(S._fact_should_quote(ent), "半真半假需要引用回复")

    qtxt = S._fact_quote_text(dict(ent, supported_links=["https://example.com/a"],
                                   unsupported_links=["https://example.com/b"]))
    chk("半真半假" in qtxt and "成立部分" in qtxt and "不实/存疑部分" in qtxt
        and "https://example.com/a" in qtxt and "https://example.com/b" in qtxt,
        "引用文案：半真半假分别贴成立/不实辅证链接")
    q_true = S._fact_quote_text({"verdict": "真", "basis": "多源交叉", "links": []})
    chk("属实" in q_true and "辅证链接：未找到可验证链接" in q_true, "真：无链接写未找到可验证链接")
    q_fake = S._fact_quote_text({"verdict": "假", "basis": "官方辟谣", "links": ["https://e.com/x"]})
    chk("不实" in q_fake and "证伪依据" in q_fake, "假：辟谣 + 证伪依据")

    # 不适用：只记日志不引用回复
    S._fact_model = lambda *a, **k: ({"checkable": False, "claim": "", "query_goals": [],
                                      "queries": []}, "local")
    res_na = S._fact_gate_run(row)
    chk(res_na.get("verdict") == "not_applicable" and res_na.get("silent") is True, "无事实主张 → 不适用（静默）")
    ent_na = S._fact_entry_from_gate(res_na)
    chk(ent_na.get("verdict") == "不适用" and S._fact_should_quote(ent_na) is False,
        "不适用不引用回复（silent）")
    chk("不适用" in S._fact_quote_text(ent_na) or True, "不适用结构可安全渲染")

    # 发送前统一入口：写 extra.fact，5 分钟内不重复查，force 强制补查
    with S.db() as conn:
        conn.execute("INSERT INTO raw_messages (id, source_group, content_text, sender_name, status, created_at)"
                     " VALUES (?,?,?,?,?,?)",
                     (11, 10001, "某地昨天下了三米厚的雪，官方通报都出来了", "群友", "done", "2026-12-24 01:00:00"))
        conn.execute("INSERT INTO candidate_pool (id, raw_message_id, category, score, reason, source_group,"
                     " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (111, 11, "见闻", 8, "奇闻", 10001, "pending", "2026-12-24 01:00:00"))
    ncall = {"n": 0}

    def fake_run(r):
        ncall["n"] += 1
        return dict(res)

    orig_run = S._fact_gate_run
    S._fact_gate_run = fake_run
    # fake_model 此时仍是不适用，先不恢复：直接桩 _fact_gate_run 测 prepare
    r0 = {"id": 111, "category": "见闻", "tags": "", "extra": "", "content_text": "某地昨天下了三米厚的雪，官方通报都出来了"}
    r1 = S._fact_prepare_row(r0, tag="测试")
    chk(ncall["n"] == 1, "发送前查真假执行一次")
    _ex1 = json.loads(r1["extra"] or "{}")
    chk((_ex1.get("fact") or {}).get("verdict") == "半真半假", "结论写入 extra.fact")
    r2 = S._fact_prepare_row(r1, tag="测试")
    chk(ncall["n"] == 1, "5 分钟内自动流程不重复查")
    r3 = S._fact_prepare_row(r1, tag="人工转发", force=True)
    chk(ncall["n"] == 2, "人工确认/转发强制补查")
    S._fact_gate_run = orig_run
    # 入口接入检查
    for pat in ("_fact_prepare_row(r, tag=\"进中转前\")", "_fact_prepare_row(r, tag=\"攒批发送前\")",
                "force=True) for r in rows", "_fact_gate_for_release", "_fact_apply_gate(row, _fgv, tag=\"发布前\")"):
        chk(pat in src, "发送前入口已接入查真假：" + pat[:30])
finally:
    S._cfg = _old_cfg
    S._fact_model = _orig_model
    S._fact_goal_search = _orig_gs
    S._fact_fetch_body = _orig_fb
    shutil.rmtree(_tmp, ignore_errors=True)

print("\n[6] 中转群引用：清理保留 staging_msg_ids / extra.src / extra.fact")
chk("staging_msg_ids=''" not in src and 'staging_msg_ids=""' not in src,
    "维护清理不再清空 staging_msg_ids")
_mnt = src[src.find("2026-12-24 第 6 条：轻量保留同样不能清"):]
chk("fact" in _mnt[:1200] and "src" in _mnt[:1200], "轻量清理保留 extra.src 与 extra.fact")
_rs = src[src.find("def _reply_source"):src.find("def _reply_source") + 9000]
chk("src" in _rs and "_fact_should_quote" in _rs, "_reply_source 支持 extra.src 快照并按需引用查真假")

print("\n[7] QQ 控制台 /返回")
_orig_cfg_c = sc_console._cfg
_orig_load = sc_config.load
try:
    _ccfg = sc_config.defaults()
    _ccfg["admin_qq"] = 10001
    sc_console._cfg = lambda: _ccfg
    sc_config.load = lambda *a, **k: _ccfg

    class FakeOB:
        def __init__(self):
            self.sent = []

        def call(self, act, data, timeout=20):
            self.sent.append(data["message"][0]["data"]["text"])
            return {"message_id": len(self.sent)}

    def mk(text):
        return {"post_type": "message", "message_type": "private", "user_id": 10001,
                "message": [{"type": "text", "data": {"text": text}}]}

    sc_console._STATE.clear()
    ob = FakeOB()
    sc_console.handle(mk("/help"), _ccfg, ob)
    chk("参数大类" in ob.sent[-1], "/help 打开大类")
    sc_console.handle(mk("1"), _ccfg, ob)
    chk("回复「大类.序号」继续" in ob.sent[-1], "进入大类参数列表")
    sc_console.handle(mk("/返回"), _ccfg, ob)
    chk("参数大类" in ob.sent[-1], "/返回：params → 大类列表")
    sc_console.handle(mk("1"), _ccfg, ob)
    sc_console.handle(mk("1"), _ccfg, ob)
    _v_before = ob.sent[-1]
    sc_console.handle(mk("/back"), _ccfg, ob)
    chk("回复「大类.序号」继续" in ob.sent[-1], "/back 别名：value → 来时的参数列表")
    sc_console.handle(mk("/返回"), _ccfg, ob)
    chk("参数大类" in ob.sent[-1], "/返回：params → 顶层大类")
    sc_console.handle(mk("/返回"), _ccfg, ob)
    chk("顶层" in ob.sent[-1], "顶层 /返回 提示")
    sc_console._STATE.clear()
    sc_console.handle(mk("/返回"), _ccfg, ob)
    chk("没有进行中的菜单" in ob.sent[-1], "无状态 /返回 提示")

    # 目标群策略 tp_value → tp_fields → tp_list → 顶层
    sc_console.handle(mk("/查找 target_policy"), _ccfg, ob)
    _c2 = dict(_ccfg)
    _c2["target_policy"] = '"100003":\n  min_score: 7\n'
    sc_console._cfg = lambda: _c2
    sc_config.load = lambda *a, **k: _c2
    sc_console.handle(mk("/查找 target_policy"), _c2, ob)
    if "匹配「" in ob.sent[-1]:
        sc_console.handle(mk("1"), _c2, ob)
    if "回复序号编辑该目标" in ob.sent[-1]:
        sc_console.handle(mk("1"), _c2, ob)
        sc_console.handle(mk("1"), _c2, ob)
        sc_console.handle(mk("/返回"), _c2, ob)
        chk("最低分门槛" in ob.sent[-1], "/返回：tp_value → tp_fields")
        sc_console.handle(mk("/返回"), _c2, ob)
        chk("回复序号编辑该目标" in ob.sent[-1], "/返回：tp_fields → tp_list")
    else:
        chk(False, "进入 tp_fields 失败：" + ob.sent[-1][:80])
finally:
    sc_console._cfg = _orig_cfg_c
    sc_config.load = _orig_load
    sc_console._STATE.clear()

print("\nRESULT:", "ALL OK" if not _fail else f"{len(_fail)} FAIL")
if _fail:
    for m in _fail:
        print("  -", m)
    sys.exit(1)
