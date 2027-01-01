# -*- coding: utf-8 -*-
"""回归：2026-12-25 用户修改意见（14 条）落地后的新口径。

覆盖：
  [1] schema：删掉的旧字段 / 新增 fact_check.enabled+mode / 连发聚合字段归位 /
      屏数支持小数倍 / 云端模型区块 API 池置顶
  [2] 旧配置兼容：旧开关合并迁移、本地模型老字段迁角色、旧键提示
  [3] 查真假新口径：总开关+互斥模式、仅 local 走本地闸门、仅 cloud 注入云端结论、
      查不出固定「未核验 + 原因」且不拦发布、不适用只记日志
  [4] 关键词模式固定：命中 10 分直通、未命中丢弃、门槛 0、无 keyword_score/skip_other
  [5] 鉴图全量：opts 无采样项、plan 默认全看、同史折叠仍按 fold_min 生效
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import sc_config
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


def _read(rel):
    return open(os.path.join(ROOT, rel), encoding="utf-8").read()


print("[1] schema：旧字段删除 / 新字段 / 位置 / 小数倍 / API 池置顶")
_fields = {f["path"]: f for _, f in sc_config.all_fields()}
for _k in ("llm.fact_check", "llm.prompt_fact_block", "mode.keyword_score",
           "mode.keyword_skip_other", "local_model.model", "local_model.vision_model",
           "vision_triage.scan_all", "vision_triage.publish_checked_only",
           "vision_triage.sample_max", "vision_triage.sample_similar",
           "vision_triage.fold_same_series", "vision_triage.max_images",
           "fact_check.gate_enabled", "fact_check.categories", "fact_check.cloud_fallback",
           "fact_check.annotate_skip", "review.pack_gate_mode"):
    chk(_k not in _fields, "已删字段不在 schema：" + _k)
chk("fact_check.enabled" in _fields and "fact_check.mode" not in _fields
    and "search.mode" in _fields and "search.caller" in _fields,
    "查真假总开关保留；模式已并入 search.mode（免费/API/混合）+ search.caller（本地/云端）")
chk(_fields["search.mode"]["type"] == "select"
    and _fields["search.mode"]["options"] == ["free", "api", "hybrid"]
    and _fields["search.caller"]["type"] == "select"
    and _fields["search.caller"]["options"] == ["local", "cloud"]
    and _fields["search.caller"]["default"] == "local",
    "联网搜索三档 + 复核执行方二选一、默认本地 VLM")
chk(_fields["fact_check.enabled"]["type"] == "bool"
    and _fields["fact_check.enabled"]["default"] is False, "查真假总开关默认关（分发版）")

_agg = next(s for s in sc_config.SECTIONS if s["id"] == "aggregate")
_ap = [f["path"] for f in _agg["fields"]]
chk("review_under_threshold" in _ap
    and _ap.index("review_under_threshold") == _ap.index("aggregate.enabled") + 1,
    "review_under_threshold 已移到连发聚合页、紧跟在「启用连发聚合」后")
chk(all(f["path"] != "review_under_threshold"
        for s in sc_config.SECTIONS if s["id"] == "conn" for f in s["fields"]),
    "连接与群号页不再有这个字段")
_d = sc_config.defaults()
chk(_d.get("review_under_threshold") is False, "配置文件键仍是顶层 review_under_threshold")

# 2026-12-26 #7：normal_max_screens 与 flood_threshold_screens 二合一 → 只留刷屏阈值
_f = _fields["hot_chat_deferral.flood_threshold_screens"]
chk(_f["type"] == "float" and float(_f.get("min") or 0) <= 0.5
    and float(_f.get("step") or 0) == 0.1 and "小数倍" in _f["hint"],
    "hot_chat_deferral.flood_threshold_screens 支持小数倍（min 0.5 / step 0.1）")
chk("hot_chat_deferral.normal_max_screens" not in _fields
    and "hot_chat_deferral.exclude_self_messages" not in _fields,
    "normal_max_screens / exclude_self_messages 已删除")
chk(sc_config.coerce(_fields["hot_chat_deferral.flood_threshold_screens"], 1.8) == 1.8,
    "刷屏阈值 1.8 小数倍能正常读入")
chk(_fields["hot_chat_deferral.overflow_action"]["type"] == "select",
    "overflow_action 是下拉选择（select）不是文本输入框")

_plan = [x for x in sc_config._PLAN if x[0] == "model"][0]
chk(list(_plan[3]) == ["vlmapi", "model"], "云端模型区块：API 池（vlmapi）排在语言模型前面")
_ex = _read("config.example.yaml")
chk("\nreview_under_threshold: false" in _ex and "  review_under_threshold" not in _ex,
    "示例配置：review_under_threshold 在顶层（不在 aggregate 缩进下）")
_yaml_ok = True
try:
    import yaml
    y = yaml.safe_load(_ex)
    yaml_ok = (y.get("review_under_threshold") is False
               and "review_under_threshold" not in (y.get("aggregate") or {}))
except Exception:  # noqa: BLE001
    pass
chk(yaml_ok, "示例配置可正常解析且键位正确")

print("\n[2] 旧配置兼容与提示")
_c1 = sc_config.normalize({"fact_check": {"gate_enabled": True}, "llm": {"fact_check": False}})
chk(_c1["fact_check"]["enabled"] is True and _c1["search"]["caller"] == "local"
    and "mode" not in _c1["fact_check"],
    "旧 fact_check.gate_enabled=True → 总开关开、复核执行方 local（不再写已删的 fact_check.mode）")
_c2 = sc_config.normalize({"llm": {"fact_check": True, "prompt_fact_block": "x"},
                           "fact_check": {"cloud_fallback": True, "categories": ["见闻"]}})
chk(_c2["fact_check"]["enabled"] is True and _c2["search"]["caller"] == "cloud"
    and "mode" not in _c2["fact_check"],
    "旧 llm.fact_check=True → 总开关开、复核执行方 cloud（不再写已删的 fact_check.mode）")
_notes2 = "\n".join(_c2.get("_legacy_notes") or [])
for _nk in ("llm.fact_check", "llm.prompt_fact_block", "fact_check.cloud_fallback",
            "fact_check.categories"):
    chk(_nk in _notes2, "旧键提示含：" + _nk)
_c3 = sc_config.normalize({"fact_check": {"gate_enabled": False}, "llm": {"fact_check": False}})
chk(_c3["fact_check"]["enabled"] is False and _c3["search"]["caller"] == "local",
    "旧开关都关 → 新总开关保持关、复核执行方仍默认 local")
_c4 = sc_config.normalize({"local_model": {"model": "qwen2.5:7b-instruct",
                                           "vision_model": "qwen2.5-vl:7b",
                                           "roles": {"judge": "auto", "ocr_fallback": "auto"}}})
chk("roles" not in _c4["local_model"] and "model" not in _c4["local_model"]
    and "vision_model" not in _c4["local_model"],
    "local_model.model/vision_model/roles 已删：旧配置自动忽略、不再落盘")
chk(any("local_model.model" in x for x in (_c4.get("_legacy_notes") or [])),
    "旧本地模型字段给出已删提示")
_c5 = sc_config.normalize({"mode": {"keyword_score": 7, "keyword_skip_other": False},
                           "review": {"pack_gate_mode": "wide"},
                           "vision_triage": {"scan_all": True, "sample_max": 5}})
_n5 = "\n".join(_c5.get("_legacy_notes") or [])
chk("mode.keyword_score" in _n5 and "mode.keyword_skip_other" in _n5, "关键词旧键已删并提示")
chk("pack_gate_mode" in _n5, "pack_gate_mode 已删并提示")
chk("vision_triage.scan_all" in _n5, "鉴图旧采样键已删并提示")
chk("keyword_score" not in (_c5.get("mode") or {})
    and "keyword_skip_other" not in (_c5.get("mode") or {}), "规范化后旧键不再落盘")

print("\n[3] 查真假：模式互斥 / 未核验固定口径 / 范围固定")
_old_cfg = S._cfg
try:
    S._cfg = {"fact_check": {"enabled": False}, "search": {"caller": "local"}}
    chk(S._fact_mode() == "off", "总开关关 → off")
    S._cfg = {"fact_check": {"enabled": True}, "search": {"caller": "local"}}
    chk(S._fact_mode() == "local", "开 + 复核执行方 local → local")
    S._cfg = {"fact_check": {"enabled": True}, "search": {"caller": "cloud"}}
    chk(S._fact_mode() == "cloud", "开 + 复核执行方 cloud → cloud")
    S._cfg = {"fact_check": {"enabled": True}}
    chk(S._fact_mode() == "local", "只开总开关默认走 local")

    _row = {"category": "见闻", "tags": "", "content_text": "某地昨天发布了新的交通规定"}
    S._cfg = {"fact_check": {"enabled": True}, "search": {"caller": "cloud"}}
    chk(S._fact_gate_run(_row).get("verdict") != "disabled",
        "复核执行方=cloud 时闸门照常跑（由云端模型判定，不是互斥）")
    # 2027-01-01：云端知识不再做兜底，云端打分输出里的无检索 fact 一律不采纳
    chk(S._fact_of({"fact": {"verdict": "真", "basis": "多源一致"}}, "见闻", 8) == {},
        "cloud 模式也不采纳云端输出里的 fact（无检索证据=云端知识兜底已停用）")
    S._cfg = {"fact_check": {"enabled": True}, "search": {"caller": "local"}}
    chk(S._fact_of({"fact": {"verdict": "真", "basis": "多源一致"}}, "见闻", 8) == {},
        "local 模式下不采纳/不注入云端查真假结论")
    S._cfg = {"fact_check": {"enabled": True}, "search": {"caller": "cloud"}}
    _wu = S._fact_entry_from_gate({"verdict": "unavailable", "why": "免费搜索与搜索 API 均未找到结果"})
    chk(_wu.get("verdict") == "未核验" and "未找到结果" in _wu.get("basis", "")
        and _wu.get("silent") is False,
        "无检索结果 → 固定标「未核验」+ 简短原因、不静默（不拦发布）")
    _na = S._fact_entry_from_gate({"verdict": "not_applicable"})
    chk(_na.get("verdict") == "不适用" and _na.get("silent") is True,
        "无明确事实主张 → 不适用且仅记日志")
    chk(S._fact_should_quote(_wu) is True, "未核验要标出来（可引用）")
    chk(S._fact_should_quote(_na) is False, "不适用不引用回复")
    _qt = S._fact_quote_text({"verdict": "未核验", "basis": "未核验原因：搜索全部失败",
                              "mode": "免费搜索", "links": []})
    chk("未核验" in _qt and "未核验原因" in _qt and "未找到可验证链接" in _qt,
        "未核验引用文案：原因 + 未找到可验证链接")
    _ent = S._fact_entry_from_gate({"verdict": "unavailable", "why": "搜索全部失败"})
    chk(_ent.get("verdict") == "未核验" and _ent.get("silent") is False
        and "未核验原因" in _ent.get("basis", ""),
        "闸门 unavailable → 落库为「未核验 + 原因」")
    _ri = S._fact_row_info({"extra": json.dumps({"fact": _ent}, ensure_ascii=False)})
    chk(_ri.get("verdict") == "未核验" and _ri.get("silent") is False,
        "行读取：未核验不被当成静默")

    chk(S._fact_scope_ok("见闻", [], "任意文本")[0] is True, "范围：主分类见闻")
    chk(S._fact_scope_ok("搞笑", ["知识"], "官方通报：某地新规本周起实施")[0] is True,
        "范围：副标签带知识 + 正文有公开事实陈述")
    # 2026-12-31 去关键词化：副标签带见闻/知识只做粗筛（送抽取模型判 checkable），
    # 不再按关键词/句式/分类黑名单在规则层一票否决（教程/观点/玩梗由 _FACT_EXTRACT_SYS 语义判 false）
    chk(S._fact_scope_ok("搞笑", ["知识"], "把鸡蛋打散，热锅下油，翻炒两分钟")[0] is True,
        "范围：副标签带知识 → 粗筛放行，交抽取模型按语义判可查性")
    chk(S._fact_scope_ok("二次元美图", ["见闻"], "角色展示页截图")[0] is True,
        "范围：图类+副标签见闻不再一刀切不查（由抽取模型判有没有事实主张）")
    chk(S._fact_scope_ok("政治", ["见闻"], "任意文本")[0] is True, "范围：政治带见闻属性")
    chk(S._fact_scope_ok("搞笑", [], "哈哈哈哈")[0] is False, "范围：纯搞笑不查")
    chk("apis" in _d.get("search", {}), "搜索 API 列表仍在（查真假配置保留）")
finally:
    S._cfg = _old_cfg

print("\n[4] 关键词模式固定口径")
_old_cfg = S._cfg
try:
    S._cfg = {"score_threshold": 5.0, "mode": {"engine": "关键词模式", "keywords": ["测试"]},
              "categories": {}}
    chk(S.effective_floor("关键词") == 0.0, "关键词分类投放门槛固定 0（不再被全局及格线卡住）")
    _mo = S.mode_opts()
    chk("score" not in _mo and "skip_other" not in _mo, "mode_opts 不再输出已删的 score/skip_other")
    _cr = S.cat_rule("关键词")
    chk(_cr.get("min_score") == 0 and _cr.get("enabled") is True, "关键词虚拟分类：门槛 0、可用")
finally:
    S._cfg = _old_cfg
_src = _read("shicurator.py")
chk('local["share"] = 10.0' in _src and 'local["score"] = 10.0' in _src,
    "关键词命中固定 10 分（不再由 keyword_score 配置）")
_kw_seg = _src[_src.find("7.0 关键词模式"):]
_kw_seg = _kw_seg[:_kw_seg.find("elif mo[\"engine\"]") + 400]
chk('status=\'skipped_kw\'' in _kw_seg and "未命中关键词，丢弃" in _kw_seg,
    "关键词模式未命中直接丢弃（不再由 keyword_skip_other 配置）")

print("\n[5] 鉴图全量 + 同史折叠")
_vo = sc_vision.opts({"vision_triage": {}})
for _k in ("scan_all", "publish_checked_only", "sample_max", "sample_similar",
           "fold_same_series", "max_images"):
    chk(_k not in _vo, "vision_triage.opts 不再含已删项：" + _k)
chk("fold_min" in _vo and "fold_similar" in _vo, "保留 fold_min / fold_similar（同史折叠）")

_orig_dh = sc_vision._dhash
try:
    _paths = [f"p{i}.jpg" for i in range(5)]
    _hm = {"p0.jpg": 0b10101010, "p1.jpg": 0b10101010, "p2.jpg": 0b11110000,
           "p3.jpg": 0b11110000, "p4.jpg": 0b00001111}
    sc_vision._dhash = lambda p: _hm.get(p)
    _pl = sc_vision.plan(_paths, {"vision_triage": {"fold_min": 10}})
    chk(_pl["picked"] == _paths and _pl["folded"] is False and "全看 5 张" in _pl["why"],
        "未达 fold_min：全部图都看（不再采样）")
    _pl2 = sc_vision.plan(_paths, {"vision_triage": {"fold_min": 4, "fold_similar": 2}})
    chk(_pl2["folded"] is True and _pl2["picked"] == ["p0.jpg", "p2.jpg", "p4.jpg"]
        and len(_pl2["groups"]) == 3,
        "达到 fold_min 且同史：每组只精读组首、其余仍逐张跑器官检测")
    _pl3 = sc_vision.plan(["p0.jpg", "p2.jpg", "p4.jpg"],
                          {"vision_triage": {"fold_min": 3, "fold_similar": 2}})
    chk(_pl3["folded"] is False and _pl3["picked"] == ["p0.jpg", "p2.jpg", "p4.jpg"],
        "达到 fold_min 但各不相同：仍全部图都看")
finally:
    sc_vision._dhash = _orig_dh

print("\n[6] 分发策略同步")
chk(sc_strategy.get("ai_mouth")["values"]["fact_check.enabled"] is True
    and sc_strategy.get("ai_mouth")["values"].get("search.caller") == "local"
    and sc_strategy.get("ai_mouth")["values"].get("search.mode") == "hybrid",
    "ai_mouth：查真假总开关开 + 混合检索 + 本地 VLM 复核（0 Token 嘴替）")
chk(sc_strategy.get("fact_gate")["values"].get("search.caller") in (None, "local"),
    "fact_gate：复核执行方未改成 cloud（本地免费预检）")
chk(not any(k in sc_strategy._FORBIDDEN_EXACT
            for k in ("local_model.model", "local_model.vision_model")),
    "策略禁用字段已更新（不再禁已删旧字段）")
sc_strategy.validate()

print("\nRESULT:", "ALL OK" if not _fail else f"{len(_fail)} FAIL")
if _fail:
    for _m in _fail:
        print("  -", _m)
    sys.exit(1)
