# -*- coding: utf-8 -*-
"""回归：2026-12-23 第二轮 10 条需求（除搁置的个性化策略）。

覆盖：
  · 需求 9：offpeak.api_floor 归到「本地模型」分节 + Token 汇总 local 组
  · 需求 0：语义规则 mode=llm/literal 解析；LLM 语义判定 + 无模型/失败回退字面匹配 + 缓存
  · 需求 5：本地 VLM「值不值得发」复核（模型在线且 model 分 ≥ 门槛才 worth；启发式/离线不生效）
  · 需求 4/7/8：前端静态检查（时段卡样式对齐、弹窗去全屏模糊、懒渲染、统一搜索高亮/上下条）
  · 需求 6：关页快速退出（释放本地资源、跳过遮罩动画、宽限缩短）
"""
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import time
import sc_config
import sc_aggregate
import shicurator as sc

_fail = []


def chk(cond, msg):
    if cond:
        print("  ok " + msg)
    else:
        print("  FAIL " + msg)
        _fail.append(msg)


# ---- 需求 9：offpeak.api_floor 归到本地模型分节
secs = {s["id"]: s for s in sc_config.SECTIONS}
local_paths = [f["path"] for f in secs["local"]["fields"]]
peak_paths = [f["path"] for f in secs["peakvalley"]["fields"]]
chk("offpeak.api_floor" in local_paths, "api_floor：字段定义在「本地模型」分节")
chk("offpeak.api_floor" not in peak_paths, "api_floor：已不在「峰谷调度」分节")
tg = {g["id"]: [f["path"] for f in g["fields"]] for g in sc_config.token_schema()}
chk("offpeak.api_floor" in tg.get("local", []), "api_floor：Token 汇总归在本地先筛组")
d = sc_config.defaults()
chk(d["offpeak"]["api_floor"] == 4.5, "api_floor：默认值仍为 4.5（配置键路径不变）")

# ---- 需求 0：语义规则 mode 解析
NL = chr(10)
Y = ("100001:" + NL + "  semantic_rules:" + NL
     + "    - text: 二游互喷" + NL + "      action: review" + NL
     + "    - text: 求资源" + NL + "      action: deny" + NL + "      mode: literal" + NL)
doc, errs = sc_config.parse_target_policy(Y)
chk(not errs, "语义规则：mode 缺省/显式 literal 都能解析")
if not errs:
    rs = doc["100001"]["semantic_rules"]
    chk(rs[0].get("mode") == "llm", "语义规则：不写 mode 默认 llm（AI 语义判断）")
    chk(rs[1].get("mode") == "literal", "语义规则：显式 mode=literal 保留")
BAD = ("100001:" + NL + "  semantic_rules:" + NL
       + "    - text: x" + NL + "      action: review" + NL + "      mode: magic" + NL)
_, e = sc_config.parse_target_policy(BAD)
chk(bool(e) and "mode" in e[0], "语义规则：非法 mode 报错并点名字段")


# ---- 需求 0：target_policy_eval 走 LLM 判定 / 回退字面匹配 / 缓存
POL = '''100001:
  semantic_rules:
    - text: 二游互喷
      action: review
    - text: 求资源
      action: deny
      mode: literal
'''
old_cfg = sc._cfg
old_fn = sc._policy_llm_hits
saved_cache = dict(sc._POLICY_LLM_CACHE)
try:
    sc._cfg = {"target_policy": POL, "categories": {}, "score_threshold": 5}
    sc._TP_DOC_CACHE.clear()
    sc._POLICY_LLM_CACHE.clear()

    # 无模型：_policy_llm_hits 返回 None（需先打断真实调用）
    calls = {"n": 0}
    sc._policy_llm_hits = lambda label, rules, text: None
    ev = sc.target_policy_eval("group:100001", {"category": "搞笑", "score": 7,
                                                "content_text": "两个手游玩家对线互喷"})
    chk(ev["decision"] == "allow", "语义规则：模型不可用时回退字面匹配（不误命中）")
    ev = sc.target_policy_eval("group:100001", {"category": "搞笑", "score": 7,
                                                "content_text": "聊聊二游互喷那些事"})
    chk(ev["decision"] == "review", "语义规则：字面回退仍能命中字面包含")

    # 模型判命中：即使字面上没有「二游互喷」也按语义命中
    def fake_llm(label, rules, text):
        calls["n"] += 1
        # 规则列表按原下标屏蔽了 literal 项（text 为空），第 0 条是 llm 规则
        return {0}
    sc._policy_llm_hits = fake_llm
    ev = sc.target_policy_eval("group:100001", {"category": "搞笑", "score": 7,
                                                "content_text": "两个手游玩家为角色吵起来了"})
    chk(ev["decision"] == "review" and "二游互喷" in ev["why"],
        "语义规则：LLM 判语义命中 → review")
    chk(calls["n"] == 1, "语义规则：同一目标群一次调用判完全部规则（按群一次）")
    # literal 规则不走 LLM 判定：模型只报第 0 条，第 1 条仍靠字面
    ev = sc.target_policy_eval("group:100001", {"category": "搞笑", "score": 7,
                                                "content_text": "求资源 大佬带带"})
    chk(ev["decision"] in ("allow", "review"), "语义规则：literal 项不依赖 AI 结果")
finally:
    sc._cfg = old_cfg
    sc._policy_llm_hits = old_fn
    sc._POLICY_LLM_CACHE.clear()
    sc._POLICY_LLM_CACHE.update(saved_cache)
    sc._TP_DOC_CACHE.clear()

# ---- 需求 5：本地 VLM 值不值得发复核
old_status = sc.sc_local.status_cached
old_judge = sc.sc_local.judge
old_cfg = sc._cfg
try:
    sc._cfg = {"local_model": {"enabled": True}, "categories": {"搞笑": {"enabled": True, "min_score": 5}},
               "score_threshold": 5}
    sc.sc_local.status_cached = lambda probe=False, cfg=None, auto=False: {"ok": False}
    r = sc._local_worth_gate("测试内容", "", [], "", where="test")
    chk(not r["ok"] and not r["worth"], "worth复核：本地 VLM 未载入 → 不生效（按原规则处理）")

    sc.sc_local.status_cached = lambda probe=False, cfg=None, auto=False: {"ok": True, "base": "http://x"}
    sc.sc_local.judge = lambda *a, **k: {"share": 7.5, "score_kind": "model", "category": "搞笑",
                                         "why": "够好笑", "engine": "local"}
    r = sc._local_worth_gate("测试内容", "", [], "", where="test")
    chk(r["ok"] and r["worth"] and r["share"] == 7.5, "worth复核：本地模型 7.5 分 ≥ 门槛 → 值得发，规则让路")

    sc.sc_local.judge = lambda *a, **k: {"share": 4.0, "score_kind": "model", "category": "搞笑",
                                         "why": "一般", "engine": "local"}
    r = sc._local_worth_gate("测试内容", "", [], "", where="test")
    chk(r["ok"] and not r["worth"], "worth复核：本地模型 4.0 分不够线 → 仍按规则处理")

    sc.sc_local.judge = lambda *a, **k: {"share": 8.0, "score_kind": "heuristic", "category": "搞笑",
                                         "why": "", "engine": "heuristic"}
    r = sc._local_worth_gate("测试内容", "", [], "", where="test")
    chk(not r["ok"], "worth复核：启发式粗估不算本地模型判过 → 不生效")

    sc.sc_local.judge = lambda *a, **k: {"share": 8.5, "score_kind": "model", "category": "色情",
                                         "why": "", "engine": "local"}
    r = sc._local_worth_gate("测试内容", "", [], "", where="test")
    chk(r["ok"] and not r["worth"], "worth复核：模型自己判成敏感类 → 不让路")
finally:
    sc.sc_local.status_cached = old_status
    sc.sc_local.judge = old_judge
    sc._cfg = old_cfg

# ---- 需求 6：关页快速退出
s_src = io.open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
p_src = io.open(os.path.join(ROOT, "sc_panel.py"), encoding="utf-8").read()
chk("_PAGE_CLOSE = threading.Event()" in s_src and "_panel_closed_stop" in s_src,
    "快速退出：页面关闭专用停止入口")
chk("_release_local_resources(\"退出收尾\")" in s_src and "sc_guard.stop()" in s_src,
    "快速退出：退出前释放本地模型/子进程/守护线程")
chk("fast = _EMERGENCY.is_set() or _PAGE_CLOSE.is_set()" in s_src and "跳过停止动画等待" in s_src,
    "快速退出：页面已关时跳过 2.5 秒遮罩动画")
chk("BYE_GRACE = 3" in p_src and "time.sleep(1.0)" in p_src,
    "快速退出：关页宽限 3 秒、轮询间隔 1 秒")
_cfg_src = io.open(os.path.join(ROOT, "sc_config.py"), encoding="utf-8").read()
chk(("所有控制台标签页都关掉之后约 3 秒" in _cfg_src
     and "只要还有一个页面开着" in _cfg_src),
    "快速退出：exit_on_close 说明同步（多标签页全部关完才退出）")
chk("只清记录、不停引擎" in p_src and "唯一会触发引擎退出的信号" in p_src,
    "掉线修复：心跳超时只清标签页记录，不停引擎")
_js0 = io.open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read()
chk('addEventListener("beforeunload"' in _js0 and 'addEventListener("pagehide"' not in _js0,
    "掉线修复：只有 beforeunload 发 bye，pagehide 不再误发告别")

# ---- 前端静态检查（需求 4/7/8）
page = io.open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read()
css = io.open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8").read()
html = io.open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
chk("function smMark(" in page and "function makeSmNav(" in page and "function smReveal(" in page,
    "搜索：统一高亮/计数/上下条公共实现")
chk('"search-hcnt"' in page and '"log-hcnt"' in page and '"cand-hcnt"' in page,
    "搜索：参数/日志/候选三处接入上下条计数")
chk('id="search-hcnt"' in html and 'id="log-hcnt"' in html and 'id="cand-hcnt"' in html,
    "搜索：三处搜索框有上一条/下一条按钮")
chk('smNavEl()' in page and 'smBindKeys' in page and page.count("smBindKeys(") >= 5,
    "搜索：体检/使用说明也接入同一套逻辑")
chk('smClear(doc)' in page and 'smMark(doc, q)' in page, "搜索：使用说明正文高亮")
chk('data-lazy' in page and 'details.doctor-sec[data-lazy]' in page,
    "体检：全部模式分节懒渲染")
chk('await new Promise((res) => setTimeout(res, 20))' in page and '正在逐项体检' in page,
    "卡顿：使用说明先弹窗再建 DOM，体检先显示进行中")
_modal_block = css.split(".modal {", 1)[1].split("}", 1)[0] if ".modal {" in css else ""
_top_block = css.split(".topbar {", 1)[1].split("}", 1)[0] if ".topbar {" in css else ""
chk("backdrop-filter" not in _modal_block and "backdrop-filter" not in _top_block,
    "卡顿：移除弹窗/顶栏全屏模糊")
chk("input[type=\"time\"]" in css and "color-scheme: dark" in css,
    "外观：时间输入框改深色，不再白底原生控件")
chk(".seg {" in css and ".seg > button" in css and ".seg > button.on" in css,
    "外观：模式切换分段按钮统一深色样式")
chk(".tw-card" in css and "select.tw-in" in css and "calc(100% - 13px) 12px" in css,
    "外观：时段卡片控件与下拉箭头对齐页面风格")

# ---- 第三轮：个性化配置策略按最新版更新、候选头部紧凑、README 演示素材
import sc_strategy as _ST
chk(not _ST.validate(), "策略：更新后全量校验通过")
_chk = lambda sid, key, val: chk(_ST.get(sid)["values"].get(key) == val, f"策略：{sid}.{key} = {val}")
_chk("cloud_lover", "offpeak.api_floor", 2.0)
_chk("taihu", "offpeak.api_floor", 7.0)
_chk("loose_pass", "offpeak.api_floor", 4.0)
_chk("minimal_resource", "vision_triage.release_after", True)
_chk("agg_aggressive", "aggregate.flood_enabled", False)
_chk("agg_conservative", "aggregate.flood_enabled", False)
chk("aggregate.same_enabled" not in _ST.get("agg_conservative")["values"],
    "策略：agg_conservative 已移除旧 aggregate.same_enabled（2026-12-26 删本地拆包参数）")
chk(_ST.get("fact_gate")["name"] == "查真假旁证 · 吃瓜先求真", "策略：fact_gate 更名查真假旁证（第 5 条口径）")
chk("不扣分、不转审" in _ST.get("fact_gate")["detail"] and "转审核群" not in _ST.get("fact_gate")["detail"],
    "策略：查真假旁证不再声称转审/拦发布")
chk("本地 VLM" in _ST.get("ai_mouth")["detail"] and "0 元" in _ST.get("ai_mouth")["detail"],
    "策略：AI 嘴替说明更正为本地 VLM 也能嘴替（0 Token）")
chk("cn.bing → 360 → 百度" in _ST.get("meme_scholar")["detail"], "策略：梗图免费搜索链顺序更新")
chk("存疑不搬" not in io.open(os.path.join(ROOT, "README.md"), encoding="utf-8").read(), "README：旧策略名已清理")
chk("还打算做人" not in page and "以上只是参考，请确认是否套用这组策略" in page,
    "沙盘：确认文案去掉攻击性")
chk("gallery_enabled" not in page, "沙盘：失效的 gallery_* 字段引用已移除")
chk("offpeak.api_floor" in page.split("function stratSandbox", 1)[1].split("function openStrategySandbox", 1)[0],
    "沙盘：Token 估算计入最低送云端分")
chk("let _usageEl = null, _usageMd = \"\", _usageApi = null, _usageCleanup = null;" in page,
    "修复：_usageCleanup 已声明（打开页面不再报 usageCleanup is not defined）")
# 候选队列头部：紧凑单行 + 更多菜单
chk('class="qbar cand-bar"' in html and 'id="cand-more-btn"' in html and 'id="cand-more-menu"' in html,
    "候选队列：紧凑头部 + 更多下拉菜单")
_menu = html.split('id="cand-more-menu"', 1)[1].split("</div>", 1)[0]
chk(all(x in _menu for x in ('id="c-clean"', 'id="c-regate"', 'id="c-backfill"')),
    "候选队列：清理过期/按现门槛重判/补采历史收进更多菜单")
chk(".cand-bar { align-items: center;" in css and ".cand-more-menu {" in css and ".cand-sbox { flex: 0 1 220px" in css,
    "候选队列：单行紧凑样式与下拉菜单样式")
chk('$("cand-more-btn")' in page and '$("cand-more-menu")' in page, "候选队列：更多菜单交互已绑定")
# README：大肥鱼、最新演示图、流程图
rd = io.open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
chk("赛博诗人修图.jpeg" in rd and "失控机仆大肥鱼" in rd, "README：恢复大肥鱼吉祥物图与署名")
for _img in ("panel-candidates.png", "panel-strategy.png", "panel-prompt.png", "panel-models.png",
             "panel-token.png", "review-group.png", "qq-console.png", "赛博诗人修图.jpeg"):
    chk(os.path.exists(os.path.join(ROOT, "docs", "screenshots", _img)), f"README 图片存在：{_img}")
chk("### 8. 词库与 AI 提示词" in rd and "个性化配置策略" in rd, "README：补充词库提示词与个性化策略说明")
chk("A[源群消息]" in rd and "-->" in rd.split("```mermaid", 1)[1].split("```", 1)[0]
    and "|\"" not in rd.split("```mermaid", 1)[1].split("```", 1)[0],
    "README：流程图改为最简无引号语法（修复 GitHub mermaid 渲染报错）")
chk("资源看门狗（防爆内存 / 爆显存）" in rd and "图像匹配/分类资源看门狗" not in rd,
    "README：看门狗行标题与说明匹配")

# ---- 第四轮：api_floor 位置、连发聚合不设上限、README 措辞与图片位置、FAQ、备份
_paths = [f["path"] for _, f in sc_config.all_fields()]
chk("local_model.decide" in _paths and "offpeak.api_floor" in _paths
    and _paths.index("offpeak.api_floor") == _paths.index("local_model.decide") + 1,
    "字段：最低送云端分紧跟在「谁来定稿」下方（本地模型分节）")
chk("aggregate.max_window" in _paths and "aggregate.max_parts" in _paths,
    "聚合：保留 max_window / max_parts 两个独立可配参数（0=不设上限）")
chk("max_window" in page and "max_parts" in page, "聚合：前端单位表含上限两项（秒/条）")
_f_max_w = next(f for _, f in sc_config.all_fields() if f["path"] == "aggregate.max_window")
_f_max_p = next(f for _, f in sc_config.all_fields() if f["path"] == "aggregate.max_parts")
chk(_f_max_w["default"] == 0 and _f_max_p["default"] == 0, "聚合：两个上限默认 0（不限制）")
_agg_cfg = {"aggregate": {"enabled": True, "gap_done": 8, "image_wait_gap": 10, "join_gap": 90}}
_agg = sc_aggregate.Aggregator(lambda: _agg_cfg)
def _mk(i):
    return {"post_type": "message", "message_type": "group", "group_id": 1, "user_id": 7,
            "sender": {"nickname": "u7"},
            "message": [{"type": "text", "data": {"text": f"第{i}条"}},
                        {"type": "image", "data": {"url": f"http://x/{i}.jpg"}}]}
_mid = sum(len(_agg.feed(_mk(i))) for i in range(15))
chk(_mid == 0 and len(_agg._bufs[(1, 7)]["evts"]) == 15, "聚合：连发 15 条中途不截断（无条数上限）")
_agg._bufs[(1, 7)]["last_ts"] = time.time() - 30
_out = _agg.tick()
chk(_out and _out[0]["_agg"]["parts"] == 15 and "静默" in _out[0]["_agg"]["why"],
    "聚合：静默到期整包结清，不因时长上限硬拆")
chk(_ST.get("agg_aggressive")["values"].get("aggregate.max_parts") == 0
    and _ST.get("agg_aggressive")["values"].get("aggregate.max_window") == 0,
    "策略：连发激进聚合保留上限参数且默认 0（不设上限）；保守策略不设上限")
chk("不设条数 / 时长上限" in _ST.get("agg_aggressive")["detail"], "策略：连发激进聚合文案说明不设上限")
chk("不设条数和时长上限" in rd and "180 秒/12 条" not in rd and "兜底上限" not in rd,
    "README：连发聚合改为不设条数/时长上限")
chk("不能传播的敏感内容" in rd, "README：简介补上不能传播的敏感内容")
chk("先集中转审核群由你自己看过再决定" in rd, "README：真人图成批/资源包改为中性说明（集中给自己过目）")
chk("动图不止一帧" in rd and "逐帧全判成本高又容易漏" in rd, "README：三次元动图补充原因")
_rd5 = rd.index("### 5. 中转、审核与人工指令"); _rd6 = rd.index("### 6. 不静默丢弃")
_rd8 = rd.index("### 8. 词库与 AI 提示词"); _rd_arch = rd.index("## 三、架构与数据流")
_rg = rd.index("docs/screenshots/review-group.png"); _qq = rd.index("docs/screenshots/qq-console.png")
chk(_rd5 < _rg < _rd6, "README：审核群演示图放在「中转、审核与人工指令」之后")
chk(rd.index("### QQ 控制台") < _qq < rd.index("### 目标群反馈"), "README：QQ 控制台演示图放在控制台小节之后")
chk(not (_rd8 < _rg < _rd_arch) and not (_rd8 < _qq < _rd_arch), "README：演示图不再堆在词库与提示词末尾")
_faq = rd.split("**Q：如何备份或迁移？**", 1)[1].split("**Q：", 1)[0]
chk("导出配置" in _faq and "导入配置" in _faq and "打码" in _faq, "README FAQ：备份/迁移提到导出配置与导入配置")
_ex = io.open(os.path.join(ROOT, "config.example.yaml"), encoding="utf-8").read()
chk("max_window:" in _ex and "max_parts:" in _ex, "示例配置：保留聚合上限两项（0=不限制）")
_us = io.open(os.path.join(ROOT, "使用说明.md"), encoding="utf-8").read()
chk("攒到 12 条或窗口到期" not in _us and "不设条数 / 时长上限" in _us, "使用说明：两道闸说明改为不设上限")
chk("只是先集中到你自己的审核群，由你看过再决定要不要发，不是判违规" in _us, "使用说明：真人图成批改为中性说明")

# ---- 第五轮：#1694 纯图连发不同史不能硬并 ----
_agg2 = sc_aggregate.Aggregator(lambda: _agg_cfg)
def _mkimg(i):
    return {"post_type": "message", "message_type": "group", "group_id": 1, "user_id": 8,
            "sender": {"nickname": "u8"},
            "message": [{"type": "image", "data": {"url": f"http://x/story{i}.jpg"}}]}
_outs = []
for _i in range(4):
    _outs += _agg2.feed(_mkimg(_i))
_outs += _agg2.flush_all()
chk(len(_outs) == 1 and len(_outs[0]["message"]) == 4,
    "第 20 条：同一梭子 4 条纯图无配文消息并成 1 个候选/同一 cid（联合判定判分）")
chk(_outs[0]["_agg"]["parts"] == 4 and _outs[0]["_agg"]["images"] == 4,
    "第 20 条：合并后的 agg 记 4 条 4 图，交给判定端联合判分")
# 同一条消息自带多图仍算一套，不拆
_agg3 = sc_aggregate.Aggregator(lambda: _agg_cfg)
def _mkset():
    return {"post_type": "message", "message_type": "group", "group_id": 1, "user_id": 9,
            "sender": {"nickname": "u9"},
            "message": [{"type": "image", "data": {"url": f"http://x/set{i}.jpg"}} for i in range(3)]}
_o3 = _agg3.feed(_mkset()) + _agg3.flush_all()
chk(len(_o3) == 1 and len(_o3[0]["message"]) == 3, "聚合：同一条消息自带 3 图仍是一套")
# 图 + 短配文仍并一条
_agg4 = sc_aggregate.Aggregator(lambda: _agg_cfg)
_agg4.feed(_mkimg(9))
_o4 = _agg4.feed({"post_type": "message", "message_type": "group", "group_id": 1, "user_id": 8,
                  "sender": {"nickname": "u8"},
                  "message": [{"type": "text", "data": {"text": "哈哈哈哈"}}]}) + _agg4.flush_all()
chk(len(_o4) == 1 and any(s.get("type") == "text" for s in _o4[0]["message"]),
    "聚合：图 + 短配文仍并成一条")
chk("纯图连发并成" in rd and "同一 cid" in rd and "纯图" in _us,
    "文档：连发聚合补充「纯图连发并成同一 cid 联合判定」规则")

print("")
if _fail:
    print("有失败：" + "；".join(_fail))
    sys.exit(1)
print("全部通过")
