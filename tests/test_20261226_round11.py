# -*- coding: utf-8 -*-
"""2026-12-26 第十三轮：
  1. 审核群引用原内容无反应修复：message_id 为负数（合并卡/协议端负 id）也要记映射；
  2. 引用原内容直接回 /发 /丢 /撤 /看 /依据 → 不再先回【待审】审核消息，直接执行指令；
     引用原内容回别的闲话 → 仍回该条审核消息；
  3. 查真假收紧：辅证链接必须直接相关；首页/列表/直播/搜索/导航页不能当证据；
     判真但无直接来源 → 降存疑（未核验）；记录每条链接匹配度，低相关标无关/未采用；
  4. 本地 VLM 高分校准：非美图分类里只有泛泛夸奖、无具体看点的 8 分压回 flat_cap；
     二次元美图/三次元美图不压；二次元美图提示词补充画质/结构/完成度细则。
"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sc_config
import sc_local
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


class FakeOB:
    def __init__(self):
        self.calls = []

    def call(self, action, params, timeout=30):
        self.calls.append((action, dict(params or {}), 9000 + len(self.calls)))
        if action in ("send_group_msg", "send_private_msg", "send_forward_msg"):
            return {"message_id": 9000 + len(self.calls)}
        return {"status": "ok"}


def _msgs(ob, action, key, val):
    out = []
    for act, params, mid in ob.calls:
        if act == action and params.get(key) == val:
            out.append((params, mid))
    return out


def main():
    tmp = tempfile.mkdtemp(prefix="sc_r11_")
    old = S._cfg
    try:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log"), "image_send_delay_ms": 0})
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()

        print("=== 1. 负数 message_id 也记引用映射 ===")
        S._review_map_add(-372283853, 202, "content")
        S._review_map_add(-1001, 202, "review")
        S._review_map_add(0, 202, "content")
        with S.db() as conn:
            r1 = conn.execute("SELECT cid, role FROM review_msg_map WHERE msg_id=-372283853").fetchone()
            r0 = conn.execute("SELECT 1 FROM review_msg_map WHERE msg_id=0").fetchone()
        chk(bool(r1) and int(r1["cid"]) == 202 and r1["role"] == "content",
            "合并卡负数 message_id（-372283853）成功记入 review_msg_map（role=content）")
        chk(r0 is None, "message_id=0 仍按无效丢弃")

        evq = {"group_id": 888, "user_id": 999, "message": [
            {"type": "reply", "data": {"id": "-372283853"}},
            {"type": "text", "data": {"text": "/发"}}]}
        qcid, qrole, qmid = S._review_quote_lookup(evq)
        chk(qcid == 202 and qrole == "content" and qmid == -372283853,
            "_review_quote_lookup 从负数 msg_id 反查到 (202, content, -372283853)")

        print("=== 2. 引用原内容直接回指令 → 直接执行，不回【待审】 ===")
        cfg["review_group"] = 888
        cfg["targets"] = [{"kind": "group", "id": 100001}]
        cfg["review"].update({"default_mode": "content", "modes": {}})
        cfg["target_policy"] = "100001:\n  min_score: 1\n"
        S._TP_DOC_CACHE.clear()
        S._POLICY_LLM_CACHE.clear()
        S.OB = FakeOB()
        with S.db() as conn:
            conn.execute(
                "INSERT INTO raw_messages (id, source_group, content_text, status, created_at) "
                "VALUES (?,?,?,?,?)", (1, 123, "原内容正文", "quarantined", "2026-12-26 03:00:00"))
            conn.execute(
                "INSERT INTO candidate_pool (id, raw_message_id, category, score, reason,"
                " source_group, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (202, 1, "搞笑", 7, "乐子很足", 123, "quarantined", "2026-12-26 03:00:00"))

        cap = {}
        old_pa = S.panel_action
        S.panel_action = lambda name, payload: (cap.update({"name": name, "payload": dict(payload or {})})
                                                or {"ok": True, "title": "已发", "message": "发到 群100001"})
        try:
            S.OB.calls.clear()
            S.handle_review_cmd(evq)
            for _ in range(60):
                time.sleep(0.05)
                if cap:
                    break
            sent_txt = " ".join(str(p.get("message")) for p, _ in
                                _msgs(S.OB, "send_group_msg", "group_id", 888))
            chk(cap.get("name") == "quarantine_send" and cap.get("payload", {}).get("ids") == [202]
                and cap.get("payload", {}).get("only") == ["group:100001"],
                "引用原内容回 /发 → 直接执行发送指令（202 → 目标群 100001）")
            chk("【待审】" not in sent_txt,
                "直接执行指令时不再先回【待审】审核消息（不回刷屏消息）")

            # 引用原内容回闲话 → 仍然回该条审核消息
            S.OB.calls.clear()
            evq2 = {"group_id": 888, "user_id": 999, "message": [
                {"type": "reply", "data": {"id": "-372283853"}},
                {"type": "text", "data": {"text": "这条不错啊"}}]}
            S.handle_review_cmd(evq2)
            shown = ""
            for _ in range(60):
                time.sleep(0.05)
                shown = " ".join(str(p.get("message")) for p, _ in
                                 _msgs(S.OB, "send_group_msg", "group_id", 888))
                if shown:
                    break
            chk("【待审】" in shown and "#202" in shown,
                "引用原内容回闲话 → 仍回该条【待审】审核消息（含 #202）")
        finally:
            S.panel_action = old_pa

        print("=== 3. 查真假：链接相关性与直接证据硬约束 ===")
        chk(S._fact_page_kind("https://tv.cctv.com/index.shtml") == "index",
            "tv.cctv.com/index.shtml → 首页（不能当直接证据）")
        chk(S._fact_page_kind("https://tv.cctv.com/live") == "live"
            and S._fact_page_kind("https://tv.cctv.com/live/") == "live",
            "tv.cctv.com/live → 直播页（不能当直接证据）")
        chk(S._fact_page_kind("https://tv.cctv.com/2026/01/01/VIDExxx.shtml") == "article",
            "具体节目/文章页 → article（可作证据）")
        chk(S._fact_page_kind("https://www.baidu.com/s?wd=%E5%A4%AE%E8%A7%86") == "search"
            and S._fact_page_kind("https://example.com/search?q=x") == "search",
            "search 页 → search（不能当直接证据）")
        chk(S._fact_page_kind("https://example.com/list/news.html") == "list"
            and S._fact_page_kind("https://example.com/nav") == "list",
            "列表/导航页 → list（不能当直接证据）")

        sys_txt = S._FACT_JUDGE_SYS
        chk("官网首页" in sys_txt and "节目单" in sys_txt and "直播页" in sys_txt
            and "搜索结果页" in sys_txt and "导航页" in sys_txt,
            "查真假判定提示词明确禁用首页/列表/直播/搜索/导航页当证据")
        chk("不能证明里面提到过某件事" in sys_txt or "无关" in sys_txt,
            "提示词明确：页面存在不能证明内容提到过某件事")
        chk("直接来源" in sys_txt and "未核验" in sys_txt and "存疑" in sys_txt,
            "提示词：成立部分必须有直接来源，否则存疑/未核验")
        chk("link_matches" in sys_txt and "匹配度" in sys_txt,
            "提示词要求输出每条链接对应主张与匹配度（link_matches）")
        chk("硬推" in sys_txt and "不要硬猜" in sys_txt,
            "提示词禁止用官网存在/内容索引硬推成立，拿不准判无法判断")

        ev = [
            {"id": 1, "goal": "央视是否宣传过挂靠代缴", "title": "央视网首页", "url": "https://tv.cctv.com/index.shtml", "snippet": "央视网", "body": ""},
            {"id": 2, "goal": "央视是否宣传过挂靠代缴", "title": "央视直播", "url": "https://tv.cctv.com/live", "snippet": "直播", "body": ""},
        ]
        fake = {"verdict": "真", "supported_parts": ["央视曾宣传挂靠代缴"],
                "unsupported_parts": [], "reason": "证据[1]和[2]展示了央视平台页面，支持该可能性",
                "supported_links": ["1", "2"], "unsupported_links": [],
                "link_matches": [{"id": "1", "match": "支持", "level": "高", "part": "央视宣传"},
                                 {"id": "2", "match": "支持", "level": "中", "part": "央视宣传"}]}
        old_fm = S._fact_model
        captured = {}

        def fake_fm(prompt, system, max_tokens=420, timeout=20.0):
            captured["prompt"] = prompt
            captured["system"] = system
            return fake, "local"

        S._fact_model = fake_fm
        try:
            jd = S._fact_judge_with("央视曾宣传挂靠代缴", ev, ["央视是否宣传过挂靠代缴"])
            chk(jd.get("verdict") == "存疑",
                "只有首页/直播页却判「真」→ 硬降为存疑（未核验）")
            chk(jd.get("supported_ids") == [] and not jd.get("supported_parts"),
                "首页/直播页被剔除出 supported_ids，成立部分撤回")
            chk("未核验" in str(jd.get("reason") or ""),
                "reason 写明未核验原因")
            _lm = {x["id"]: x for x in (jd.get("link_matches") or [])}
            chk(_lm.get("1", {}).get("match") == "无关" and _lm.get("1", {}).get("level") == "低"
                and _lm.get("2", {}).get("match") == "无关",
                "首页/直播页在 link_matches 标「无关/低」（未采用）")
            chk("不能当直接证据" in captured.get("prompt", ""),
                "送给模型的证据里明确标注首页/直播页「不能当直接证据」")
        finally:
            S._fact_model = old_fm

        # 有好链接时正常成立，且 link_matches 保留对应主张
        ev2 = [{"id": 1, "goal": "央视是否宣传过挂靠代缴", "title": "央视节目报道挂靠代缴",
                "url": "https://tv.cctv.com/2023/05/01/VIDEabc.shtml", "snippet": "节目提到挂靠代缴",
                "body": "本期节目介绍挂靠代缴的风险"}]
        fake2 = {"verdict": "真", "supported_parts": ["央视节目曾报道挂靠代缴"],
                 "unsupported_parts": [], "reason": "证据[1]直接提到挂靠代缴",
                 "supported_links": ["1"], "unsupported_links": [],
                 "link_matches": [{"id": "1", "match": "支持", "level": "高", "part": "央视节目报道"}]}
        old_fm = S._fact_model
        S._fact_model = lambda *a, **k: (fake2, "local")
        try:
            jd2 = S._fact_judge_with("央视曾宣传挂靠代缴", ev2, ["央视是否宣传过挂靠代缴"])
            chk(jd2.get("verdict") == "真" and jd2.get("supported_ids") == ["1"]
                and jd2.get("link_matches", [{}])[0].get("part") == "央视节目报道",
                "具体节目报道页可直接支持 → 维持「真」并记录链接对应主张")
        finally:
            S._fact_model = old_fm

        # 不再拿搜索前几条凑数
        src = _read("shicurator.py")
        chk("sup_links = _all_links[:3]" not in src and "uns_links = _all_links[:3]" not in src
            and "sup_links = _all_links[:2]" not in src,
            "删掉「判真没填支持链接就拿搜索前几条凑数」的兜底")
        chk("未采用" in _read("shicurator.py") and "unused_links" in src,
            "记录未采用链接（首页/列表/无关）")

        print("=== 4. 本地 VLM 高分校准与二次元美图口径 ===")
        o = sc_local.calibrate_score({"score": 8.0, "share": 8.0, "category": "见闻",
                                      "why": "画面构图不错，氛围感很好，挺可爱", "worth": True}, {})
        chk(o.get("score") == 5.0 and o.get("calibrated") is True and o.get("worth") is True,
            "非美图分类：只有泛泛夸奖的 8.0 → 压到 5.0（不再强改 worth，避免叠低质自相矛盾）")
        chk("校准压到 5 分" in str(o.get("why") or ""),
            "压分理由改成「理由笼统…未给出具体看点→校准压到 5 分」")
        o2 = sc_local.calibrate_score({"score": 8.0, "share": 8.0, "category": "搞笑",
                                       "why": "图里的人把收款码贴反了，反转很好笑", "worth": True}, {})
        chk(o2.get("score") == 8.0 and not o2.get("calibrated"),
            "有具体看点（反转/好笑）的 8.0 不被压")
        o3 = sc_local.calibrate_score({"score": 8.0, "share": 8.0, "category": "二次元美图",
                                       "why": "画风精致，构图舒服", "worth": True}, {})
        chk(o3.get("score") == 8.0 and not o3.get("calibrated"),
            "二次元美图不压（按用户口径以本地 VLM 画质判断为准）")
        chk("二次元美图" in sc_local._build_system(["二次元美图"], {}, mode="lite")
            and "严格打分校准" in sc_local._build_system(["见闻"], {}, mode="full"),
            "本地 VLM 提示词已注入严格打分校准（先 why 后 score、泛泛夸奖封顶）")
        chk("画风统一" in S.CATEGORY_RULES.get("二次元美图", "")
            and "手部不崩" in S.CATEGORY_RULES.get("二次元美图", "")
            and "廉价AI感" in S.CATEGORY_RULES.get("二次元美图", ""),
            "二次元美图分类口径补充：画风统一/线条干净/手部五官不崩/构图光影/廉价AI感")
        chk("二次元美图另看" in S.DEFAULT_BEAUTY_BLOCK and "多手指" in S.DEFAULT_BEAUTY_BLOCK,
            "云端默认提示词补充二次元美图逐项画质细则")
        _sf = {f["path"]: f for _, f in sc_config.all_fields()}
        chk("local_model.trust_cats" in _sf and "local_model.flat_cap" in _sf,
            "配置面板新增 local_model.trust_cats（本地 VLM 定稿分类）与 flat_cap（高分校准封顶）")
        chk("trust_cats" in _read("shicurator.py") and "按配置以本地 VLM 判定为准" in _read("shicurator.py"),
            "路由层支持 trust_cats：指定分类以本地 VLM 分数/理由为准、不送云端")
    finally:
        S._cfg = old

    if FAILS:
        print("\nFAILED: %d 项" % len(FAILS))
        for f in FAILS:
            print(" -", f)
        sys.exit(1)
    print("\n全部通过")


if __name__ == "__main__":
    main()
