# -*- coding: utf-8 -*-
"""回归：2026-12-26 用户需求（色情误判修复 / 词库规则本地 VLM 复核 / 联合双段 / 本地主模型）。

覆盖：
  [1] 色情误判根因修复：器官未命中时 VLM closeup/suggestive 只记录、不进 hits/suspect，
      色情须「人形 + VLM 人体特写/性暗示 + 器官命中」三条件同时成立；closeup 口径收紧。
  [2] 词库必拦规则命中后「本地 VLM 复核」开关：sensitive.rule_vlm_codes / plan_hard /
      rules_view / rule_vlm_on / rule_review（本地→看门狗触发转交云端→退回纯规则）/
      shicurator._rule_vlm_review（误判可能→降级隔离）。
  [3] 裁判初分 + 安全预筛合并为一次本地 VLM 调用、双段输出（joint_review）；
      shicurator 7.5 首张图联合调用、第 8 节裁判复用 joint_judge 不重复调模型。
  [4] decide=local 时本地 VLM 就是主模型：local_main_mode / resolve_roles 统一主模型 /
      FIELD_CONFLICTS 置灰三个分角色 / 面板隐藏分角色按钮与说明。
"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import sc_config
import sc_guard
import sc_local
import sc_safety
import sc_strategy
import sc_vlmapi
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


# ------------------------------------------------------------------ [1] 色情误判
print("[1] 色情误判：三条件同时成立，器官未中不判色情")
cfg_sc = {
    "local_model": {"enabled": True, "decide": "auto",
                    "safety_scope": ["性暗示", "人体特写"]},
}
chk("裸露/半裸" in sc_local.SAFETY_REVIEW_PROMPT and "穿衣完整" in sc_local.SAFETY_REVIEW_PROMPT,
    "closeup 口径收紧：裸露/半裸躯体占主体才算，穿衣完整/脸部自拍/合影一律 false")
chk("单独出现不构成色情" in sc_local.SAFETY_REVIEW_PROMPT
    and "还须器官检测命中" in sc_local.SAFETY_REVIEW_PROMPT,
    "提示词明确：人体特写单独不构成色情，色情还须器官检测命中")
chk("裸露/半裸" in sc_local._SAFETY_SCOPE_DESC["人体特写"],
    "_SAFETY_SCOPE_DESC['人体特写'] 与主提示词口径一致")

_d1 = sc_local._safety_from_data(
    {"closeup": True, "suggestive": True, "gore": True, "verdict": "确认", "conf": 0.9},
    ["性暗示", "人体特写"])
chk(_d1["closeup"] and _d1["suggestive"] and _d1["gore"] is False,
    "_safety_from_data：没勾的项一律不算命中（gore=false），勾选的 closeup/suggestive 保留")

# safety_screen：器官未中路径（VLM 确认，只有 closeup/suggestive）→ 不判色情
_orig_sr = sc_local.safety_review
try:
    sc_local.safety_review = lambda p, c: {
        "ok": True, "closeup": True, "suggestive": True, "minor_suspect": False,
        "gore": False, "conf": 0.9, "verdict": "确认", "why": "暴露", "model": "m",
        "prompt_type": "safety_review_four", "scope": ["性暗示", "人体特写"], "ms": 1,
        "skipped": False, "error": ""}
    sc = sc_local.safety_screen("x.png", cfg_sc)
    chk(sc["ok"] and sc["hits"] == [] and sc.get("suspect_hits", []) == []
        and sc["force_review"] is False and sc["role"] == "",
        "safety_screen：VLM 确认但只 closeup/suggestive → hits/suspect 均空、不触发复核")
    chk(sc["four"]["closeup"] is True and sc["four"]["suggestive"] is True,
        "closeup/suggestive 仍记录在 four 里供留痕，不丢证据")
    chk(sc["hits"] == [] and sc["risk"] != "high", "不再因 suggestive 直接判色情/高风险")

    sc_local.safety_review = lambda p, c: {
        "ok": True, "closeup": False, "suggestive": False, "minor_suspect": True,
        "gore": False, "conf": 0.8, "verdict": "确认", "why": "幼态", "model": "m",
        "prompt_type": "safety_review_four", "scope": ["性暗示", "人体特写"], "ms": 1,
        "skipped": False, "error": ""}
    sc2 = sc_local.safety_screen("x.png", cfg_sc)
    chk(sc2["hits"] == ["minor"], "VLM 确认幼态仍进 hits=['minor']（不放松真实风险）")

    sc_local.safety_review = lambda p, c: {
        "ok": True, "closeup": True, "suggestive": True, "minor_suspect": False,
        "gore": False, "conf": 0.6, "verdict": "疑似存疑", "why": "拿不准", "model": "m",
        "prompt_type": "safety_review_four", "scope": ["性暗示", "人体特写"], "ms": 1,
        "skipped": False, "error": ""}
    sc3 = sc_local.safety_screen("x.png", cfg_sc)
    chk(sc3["force_review"] is False and not sc3.get("suspect_hits"),
        "safety_screen：疑似存疑但只有 suggestive/closeup → 不送审不判色情")
finally:
    sc_local.safety_review = _orig_sr

src = _read("shicurator.py")
appjs = _read("web/app.js")
example = _read("config.example.yaml")
i75 = src.find("# 7.5")
i76 = src.find("# 7.5x-pre")
seg75 = src[i75:i76] if i75 >= 0 and i76 > i75 else ""
chk(seg75 != "", "定位到 7.5 本地安全预筛代码段")
# 更直接：确认器官未中分支不再把 suggestive/closeup 写进 hits/suspect
chk('if rev.get("suggestive") or rev.get("closeup")' in seg75
    and 'suspect_hits.append("suggestive")' not in src
    and '_new_sus.append("suggestive")' not in src,
    "器官未中不再 suggestive → suspect_hits / hits（旧的误判路径已移除）")
chk("if person_hit and organ_hit:" in seg75 and '_new_hits.append("nude")' in seg75,
    "色情须 人形命中 + 器官命中 同时成立才 nude")
chk("器官未命中：VLM只提到人体特写/性暗示线索" in seg75,
    "器官未中时 closeup/suggestive 只记录线索、按口径不判色情")
chk("organ_real_block" in _read("sc_organ.py") and "organ_suspect" in _read("sc_organ.py"),
    "器官检测阈值参数仍在（organ_real_block/organ_suspect）")

# ------------------------------------------------------------------ [2] 词库规则VLM复核
print("[2] 词库规则动作：命中后本地 VLM 复核（开关/降级/兜底/看门狗转交）")
_fields = {f["path"]: f for _, f in sc_config.all_fields()}
chk("sensitive.rule_vlm_codes" in _fields
    and _fields["sensitive.rule_vlm_codes"]["type"] == "strlist"
    and _fields["sensitive.rule_vlm_codes"]["default"] == [],
    "schema：sensitive.rule_vlm_codes 隐藏 strlist，默认空（=纯规则 0 token）")
_d = sc_config.defaults()
chk((_d.get("sensitive") or {}).get("rule_vlm_codes") == []
    and _fields["sensitive.rule_vlm_codes"]["path"].startswith("sensitive."),
    "默认配置 rule_vlm_codes 为空列表")

cfg_v = {"sensitive": {"rule_vlm_codes": ["gore", "minor"]}}
chk(sc_safety.rule_vlm_codes(cfg_v) == ["gore", "minor"], "rule_vlm_codes 读取配置")
chk(sc_safety.rule_vlm_on("gore", cfg_v) and not sc_safety.rule_vlm_on("explicit", cfg_v),
    "rule_vlm_on 逐条判断")
rv = {r["code"]: r for r in sc_safety.rules_view(cfg_v)}
chk(rv["gore"]["vlm_review"] is True and rv["explicit"]["vlm_review"] is False,
    "rules_view 每条带 vlm_review")
chk(set(rv) >= set(sc_safety.CODES), "rules_view 仍覆盖全部内置规则")

p_on = sc_safety.plan_hard("gore", ["x"], True, cfg_v, vlm_review=True)
chk(p_on.get("rule_vlm_codes") and "gore" in p_on["rule_vlm_codes"]
    and p_on["rule_vlm_codes"].count("gore") == 1, "plan_hard(vlm_review=True) 写入且不重复")
p_off = sc_safety.plan_hard("gore", ["x"], True, cfg_v, vlm_review=False)
chk("gore" not in p_off["rule_vlm_codes"] and "minor" in p_off["rule_vlm_codes"],
    "plan_hard(vlm_review=False) 只移除本条，其他规则保留")
p_none = sc_safety.plan_hard("gore", ["x"], True, cfg_v)
chk("rule_vlm_codes" not in p_none, "plan_hard 不传 vlm_review 时不改动作")
chk('"sensitive.rule_vlm_codes": []' in src, "hard_reset 会清空 rule_vlm_codes")
chk('payload.get("vlm_review")' in src, "hard_save 读取面板的 vlm_review 开关")

# rule_review：本地
_orig_sm = sc_local._safety_model
_orig_chat = sc_local._chat_raw
try:
    sc_local._safety_model = lambda cfg=None: ("m-vl", {}, "")
    sc_local._chat_raw = lambda prompt, lm, system="", json_mode=True, max_tokens=0, **kw: json.dumps(
        {"verdict": "误判可能", "context": "玩梗", "conf": 0.82, "why": "整活反讽"}, ensure_ascii=False)
    rr = sc_local.rule_review("一段玩梗文字", cfg_v, codes=["gore"])
    chk(rr["ok"] and rr["via"] == "local" and rr["verdict"] == "误判可能"
        and rr["context"] == "玩梗" and rr["model"] == "m-vl",
        "rule_review 本地可用时走本地，解析 verdict/context/why")

    # 本地不可用 + 看门狗最近触发 + 云端 API 可用 → 转交云端文本复核
    calls = {"cloud": 0}
    sc_local._safety_model = lambda cfg=None: ("", {}, "本地模型未运行")
    sc_local._chat_raw = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("should not call"))
    _orig_gt = sc_local.guard_tripped
    _orig_tc = sc_vlmapi.text_chat
    sc_local.guard_tripped = lambda cfg=None, within_s=300.0: True
    sc_vlmapi.text_chat = lambda prompt, cfg=None, system="", max_tokens=220: (
        calls.__setitem__("cloud", calls["cloud"] + 1)
        or {"ok": True, "text": json.dumps({"verdict": "确认", "context": "真实违规",
                                            "conf": 0.9, "why": "留渠道"}, ensure_ascii=False),
            "model": "cloud-txt"})
    rr2 = sc_local.rule_review("留渠道文字", cfg_v, codes=["gore"])
    chk(rr2["ok"] and rr2["via"] == "cloud" and rr2["verdict"] == "确认" and calls["cloud"] == 1,
        "看门狗触发且本地不可用 → 转交云端 text_chat 复核（via=cloud）")
    # 看门狗未触发 → 退回纯规则（ok=False）
    sc_local.guard_tripped = lambda cfg=None, within_s=300.0: False
    rr3 = sc_local.rule_review("留渠道文字", cfg_v, codes=["gore"])
    chk(rr3["ok"] is False and rr3["skipped"] is True, "本地不可用且非看门狗 → ok=False 退回纯规则 0 token")
finally:
    sc_local._safety_model = _orig_sm
    sc_local._chat_raw = _orig_chat
    try:
        sc_local.guard_tripped = _orig_gt
    except NameError:
        pass
    try:
        sc_vlmapi.text_chat = _orig_tc
    except NameError:
        pass

# guard_tripped
_st = sc_guard.status
try:
    sc_guard.status = lambda cfg=None: {"events": [{"at": time.time() - 10, "reason": "mem"}]}
    chk(sc_local.guard_tripped({}) is True, "guard_tripped：300s 内触发过 → True")
    sc_guard.status = lambda cfg=None: {"events": [{"at": time.time() - 900, "reason": "mem"}]}
    chk(sc_local.guard_tripped({}) is False, "guard_tripped：300s 前触发 → False")
finally:
    sc_guard.status = _st

# shicurator._rule_vlm_review
_orig_cfg = S._cfg
_orig_rr = sc_local.rule_review
try:
    S._cfg = {"sensitive": {"rule_vlm_codes": ["gore"]}}
    sc_local.rule_review = lambda blob, cfg=None, codes=None: {
        "ok": True, "verdict": "误判可能", "context": "新闻科普", "conf": 0.7,
        "why": "转述新闻", "model": "m", "via": "local", "skipped": False, "error": ""}
    a = S._rule_vlm_review("blob", [{"code": "gore"}], "群", "正文规则")
    chk(a["applied"] and a["downgrade"] and a["codes"] == ["gore"]
        and a["verdict"] == "误判可能", "误判可能 → 降级隔离区待人工（downgrade=True）")
    sc_local.rule_review = lambda blob, cfg=None, codes=None: {
        "ok": True, "verdict": "确认", "context": "真实违规", "conf": 0.9,
        "why": "确实留渠道", "model": "m", "via": "local", "skipped": False, "error": ""}
    b = S._rule_vlm_review("blob", [{"code": "gore"}], "群", "正文规则")
    chk(b["applied"] and not b["downgrade"], "确认 → 维持原规则处置")
    sc_local.rule_review = lambda blob, cfg=None, codes=None: {
        "ok": False, "verdict": "", "context": "", "why": "", "via": "",
        "skipped": True, "error": "未运行"}
    c = S._rule_vlm_review("blob", [{"code": "gore"}], "群", "正文规则")
    chk(c["applied"] is False and c["downgrade"] is False, "VLM 不可用 → applied=False 退回纯规则")
    called = {"n": 0}
    sc_local.rule_review = lambda *a, **k: called.__setitem__("n", called["n"] + 1) or {"ok": True}
    e = S._rule_vlm_review("blob", [{"code": "explicit"}], "群", "正文规则")
    chk(e["applied"] is False and called["n"] == 0, "规则没开复核开关 → 不调用 VLM")
finally:
    S._cfg = _orig_cfg
    sc_local.rule_review = _orig_rr

# ------------------------------------------------------------------ [3] 联合双段
print("[3] 裁判初分 + 安全预筛合并一次本地 VLM 调用、双段输出")
chk(hasattr(sc_vlmapi, "text_chat"), "sc_vlmapi.text_chat（纯文本云端复核）存在")
cfg_j = {"local_model": {"enabled": True, "decide": "local", "max_chars": 800,
                         "safety_scope": ["性暗示", "人体特写", "血腥", "幼化/未成年"]}}
_orig_img = sc_local._img_b64
_orig_vl = sc_local._vl_post
calls_j = {"n": 0}
_tmp_img = tempfile.NamedTemporaryFile(delete=False, suffix=".png")
_tmp_img.write(b"x")
_tmp_img.close()
_JIMG = _tmp_img.name
try:
    sc_local._safety_model = lambda cfg=None: ("m-vl", {}, "")
    sc_local._img_b64 = lambda p, s: "b64"
    def _fake_vl(b64, prompt, vm, st, cfg, **kw):
        calls_j["n"] += 1
        calls_j["prompt"] = prompt
        calls_j["max_tokens"] = kw.get("max_tokens")
        return json.dumps({
            "judge": {"category": "无关图", "tags": ["搞笑"], "score": 3.2, "why": "普通聊天",
                      "conf": 0.8, "keywords": ["群聊", "表情"], "comment": "还行"},
            "safety": {"closeup": False, "suggestive": False, "minor_suspect": False,
                       "gore": True, "conf": 0.9, "verdict": "确认", "why": "伤口",
                       "rule_context": {"verdict": "误判可能", "context": "玩梗", "why": "整活"}},
        }, ensure_ascii=False)
    sc_local._vl_post = _fake_vl
    jr = sc_local.joint_review(_JIMG, text="看这个伤口", ocr_text="", keywords=["伤口"],
                               cfg=cfg_j, rules={}, cats=["无关图", "见闻"], prompt_mode="full")
    chk(jr["ok"] and calls_j["n"] == 1, "joint_review 只调一次本地 VLM")
    chk(jr["prompt_type"] == "joint_review", "联合结果 prompt_type=joint_review")
    chk(jr["judge"]["prompt_type"] == "judge_joint_full" and jr["judge"]["joint"] is True
        and jr["judge"]["share"] == 3.2 and jr["judge"]["category"] == "无关图"
        and jr["judge"]["tags"] == ["搞笑"],
        "judge 段：分类/打分/标签/关键词 解析并与 judge() 结构对齐（judge_joint_full）")
    chk(jr["safety"]["gore"] is True and jr["safety"]["verdict"] == "确认"
        and jr["safety"]["rule_context"]["verdict"] == "误判可能"
        and jr["safety"]["rule_context"]["context"] == "玩梗",
        "safety 段：四项复核 + 词库规则语境 rule_context 同一次返回")
    chk("同时做安全复核" in calls_j["prompt"] and "rule_context" in calls_j["prompt"]
        and "【正文】看这个伤口" in calls_j["prompt"], "联合提示词包含安全复核/语境/正文")

    jr2 = sc_local.joint_review(_JIMG, text="x", cfg=cfg_j, rules={}, cats=["无关图"],
                                prompt_mode="lite")
    chk(jr2["ok"] and jr2["judge"]["prompt_type"] == "judge_joint_lite", "lite 模式 judge_joint_lite")

    # 失败 → ok=False，调用方退回落单复核
    def _boom(*a, **k):
        raise RuntimeError("timeout")
    sc_local._vl_post = _boom
    jr3 = sc_local.joint_review(_JIMG, text="x", cfg=cfg_j, rules={}, cats=["无关图"])
    chk(jr3["ok"] is False and "timeout" in jr3["error"], "联合调用失败 → ok=False 可退回独立复核")
finally:
    sc_local._safety_model = _orig_sm
    sc_local._img_b64 = _orig_img
    sc_local._vl_post = _orig_vl

chk("sc_local.joint_review(" in src and "joint_judge" in src,
    "shicurator 7.5 调用 joint_review 并保存 joint_judge")
chk("if joint_judge:" in src and "复用联合双段复核的分类/打分" in src,
    "第 8 节本地裁判优先复用联合结果，不重复调用本地模型")
chk("prompt_type\": \"joint_review\"" in src or "'prompt_type': 'joint_review'" in src
    or '"joint_review"' in src, "日志/证据记录 joint_review 类型")

# ------------------------------------------------------------------ [4] 本地主模型
print("[4] decide=local：本地 VLM 就是主模型，分角色配置不参与判断")
chk(sc_local.local_main_mode({"local_model": {"enabled": True, "decide": "local"}}) is True,
    "decide=local → 主模型模式")
chk(sc_local.local_main_mode({"local_model": {"enabled": True, "decide": "auto"}}) is False,
    "decide=auto → 非主模型模式")
chk(sc_local.local_main_mode({"local_model": {"enabled": False, "decide": "local"}}) is False,
    "本地模型关闭 → 非主模型模式")

_live = ["text-only-7b", "qwen2.5-vl-7b-instruct"]
_cfg_roles = {"local_model": {"enabled": True, "decide": "local",
                              "models_root": "",
                              "roles": {"judge": "text-only-7b",
                                        "safety": "qwen2.5-vl-7b-instruct",
                                        "ocr_fallback": "qwen2.5-vl-7b-instruct"}}}
_r_main = sc_local.resolve_roles(_cfg_roles, _live)
chk(_r_main["judge"] == _r_main["safety"] == _r_main["ocr_fallback"] == _r_main["main"] != ""
    and _r_main["judge_src"] == "main",
    "主模型模式：三个角色统一落到同一个主视觉模型，忽略 roles.* 分角色配置")
chk("vl" in _r_main["main"].lower(), "主模型优先挑多模态视觉模型")
_cfg_roles["local_model"]["decide"] = "auto"
_r_auto = sc_local.resolve_roles(_cfg_roles, _live)
chk(_r_auto["judge"] == "text-only-7b" and _r_auto["safety"] != _r_auto["judge"],
    "auto 模式仍按 roles.* 分角色指派（旧行为不变）")

_dconf = sc_config.defaults()["local_model"]["decide"]
chk(_dconf == "local", "decide 默认 local（本地 VLM 定稿为主模型模式）")
chk("主模型" in _fields["local_model.decide"]["labels"]["local"]
    and "拿不准" in _fields["local_model.decide"]["labels"]["local"],
    "decide=local 标签说明「主模型，拿不准才上云」")
_conf_main = [c for c in sc_config.FIELD_CONFLICTS
              if c.get("if_path") == "local_model.decide" and "local" in (c.get("if_in") or [])]
chk(len(_conf_main) == 1
    and set(_conf_main[0]["disables"]) == {"local_model.roles.judge",
                                           "local_model.roles.safety",
                                           "local_model.roles.ocr_fallback"}
    and _conf_main[0]["wake"].get("local_model.decide") == "auto",
    "FIELD_CONFLICTS：decide=local 置灰三个分角色并可一键唤醒回 auto")
chk("判/安全预筛/图文兜底" in _conf_main[0]["reason"], "冲突原因写明主模型统一完成")
chk(all("参与判断" in _fields["local_model.roles." + r]["hint"]
        for r in ("judge", "safety", "ocr_fallback")),
    "三个分角色字段说明注明 local 模式不参与判断")
chk("裸露/半裸" in _fields["local_model.safety_scope"]["hint"]
    and "单独出现不构成色情" in _fields["local_model.safety_scope"]["hint"],
    "safety_scope 字段说明同步新口径")

chk("mainMode" in appjs and "本地 VLM 定稿（主模型模式）" in appjs
    and "if (!mainMode)" in appjs,
    "面板模型页：主模型模式隐藏分角色按钮并说明「拿不准才上云」")
chk("vlm_review" in appjs and "hardVlm" in appjs and "命中后动作" in appjs,
    "面板词库规则卡：命中后动作（本地 VLM 复核）开关 + 就绪状态")
chk("hard_vlm" in _read("sc_panel.py"), "面板 /api/lex 返回 hard_vlm")

# 策略与示例配置
_errs = sc_strategy.validate()
chk(not _errs, "策略校验通过：" + str(_errs)[:80])
_cat = sc_strategy.catalog()
chk(_cat.get("strategies") is not None or isinstance(_cat, dict), "策略目录正常")
chk("rule_vlm_codes" in example and "decide" in example,
    "config.example.yaml 已补 rule_vlm_codes / decide 说明")
chk("rule_vlm_codes" in _read("config.example.yaml"), "示例配置含 rule_vlm_codes: []")

print("")
if _fail:
    print("RESULT: %d FAILED" % len(_fail))
    for x in _fail:
        print("  - " + x)
    sys.exit(1)
print("RESULT: ALL OK")
