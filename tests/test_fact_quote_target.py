# -*- coding: utf-8 -*-
"""目标群里也看得见查真假：发到目标群后，引用刚发的那条史追一条判定+依据/来源。

用户 2026-12-19 晚要求：目标群里也要能看见查真假，采用引用史消息的形式附加
真假判定和证据（能做到的话）。口径：
- 候选旁证 extra.fact 里有结论（verdict）才追；
- 只对目标群（group:ID）追，且必须拿到刚发出去那条消息的 message_id；
- 消息格式：[reply(id=那条史)] + 文字「【AI 查真假】判定 / 依据：… / 来源：…」；
- 拿不到消息号、私聊目标、没有 fact 都静默跳过；追发失败不影响正文已发出。
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import shicurator as S

FACT = {"verdict": "假", "basis": "时间地点与官方通报矛盾",
        "source": "https://example.com/police/1\nhttps://example.com/news/2"}


class FakeOB:
    def __init__(self, with_ids=True):
        self.calls = []
        self.with_ids = with_ids

    def call(self, act, data=None, timeout=30):
        self.calls.append((act, data or {}))
        if not self.with_ids:
            return {}
        return {"message_id": 1000 + len(self.calls)}

    def acts(self):
        return [a for a, _ in self.calls]

    def get_group_name(self, gid):
        return f"群{gid}"


def make_cfg(tmp, **kw):
    cfg = sc_config.defaults()
    cfg.update({
        "db_path": os.path.join(tmp, "fq.db"),
        "image_dir": os.path.join(tmp, "img"),
        "log_file": os.path.join(tmp, "fq.log"),
        "targets": [{"kind": "group", "id": 111}],
        "staging_group": 999,
        "stage_first": False,
        "staging_only": False,
        "forward_mode": "plain",
        "forward": {"anon_style": "nickname", "image_caption": False,
                    "per_msg_delay_ms": 0, "single_as_card": True},
        "max_images_publish": 9,
        "image_send_delay_ms": 0,
        "delete_images_after_send": False,
        "dry_run": False,
        "score_threshold": 5,
        "max_per_source_per_day": 50,
        "max_publish_per_day": 50,
        "legal": {"accepted": True},
        "categories": {"搞笑": {"enabled": True, "weight": 1.0, "min_score": None}},
    })
    cfg.update(kw)
    return cfg


def seed(extra="", text="某地突发新闻，配图一张", img_dir=None):
    from PIL import Image
    os.makedirs(img_dir, exist_ok=True)
    p = os.path.join(img_dir, f"s{os.urandom(3).hex()}.png")
    Image.new("RGB", (16, 16), (10, 40, 60)).save(p)
    with S.db() as conn:
        cur = conn.execute(
            "INSERT INTO raw_messages (source_group,message_type,content_text,image_path,image_paths,"
            "video_urls,forward_nodes,source_msg_id,forward_summary,msg_hash,status,created_at) "
            "VALUES (222,'image',?,?,'[]','[]','[]',NULL,'',?,'new',datetime('now','localtime'))",
            (text, p, os.urandom(6).hex()))
        rid = cur.lastrowid
        conn.execute("UPDATE raw_messages SET image_path=?, image_paths=? WHERE id=?",
                     (p, json.dumps([p]), rid))
        cur = conn.execute(
            "INSERT INTO candidate_pool (raw_message_id,category,score,reason,roast,source_group,status,"
            "created_at,route,engine,token_saved,extra,defer_reason,staging_msg_ids,sensitive_kind,"
            "safety_role) VALUES (?,?,?,?,?,?,?,datetime('now','localtime'),'local','t',0,?,'','','','')",
            (rid, "见闻", 8, "测试", "好活", 222, "staged", extra))
        return int(cur.lastrowid)


def test_fact_quote_text():
    txt = S._fact_quote_text(FACT)
    assert "【AI 辟谣】不实" in txt and "证伪依据：时间地点与官方通报矛盾" in txt, txt
    assert "辅证链接：" in txt and "1. https://example.com/police/1" in txt \
        and "2. https://example.com/news/2" in txt, txt
    assert "（AI 判断，仅供参考）" in txt, txt
    # 真 → 【AI 判断】属实；找不到链接 → 明说未找到，不编造
    t2 = S._fact_quote_text({"verdict": "真", "basis": "官方原文", "source": "当地通报"})
    assert "【AI 判断】属实" in t2 and "辅证链接：未找到" in t2, t2
    t3 = S._fact_quote_text({"verdict": "存疑", "basis": "半真半假", "source": ""})
    assert "存疑" in t3 and "辅证链接：未找到" in t3, t3
    print("  ok 文案：AI 判断/辟谣 + 依据 + 辅证链接（找不到写未找到可验证链接）")


def test_quote_only_group_with_id_and_fact():
    with tempfile.TemporaryDirectory() as tmp:
        S._cfg = make_cfg(tmp)
        row = {"extra": json.dumps({"fact": FACT}, ensure_ascii=False)}
        S.OB = FakeOB()
        assert S._quote_fact_to_target(row, "group:111", "777") is True
        act, data = S.OB.calls[-1]
        assert act == "send_group_msg" and data["group_id"] == 111
        msg = data["message"]
        assert msg[0] == {"type": "reply", "data": {"id": "777"}}, msg
        assert "【AI 辟谣】不实" in msg[1]["data"]["text"]

        S.OB = FakeOB()
        assert S._quote_fact_to_target(row, "private:111", 777) is False, "私聊目标不追"
        assert S._quote_fact_to_target(row, "group:111", None) is False, "没消息号不追"
        assert S._quote_fact_to_target({"extra": ""}, "group:111", 777) is False, "没 fact 不追"
        assert S._quote_fact_to_target({"extra": '{"fact":{}}'}, "group:111", 777) is False
        assert S.OB.calls == [], S.OB.calls
        print("  ok 只在「群目标 + 有消息号 + 有 fact」时才追")


def test_release_quotes_posted_message():
    with tempfile.TemporaryDirectory() as tmp:
        S._cfg = make_cfg(tmp)
        S.init_db()
        cid = seed(extra=json.dumps({"fact": FACT}, ensure_ascii=False), img_dir=S._cfg["image_dir"])
        ob = FakeOB()
        S.OB = ob
        r = S.release_candidate(cid)
        assert r.get("ok"), r.get("error")
        grp = [(i, d) for i, (a, d) in enumerate(ob.calls) if a == "send_group_msg"]
        assert len(grp) >= 2, f"正文发完后还要追一条引用：{ob.acts()}"
        # 最后一条是引用第一条已发消息（回复段 id = 那条消息的 message_id）
        first_idx, first_data = grp[0]
        first_mid = str(1000 + first_idx + 1)
        last = grp[-1][1]
        assert last["group_id"] == 111
        assert last["message"][0] == {"type": "reply", "data": {"id": first_mid}}, last["message"][0]
        assert "【AI 辟谣】不实" in last["message"][1]["data"]["text"]
        print("  ok 放行到目标群后：引用刚发的史追查真假")


def test_no_fact_no_quote_and_no_id_no_quote():
    with tempfile.TemporaryDirectory() as tmp:
        S._cfg = make_cfg(tmp)
        S.init_db()
        cid = seed(extra="", img_dir=S._cfg["image_dir"])
        ob = FakeOB()
        S.OB = ob
        assert S.release_candidate(cid).get("ok")
        for _a, d in ob.calls:
            for seg in (d.get("message") or []):
                if isinstance(seg, dict):
                    assert seg.get("type") != "reply", "没有 fact 不该追引用"
        print("  ok 没有 fact：不追")

    with tempfile.TemporaryDirectory() as tmp:
        S._cfg = make_cfg(tmp)
        S.init_db()
        cid = seed(extra=json.dumps({"fact": FACT}, ensure_ascii=False), img_dir=S._cfg["image_dir"])
        ob = FakeOB(with_ids=False)
        S.OB = ob
        assert S.release_candidate(cid).get("ok")
        for _a, d in ob.calls:
            for seg in (d.get("message") or []):
                if isinstance(seg, dict):
                    assert seg.get("type") != "reply", "拿不到消息号就追不了"
        print("  ok 拿不到 message_id：不追，正文照发")


def main():
    test_fact_quote_text()
    test_quote_only_group_with_id_and_fact()
    test_release_quotes_posted_message()
    test_no_fact_no_quote_and_no_id_no_quote()
    print("全部通过")


if __name__ == "__main__":
    main()
