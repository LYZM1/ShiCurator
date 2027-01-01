# -*- coding: utf-8 -*-
"""回归：2026-12-26 用户需求（色情误判修复 / 统一本地 VLM 复核开关 / 联合双段 / 本地主模型 / 清理不崩）。

覆盖：
  [1] 色情判定按用户口径：器官命中是前提——人形+器官都中→隔离送审；人形未中+器官命中（如人体部位特写）
      →VLM 复核（确认→隔离送审 / 疑似→审核群 / 误判→放行 / 无法判断→审核群）；器官未命中不单独判色情，
      但 VLM 报性暗示（suggestive，确认/疑似/无法判断）→ 隔离待人工（2026-12-26 晚：性暗示判得准）；
      只报人体特写（无性暗示）仅记录；幼化/血腥按 VLM 处理；closeup 口径收紧。
  [2] 词库必拦规则「本地 VLM 复核」统一总开关（sensitive.rule_vlm_review）：不再逐条配置；
      sc_safety 接口 / shicurator._rule_vlm_review / rule_review（本地→看门狗触发转交云端→退回纯规则）；
      前端只有一个统一开关、逐条「命中就拦」开关与逐条动作开关移除。
  [3] 裁判初分 + 安全预筛合并为一次本地 VLM 调用、双段输出（joint_review），第 8 节复用。
  [4] decide=local 时本地 VLM 就是主模型（resolve_roles 统一主模型 / FIELD_CONFLICTS / 面板）。
  [5] 批量删除防护：_rm_file 捕获 SystemExit 等异常不外泄；隔离区销毁/清理不再把服务带崩。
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


src = _read("shicurator.py")
appjs = _read("web/app.js")
example = _read("config.example.yaml")
_fields = {f["path"]: f for _, f in sc_config.all_fields()}

# ------------------------------------------------------------------ [1] 色情判定
print("[1] 色情判定：器官命中是前提，人形未中+器官命中走 VLM 复核")
cfg_sc = {
    "local_model": {"enabled": True, "decide": "auto",
                    "safety_scope": ["性暗示", "人体特写"]},
}
chk("裸露/半裸" in sc_local.SAFETY_REVIEW_PROMPT and "穿衣完整" in sc_local.SAFETY_REVIEW_PROMPT,
    "closeup 口径收紧：裸露/半裸躯体占主体才算，穿衣完整/脸部自拍/合影一律 false")
chk("单独出现不构成色情" in sc_local.SAFETY_REVIEW_PROMPT
    and "色情判定前提是器官检测命中" in sc_local.SAFETY_REVIEW_PROMPT
    and "人形检测没命中时也可能正是人体部位特写" in sc_local.SAFETY_REVIEW_PROMPT,
    "提示词按用户口径：器官命中是前提；人形未中也可能就是人体部位特写，由 closeup+verdict 复核")
chk("裸露/半裸" in sc_local._SAFETY_SCOPE_DESC["人体特写"]
    and "前提是器官检测命中" in sc_local._SAFETY_SCOPE_DESC["人体特写"],
    "_SAFETY_SCOPE_DESC['人体特写'] 与主提示词口径一致")

_d1 = sc_local._safety_from_data(
    {"closeup": True, "suggestive": True, "gore": True, "verdict": "确认", "conf": 0.9},
    ["性暗示", "人体特写"])
chk(_d1["closeup"] and _d1["suggestive"] and _d1["gore"] is False,
    "_safety_from_data：没勾的项一律不算命中（gore=false），勾选的 closeup/suggestive 保留")

# safety_screen：VLM 侧只保留幼态/血腥命中，closeup/suggestive 仅记录
_orig_sr = sc_local.safety_review
try:
    sc_local.safety_review = lambda p, c: {
        "ok": True, "closeup": True, "suggestive": True, "minor_suspect": False,
        "gore": False, "conf": 0.9, "verdict": "确认", "why": "暴露", "model": "m",
        "prompt_type": "safety_review_four", "scope": ["性暗示", "人体特写"], "ms": 1,
        "skipped": False, "error": ""}
    sc = sc_local.safety_screen("x.png", cfg_sc)
    chk(sc["ok"] and sc["hits"] == [] and sc.get("suspect_hits") == ["suggestive"]
        and sc["force_review"] is True and sc["role"] == "",
        "safety_screen：VLM 确认且报性暗示 → 不判 nude 但 suspect_hits=['suggestive']、隔离待人工")
    chk(sc["four"]["closeup"] is True and sc["four"]["suggestive"] is True,
        "closeup/suggestive 仍记录在 four 里供留痕，不丢证据")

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
    chk(sc3["force_review"] is True and sc3.get("suspect_hits") == ["suggestive"],
        "safety_screen：疑似存疑且报性暗示 → 隔离待人工（suspect_hits=['suggestive']）")
finally:
    sc_local.safety_review = _orig_sr

# 7.5 单图决策纯函数 _safety_img_decision（用户四分支口径）
D = S._safety_img_decision
_rev_ok = {"closeup": True, "suggestive": True, "gore": False, "minor_suspect": False,
           "verdict": "确认", "why": "人体特写"}
_rev_sus = dict(_rev_ok, verdict="疑似存疑")
_rev_mis = dict(_rev_ok, verdict="误判可能")
_rev_unk = dict(_rev_ok, verdict="无法判断")
h, sus, txt = D(True, True, {}, False)
chk(h == ["nude"] and not sus and "人形+器官都命中" in txt,
    "人形+器官都命中 → nude（隔离/送审核群），不依赖 VLM")
h, sus, txt = D(True, True, _rev_ok, True)
chk(h == ["nude"] and "佐证" in txt, "人形+器官都命中时 VLM 结论只作佐证补充")
h, sus, txt = D(True, True, dict(_rev_ok, minor_suspect=True, gore=True), True)
chk(h == ["nude", "gore", "minor"], "人形+器官都命中时 VLM 的幼态/血腥照常追加命中")
h, sus, txt = D(False, True, _rev_ok, True)
chk(h == ["nude"] and not sus and "确认" in txt and "人体部位特写" in txt,
    "人形未中+器官命中（人体部位特写）+VLM确认 → 隔离/送审（不要求人形命中）")
h, sus, txt = D(False, True, _rev_sus, True)
chk(not h and sus == ["nude"] and "审核群" in txt,
    "人形未中+器官命中 +VLM疑似存疑 → 审核群")
h, sus, txt = D(False, True, _rev_mis, True)
chk(not h and not sus and "误判可能" in txt and "转正常打分" in txt and "放行" not in txt,
    "人形未中+器官命中 +VLM误判可能 → 不按安全项处置，转正常打分/门槛/目标群策略（不再写模糊的「放行」）")
h, sus, txt = D(False, True, _rev_unk, True)
chk(not h and sus == ["nude"] and "无法判断" in txt,
    "人形未中+器官命中 +VLM无法判断 → 审核群")
h, sus, txt = D(False, True, {}, False)
chk(not h and sus == ["nude"] and "不可用" in txt,
    "人形未中+器官命中 +VLM不可用 → 审核群（不单独定罪）")
h, sus, txt = D(True, False, _rev_ok, True)
chk(not h and sus == ["nude"] and "隔离待人工" in txt and "不判色情" not in txt,
    "人形命中但器官未命中 +VLM确认性暗示 → 隔离待人工（不再只记录）")
h, sus, txt = D(False, False, _rev_sus, True)
chk(not h and sus == ["nude"] and "隔离待人工" in txt,
    "人形未中+器官未命中 +VLM疑似性暗示 → 隔离待人工")
h, sus, txt = D(True, False, dict(_rev_ok, suggestive=False, closeup=True), True)
chk(not h and not sus and "不判色情" in txt and "记录" in txt,
    "器官未命中且 VLM 只报人体特写（无性暗示）→ 仅记录，不判色情")
_rev_gore = {"closeup": False, "suggestive": False, "gore": True, "minor_suspect": False,
             "verdict": "确认"}
h, sus, txt = D(False, False, _rev_gore, True)
chk(h == ["gore"] and "不判色情" in txt, "器官未命中但 VLM 确认血腥 → 仅按血腥处理，不判色情")
h, sus, txt = D(False, True, dict(_rev_ok, closeup=False, suggestive=False,
                                  gore=True, minor_suspect=False, verdict="确认"), True)
chk(h == ["gore"] and "nude" not in h,
    "人形未中+器官命中但 VLM 只确认血腥（没报性化）→ 不硬套色情 nude")

i75 = src.find("# 7.5")
i76 = src.find("# 7.5x-pre")
seg75 = src[i75:i76] if i75 >= 0 and i76 > i75 else ""
chk(seg75 != "", "定位到 7.5 本地安全预筛代码段")
chk("_safety_img_decision(" in seg75, "7.5 调用 _safety_img_decision 统一判定")
chk('suspect_hits.append("suggestive")' not in src
    and '_new_sus.append("suggestive")' not in src,
    "旧的器官未命中 → suspect_hits=[suggestive] 误判路径已移除")
chk("if person_hit and organ_hit:" in src and "if organ_hit and not person_hit:" not in src,
    "判定集中在 _safety_img_decision（person_hit+organ_hit 与 organ_hit 分支）")
chk("organ_real_block" in _read("sc_organ.py") and "organ_suspect" in _read("sc_organ.py"),
    "器官检测阈值参数仍在（organ_real_block/organ_suspect）")
chk("三条件同时成立" not in _read("README.md")
    and "三条件同时成立" not in _read("config.example.yaml"),
    "文档/示例配置不再写错误的「三条件同时成立」")
chk("人形未中+器官命中" in _read("README.md") or "人形未中 + 器官命中" in _read("README.md"),
    "README 写明人形未中+器官命中 → VLM 复核的口径")

# ------------------------------------------------------------------ [2] 统一总开关
print("[2] 必拦规则本地 VLM 复核：统一总开关（不再逐条）")
chk("sensitive.rule_vlm_review" in _fields
    and _fields["sensitive.rule_vlm_review"]["type"] == "bool"
    and _fields["sensitive.rule_vlm_review"]["default"] is False,
    "schema：sensitive.rule_vlm_review 统一 bool 总开关，默认关（纯规则 0 token）")
chk("sensitive.rule_vlm_codes" not in _fields, "schema 已移除逐条 rule_vlm_codes")
chk((sc_config.defaults().get("sensitive") or {}).get("rule_vlm_review") is False,
    "默认配置 rule_vlm_review=False")
_mig = sc_config.normalize({"sensitive": {"rule_vlm_codes": ["gore"]}})
chk(_mig["sensitive"].get("rule_vlm_review") is True
    and "rule_vlm_review" in " ".join(_mig.get("_legacy_notes") or []),
    "旧配置迁移：rule_vlm_codes 非空 → 统一总开关打开并留迁移提示")

cfg_v = {"sensitive": {"rule_vlm_review": True}}
cfg_v_off = {"sensitive": {"rule_vlm_review": False}}
chk(sc_safety.rule_vlm_review(cfg_v) is True and sc_safety.rule_vlm_review(cfg_v_off) is False,
    "sc_safety.rule_vlm_review 读总开关")
chk(sc_safety.rule_vlm_on("gore", cfg_v) and sc_safety.rule_vlm_on("explicit", cfg_v)
    and not sc_safety.rule_vlm_on("gore", cfg_v_off),
    "rule_vlm_on 统一按总开关判断（所有规则一致）")
rv = {r["code"]: r for r in sc_safety.rules_view(cfg_v)}
chk(len(rv) >= len(sc_safety.CODES), "rules_view 仍覆盖全部内置规则")
chk(all("vlm_review" not in r for r in rv.values()), "rules_view 不再带逐条 vlm_review")
p = sc_safety.plan_hard("gore", ["x"], True, cfg_v)
# 2026-12-28 第 02 条：每条规则可单独勾选「命中就拦截内容」，plan_hard 多回一份 hard_block_codes
chk(set(p) == {"hard_words_extra", "hard_words_drop", "hard_block_codes", "hard_rule_off"}
    and "rule_vlm_codes" not in p, "plan_hard 只回词/开关清单，不再维护逐条复核")
chk('"hard_vlm_review"' in src and '"sensitive.rule_vlm_review": False' in src,
    "shicurator 新增 hard_vlm_review 动作；hard_reset 复位总开关")
# 2026-12-29：面板统一改走草稿保存（_draftSet），前端不再直接调 hard_vlm_review 动作
chk("sensitive.rule_vlm_review" in appjs and "hard-action-sw" in appjs and "统一「命中后动作」总开关" in appjs
    and "hard_intercept" in appjs and "命中规则时拦截内容" in appjs,
    "前端：必拦规则卡有统一「命中后动作」开关 + 总开关「命中规则时拦截内容」")

# rule_review：本地 / 看门狗转交云端 / 退回纯规则
_orig_sm = sc_local._safety_model
_orig_chat = sc_local._chat_raw
_orig_gt = sc_local.guard_tripped
_orig_tc = sc_vlmapi.text_chat
try:
    sc_local._safety_model = lambda cfg=None: ("m-vl", {}, "")
    sc_local._chat_raw = lambda prompt, lm, system="", json_mode=True, max_tokens=0, **kw: json.dumps(
        {"verdict": "误判可能", "context": "玩梗", "conf": 0.82, "why": "整活反讽"}, ensure_ascii=False)
    rr = sc_local.rule_review("一段玩梗文字", cfg_v, codes=["gore"])
    chk(rr["ok"] and rr["via"] == "local" and rr["verdict"] == "误判可能"
        and rr["context"] == "玩梗" and rr["model"] == "m-vl",
        "rule_review 本地可用时走本地，解析 verdict/context/why")

    calls = {"cloud": 0}
    sc_local._safety_model = lambda cfg=None: ("", {}, "本地模型未运行")
    sc_local._chat_raw = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("should not call"))
    sc_local.guard_tripped = lambda cfg=None, within_s=300.0: True
    sc_vlmapi.text_chat = lambda prompt, cfg=None, system="", max_tokens=220: (
        calls.__setitem__("cloud", calls["cloud"] + 1)
        or {"ok": True, "text": json.dumps({"verdict": "确认", "context": "真实违规",
                                            "conf": 0.9, "why": "留渠道"}, ensure_ascii=False),
            "model": "cloud-txt"})
    rr2 = sc_local.rule_review("留渠道文字", cfg_v, codes=["gore"])
    chk(rr2["ok"] and rr2["via"] == "cloud" and rr2["verdict"] == "确认" and calls["cloud"] == 1,
        "看门狗触发且本地不可用 → 转交云端 text_chat 复核（via=cloud）")
    sc_local.guard_tripped = lambda cfg=None, within_s=300.0: False
    rr3 = sc_local.rule_review("留渠道文字", cfg_v, codes=["gore"])
    chk(rr3["ok"] is False and rr3["skipped"] is True,
        "本地不可用且非看门狗 → ok=False 退回纯规则 0 token")
finally:
    sc_local._safety_model = _orig_sm
    sc_local._chat_raw = _orig_chat
    sc_local.guard_tripped = _orig_gt
    sc_vlmapi.text_chat = _orig_tc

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
    S._cfg = {"sensitive": {"rule_vlm_review": False}}
    called = {"n": 0}
    sc_local.rule_review = lambda *a, **k: called.__setitem__("n", called["n"] + 1) or {"ok": True}
    off = S._rule_vlm_review("blob", [{"code": "gore"}], "群", "正文规则")
    chk(off["applied"] is False and called["n"] == 0, "总开关关 → 不调用本地 VLM，直接按规则处置")

    S._cfg = {"sensitive": {"rule_vlm_review": True}}
    sc_local.rule_review = lambda blob, cfg=None, codes=None, images=None: {
        "ok": True, "verdict": "误判可能", "context": "新闻科普", "conf": 0.7,
        "why": "转述新闻", "model": "m", "via": "local", "skipped": False, "error": ""}
    a = S._rule_vlm_review("blob", [{"code": "gore"}, {"code": "minor"}], "群", "图内文字规则")
    chk(a["applied"] and a["downgrade"] and a["codes"] == ["gore", "minor"]
        and a["verdict"] == "误判可能", "总开关开：误判可能 → 降级隔离区待人工（所有命中规则统一复核）")
    sc_local.rule_review = lambda blob, cfg=None, codes=None, images=None: {
        "ok": True, "verdict": "确认", "context": "真实违规", "conf": 0.9,
        "why": "确实留渠道", "model": "m", "via": "local", "skipped": False, "error": ""}
    b = S._rule_vlm_review("blob", [{"code": "gore"}], "群", "正文规则")
    chk(b["applied"] and not b["downgrade"], "确认 → 维持原规则处置")
    sc_local.rule_review = lambda blob, cfg=None, codes=None, images=None: {
        "ok": False, "verdict": "", "context": "", "why": "", "via": "",
        "skipped": True, "error": "未运行"}
    c = S._rule_vlm_review("blob", [{"code": "gore"}], "群", "正文规则")
    chk(c["applied"] is False and c["downgrade"] is False, "VLM 不可用 → applied=False 退回纯规则")
finally:
    S._cfg = _orig_cfg
    sc_local.rule_review = _orig_rr

# 前端不再有逐条「这条规则（命中就拦）」开关与逐条动作开关
i_hr = appjs.find("function hardRow(r)")
i_save = appjs.find("async function saveHard(", i_hr)
seg_row = appjs[i_hr:i_save] if i_hr >= 0 and i_save > i_hr else ""
chk(seg_row != "", "定位到 hardRow 函数")
chk("vlmReview" not in seg_row and "swRow" not in seg_row and "vlm_review" not in seg_row,
    "前端规则行已移除逐条「命中就拦」开关与逐条本地 VLM 复核开关")
chk("_draftSet(\"sensitive.rule_vlm_review\"" in appjs and "hard_vlm_review" in src,
    "前端统一开关写入 sensitive.rule_vlm_review 草稿（后端动作 hard_vlm_review 保留）")

# ------------------------------------------------------------------ [3] 联合双段
print("[3] 裁判初分 + 安全预筛合并一次本地 VLM 调用、双段输出")
chk(hasattr(sc_vlmapi, "text_chat"), "sc_vlmapi.text_chat（纯文本云端复核）存在")
cfg_j = {"local_model": {"enabled": True, "decide": "local", "max_chars": 800,
                         "safety_scope": ["性暗示", "人体特写", "血腥", "幼化/未成年"]}}
_orig_sm2 = sc_local._safety_model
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

    def _boom(*a, **k):
        raise RuntimeError("timeout")
    sc_local._vl_post = _boom
    jr3 = sc_local.joint_review(_JIMG, text="x", cfg=cfg_j, rules={}, cats=["无关图"])
    chk(jr3["ok"] is False and "timeout" in jr3["error"], "联合调用失败 → ok=False 可退回独立复核")
finally:
    sc_local._safety_model = _orig_sm2
    sc_local._img_b64 = _orig_img
    sc_local._vl_post = _orig_vl

chk("sc_local.joint_review(" in src and "joint_judge" in src,
    "shicurator 7.5 调用 joint_review 并保存 joint_judge")
chk("if joint_judge:" in src and "复用联合双段复核的分类/打分" in src,
    "第 8 节本地裁判优先复用联合结果，不重复调用本地模型")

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
    "单模型兼任：三个角色统一落到同一个主模型，忽略 roles.* 分角色配置")
chk("vl" in _r_main["main"].lower(), "主模型优先挑多模态视觉模型")
_cfg_roles["local_model"]["decide"] = "auto"
_r_auto = sc_local.resolve_roles(_cfg_roles, _live)
chk(_r_auto["judge"] == _r_auto["safety"] == _r_auto["ocr_fallback"] == _r_auto["main"]
    and _r_auto["main"] == _r_main["main"],
    "auto 模式也同样是单模型兼任（不再按 roles.* 分角色指派）")

chk(sc_config.defaults()["local_model"]["decide"] == "local",
    "decide 默认 local（本地 VLM 定稿为主模型模式）")
chk("主模型" in _fields["local_model.decide"]["labels"]["local"]
    and "拿不准" in _fields["local_model.decide"]["labels"]["local"],
    "decide=local 标签说明「主模型，拿不准才上云」")
chk(all(("local_model.roles." + r) not in _fields for r in ("judge", "safety", "ocr_fallback")),
    "local_model.roles.judge/safety/ocr_fallback 三个分角色字段已删")
_conf_main = [c for c in sc_config.FIELD_CONFLICTS
              if c.get("if_path") == "local_model.decide" and "local" in (c.get("if_in") or [])]
chk(len(_conf_main) == 0, "FIELD_CONFLICTS 不再有 decide=local 置灰分角色的条目")
_sec_local = [s for s in sc_config.SECTIONS if s.get("id") == "local"][0]
chk("自动同时兼任" in _sec_local["desc"] and "只认一个本地模型" in _sec_local["desc"],
    "本地模型段落说明：只认一个模型自动兼任三角色")
chk("裸露/半裸" in _fields["local_model.safety_scope"]["hint"]
    and "单独出现不构成色情" in _fields["local_model.safety_scope"]["hint"]
    and "人形未中+器官命中" in _fields["local_model.safety_scope"]["hint"],
    "safety_scope 字段说明同步四分支口径")

chk("一个本地模型兼任全部角色" not in appjs and "setRole" not in appjs and "ROLE_LABEL" not in appjs,
    "面板模型页：单模型兼任全部角色（2026-12-27 已按用户要求删掉该说明块），不再有分角色指派按钮")
chk("hard_vlm" in _read("sc_panel.py") and "rule_vlm_review" in _read("sc_panel.py"),
    "面板 /api/lex 返回 hard_vlm（含统一开关状态 review）")

# ------------------------------------------------------------------ [5] 清理防护
print("[5] 清理/销毁防护：批量删除异常不再把服务带崩")
chk(hasattr(S, "_rm_file") and callable(S._rm_file), "shicurator 新增 _rm_file 安全删除辅助")
_rm_body = src[src.find("def _rm_file"):src.find("def _safety_img_decision")]
chk(src.count("os.remove(") <= 1 and "os.remove(pth)" in _rm_body,
    "shicurator 的文件删除统一走 _rm_file（只剩 _rm_file 内部一处 os.remove）")
chk("_rm_file(pth)" in src.split("if name == \"quarantine_destroy\":")[1][:1800],
    "quarantine_destroy 批量销毁改走 _rm_file（捕获 SystemExit 不再中断请求）")
chk("except BaseException" in _rm_body,
    "_rm_file 捕获 BaseException（含沙箱批量删除拦截抛出的 SystemExit）")

_rm_orig = os.remove
_tmpf = tempfile.NamedTemporaryFile(delete=False, suffix=".tmp")
_tmpf.write(b"x")
_tmpf.close()
try:
    def _sys_exit(p):
        raise SystemExit(1)
    os.remove = _sys_exit
    chk(S._rm_file(_tmpf.name) is False, "_rm_file 在 os.remove 抛 SystemExit 时安全返回 False")
finally:
    os.remove = _rm_orig
    try:
        os.remove(_tmpf.name)
    except OSError:
        pass

# 策略与示例配置
_errs = sc_strategy.validate()
chk(not _errs, "策略校验通过：" + str(_errs)[:80])
chk(isinstance(sc_strategy.catalog(), dict), "策略目录正常")
chk("rule_vlm_review" in example and "统一总开关" in example and "decide" in example,
    "config.example.yaml 已补 decide / 统一总开关 rule_vlm_review 说明")
chk("三条件" not in example, "示例配置不再写错误的「三条件」")


# ------------------------------------------------------------------ [6] 当晚增补
print("[6] 2026-12-26 晚：词表规则复核 / 逐条启用开关 / 美图分张 / 聚合删旧参 / 面板布局")
chk("必拦规则 + 词表规则" in _fields["sensitive.rule_vlm_review"]["label"]
    and "广告词/敏感词" in _fields["sensitive.rule_vlm_review"]["hint"]
    and "政治类" in _fields["sensitive.rule_vlm_review"]["hint"],
    "统一开关「本地 VLM复核（开/关）」覆盖必拦规则 + 广告词/敏感词/政治类")
chk('_rule_vlm_review(text, [{"code": "广告词"}]' in src
    and '_rr_detail.append({"code": "敏感词"})' in src
    and '_rr_ocr_detail.append({"code": "敏感词"})' in src
    and '_rr_ado = _rule_vlm_review(ocr_text or ocr_all, [{"code": "广告词"}]' in src
    and '_rr_txt = _rule_vlm_review(text, _rr_detail' in src,
    "shicurator：正文/图内 广告词、敏感词、政治类（hard_detail）都走 _rule_vlm_review")

chk("hard-en-sw" in seg_row and "_hardDraft(r.code, words, next" in seg_row
    and "vlmReview" not in seg_row and "vlm_review" not in seg_row,
    "hardRow：每条规则恢复启用/停用开关（走草稿），且无逐条 VLM 复核开关")
chk("on: wantOn === undefined ? on : !!wantOn" in appjs
    and 'bool(payload.get("on", True))' in src,
    "saveHard 载荷带 on，后端 hard_save 读 on 写 hard_rule_off")
chk("本地 VLM复核（开/关）" in appjs and "命中后动作：统一" not in appjs
    and "命中后动作：统一" not in example,
    "面板/示例不再用「命中后动作：统一开关」让人猜，统一叫「本地 VLM复核（开/关）」")

chk("joint_judges" in src and "_beauty_note" in src
    and "成套不拆、不做中间裁剪" in src
    and "_bj = joint_judges.get(_bi)" in src,
    "同批美图成套不拆（D-011）：发送形式即声明相关性，未过线图保留、代表分取过线最高张（旧分张判定口径已推翻）")
chk("器官未命中但VLM确认性暗示" in src and "器官未命中但VLM" in src,
    "_safety_img_decision：器官未命中 + VLM 报性暗示 → 隔离待人工")

_removed_agg = ["max_images", "split_complete", "split_text_chars", "split_similar_max",
                "same_enabled", "same_min_parts", "same_sim_hi", "same_sim_lo",
                "bisect_max_calls"]
chk(all(("aggregate." + k) not in _fields for k in _removed_agg),
    "schema 已删 aggregate 旧本地拆包/二分同串参数")
_aggn = sc_config.normalize({"aggregate": {"max_images": 4, "same_sim_hi": 0.75}})
_aggn_notes = _aggn.get("_legacy_notes") or []
chk(any("aggregate." in n and "已删" in n for n in _aggn_notes)
    and "max_images" not in (_aggn.get("aggregate") or {}),
    "旧配置 aggregate.max_images 等被忽略并给出旧配置提示")
chk("连发闭合" in _fields["aggregate.gap_done"]["hint"]
    and "整体内容判定" in _fields["aggregate.gap_done"]["hint"],
    "gap_done 文案：连发闭合、开始整体内容判定（不是发送）")
import sc_aggregate
_o = sc_aggregate._opts({"aggregate": {"max_images": 9, "same_enabled": True}})
chk("max_images" not in _o and _o["same_sim_hi"] == 0.75 and _o["same_sim_lo"] == 0.45,
    "_opts 不再暴露旧参数（仅保留内部相似度常量给集中搬运闸）")
_evs = [{"message": [{"type": "text", "data": {"text": "a"}}], "user_id": 1},
        {"message": [{"type": "text", "data": {"text": "b"}}], "user_id": 1}]
chk(len(sc_aggregate._group_events(_evs, _o)) == 1
    and len(sc_aggregate._group_events(_evs, _o)[0]) == 2,
    "_group_events 整梭子合成一组，不再本地切分")
_src_agg = _read("sc_aggregate.py")
chk("_series_same" not in _src_agg and "闸 B" not in _src_agg,
    "已删旧二分同串 _series_same 与闸 B")
chk('f.path === "review_under_threshold"' not in appjs and "rm-under" not in appjs
    and _fields["review_under_threshold"].get("hidden") is not True,
    "review_under_threshold 已移回连发聚合段左栏原位（审核通知模式卡片不再代管、不再隐藏）")

_html = _read("web/index.html")
_css = _read("web/style.css")
_i_dash = _html.find('class="dash"')
_i_tabs = _html.find('class="tabs"')
_kwbar = _html.find('id="kwbar"')
_kw = _html.find('id="kwcloud"')
_i_card1 = _html.find('分数仪表盘')
_i_dash_end = _html.find('今日分数分布')
chk('class="kwbar"' in _html and "今日高频关键词" in _html
    and _i_card1 < _kwbar < _kw < _i_dash_end < _i_tabs
    and _html.count('id="kwcloud"') == 1
    and "kwcloud-wrap" not in _html,
    "今日高频关键词词云放进分数仪表盘卡片底部（红框处），不再单独占全宽一行")
_kw_css = _css.split(".kwcloud {")[1].split("}")[0] if ".kwcloud {" in _css else ""
_kwbar_css = _css.split(".kwbar .kwcloud {")[1].split("}")[0] if ".kwbar .kwcloud {" in _css else ""
chk("flex-wrap: nowrap" in _kwbar_css and "overflow: hidden" in _kwbar_css
    and "nowrap" in _css.split(".kw {")[1].split("}")[0]
    and "getBoundingClientRect" in appjs and "c.style.display = \"none\"" in appjs,
    "词云单行不换行，排到卡片右边界外的词不再显示（按容器宽度裁）")
chk("kws.slice(0, 16)" in appjs, "关键词云最多渲染 16 个（与说明一致）")
_i_lm = appjs.find('$("s-lm").textContent')
_i_lmb = appjs.find('$("s-lm-b").className')
chk("shortModel" not in appjs[_i_lm:_i_lmb] and "lmName" in appjs[_i_lm:_i_lmb],
    "本地 VLM预筛状态行完整显示模型名，不再 shortModel 截断")
chk('class="status-item si-wrap"' in _html
    and ".status-item.si-wrap .si-val" in _css
    and "word-break: break-word" in _css
    and "align-items: flex-start" in _css,
    "本地 VLM预筛行支持换行，值列首字对齐（不跑到标签名下方）")

# ------------------------------------------------------------------ [8] 2026-12-26 第二轮
print("\n[8] 单模型三角色 / 删旧开关 / 多标签页收工 / SigLIP 残留清理")
_src_sh = _read("shicurator.py")
_src_cfg = _read("sc_config.py")
_src_panel = _read("sc_panel.py")
_src_strat = _read("sc_strategy.py")
_src_safety = _read("sc_safety.py")
_ex_yaml = _read("config.example.yaml")

# 8.1 模型页：SigLIP 残留 / 释放鉴图内存按钮 / 鉴黄提示
chk("SigLIP" not in appjs and "释放鉴图内存" not in appjs and "vision_release" not in appjs,
    "模型页已删 SigLIP 分类模型 tick、「释放鉴图内存」按钮及其悬浮提示")
chk("本地模型和云端模型都可能误判或漏判" in appjs
    and "本地模型会漏（远景" not in appjs and "云端也会漏（模糊" not in appjs,
    "鉴黄提示文案更新：本地与云端都可能误判漏判，不再具体举例")
chk("SigLIP" not in _src_cfg and "SigLIP" not in _src_strat,
    "配置字段说明与策略文案不再出现 SigLIP")
chk("本地图片分类无结论" not in _src_sh and "gallery_notes" not in _src_sh,
    "日志不再打「本地图片分类无结论」与 gallery_notes 残留")
_i_reuse = _src_sh.find("复用联合双段复核的分类/打分")
chk(_i_reuse > 0 and "把握 " in _src_sh[_i_reuse - 200:_i_reuse + 500]
    and "理由：" in _src_sh[_i_reuse - 200:_i_reuse + 500],
    "[judge] 复用联合双段复核日志补上 conf（把握）与 why（理由）")

# 8.2 单模型兼任三角色 + 三参数删除
chk(all(p not in _fields for p in ("local_model.roles.judge", "local_model.roles.safety",
                                   "local_model.roles.ocr_fallback")),
    "local_model.roles.judge/safety/ocr_fallback 三个参数已删")
_r_live = ["text-only-7b", "qwen2.5-vl-7b-instruct"]
_rr = sc_local.resolve_roles({"local_model": {"enabled": True, "decide": "auto",
                                              "roles": {"judge": "text-only-7b"}}}, _r_live)
chk(_rr["judge"] == _rr["safety"] == _rr["ocr_fallback"] == _rr["main"]
    and "vl" in _rr["main"].lower(),
    "单模型模式：忽略旧 roles.*，多模态模型自动兼任裁判/安全预筛/图文兜底")
_rr2 = sc_local.resolve_roles({}, ["text-only-7b"], with_meta=False)
chk(_rr2["judge"] == "text-only-7b" and _rr2["safety"] == "" and _rr2["ocr_fallback"] == "",
    "只有纯文本模型：只兼任裁判，看图两角色留空自动跳过")
chk("setRole" not in appjs and "ROLE_LABEL" not in appjs and "roleBtns" not in appjs
    and "本地主模型 · 兼任全部角色" in appjs,
    "模型行不再有 裁判/预筛/兜底 指派按钮；改为标出自动兼任全部角色")
chk("只认一个本地模型" in sc_config.SECTIONS[[s["id"] for s in sc_config.SECTIONS].index("local")]["desc"]
    and "自动同时兼任三个角色" in sc_config.SECTIONS[[s["id"] for s in sc_config.SECTIONS].index("local")]["desc"],
    "本地模型段落说明重写：单模型自动兼任三角色")

# 8.3 删旧字段：hide_categories / never_release_kinds / side_allow_kinds
for _p in ("panel.hide_categories", "sensitive.never_release_kinds", "sensitive.side_allow_kinds"):
    chk(_p not in _fields, f"字段已删：{_p}")
_c_old = sc_config.normalize({"panel": {"hide_categories": ["政治"]},
                              "sensitive": {"never_release_kinds": ["色情"],
                                            "side_allow_kinds": ["暴力"]},
                              "local_model": {"roles": {"judge": "x"}}})
_old_notes = "\n".join(_c_old.get("_legacy_notes") or [])
chk("hide_categories" not in (_c_old.get("panel") or {})
    and "never_release_kinds" not in (_c_old.get("sensitive") or {})
    and "side_allow_kinds" not in (_c_old.get("sensitive") or {})
    and "roles" not in (_c_old.get("local_model") or {}),
    "旧配置残留的四个旧键 normalize 后全部忽略不落盘")
chk("panel.hide_categories" in _old_notes and "never_release_kinds" in _old_notes
    and "side_allow_kinds" in _old_notes and "local_model" in _old_notes,
    "旧键被删时给出 _legacy_notes 提示")
chk("hide_categories" not in _ex_yaml and "never_release_kinds" not in _ex_yaml
    and "side_allow_kinds" not in _ex_yaml and "roles:" not in _ex_yaml,
    "config.example.yaml 同步删四个旧键")
chk('catHiddenSet' not in appjs and 'panel.hide_categories' not in appjs,
    "前端删除隐藏分类过滤与删除分类时的旧键清理")
chk("_never_release_kind" not in _src_sh and 'get("never_release_kinds")' not in _src_sh
    and 'get("side_allow_kinds")' not in _src_safety and "_never_release_kind(" not in _src_sh,
    "引擎/安全判定不再读取 never_release_kinds / side_allow_kinds")
_d_allow = sc_safety.decide("暴力", "side", False, {"sensitive": {"enforcement": "allow"}})
_d_quar = sc_safety.decide("暴力", "side", False, {"sensitive": {"enforcement": "quarantine"}})
chk(_d_allow["status"] == "pending" and _d_quar["status"] == "quarantined",
    "allow 档擦边项直接按主看点打分；隔离档擦边项进隔离区")

# 8.4 多标签页：全部关完才收工
chk("closed: false" in appjs and "HEARTBEAT.closed = true" in appjs
    and "if (!HEARTBEAT.on || HEARTBEAT.closed) return;" in appjs,
    "前端 bye 后锁死心跳（closed），迟到的 visibilitychange / 定时器不再发心跳")
chk('"closed": set()' in _src_panel and "tid in HB[\"closed\"]" in _src_panel
    and "HB[\"closed\"].add(tid)" in _src_panel,
    "后端记住已告别的标签页 id：同一 id 的竞态心跳被忽略，不会重新注册导致永不退出")
chk("只要还有一个页面开着" in _src_cfg and "所有控制台标签页都关掉之后约 3 秒" in _src_cfg,
    "exit_on_close 字段说明同步：多标签页只关一个不退出，全部关完才收工")

print("")
if _fail:
    print("RESULT: %d FAILED" % len(_fail))
    for x in _fail:
        print("  - " + x)
    sys.exit(1)
print("RESULT: ALL OK")
