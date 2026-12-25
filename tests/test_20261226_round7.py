# -*- coding: utf-8 -*-
"""2026-12-26 第八轮（离线 mock，不发真实消息、不花 token）：

  1. 配置：review.group_content_only 默认 False（发审核通知消息），审核汇总页可见；
  2. 审核群「只发原内容」：审核群只收原内容（role=content），私聊自己仍是完整审核消息；
  3. 引用原内容 → 回该条的审核消息（role=review）；再引用审核消息 → /发 等指令可执行；
  4. /发 不带序号 = 到策略目标群（策略命中的才发），/发 1 可越过策略硬发指定群；
  5. 例外退回：涉未成年（block_reason=minor）/ 已拦截 blocked → 发审核消息，不发原内容；
  6. 文案：引用本条消息回复 已改成「到策略目标群」「/发 1,2… 只发指定群」。
"""
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shicurator as S
import sc_config

FAILS = []


def chk(cond, msg):
    print(("  ok " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeOB:
    alive = True

    def __init__(self):
        self.calls = []
        self._mid = 5000

    def call(self, action, params, timeout=30):
        self._mid += 1
        self.calls.append((action, params, self._mid))
        return {"message_id": self._mid}

    def get_group_name(self, gid):
        return f"群{gid}"


def _msgs_to(ob, action, key, val):
    out = []
    for act, params, mid in ob.calls:
        if act == action and params.get(key) == val:
            out.append((params, mid))
    return out


def main():
    old_cfg, old_ob = S._cfg, S.OB
    tmp = tempfile.mkdtemp(prefix="sc_r7_")
    try:
        # ---------- 1. 配置默认值 ----------
        d = sc_config.defaults()
        chk(d["review"]["default_mode"] == "full" and not d["review"].get("group_content_only"),
            "配置默认：default_mode=full（发审核通知消息）、group_content_only 兼容字段默认 False")
        # 2026-12-26 第十轮：「只发原内容」并入「审核群通知默认模式」下拉（第四项），不再单列复选框
        _sf = {f["path"]: f for _, f in sc_config.all_fields()}
        _dm = _sf.get("review.default_mode") or {}
        chk("content" in (_dm.get("options") or [])
            and "只发原内容" in str((_dm.get("labels") or {}).get("content") or "")
            and "引用" in str(_dm.get("hint") or ""),
            "「审核群通知默认模式」下拉含「📄 只发原内容（不发审核通知消息）」第四项，说明写清引用流程")
        _gc = _sf.get("review.group_content_only") or {}
        chk("只发原内容" in _gc.get("label", "") and _gc.get("hidden") is True,
            "旧开关 review.group_content_only 保留为 hidden 兼容字段")
        _appj7 = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "app.js"), encoding="utf-8").read()
        chk("reviewContentOnlyCtl" not in _appj7
            and '["content", "📄 只发原内容（不发审核通知消息）"]' in _appj7
            and "review.group_content_only" not in {f["path"] for g in sc_config.audit_schema() for f in g["fields"]},
            "前端把只发原内容并入默认模式下拉（第四项），不再单独做复选框")

        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log"), "image_send_delay_ms": 0})
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()
        img = os.path.join(cfg["image_dir"], "a.png")
        with open(img, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nfake")
        cfg["review_group"] = 888
        cfg["targets"] = [{"kind": "group", "id": 100001}, {"kind": "group", "id": 100002}]
        cfg["sensitive"].update({"self_qq": 999, "staging_channel": "both"})
        cfg["review"].update({"default_mode": "content", "modes": {}, "group_content_only": False})
        cfg["target_policy"] = ("100001:\n  deny_categories: [\"搞笑\"]\n"
                                "100002:\n  min_score: 1\n")
        S._TP_DOC_CACHE.clear()
        S._POLICY_LLM_CACHE.clear()
        S.OB = FakeOB()

        with S.db() as conn:
            conn.execute(
                "INSERT INTO raw_messages (id, source_group, content_text, image_path, image_paths,"
                " status, created_at) VALUES (?,?,?,?,?,?,?)",
                (1, 123, "这是一条搞笑原内容正文", img, json.dumps([img]), "quarantined",
                 "2026-12-26 01:00:00"))
            conn.execute(
                "INSERT INTO candidate_pool (id, raw_message_id, category, score, reason,"
                " source_group, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (101, 1, "搞笑", 7, "乐子很足", 123, "quarantined", "2026-12-26 01:00:00"))

        # ---------- 2. 只发原内容（审核群） ----------
        rv = S._review_text(None, category="搞笑", score=7, reason="乐子很足",
                            group_name="测试群", group=123, nickname="群友", cid=101)
        ok = S.notify_review(rv, [img], orig_text="这是一条搞笑原内容正文", cid=101)
        chk(bool(ok), "只发原内容：notify_review 返回成功")
        grp_texts = [p for p, _ in _msgs_to(S.OB, "send_group_msg", "group_id", 888)]
        grp_cards = [p for p, _ in _msgs_to(S.OB, "send_forward_msg", "group_id", 888)]
        chk(not grp_texts, "只发原内容：审核群没收到审核通知消息文字（0 条 send_group_msg）")
        chk(len(grp_cards) == 1, "只发原内容：审核群收到 1 张原内容合并卡（send_forward_msg）")
        priv_t = _msgs_to(S.OB, "send_private_msg", "user_id", 999)
        priv_c = _msgs_to(S.OB, "send_forward_msg", "user_id", 999)
        chk(len(priv_t) == 1 and "【待审】" in str(priv_t[0][0].get("message"))
            and len(priv_c) == 1,
            "只发原内容：私聊自己仍收到完整审核消息（文字 + 合并卡）")
        with S.db() as conn:
            rows = conn.execute("SELECT msg_id, cid, role FROM review_msg_map WHERE cid=101").fetchall()
            roles = {int(r["msg_id"]): r["role"] for r in rows}
        content_mid = None
        for act, params, mid in S.OB.calls:
            if act == "send_forward_msg" and params.get("group_id") == 888:
                content_mid = mid
        chk(content_mid and roles.get(content_mid) == "content",
            "只发原内容：审核群那张原内容卡记 role=content")

        # ---------- 3. 引用原内容 → 回该条的审核消息 ----------
        S.OB.calls.clear()
        evq = {"group_id": 888, "user_id": 999, "message": [
            {"type": "reply", "data": {"id": str(content_mid)}},
            {"type": "text", "data": {"text": "看看"}}]}
        S.handle_review_cmd(evq)
        shown_mid = None
        for _ in range(40):
            time.sleep(0.05)
            got = _msgs_to(S.OB, "send_group_msg", "group_id", 888)
            if got:
                shown_mid = got[-1][1]
                break
        shown_txt = ""
        for p, _ in _msgs_to(S.OB, "send_group_msg", "group_id", 888):
            for seg in (p.get("message") or []):
                if isinstance(seg, dict) and seg.get("type") == "text":
                    shown_txt += str((seg.get("data") or {}).get("text") or "")
                if isinstance(seg, dict) and seg.get("type") == "reply":
                    chk(str((seg.get("data") or {}).get("id")) == str(content_mid),
                        "引用原内容：回的审核消息是真引用（reply 段指向原内容消息）")
        chk(("【待审】" in shown_txt) and ("编号 #101" in shown_txt)
            and ("引用本条消息回复" in shown_txt),
            "引用原内容：机器人回出来的是该条的审核消息（含编号 #101 与操作指令）")
        if shown_mid:
            with S.db() as conn:
                rr = conn.execute("SELECT role FROM review_msg_map WHERE msg_id=?",
                                  (int(shown_mid),)).fetchone()
            chk(bool(rr) and rr["role"] == "review",
                "回出来的审核消息记 role=review（再引用它即可下指令）")

        # ---------- 4. 引用审核消息 → /发 到策略目标群 ----------
        cap = {}

        def fake_pa(name, payload):
            cap["name"] = name
            cap["payload"] = dict(payload or {})
            return {"ok": True, "title": "已发到目标群 1 条", "message": "发到 群100002"}

        old_pa = S.panel_action
        S.panel_action = fake_pa
        try:
            S.OB.calls.clear()
            evf = {"group_id": 888, "user_id": 999, "message": [
                {"type": "reply", "data": {"id": str(shown_mid)}},
                {"type": "text", "data": {"text": "/发"}}]}
            S.handle_review_cmd(evf)
            for _ in range(40):
                time.sleep(0.05)
                if cap:
                    break
            chk(cap.get("name") == "quarantine_send"
                and cap.get("payload", {}).get("ids") == [101]
                and cap.get("payload", {}).get("only") == ["group:100002"],
                "/发 不带群序号 → 只发策略命中的目标群（100001 屏蔽「搞笑」未投，只发 100002）")
            rep = ""
            for p, _ in _msgs_to(S.OB, "send_group_msg", "group_id", 888):
                rep += str(p.get("message"))
            chk("只发策略命中的目标群" in rep, "/发 回执说明「只发策略命中的目标群」")

            cap.clear()
            S.OB.calls.clear()
            evf2 = {"group_id": 888, "user_id": 999, "message": [
                {"type": "reply", "data": {"id": str(shown_mid)}},
                {"type": "text", "data": {"text": "/发 1"}}]}
            S.handle_review_cmd(evf2)
            for _ in range(40):
                time.sleep(0.05)
                if cap:
                    break
            chk(cap.get("payload", {}).get("only") == ["group:100001"],
                "/发 1 → 只发指定群（可越过策略硬发 100001）")

            # 策略全部未命中 → 不发送、回执说明
            cap.clear()
            S.OB.calls.clear()
            cfg["target_policy"] = ("100001:\n  deny_categories: [\"搞笑\"]\n"
                                    "100002:\n  deny_categories: [\"搞笑\"]\n")
            S._TP_DOC_CACHE.clear()
            S._POLICY_LLM_CACHE.clear()
            evf3 = {"group_id": 888, "user_id": 999, "message": [
                {"type": "reply", "data": {"id": str(shown_mid)}},
                {"type": "text", "data": {"text": "/发"}}]}
            S.handle_review_cmd(evf3)
            for _ in range(20):
                time.sleep(0.05)
            rep2 = ""
            for p, _ in _msgs_to(S.OB, "send_group_msg", "group_id", 888):
                rep2 += str(p.get("message"))
            chk(not cap and "没有策略命中的目标群" in rep2,
                "/发 全部目标群策略未命中 → 不硬发，回执说明（可 /发 群序号 硬发）")
        finally:
            S.panel_action = old_pa

        # ---------- 5. 文案 ----------
        cl = S._review_cmd_lines(101)
        chk("到策略目标群" in cl and "/发 1,2" in cl and "只发指定群" in cl
            and "到全部目标群" not in cl,
            "文案：/发 [到策略目标群]；/发 1,2… [只发指定群]（已无「到全部目标群」）")
        hl = S._review_direct_help()
        chk("到策略目标群" in hl and "只发指定群" in hl and "引用原内容" in hl,
            "/发 目标群清单帮助文案同步更新")

        # ---------- 6. 例外退回：涉未成年 / 已拦截 ----------
        with S.db() as conn:
            conn.execute(
                "INSERT INTO raw_messages (id, source_group, content_text, status, created_at)"
                " VALUES (?,?,?,?,?)",
                (2, 123, "涉未成年测试文本", "blocked", "2026-12-26 01:00:00"))
            conn.execute(
                "INSERT INTO candidate_pool (id, raw_message_id, category, score, reason,"
                " source_group, status, sensitive_kind, block_reason, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (102, 2, "敏感", 0, "疑似涉未成年", 123, "blocked", "色情", "minor",
                 "2026-12-26 01:00:00"))
        S.OB.calls.clear()
        rv2 = S._review_text(None, category="敏感", score=0, reason="疑似涉未成年",
                             group_name="测试群", group=123, nickname="群友", cid=102)
        S.notify_review(rv2, [], orig_text="涉未成年测试文本", cid=102)
        g2 = _msgs_to(S.OB, "send_group_msg", "group_id", 888)
        g2c = _msgs_to(S.OB, "send_forward_msg", "group_id", 888)
        chk(len(g2) == 1 and "【待审】" in str(g2[0][0].get("message")) and not g2c,
            "例外：涉未成年（block_reason=minor）→ 自动退回发审核消息，不发原内容")

        with S.db() as conn:
            conn.execute(
                "INSERT INTO raw_messages (id, source_group, content_text, status, created_at)"
                " VALUES (?,?,?,?,?)",
                (3, 123, "已拦截测试文本", "blocked", "2026-12-26 01:00:00"))
            conn.execute(
                "INSERT INTO candidate_pool (id, raw_message_id, category, score, reason,"
                " source_group, status, block_reason, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (103, 3, "敏感", 0, "硬规则拦截", 123, "blocked", "channel", "2026-12-26 01:00:00"))
        S.OB.calls.clear()
        rv3 = S._review_text(None, category="敏感", score=0, reason="硬规则拦截",
                             group_name="测试群", group=123, nickname="群友", cid=103)
        S.notify_review(rv3, [], orig_text="已拦截测试文本", cid=103)
        g3 = [p for p, _ in _msgs_to(S.OB, "send_group_msg", "group_id", 888)]
        chk(len(g3) == 1 and "【待审】" in str(g3[0].get("message")),
            "例外：已拦截条目（原图按设定会删）→ 自动退回发审核消息")

        # ---------- 7. 模式切回 full → 恢复旧行为（审核群先发审核消息再发合并卡） ----------
        cfg["review"]["default_mode"] = "full"
        S.OB.calls.clear()
        S.notify_review(rv, [img], orig_text="这是一条搞笑原内容正文", cid=101)
        g4 = _msgs_to(S.OB, "send_group_msg", "group_id", 888)
        g4c = _msgs_to(S.OB, "send_forward_msg", "group_id", 888)
        chk(len(g4) == 1 and "【待审】" in str(g4[0][0].get("message")) and len(g4c) == 1,
            "开关关闭（默认）→ 审核群照旧先发审核通知消息，再发原内容合并卡")
        with S.db() as conn:
            r4 = conn.execute("SELECT role FROM review_msg_map WHERE msg_id=?",
                              (int(g4[0][1]),)).fetchone()
            r4c = conn.execute("SELECT role FROM review_msg_map WHERE msg_id=?",
                               (int(g4c[0][1]),)).fetchone()
        chk(bool(r4) and r4["role"] == "review" and bool(r4c) and r4c["role"] == "content",
            "旧模式下：摘要消息 role=review，原内容卡 role=content")

        # ---------- 8. 整包推送（集中搬运）同样只发原内容 ----------
        cfg["review"]["default_mode"] = "content"
        with S.db() as conn:
            conn.execute(
                "INSERT INTO candidate_pool (id, raw_message_id, category, score, reason,"
                " source_group, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (104, 1, "集中搬运", 0, "整包待人工", 123, "quarantined",
                 "2026-12-26 01:00:00"))
        S.OB.calls.clear()
        nodes = [{"type": "node", "data": {"name": "群友", "uin": "123",
                                           "content": [{"type": "text", "data": {"text": "整包原内容"}}]}}]
        S._send_bundle_review("【🚚 集中搬运型连发·整包转审核】摘要", nodes, [], cid=104)
        gb = _msgs_to(S.OB, "send_group_msg", "group_id", 888)
        gbc = _msgs_to(S.OB, "send_forward_msg", "group_id", 888)
        chk(not gb and len(gbc) == 1,
            "整包推送：只发原内容合并卡，审核群不先发摘要消息")
    finally:
        S._cfg = old_cfg
        S.OB = old_ob
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    print("RESULT:", "ALL OK" if not FAILS else f"{len(FAILS)} FAIL")
    if FAILS:
        sys.exit(1)


if __name__ == "__main__":
    main()
