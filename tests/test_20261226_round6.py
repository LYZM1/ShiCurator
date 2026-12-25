# -*- coding: utf-8 -*-
"""2026-12-26 第六轮：
  1. 面板：Token/审核汇总页分组折叠 + 一键全部收起/展开；审核通知模式卡片接入审核汇总页；审核页三栏并排
  2. R1 拆分闸之前先跑 0-token 硬丢闸（不白跑本地 VLM）
  3. R3 外链抽取作 hint 写进 9.2 云端打分上下文 + 链接云端复核缓存
  4. R5 语义规则 LLM 判定缓存补强（失败短 TTL 负缓存）
  5. 嵌套聊天记录协议端能力探测 + 失败自动降级（sc_fwdprobe）
  6. 离线 mock：链接审查 / 查真假 / 目标群语义规则（不花真实 token）
"""
import inspect
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import sc_fwdprobe
import sc_linkfetch as LF
import sc_vlmapi
import shicurator as S

FAILS = []


def chk(cond, msg):
    if cond:
        print("  ok " + msg)
    else:
        print("  FAIL " + msg)
        FAILS.append(msg)


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ================================================================ 1. 面板
print("=== 1. 面板：折叠 / 三栏 / 审核通知模式卡片入页 ===")
appjs = read("web/app.js")
css = read("web/style.css")
html = read("web/index.html")
chk("function _sumSection(" in appjs and "function _sumToggleAll(" in appjs
    and "function _sumSyncFoldBtn(" in appjs and '"全部收起"' in appjs and '"全部展开"' in appjs,
    "汇总页有按组折叠 + 页头「全部收起/全部展开」一键切换")
chk('_sumSection("token"' in appjs and '_sumSection("audit"' in appjs
    and 'data-page="token"' in appjs and 'data-page="audit"' in appjs,
    "Token 页与审核页都接上了折叠")
chk("_sumPersist" in appjs and 'localStorage.setItem("shicurator."' in appjs,
    "折叠状态存 localStorage（重开面板还记得）")
chk('const RM_INSTANCES = []' in appjs and "function _rmRedrawAll()" in appjs
    and 'RM_INSTANCES.push({ host: wrap, draw })' in appjs,
    "审核通知模式卡片支持多实例（左栏 + 审核汇总页同时联动重绘）")
chk('reviewModesCard({ id: "review-mode-card-audit", cols: 3 })' in appjs
    and 'wrap.id = (opts && opts.id) || "review-mode-card"' in appjs,
    "审核汇总页里渲染了「审核通知模式」卡片（独立 id，三栏切分，不撞左栏那份）")
# 2026-12-26 修正：三栏切分的是「审核通知模式」卡片，下面 5 组回归竖排
chk(".rm-cols {" in css and ".rm-col {" in css and "audit-cols" not in appjs
    and "audit-cols" not in css
    and 'host.appendChild(_sumSection("audit"' in appjs
    and 'reviewModesCard({ id: "review-mode-card-audit", cols: 3 })' in appjs,
    "审核通知模式卡片切三段横向并排（敏感+通用 / 内容类型 / 其他），下面 5 组配置回归竖排")
# 2026-12-26 第九轮：审核群通知默认模式块（含只发原内容开关）移到卡片上面，不再在 5 组里重复
_apaths6 = [f["path"] for g in sc_config.audit_schema() for f in g["fields"]]
chk("review.default_mode" not in _apaths6
    and '_fieldDef("review.default_mode")' in appjs
    and appjs.find('_fieldDef("review.default_mode")') < appjs.find("reviewModesCard({ id: \"review-mode-card-audit\"", appjs.find("function renderAuditPage")),
    "审核汇总页把 review.default_mode 块渲染在审核通知模式卡片上面（5 组里不重复出现）")
aud_paths = _apaths6
chk("forward.nested_probe" in aud_paths and "forward.nested_probe_timeout_seconds" in aud_paths,
    "审核汇总页「连发与嵌套记录转审」组包含嵌套探测两个实验参数")
chk('id="pane-audit"' in html and "审核通知模式" in html,
    "index.html 审核页签标题说明已更新")

# ================================================================ 2. R1
print("=== 2. R1：0-token 硬丢闸提到拆分闸之前 ===")
src_proc = inspect.getsource(S.process_source_event)
chk(src_proc.find("_pre_split_hard_drop(") > 0
    and src_proc.find("_pre_split_hard_drop(") < src_proc.find("_maybe_split_burst("),
    "process_source_event 先跑 _pre_split_hard_drop 再跑 _maybe_split_burst")
chk("def _pre_split_hard_drop(" in inspect.getsource(S) and "def _burst_split_ready(" in inspect.getsource(S),
    "新增 _burst_split_ready / _pre_split_hard_drop")

old_cfg = S._cfg
old_env = (S.meme_check, S._rule_vlm_review, S.sc_ocr.recon_many, S.sc_ocr.looks_like_ad,
           S.sc_lex.boost_hit, S.sc_shop.screen_many, S.sc_local.joint_review)
try:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log")})
        S._cfg = cfg
        S.init_db()
        segs = [{"type": "image", "data": {"url": "http://x/1.jpg"}},
                {"type": "image", "data": {"url": "http://x/2.jpg"}}]
        evt = {"_agg": {"parts": 2, "images": 2}, "message_id": 999}
        imgs = ["/tmp/a1.jpg", "/tmp/a2.jpg"]
        called = {"joint": 0}

        def _boom_joint(*a, **k):
            called["joint"] += 1
            raise AssertionError("不该调 joint_review")

        # 非纯图连发（有正文）→ 门槛不满足，直接 False（路由照旧）
        S.meme_check = lambda *a, **k: ""
        chk(S._pre_split_hard_drop(evt, imgs, segs, 1, "群1", "带点文字", None) is False,
            "非拆分候选（有配文）不做前置硬丢")

        # 表情包兜底命中 → 整包丢，不花本地 VLM
        S.meme_check = lambda *a, **k: "小方图+短正文"
        S.sc_local.joint_review = _boom_joint
        r = S._pre_split_hard_drop(evt, imgs, segs, 1, "群1", "", None)
        chk(r is True and called["joint"] == 0, "连发纯图表情包在拆分闸前被丢，不调本地 VLM")

        # 图内广告命中 → 整包丢
        S.meme_check = lambda *a, **k: ""
        S.sc_ocr.recon_many = lambda *a, **k: {"text": "低价代练 加微信 某某工作室", "text_all": "低价代练 加微信 某某工作室"}
        S.sc_ocr.looks_like_ad = lambda *a, **k: True
        S._rule_vlm_review = lambda *a, **k: {}
        r = S._pre_split_hard_drop(evt, imgs, segs, 1, "群1", "", None)
        chk(r is True, "连发图内广告在拆分闸前整包丢")
        # 本地 VLM 复核判误伤 → 不丢，继续走拆分
        S._rule_vlm_review = lambda *a, **k: {"applied": True, "downgrade": True}
        r = S._pre_split_hard_drop(evt, imgs, segs, 1, "群1", "", None)
        chk(r is False, "广告词被本地复核判误伤 → 不丢，照旧往下走")

        # 拉人头 → 整包丢
        S.sc_ocr.looks_like_ad = lambda *a, **k: False
        S.sc_lex.boost_hit = lambda *a, **k: {"hit": True, "why": "助力"}
        r = S._pre_split_hard_drop(evt, imgs, segs, 1, "群1", "", None)
        chk(r is True, "连发图内拉人头/助力在拆分闸前整包丢")

        # 图内文字重复 → 整包丢
        S.sc_lex.boost_hit = lambda *a, **k: {"hit": False}
        S.sc_ocr.recon_many = lambda *a, **k: {"text": "同一张梗图", "text_all": "同一张梗图", "hash": "h_dup"}
        with S.db() as _c:
            _c.execute("INSERT OR REPLACE INTO image_texts (hash,preview,created_at) VALUES ('h_dup','x','2026-12-26')")
        r = S._pre_split_hard_drop(evt, imgs, segs, 1, "群1", "", None)
        chk(r is True, "连发图内文字重复在拆分闸前整包丢")

        # 整条商品页 → 整包丢；非整条（只摘几张）→ 不丢（交给后面逐张处理）
        S.sc_ocr.recon_many = lambda *a, **k: {"text": "商品页", "text_all": "商品页"}
        S.sc_shop.screen_many = lambda *a, **k: {"hit": True, "all_shop": True, "why": "全是商品页"}
        chk(S._pre_split_hard_drop(evt, imgs, segs, 1, "群1", "", None) is True,
            "连发全是商品页在拆分闸前整包丢")
        S.sc_shop.screen_many = lambda *a, **k: {"hit": True, "all_shop": False, "drop": ["/tmp/a1.jpg"]}
        chk(S._pre_split_hard_drop(evt, imgs, segs, 1, "群1", "", None) is False,
            "只有部分商品页 → 不整包丢，照旧往下走")
        chk(called["joint"] == 0, "以上 0-token 硬丢全过程没有调过本地 VLM 联合复核")
finally:
    S._cfg = old_cfg
    (S.meme_check, S._rule_vlm_review, S.sc_ocr.recon_many, S.sc_ocr.looks_like_ad,
     S.sc_lex.boost_hit, S.sc_shop.screen_many, S.sc_local.joint_review) = old_env

# ================================================================ 3. R3
print("=== 3. R3：外链 hint 进云端打分上下文 + 云端复核缓存 ===")
chk("外链提示：" in src_proc and "_cloud_links" in src_proc
    and "_urls_in_text(" in src_proc,
    "9.2 之前抽正文/图内文字里的外链，写成「外链提示」并入 extra_brief")
chk("_LINK_CLOUD_CACHE" in inspect.getsource(S._link_gate_run)
    and "_LINK_CLOUD_CACHE_TTL" in inspect.getsource(S),
    "链接云端复核带缓存（同链接+同网页片段 30 分钟内不重复花钱）")

old_cfg = S._cfg
old_cloud = S._link_cloud_chat
old_fetch = LF.fetch
old_call_order = sc_vlmapi.call_order
try:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log")})
        S._cfg = cfg
        S._LINK_CLOUD_CACHE.clear()
        cfg["image_link_gate"] = {"mode": "all", "unknown_risky": True}
        cfg["link_policy"] = {"blacklist": [], "whitelist": [], "expand_short_links": False,
                              "local_review_enabled": False, "cloud_review_enabled": True,
                              "fetch_timeout_seconds": 1, "html_max_chars": 500,
                              "unknown_action": "review", "on_unreachable": "review"}
        cnt = {"cloud": 0}

        def fake_cloud(prompt, sys_prompt="", timeout=10.0):
            cnt["cloud"] += 1
            return '{"risk":"none","why":"普通页面"}'

        S._link_cloud_chat = fake_cloud
        LF.fetch = lambda u, timeout=5, html_max_chars=2000: {"status": "ok", "content": "hello page"}
        sc_vlmapi.call_order = lambda *a, **k: [{"name": "stub"}]
        g1 = S._link_gate_run(["https://stub-site.example/p/1"], body="看看这个", ocr_all="")
        g2 = S._link_gate_run(["https://stub-site.example/p/1"], body="看看这个", ocr_all="")
        chk(g1["action"] == "pass" and g2["action"] == "pass" and cnt["cloud"] == 1,
            "同一链接+同一网页片段第二次走缓存（云端复核只花 1 次钱）")
        # 不同片段 → 重新判
        LF.fetch = lambda u, timeout=5, html_max_chars=2000: {"status": "ok", "content": "another page"}
        g3 = S._link_gate_run(["https://stub-site.example/p/1"], body="", ocr_all="")
        chk(cnt["cloud"] == 2, "网页内容变了 → 不复用旧结论，重新复核")
finally:
    S._cfg = old_cfg
    S._link_cloud_chat = old_cloud
    LF.fetch = old_fetch
    sc_vlmapi.call_order = old_call_order
    S._LINK_CLOUD_CACHE.clear()

# ================================================================ 4. R5
print("=== 4. R5：语义规则 LLM 判定缓存补强（负缓存） ===")
old_cfg = S._cfg
old_cloud = S._link_cloud_chat
old_opts, old_order = sc_vlmapi.opts, sc_vlmapi.call_order
saved_cache = dict(S._POLICY_LLM_CACHE)
try:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log")})
        cfg["local_model"] = dict(cfg.get("local_model") or {}, enabled=True)
        S._cfg = cfg
        S._POLICY_LLM_CACHE.clear()
        sc_vlmapi.opts = lambda *a, **k: {"enabled": True}
        sc_vlmapi.call_order = lambda *a, **k: [{"name": "stub"}]
        rules = [{"text": "二游互喷"}]
        txt = "两个手游玩家为角色吵起来了"
        cnt = {"n": 0}

        def ok_cloud(prompt, sys_prompt="", timeout=10.0):
            cnt["n"] += 1
            return '{"hits":[1]}'

        S._link_cloud_chat = ok_cloud
        h1 = S._policy_llm_hits("group:1", rules, txt)
        h2 = S._policy_llm_hits("group:1", rules, txt)
        chk(h1 == {0} and h2 == {0} and cnt["n"] == 1,
            "同一 (目标群, 规则, 文本) 第二次直接命中缓存，不再调模型")

        # 失败负缓存：模型/云端挂了，同内容 120 秒内不再重复等超时
        S._POLICY_LLM_CACHE.clear()
        cnt2 = {"n": 0}

        def dead_cloud(prompt, sys_prompt="", timeout=10.0):
            cnt2["n"] += 1
            return ""

        S._link_cloud_chat = dead_cloud
        r1 = S._policy_llm_hits("group:2", rules, "另一条内容 123")
        r2 = S._policy_llm_hits("group:2", rules, "另一条内容 123")
        chk(r1 is None and r2 is None and cnt2["n"] == 1,
            "判定失败也缓存 120 秒（负缓存）：同内容第二次不再重复调模型")
        chk(any(len(v) > 2 and v[1] is None for v in S._POLICY_LLM_CACHE.values()),
            "负缓存条目记录在 _POLICY_LLM_CACHE 里（值为 None）")
finally:
    S._cfg = old_cfg
    S._link_cloud_chat = old_cloud
    sc_vlmapi.opts, sc_vlmapi.call_order = old_opts, old_order
    S._POLICY_LLM_CACHE.clear()
    S._POLICY_LLM_CACHE.update(saved_cache)

# ================================================================ 5. 嵌套探测
print("=== 5. 嵌套聊天记录：协议端能力探测 + 失败自动降级 ===")
XML_SAMPLE = (
    "<?xml version='1.0' encoding='UTF-8' standalone=\"yes\"?> "
    '<msg serviceID="35" templateID="1" action="viewMultiMsg" brief="[聊天记录]" '
    'm_fileName="1ff1c39e-4579-4e17-bcb6-689d4f8c5ebd" m_resid="" tSum="76" flag="3">'
    '<item layout="1"> <title color="#000000" size="34">目闰三水的聊天记录</title>'
    '<title color="#777777" size="26">目闰三水: 听我娓娓道来</title></item> '
    '<source name="目闰三水的聊天记录"></source></msg>'
)
INNER_NODES = [
    {"sender": {"nickname": "目闰三水", "user_id": 321},
     "message": [{"type": "text", "data": {"text": "听我娓娓道来"}}]},
    {"sender": {"nickname": "目闰三水", "user_id": 321},
     "message": [{"type": "text", "data": {"text": "外卖喂猫这事是真的吗"}}]},
]


class _OB:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def call(self, action, params, timeout=20.0):
        self.calls.append((action, dict(params or {})))
        return self.handler(action, params or {})


sc_fwdprobe.reset_state()
xml_seg = {"type": "xml", "data": {"data": XML_SAMPLE, "resid": "35"}}
info = S._xml_forward_info(xml_seg)
ctx = {"group": 123, "message_id": 456, "user_id": 1}

# 5.1 getMultiMsg 可用 → 直接取回
ob1 = _OB(lambda a, p: {"messages": INNER_NODES} if a == "getMultiMsg" else (_ for _ in ()).throw(RuntimeError("unknown action")))
nodes = sc_fwdprobe.expand_xml_forward(xml_seg, info, ctx=ctx, ob=ob1, cfg={"timeout": 1})
chk(nodes and len(nodes) == 2 and ob1.calls[0][0] == "getMultiMsg"
    and ob1.calls[0][1].get("forwardId") == "1ff1c39e-4579-4e17-bcb6-689d4f8c5ebd",
    "getMultiMsg 可用 → 第一次尝试即取回内层 2 个节点")

# 5.2 getMultiMsg 不支持 → 记死 + 退 get_forward_msg(m_fileName)；之后再遇到不试 getMultiMsg
sc_fwdprobe.reset_state()
ob2 = _OB(lambda a, p: (_ for _ in ()).throw(RuntimeError("getMultiMsg 失败: 未知 action"))
          if a == "getMultiMsg" else ({"messages": INNER_NODES} if p.get("id", "").startswith("1ff1") else []))
n1 = sc_fwdprobe.expand_xml_forward(xml_seg, info, ctx=ctx, ob=ob2, cfg={"timeout": 1})
seen_actions_1 = [a for a, _ in ob2.calls]
n2 = sc_fwdprobe.expand_xml_forward(xml_seg, info, ctx=ctx, ob=ob2, cfg={"timeout": 1})
seen_actions_2 = [a for a, _ in ob2.calls][len(seen_actions_1):]
chk(n1 and n2 and "getMultiMsg" in seen_actions_1 and "get_forward_msg" in seen_actions_1,
    "getMultiMsg 不支持 → 自动退到 get_forward_msg(m_fileName) 取回")
chk("getMultiMsg" not in seen_actions_2 and sc_fwdprobe._STATE["dead"].get("getMultiMsg"),
    "协议端说不支持的 action 记死 30 分钟，第二次不再白试它")

# 5.3 全失败 → None（调用方降级原 XML 预览逻辑）
sc_fwdprobe.reset_state()
ob3 = _OB(lambda a, p: (_ for _ in ()).throw(RuntimeError("get_forward_msg 失败: payload is empty")))
n3 = sc_fwdprobe.expand_xml_forward(xml_seg, info, ctx=ctx, ob=ob3, cfg={"timeout": 1})
chk(n3 is None, "所有扩展取法都失败 → 返回 None（自动降级为原 XML 预览 + 转审逻辑）")

# 5.4 接进 compress_forward：成功展开、不记 xml_forwards
old_ob_mod = S.OB
old_cfg = S._cfg
try:
    cfg = sc_config.normalize(sc_config.defaults())
    S._cfg = cfg
    sc_fwdprobe.reset_state()
    ob4 = _OB(lambda a, p: {"messages": INNER_NODES} if a == "getMultiMsg"
              else ({"messages": [{"sender": {"nickname": "甲", "user_id": 1},
                                   "message": [{"type": "xml", "data": {"data": XML_SAMPLE, "resid": "35"}}]}]}
                    if a == "get_forward_msg" else {}))
    S.OB = ob4
    stats = {"messages": 0, "images": 0, "depth": 0, "forwards": 0}
    outer = {"type": "forward", "data": {"id": "outer-1"}}
    txt, imgs, vids, nodes = S.compress_forward(outer, stats=stats, ctx=ctx)
    chk("听我娓娓道来" in txt and "外卖喂猫" in txt and stats.get("probed_expanded") == 1
        and not stats.get("xml_forwards"),
        "compress_forward：协议端能取回时当普通合并记录展开，不再按「无法展开」转审")
finally:
    S.OB = old_ob_mod
    S._cfg = old_cfg
    sc_fwdprobe.reset_state()

# ================================================================ 6. 离线 mock 汇总
print("=== 6. 离线 mock（链接审查 / 查真假 / 目标群语义规则）不花真实 token ===")
import sc_local

chk("_LINK_CLOUD_CACHE" in inspect.getsource(S), "链接审查：云端复核有缓存、本地预筛逻辑不变")

# ---- 6.1 查真假（离线 mock：假模型 + 假搜索） ----
old_cfg = S._cfg
old_search = LF.search_web
old_loc = (sc_local.status_cached, sc_local.resolve_roles, sc_local._chat_raw)
try:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log")})
        S._cfg = cfg
        S.init_db()
        replies = []
        prompts = []

        def st_cached(cls_or_cfg=None, **kw):
            return {"ok": True, "base": "http://127.0.0.1:9999", "backend": "openai",
                    "models": ["stub:7b"]}

        def res_roles(cfg=None, live=None, **kw):
            return {"judge": "stub:7b"}

        def chat_raw(prompt, lm, system="", json_mode=True, max_tokens=300):
            prompts.append(prompt)
            return replies.pop(0) if replies else '{"verdict":"无法判断"}'

        sc_local.status_cached = staticmethod(lambda *a, **k: {"ok": True, "models": ["stub:7b"]})
        sc_local.resolve_roles = staticmethod(res_roles)
        sc_local._chat_raw = staticmethod(chat_raw)
        cfg["fact_check"] = {"enabled": True, "mode": "local", "local_search": True,
                             "search_timeout_seconds": 3}
        row = {"category": "见闻", "score": 7, "source_group": 1, "image_paths": "[]",
               "image_path": "", "extra": "",
               "content_text": "据传某市下周起限行所有燃油车，已内部发文"}
        LF.search_web = lambda q, **kw: [{"title": "官方辟谣", "snippet": "该市否认限行传闻",
                                          "url": "https://gov.example"}]
        replies = [
            '{"checkable":true,"claim":"某市下周起限行所有燃油车","claim_type":"政策",'
            '"key_entities":["某市","燃油车"],"query_goals":["某市是否发布限行燃油车规定"],'
            '"queries":[{"goal":"某市是否发布限行燃油车规定","query":"某市 限行 燃油车"}]}',
            '{"verdict":"存疑","supported_parts":[],"unsupported_parts":["限行传闻"],'
            '"reason":"官方已辟谣，与搜索结果矛盾","unsupported_links":["1"]}']
        r = S._fact_gate_run(row)
        chk(r["verdict"] == "存疑" and "辟谣" in str(r.get("basis") or r.get("why")),
            "查真假：按子问题检索 + 模型判存疑（只作旁证/辟谣，不拦发布）")
        # 搜索全败 + 模型不在 → unavailable（不假装核验过）
        LF.search_web = lambda q, **kw: []
        replies = []
        cfg["fact_check"] = {"enabled": True, "mode": "local", "local_search": True,
                             "search_timeout_seconds": 3}
        sc_local.status_cached = staticmethod(lambda *a, **k: {"ok": False, "models": []})
        sc_local.resolve_roles = staticmethod(lambda *a, **k: {})
        sc_local._chat_raw = staticmethod(lambda *a, **k: "")
        row2 = dict(row, content_text="据传某市下周起限行所有燃油车，已内部发文")
        r2 = S._fact_gate_run(row2)
        chk(r2["verdict"] == "unavailable", "查真假：搜索全败/模型不在 → unavailable（不假装核验过）")
finally:
    S._cfg = old_cfg
    LF.search_web = old_search
    (sc_local.status_cached, sc_local.resolve_roles, sc_local._chat_raw) = old_loc

# ---- 6.2 目标群语义规则（离线 mock：假 LLM 判定） ----
old_cfg = S._cfg
old_fn = S._policy_llm_hits
saved2 = dict(S._POLICY_LLM_CACHE)
NL = chr(10)
POL = ("100001:" + NL + "  min_score: 6" + NL
       + "  semantic_rules:" + NL
       + "    - text: 二游互喷" + NL + "      action: review" + NL
       + "    - text: 引战烂梗" + NL + "      action: deny" + NL + "      allow_if_independent: true" + NL
       + "    - text: 硬核考据" + NL + "      action: boost" + NL
       + "    - text: 求资源" + NL + "      action: deny" + NL + "      mode: literal" + NL)
try:
    S._cfg = {"target_policy": POL, "categories": {}, "score_threshold": 5}
    S._TP_DOC_CACHE.clear()
    S._POLICY_LLM_CACHE.clear()
    chk(not sc_config.parse_target_policy(POL)[1], "目标群语义规则：YAML 解析通过（llm/literal/allow_if_independent/boost）")
    # 模型判命中（第 0 条：二游互喷 review）
    S._policy_llm_hits = lambda label, rules, text: {0} if "吵起来" in text else set()
    ev = S.target_policy_eval("group:100001", {"category": "搞笑", "score": 7,
                                               "content_text": "两个手游玩家为角色吵起来了"})
    chk(ev["decision"] == "review" and "二游互喷" in ev["why"],
        "语义规则：LLM 判语义命中（字面无「二游互喷」）→ review")
    # 字面回退：模型不可用时按字面包含命中
    S._policy_llm_hits = lambda label, rules, text: None
    ev = S.target_policy_eval("group:100001", {"category": "搞笑", "score": 7,
                                               "content_text": "求资源 大佬带带"})
    chk(ev["decision"] == "deny" and "求资源" in ev["why"],
        "语义规则：模型不可用回退字面匹配 → deny")
    # allow_if_independent：高分内容命中 deny 规则仍可发
    S._policy_llm_hits = lambda label, rules, text: {1}
    ev = S.target_policy_eval("group:100001", {"category": "搞笑", "score": 8,
                                               "content_text": "引战烂梗但也确实好笑"})
    chk(ev["decision"] == "allow" and any("独立看点" in n for n in ev.get("notes") or []),
        "语义规则：deny 规则 + allow_if_independent + 高分 → 仍可发（留说明）")
    ev = S.target_policy_eval("group:100001", {"category": "搞笑", "score": 5,
                                               "content_text": "引战烂梗低分版"})
    chk(ev["decision"] == "deny", "语义规则：低分内容命中 deny（无独立看点）→ 不投")
    # boost / deprioritize
    S._policy_llm_hits = lambda label, rules, text: {2}
    ev = S.target_policy_eval("group:100001", {"category": "搞笑", "score": 5.2,
                                               "content_text": "硬核考据长文"})
    chk(ev["decision"] == "allow" and abs(float(ev["score_delta"]) - 1.0) < 1e-6,
        "语义规则：boost +1.0（5.2+1.0 过该群最低分 6）")
finally:
    S._cfg = old_cfg
    S._policy_llm_hits = old_fn
    S._POLICY_LLM_CACHE.clear()
    S._POLICY_LLM_CACHE.update(saved2)
    S._TP_DOC_CACHE.clear()

# ---- 7. 审核卡片「没判出来」误显示修正（复盘 #2019：晓美焰圣诞图） ----
old_cfg7 = S._cfg
tmp7 = tempfile.mkdtemp(prefix="sc1226r7_")
try:
    cfg7 = sc_config.defaults()
    cfg7.update({"db_path": os.path.join(tmp7, "d.db"),
                 "image_dir": os.path.join(tmp7, "img"),
                 "log_file": os.path.join(tmp7, "d.log")})
    os.makedirs(cfg7["image_dir"], exist_ok=True)
    S._cfg = cfg7
    sf7 = {"hits": [], "suspect_hits": ["nude"], "force_review": True, "role": "main",
           "fictional": False, "why": "第1张 器官未命中但VLM确认性暗示 → 隔离待人工（不再只记录）",
           "details": [{"img": 1, "hits": [], "conf": 0.88, "why": "略诱", "trusted": True,
                        "organ": "none", "person": False, "vlm": "确认"}],
           "layers": [{"img": 1, "person": {"ok": True, "has": False, "count": 0, "area": 0.0, "model": "nanodet"},
                       "organ": {"ok": True, "level": "none", "score": 0.0, "model": "anime_censor_n", "kind": "", "parts": []},
                       "vlm": {"ok": True, "verdict": "确认", "closeup": True, "suggestive": True,
                               "minor_suspect": False, "gore": False, "conf": 0.9, "why": "略诱"},
                       "decision": "器官未命中但VLM确认性暗示 → 隔离待人工（不再只记录）"}]}
    judged7 = {"category": "二次元美图", "score": 7, "reason": "晓美焰圣诞配丘比，侧卧托腮构图",
               "sensitive_kind": "", "role": "unknown"}
    vd7 = S._verdict("二次元美图", judged7, sf7, "", "[本地视觉] 图", n_images=1, engine="cloud")
    chk(vd7["rule"] == "本地安全复核疑似·色情", "疑似隔离触发规则照实写本地安全复核疑似：" + vd7["rule"])
    chk("没判出来" not in vd7["evidence_brief"],
        "云端没标敏感属性时不再显示「模型判定：没判出来」：" + vd7["evidence_brief"])
    chk("模型理由：" in vd7["evidence_brief"] and "云端没标敏感属性" in vd7["evidence_brief"],
        "依据改写为模型理由 + 云端没标敏感属性")
    chk("本地安全复核疑似：nude" in vd7["evidence_brief"], "依据保留本地安全复核疑似项")
    txt7 = S._review_text(vd7, category="二次元美图", score=7, reason="安全复核疑似·色情 → 待人工｜x",
                          group_name="g", group="1", nickname="n")
    chk("触发规则" not in txt7 and "处置：" not in txt7, "卡片不再单列触发规则/处置行")
    chk("判定来源：本地安全复核（云端仅打分）" in txt7, "卡片判定来源照实写本地安全复核（云端仅打分）")
    chk("没判出来" not in txt7, "卡片全文不出现「没判出来」")
    vd8 = S._verdict("二次元", {"sensitive_kind": "色情", "role": "main", "reason": "露骨"},
                     {"hits": ["nude"], "suspect_hits": [], "role": "main"}, "", "", n_images=1, engine="local")
    chk("模型判定：主体·色情" in vd8["evidence_brief"], "正常命中仍显示模型判定：主体·色情")
    vd9 = S._verdict("二次元", {"sensitive_kind": "色情", "role": "unknown", "reason": "擦边"},
                     {"hits": [], "suspect_hits": [], "role": ""}, "", "", n_images=1, engine="local")
    chk("模型判定：身份没判出来·色情" in vd9["evidence_brief"],
        "模型没写身份但标了类别时写明身份没判出来：" + vd9["evidence_brief"])
finally:
    S._cfg = old_cfg7

print()
if FAILS:
    print("RESULT: %d FAILED" % len(FAILS))
    for x in FAILS:
        print("  -", x)
    sys.exit(1)
print("RESULT: ALL OK")
