# -*- coding: utf-8 -*-
"""2026-12-22 批次回归：Token 汇总全量 / 目标群策略解析评估 / 链接审查顺序 /
保留期默认 / 控制台防误触急停 / /状态链路 / 23类清理 / SSE 候选载荷。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import sc_config
import sc_console
import shicurator as sc

ok = 0
fail = []


def chk(cond, msg):
    global ok
    if cond:
        ok += 1
        print("  ok " + msg)
    else:
        fail.append(msg)
        print("  FAIL " + msg)


# ---- 1. TOKEN_GROUPS：全量、路径全部存在、含关键 Token 项、23 类字段已删
all_paths = {f["path"] for _, f in sc_config.all_fields()}
tg_paths = [p for g in sc_config.TOKEN_GROUPS for p in g["paths"]]
chk(all(p in all_paths for p in tg_paths), "Token 汇总：分组内路径全部存在于 schema")
chk(len(tg_paths) == len(set(tg_paths)), "Token 汇总：路径不重复")
chk(len(tg_paths) >= 80 and len(sc_config.TOKEN_GROUPS) == 8,
    f"Token 汇总：8 组 {len(tg_paths)} 项全量覆盖")
for must in ("score_threshold", "offpeak.cloud_policy", "offpeak.providers_text",
             "vision.max_images", "vision_triage.enabled", "vision.anime_role_enabled",
             "vision.meme_search", "disable_thinking", "llm.system_prompt",
             "image_link_gate.mode", "link_policy.cloud_review_enabled",
             "max_publish_per_day", "vlm_api.enabled"):
    chk(must in tg_paths, f"Token 汇总：包含 {must}")
chk("vision_triage.floor_min" not in all_paths, "23 类清理：floor_min 字段已从 schema 删除")
chk("vision_triage.floor_min" not in tg_paths, "23 类清理：floor_min 不在 Token 汇总")
chk("图片分类模型23类" not in open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read(),
    "23 类清理：前端状态不再显示 23 类分类模型")

# ---- 2. 保留期默认值
d = sc_config.defaults()
chk(d.get("retention_days") == 90, "保留期：原始消息默认 90 天")
chk(d.get("candidate_retention_days") == 30, "保留期：候选默认 30 天")

# ---- 3. parse_target_policy
Y1 = """100001:
  min_score: 6.5
  prefer_words: [二次元]
  allow_words: [梗]
  semantic_rules:
    - text: 二游互喷
      action: review
      allow_if_independent: true
"""
doc, errs = sc_config.parse_target_policy(Y1)
chk(not errs and doc["100001"]["min_score"] == 6.5 and doc["100001"]["prefer_words"] == ["二次元"]
    and doc["100001"]["semantic_rules"][0]["allow_if_independent"] is True,
    "策略解析：YAML 正常解析（含旧 allow_words / 语义规则）")
chk(not errs and doc["100001"]["allow_words"] == ["梗"], "策略解析：allow_words 仍兼容")
BAD_KEYS = """100001:
  bogus: 1
"""
_, e1 = sc_config.parse_target_policy(BAD_KEYS)
chk(e1 and "不认识" in e1[0] and "100001" in e1[0], "策略解析：未知字段报错并点名字段")
_, e2 = sc_config.parse_target_policy("100001:" + chr(10) + "  min_score: 99" + chr(10))
chk(e2 and "0–10" in e2[0], "策略解析：min_score 超范围报错")
BAD_ACT = """100001:
  semantic_rules:
    - text: x
      action: nuke
"""
_, e3 = sc_config.parse_target_policy(BAD_ACT)
chk(e3 and "action" in e3[0], "策略解析：非法 action 报错")
_, e4 = sc_config.parse_target_policy("abc:" + chr(10) + "  min_score: 6" + chr(10))
chk(e4 and "格式不对" in e4[0], "策略解析：非法目标键报错")
BAD_YAML = "100001:" + chr(10) + "  min_score: 6" + chr(10) + "   bad: [" + chr(10)
_, e5 = sc_config.parse_target_policy(BAD_YAML)
chk(e5 and "行" in e5[0], "策略解析：YAML 语法错误带行号")

# ---- 4. target_policy_eval
POL = '''100001:
  min_score: 6.5
  categories: [二次元图, 见闻]
  block_words: [广告]
  avoid_strict_words: [引战]
  prefer_words: [梗]
  soft_allow_words: [节目效果]
  avoid_words: [水印]
  allow_words: [旧偏好]
  semantic_rules:
    - text: 二游互喷
      action: deny
      allow_if_independent: true
    - text: 求资源
      action: review
      allow_if_independent: false
    - text: 名场面
      action: boost
    - text: 刷屏
      action: deprioritize
'''
old_cfg = sc._cfg
try:
    sc._cfg = {"target_policy": POL,
               "targets": [{"kind": "group", "id": 100001}, {"kind": "group", "id": 100002}],
               "categories": {"二次元图": {"enabled": True, "min_score": 6}, "见闻": {"enabled": True}},
               "score_threshold": 6}
    sc._TP_DOC_CACHE.clear()
    ev = sc.target_policy_eval("group:100001", {"category": "二次元图", "score": 7.0,
                                                 "content_text": "好梗，名场面"})
    chk(ev["decision"] == "allow" and ev["score_delta"] >= 1.5,
        "策略评估：偏好词 +0.5、旧 allow_words 并入偏好、boost +1.0")
    ev = sc.target_policy_eval("group:100001", {"category": "二次元图", "score": 7.0,
                                                 "content_text": "含广告内容"})
    chk(ev["decision"] == "deny" and "屏蔽词" in ev["why"], "策略评估：屏蔽词直接 deny")
    ev = sc.target_policy_eval("group:100001", {"category": "二次元图", "score": 7.0,
                                                 "content_text": "这是引战帖"})
    chk(ev["decision"] == "deny" and "引战" in ev["why"], "策略评估：硬避开词直接 deny")
    ev = sc.target_policy_eval("group:100001", {"category": "二次元图", "score": 5.8,
                                                 "content_text": "节目效果很好"})
    chk(ev["decision"] == "allow" and "软放行" in ev["why"], "策略评估：软放行词补足目标群最低分")
    ev = sc.target_policy_eval("group:100001", {"category": "二次元图", "score": 4.0,
                                                 "content_text": "普通图"})
    chk(ev["decision"] == "deny" and "最低分" in ev["why"], "策略评估：低于目标群最低分 deny")
    ev = sc.target_policy_eval("group:100001", {"category": "日常", "score": 8.0,
                                                 "content_text": "无关"})
    chk(ev["decision"] == "deny" and "只收分类" in ev["why"], "策略评估：分类不在白名单 deny")
    ev = sc.target_policy_eval("group:100001", {"category": "二次元图", "score": 9.0,
                                                 "content_text": "二游互喷大战"})
    chk(ev["decision"] == "allow" and "独立看点" in ev["why"], "策略评估：deny 规则有独立看点可豁免")
    ev = sc.target_policy_eval("group:100001", {"category": "二次元图", "score": 4.5,
                                                 "content_text": "二游互喷大战"})
    chk(ev["decision"] == "deny", "策略评估：无独立看点的 deny 规则照常拦截")
    ev = sc.target_policy_eval("group:100001", {"category": "二次元图", "score": 7.0,
                                                 "content_text": "求资源"})
    chk(ev["decision"] == "review" and "人工审核" in ev["why"], "策略评估：review 规则转人工")
    ev = sc.target_policy_eval("group:100002", {"category": "日常", "score": 1.0,
                                                 "content_text": "无关"})
    chk(ev["decision"] == "allow", "策略评估：未配置策略的目标群不受限")
    note = sc._target_policy_note({"category": "日常", "score": 8.0, "content_text": "无关"})
    chk("目标群：" in note and "100001（未投" in note and "100002（策略命中）" in note,
        "审核群目标群提示：只列命中/未投原因，不混在一起")
finally:
    sc._cfg = old_cfg
    sc._TP_DOC_CACHE.clear()

# ---- 5. 链接审查顺序：黑名单只隔离不推审；review 才推审
called = {"review": 0}


class _DummyDB:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **k):
        return None


old_linkrun, old_save, old_notify, old_db = (sc._link_gate_run, sc.save_candidate,
                                             sc.notify_review, sc.db)
old_bump = sc.sc_bus.bump
try:
    sc.db = lambda: _DummyDB()
    sc.sc_bus.bump = lambda *a, **k: None
    sc.save_candidate = lambda *a, **k: 999
    sc.notify_review = lambda *a, **k: (called.__setitem__("review", called["review"] + 1) or True)
    sc._link_gate_run = lambda *a, **k: {"action": "veto", "why": "内置黑名单命中", "links": [], "hidden": True}
    r = sc._link_gate_apply(["http://x"], raw_id=1, group=1, group_name="g", nickname="n",
                            category="见闻", score=8, local={}, keywords=[], saved=0,
                            story_key="", images=[], sent_at="")
    chk(r and r["action"] == "veto" and called["review"] == 0, "链接审查：黑名单直接拦截不推审核群")
    called["review"] = 0
    sc._link_gate_run = lambda *a, **k: {"action": "review", "why": "低风险待复核", "links": ["x.com"]}
    r = sc._link_gate_apply(["http://x.com"], raw_id=1, group=1, group_name="g", nickname="n",
                            category="见闻", score=8, local={}, keywords=[], saved=0,
                            story_key="", images=[], sent_at="")
    chk(r and r["action"] == "review" and called["review"] == 1, "链接审查：过门槛的 review 才转审核群")
    called["review"] = 0
    sc._link_gate_run = lambda *a, **k: {"action": "pass", "why": "白名单", "links": ["x.com"]}
    r = sc._link_gate_apply(["http://x.com"], raw_id=1, group=1, group_name="g", nickname="n",
                            category="见闻", score=8, local={}, keywords=[], saved=0,
                            story_key="", images=[], sent_at="")
    chk(r is None and called["review"] == 0, "链接审查：放行则返回 None 继续正常流程")
finally:
    sc._link_gate_run, sc.save_candidate, sc.notify_review, sc.db = old_linkrun, old_save, old_notify, old_db
    sc.sc_bus.bump = old_bump

# ---- 6. 控制台防误触急停
calls = []


class _Eng:
    def _emergency_stop(self, reason):
        calls.append(reason)


old_eng, old_get, old_reply = sc_console._ENGINE, sc_console._get_state, sc_console._reply
try:
    sc_console._ENGINE = _Eng()
    sc_console._get_state = lambda evt: {"stage": "value", "field": {"path": "x", "label": "x"}}
    sc_console._reply = lambda *a, **k: None
    evt = {"post_type": "message", "message_type": "private", "user_id": 1,
           "message": [{"type": "text", "data": {"text": "停止"}}]}
    sc_console.handle(evt, {"admin_qq": 1}, None, None, scope="full")
    chk(not calls, "控制台：有交互状态时的普通聊天「停止」不会触发急停")
    evt2 = {"post_type": "message", "message_type": "private", "user_id": 1,
            "message": [{"type": "text", "data": {"text": "/急停"}}]}
    sc_console.handle(evt2, {"admin_qq": 1}, None, None, scope="full")
    chk(len(calls) == 1 and "原文" in calls[0], "控制台：显式 /急停 才执行并记录来源原文")
    calls.clear()
    evt3 = {"post_type": "message", "message_type": "group", "group_id": 555, "user_id": 1,
            "message": [{"type": "text", "data": {"text": "/急停"}}]}
    sc_console.handle(evt3, {"admin_qq": 1, "source_groups": [555]}, None, None, scope="lite")
    chk(not calls, "控制台：源群/目标群里 /急停 不执行（仅私聊/中转群）")
finally:
    sc_console._ENGINE, sc_console._get_state, sc_console._reply = old_eng, old_get, old_reply

# ---- 7. /状态 含链路状态；前端/后端关键接线
src = open(os.path.join(ROOT, "sc_console.py"), encoding="utf-8").read()
chk("链路状态" in src and "本地鉴图官" in src and "人形检测" in src, "/状态：包含链路状态与人形检测")
sh = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
chk('"share": float(local.get("share") or score)' in sh, "SSE 打分事件：share 用本地初筛分")
chk("sc_anime.release()" in sh and "角色识别" in sh, "资源看门狗/急停：覆盖二次元角色识别模型")
chk("_apply_vt_floor" in sh and "23 类图片分类模型（SigLIP 图库）" in sh, "23 类抬分：已改为空壳不再生效")
page = open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read()
chk("Token消耗配置项汇总" in page, "前端：Token 页标题为「Token消耗配置项汇总」")
chk("targetPolicyCard" in page and "validate_target_policy" in page, "前端：目标群策略卡片与源码校验已接线")
chk("Object.assign({}, prev || {}, d, { key })" in page, "前端：SSE 候选合并保留图片等字段")

# ---- 8. UI 二次修正：策略卡原位渲染 / 长说明折叠 / 搜索框悬浮全文 / 顶栏网格
css = open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8").read()
html = open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
chk('if (f.path === "target_policy")' in page and 'fields.appendChild(targetPolicyCard())' in page,
    "策略字段：target_policy 不再渲染成原始 YAML 文本框，原位放策略卡片")
chk('function foldNote' in page and '.note-fold .note-body' in css and '展开说明' in page,
    "长说明：默认折叠两行 + 点击展开说明")
chk('"brand brand" "pills actions"' in css and 'border-top' not in css.split('grid-template-areas: "brand brand"')[1][:900],
    "顶栏：品牌独占第一行，状态与操作同行，两行间无分隔线")
chk('placeholder="搜索候选：关键词/分类/编号…（空格分隔多词联合查找）"' in html
    and '支持空格分隔多个关键词联合查找' in html,
    "候选搜索框：占位缩短 + 多词联合查找说明 + 悬浮显示完整说明")
chk('F("target_policy", "按目标群定制投放策略"' in open(os.path.join(ROOT, "sc_config.py"), encoding="utf-8").read(),
    "策略字段说明已改短且不再罗列字段表")

# ---- 9. 2026-12-22 第二批：配置回环 / 目标群策略保存 / 探活卡折叠 / 候选原文与发送者 / 短文本过滤
import tempfile
import sc_text

# 9.1 多行字符串（target_policy / system_prompt）保存-读取回环不能折叠换行
cfg0 = sc_config.load()
NL = chr(10)
tp_raw = '"923902308":' + NL + '  deny_categories: ["色情"]' + NL + '  semantic_rules:' + NL + '    - text: 二游互喷' + NL + '      action: review' + NL + '      allow_if_independent: true'
cfg0["target_policy"] = tp_raw
cfg0.setdefault("llm", {})["system_prompt"] = "第一行" + NL + "  缩进行" + NL + NL + "末行" + NL
p_tmp = os.path.join(tempfile.gettempdir(), "sc_rt_%d.yaml" % os.getpid())
try:
    sc_config.save(sc_config.normalize(cfg0), p_tmp)
    back = sc_config.load(p_tmp)
    chk(back.get("target_policy") == tp_raw, "配置回环：target_policy 多行原样保存/读回")
    chk(back.get("llm", {}).get("system_prompt") == cfg0["llm"]["system_prompt"],
        "配置回环：system_prompt 多行原样保存/读回")
    doc_rt, err_rt = sc_config.parse_target_policy(back.get("target_policy"))
    chk(not err_rt and doc_rt.get("923902308", {}).get("deny_categories") == ["色情"],
        "配置回环：读回后的 target_policy 可正常解析")
finally:
    try:
        os.remove(p_tmp)
    except OSError:
        pass
chk("_emit_kv" in open(os.path.join(ROOT, "sc_config.py"), encoding="utf-8").read()
    and "chomp" in open(os.path.join(ROOT, "sc_config.py"), encoding="utf-8").read(),
    "配置保存：多行字符串用 YAML 字面块而不是双引号折叠")

# 9.2 短文本吐槽不再因单个弱书面词（出处）混进判定流程
res_chat = sc_text.classify("今天好像是哪个什么至冬，这不是原神的国家吗，下次注意标明出处", {"text_only": {"enabled": True, "min_chars": 50, "mode": "copypasta_only", "chat_block": True}})
chk(res_chat.get("kind") == "chat", "纯文字门槛：29 字吐槽只含「出处」→ 判闲聊不进流程")
chk(sc_text.should_drop(res_chat, {"text_only": {"enabled": True, "chat_block": True}})[0],
    "纯文字门槛：上述闲聊直接丢弃（0 token）")
res_copy = sc_text.classify("1. 先把水烧开 2. 下面条 3. 捞出来", {"text_only": {"enabled": True, "min_chars": 50}})
chk(res_copy.get("kind") == "copypasta", "纯文字门槛：短但有编号结构仍按文本段子放行")
res_strong = sc_text.classify("冷知识：蜂蜜放三千年也能吃", {"text_only": {"enabled": True, "min_chars": 50}})
chk(res_strong.get("kind") == "copypasta", "纯文字门槛：短但命中强信号「冷知识」仍放行")

# 9.3 SSE 打分事件带上发送者 / 消息号 / 原文（实时新卡不缺发送者）
sh2 = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
chk("def _score_evt_meta" in sh2 and '"sender_name": str(nickname' in sh2,
    "SSE 打分事件：新增发送者/消息号/原文元数据")
chk(sh2.count("**_score_evt_meta(") >= 5, "SSE 打分事件：各打分出口统一补发送者与原文")
chk("target_policies" in sh2 and "target_policy_errors" in sh2 and '"target_policies": _tp_doc' in sh2,
    "配置事件：apply_config 同时推送解析后的目标群策略与错误")

# 9.4 前端：策略说明/错误提示、探活卡折叠、候选原文、顶栏简介
chk('el("details", "tp-help")' in page and "生效顺序" in page and "怎么操作" in page and "出错了怎么办" in page,
    "前端：目标群策略卡片新增条理清晰的详细使用说明")
chk('el("div", "tp-errbox")' in page and "S.tpErrors" in page and "解析不了" in page,
    "前端：策略解析失败时卡片明确提示原因与修法，不再静默显示未配置")
chk("S.tpErrors = r.target_policy_errors" in page and "S.tpErrors = b.target_policy_errors" in page,
    "前端：保存/刷新/事件同步 target_policy 错误与解析结果")
# 2026-12-23：探活卡不再单独折叠（跟着「云端模型」分节走）；顶栏改为「全部收起/展开 + 说明」两个切换
chk("probe-head" in page and "probe-body" in page and "probe-fold" not in page,
    "前端：探活卡不再单独折叠，直接并进所属参数分节")
chk("#cloud-probe .probe-head" in css and "#cloud-probe .probe-body" in css,
    "样式：探活卡标题行与内容区（无折叠）")
chk("cand-orig-btn" in page and "查看原文（" in page and "收起原文" in page,
    "前端：候选卡文字消息可展开/收起原文")
chk("cand-orig" in css and "tp-help-body" in css and "tp-errbox" in css,
    "样式：候选原文、策略说明与错误提示")
chk("群聊搬史工具：本地初筛" in html and "群聊搬史工具：本地初筛" in page or "群聊搬史工具：本地初筛" in html,
    "前端：顶栏品牌简介改为搬史项目简要介绍")
chk("pills" in html and '"brand brand" "pills actions"' in css,
    "前端：状态 pills 移到第二行与操作按钮同行")
chk("notesOpen" in page and "foldAllNotes" in page and "btn-fold-notes" in page,
    "前端：全部说明一键展开/收起（状态 notesOpen）")

print("\n%s（%d 项）" % ("全部通过" if not fail else "有失败：" + "；".join(fail), ok))
sys.exit(1 if fail else 0)
