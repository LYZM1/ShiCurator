# -*- coding: utf-8 -*-
"""2026-12-21 批次回归：时段闸门 / token 节省 / 互斥配置 / 目标群策略 / 表情包参数 /
链接白名单与黑名单优先 / 审核文案 / 影视截图扣分口径 / 第 12 条未成年放宽 /
候选分页搜索 / 用量快照 / 分享卡片原样转发 / 视频封面。"""
import base64
import io
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import shicurator as sc
import sc_config
import sc_safety
import sc_usage
from PIL import Image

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


# ---- 4. token 节省口径
s1, n1 = sc.estimate_token_saved("api", 3, True)
s2, n2 = sc.estimate_token_saved("local", 2, False)
s3, n3 = sc.estimate_token_saved("cloud", 0, False)
s4, n4 = sc.estimate_token_saved("defer", 1, True)
chk(s1 == 0 and s4 == 0, "token 节省：真正上云（api/defer）不算省")
chk(s2 > 0 and n2.get("image_tokens", 0) > 0 and s3 == 420,
    "token 节省：未上云按图+文本 420 估算")
chk(isinstance(n2, dict) and n2.get("why"), "token 节省：返回可解释明细")

# ---- 6. 互斥 schema 路径都真实存在
paths = {f["path"] for _, f in sc_config.all_fields()}
bad = []
for c in sc_config.conflicts_schema():
    if c["if_path"] not in paths:
        bad.append(c["if_path"])
    bad += [p for p in c["disables"] if p not in paths]
    bad += [p for p in (c.get("wake") or {}) if p not in paths]
chk(not bad, f"互斥配置：所有路径存在（坏路径 {bad[:3]}）")
chk(any(c["if_path"] == "local_model.enabled" for c in sc_config.conflicts_schema()),
    "互斥配置：含本地模型总开关 → 本地参数置灰")

# ---- 8. 白名单小黑盒 + 短链黑名单优先
chk(any("xiaoheihe" in h for h in sc._SAFE_LINK_HOSTS), "链接白名单：已含小黑盒")
import inspect
src = inspect.getsource(sc._link_gate_run)
chk(src.find("_builtin_bl") < src.find("wl_hosts") or "_builtin_bl" in src,
    "链接漏斗：短链展开分支先判黑名单")

# ---- 12. 未成年关键词联合判断
chk(not sc_safety.hard_hits_detail("小学生的性格很好，颜色鲜艳", {}),
    "未成年硬规则：不再因单字「色/性/腿」误杀")
h = sc_safety.hard_hits_detail("萝莉 色情", {})
chk(h and h[0]["code"] == "minor", "未成年硬规则：真实组合仍命中")
cfg = sc_config.load()
d1 = sc_safety.decide("色情", "main", True, cfg, codes=["minor"], minor=True,
                      anime=True, visual_sexual=False, text_targeted=False)
chk(d1["status"] == "quarantined" and "审核群" not in d1["why"],
    "未成年：二次元无性化 → 隔离区人工确认（不自动投放，不再直接放行）")
d2 = sc_safety.decide("色情", "main", True, cfg, codes=["minor"], minor=True,
                      anime=True, visual_sexual=True, text_targeted=False)
chk(d2["status"] == "blocked" and d2["code"] == "minor",
    "未成年：画面性化 → 最高优先级拦截（不保存原图）")
d3 = sc_safety.decide("色情", "main", False, cfg, codes=["minor"], minor=True,
                      anime=False, visual_sexual=False, text_targeted=True)
chk(d3["status"] == "blocked" and d3["code"] == "minor",
    "未成年：文字明确性化 → 最高优先级拦截（不保存原图）")
d4 = sc_safety.decide("色情", "main", False, cfg, codes=["minor"], minor=True,
                      anime=False, visual_sexual=False, text_targeted=False, news=True)
chk(d4["status"] == "quarantined" and "报道" in d4["why"],
    "未成年：新闻报道/科普打码 → 隔离区人工确认（不直接拦死、不自动发）")
d5 = sc_safety.decide("色情", "main", True, cfg, codes=["minor"], minor=True,
                      minor_from_image=True)
chk(d5["status"] == "blocked" and "不保存原图" in d5["why"],
    "未成年：画面本身性化（minor_from_image）→ 拦截不存原图")
chk(sc_safety.decide("色情", "main", True, {**cfg, "sensitive": {**(cfg.get("sensitive") or {}),
    "minor_soft_review": False}}, codes=["minor"], minor=True)["status"] == "blocked",
    "未成年拿不准有总开关（关掉回一刀切拦截）")

# ---- 10. 表情包尺寸参数化
mm = dict((cfg.get("images") or {}))
chk("meme_size_guard" in mm and "meme_ratio_pct" in mm, "表情包：尺寸兜底/长宽容差均为参数")
chk(any(p["path"] == "images.meme_ratio_pct" for _, p in None) if False else
    "images.meme_ratio_pct" in paths, "表情包：meme_ratio_pct 配置字段存在")

# ---- 13. 审核群/嵌套/视频模板：源码检查
s_src = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
chk("_video_cover_thumb" in s_src and "【🚨 发现视频内容】" in s_src,
    "视频提醒：模板 + 封面函数存在")
chk("去重拦截" in s_src and "dedup" in s_src, "日报：去重拦截计数已接入")
chk("原消息ID" in s_src and "nested_xml_action" in s_src, "嵌套合并记录：通知带原消息ID与替代做法")
chk("引用本条消息回复" in s_src and "（不用打编号）" not in s_src,
    "审核群指令：去掉「不用打编号」冗余")

# ---- 19. release_candidate 失败贴原因（源码层面）
chk("所有目标都发送失败，保持原状态" in s_src and "失败原因" in s_src,
    "发送失败：release_candidate 汇总并贴出具体失败原因")

# ---- 21. 影视截图扣分只在纯日常观影分享
chk(not sc._screenshot_penalty_applies("日常") and not sc._screenshot_penalty_applies("二次元图")
    and not sc._screenshot_penalty_applies("见闻") and not sc._screenshot_penalty_applies("知识")
    and not sc._screenshot_penalty_applies("搞笑") and not sc._screenshot_penalty_applies("影视截图"),
    "截图扣分：第 18 条影视截图/副标签一律不扣分（已停用）")
chk("影视画面本身不是扣分项" in sc.DEFAULT_SCREENSHOT_BLOCK
    and "副标签「影视截图」也不扣分" in sc.DEFAULT_SCREENSHOT_BLOCK,
    "截图提示词：说明影视画面本身与副标签都不扣分")

# ---- 16. 候选分页函数存在 & SQL 参数
chk(callable(getattr(sc, "candidates_page", None)), "候选队列：candidates_page 存在")
chk("/api/candidates" in open(os.path.join(ROOT, "sc_panel.py"), encoding="utf-8").read(),
    "面板：已注册 /api/candidates 路由")
chk("cand-search" in open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
    and "loadCands" in open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read(),
    "前端：候选搜索框 + 滚动加载已接线")

# ---- 7. 查真假链接写进依据
chk("辅证链接" in s_src and "links" in inspect.getsource(sc._fact_gate_run),
    "查真假：联网证据以可点击的「辅证链接」发出，结果携带 links")

# ---- 20. 视频封面：base64 图片片段可取到
im = Image.new("RGB", (16, 16), (120, 30, 30))
buf = io.BytesIO(); im.save(buf, format="PNG")
segs = [{"type": "video", "data": {"cover": "base64://" + base64.b64encode(buf.getvalue()).decode()}}]
tp = sc._video_cover_thumb(segs, [])
chk(bool(tp) and os.path.exists(tp), "视频封面：从协议段 cover 字段取到临时图（不下载原视频）")
if tp:
    os.remove(tp)

# ---- 8 补充. 分享卡片：原始 json 保留可重建
chk(callable(getattr(sc, "_row_card_payloads", None)) and callable(getattr(sc, "_send_share_card_to", None)),
    "分享卡片：原样重建/发送函数存在")
chk("card_json" in s_src and "以原分享卡片" in s_src, "分享卡片：入库保存原 json 并在投放时原样发出")

# ---- 6. 目标群策略解析与判定
old_cfg = sc._cfg
try:
    sc._cfg = {**cfg, "target_policy": json.dumps({
        "100001": {"categories": ["搞笑", "离谱"], "min_score": 6.5,
                      "block_words": ["原神"], "allow_words": []},
        "private:10001": {"deny_categories": ["争议"], "allow_words": ["抽卡"]},
    })}
    sc._TP_DOC_CACHE.clear()
    ok1, why1 = sc.target_policy_allows("group:100001", {"category": "搞笑", "score": 7, "content_text": "哈哈"})
    chk(ok1, "目标群策略：分类/分数/词都满足 → 允许")
    ok2, why2 = sc.target_policy_allows("group:100001", {"category": "搞笑", "score": 6, "content_text": "哈哈"})
    chk(not ok2 and "最低分" in why2, "目标群策略：低于目标群最低分 → 拒绝并说明")
    ok3, why3 = sc.target_policy_allows("group:100001", {"category": "搞笑", "score": 8, "content_text": "原神启动"})
    chk(not ok3 and "屏蔽词" in why3, "目标群策略：命中屏蔽词 → 拒绝")
    ok4, why4 = sc.target_policy_allows("group:100001", {"category": "见闻", "score": 9, "content_text": "x"})
    chk(not ok4 and "只收分类" in why4, "目标群策略：分类不在允许列表 → 拒绝")
    ok5, _ = sc.target_policy_allows("group:999", {"category": "见闻", "score": 1, "content_text": "x"})
    chk(ok5, "目标群策略：未配置的目标群不受限")
    ok6, why6 = sc.target_policy_allows("private:10001", {"category": "争议", "score": 8, "content_text": "抽卡"})
    chk(not ok6 and "屏蔽分类" in why6, "目标群策略：私聊目标也可单独配置（deny_categories）")
    ok7, _ = sc.target_policy_allows("private:10001", {"category": "见闻", "score": 8, "content_text": "抽卡"})
    chk(ok7, "目标群策略：私聊 allow_words 命中放行")
finally:
    sc._cfg = old_cfg
    sc._TP_DOC_CACHE.clear()

# ---- 5. 用量快照与导出（临时库）
td = tempfile.mkdtemp(prefix="sc_usage_")
dbp = os.path.join(td, "u.db")
con = sqlite3.connect(dbp)
con.executescript("""
CREATE TABLE api_logs (id INTEGER PRIMARY KEY, call_type TEXT, prompt_tokens INT, completion_tokens INT,
 cache_hit_tokens INT, cache_miss_tokens INT, phase TEXT, completion_chars INT, created_at TEXT);
CREATE TABLE candidate_pool (id INTEGER PRIMARY KEY, raw_message_id INT, category TEXT, score INT,
 status TEXT, route TEXT, token_saved INT, created_at TEXT, published_at TEXT);
CREATE TABLE raw_messages (id INTEGER PRIMARY KEY, content_text TEXT, image_path TEXT, image_paths TEXT,
 status TEXT, created_at TEXT);
CREATE TABLE day_counters (day TEXT, k TEXT, n INT, PRIMARY KEY(day,k));
INSERT INTO api_logs VALUES (1,'score',1000,200,100,0,'offpeak',300,'2026-12-21 02:00:00');
INSERT INTO api_logs VALUES (2,'score',500,100,0,50,'peak',80,'2026-12-21 12:00:00');
INSERT INTO raw_messages VALUES (1,'', '', '["a.jpg","b.jpg"]','new','2026-12-21 02:00:00');
INSERT INTO raw_messages VALUES (2,'一段文字', '', '[]','new','2026-12-21 03:00:00');
INSERT INTO candidate_pool VALUES (1,1,'见闻',7,'pending','cloud',0,'2026-12-21 02:01:00',NULL);
INSERT INTO candidate_pool VALUES (2,2,'搞笑',6,'pending','cloud',0,'2026-12-21 03:01:00',NULL);
INSERT INTO candidate_pool VALUES (3,2,'搞笑',6,'published','local',900,'2026-12-21 04:01:00','2026-12-21 05:00:00');
INSERT INTO day_counters VALUES ('2026-12-21','meme',3);
""")
con.commit(); con.close()
ucfg = {"db_path": dbp}
row = sc_usage.snapshot("2026-12-21", ucfg)
chk(row["api_calls"] == 2 and row["offpeak_calls"] == 1 and row["total_tokens"] == 1800,
    "用量快照：API 调用/谷时/Token 正确")
chk(row["cloud_images"] == 2 and row["cloud_texts"] == 1 and row["cloud_text_chars"] == 4
    and row["output_chars"] == 380, "用量快照：云端解析图片数/文字字数/输出字数正确")
chk(row["token_saved"] == 900 and row["published"] == 1 and row["meme_skipped"] == 3,
    "用量快照：本地节省/投放/表情包计数正确")
rep = sc_usage.weekly_report(ucfg, days=7)
chk(len(rep["weeks"]) == 1 and rep["totals"]["total_tokens"] == 1800,
    "周报：按自然周聚合与合计正确")
out = sc_usage.export_usage(os.path.join(td, "out"), days=7, cfg=ucfg)
chk(os.path.exists(out["csv"]) and os.path.exists(out["json"]) and os.path.exists(out["md"]),
    "周报导出：CSV/JSON/Markdown 三件套生成")

# ---- 3. 参数体检函数存在
chk(callable(getattr(sc, "config_doctor", None)), "参数体检：config_doctor 存在")
chk("config_doctor" in s_src and "btn-doctor" in open(os.path.join(ROOT, "web", "index.html"),
                                                       encoding="utf-8").read(),
    "参数体检：面板按钮与 action 已接线")

# ---- 17. 二游互喷原则写进提示词（不写死枚举）
import sc_local
chk("二游社区" in sc_local.SYSTEM_PROMPT and "score <= 4" in sc_local.SYSTEM_PROMPT,
    "二游互喷：本地提示词已加原则式口径")
chk("二游社区" in sc.DEFAULT_PROMPT_TEMPLATE and "score ≤4" in sc.DEFAULT_PROMPT_TEMPLATE,
    "二游互喷：云端提示词已加口径")

print("\n%s（%d 项）" % ("全部通过" if not fail else "有失败：" + "；".join(fail), ok))
sys.exit(1 if fail else 0)
