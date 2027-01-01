# -*- coding: utf-8 -*-
"""回归：集中搬运整包转审后，成员消息必须留「墓碑」，补采不得重判（2027-01-02）。

现象（用户实测 #2874）：
  00:19 13 条连发命中集中搬运闸 → 整包转审核群（#2874，不调云端）；
  00:22 补采把没登记的 12 条成员当「漏采消息」重新喂进判定流程，
        逐条跑本地 VLM + 云端定稿（#2875~#2879），整包转人工白转。

根因：
  整包留痕只落第 1 条消息的 raw_messages（source_msg_id = 第 1 条的协议端 id），
  其余成员既不在 raw_messages、也不在 seen_messages → 补采的
  _source_ids 判「没处理过」→ 重新进流程。

修复：
  1) sc_aggregate 闸 A 触发时把成员 message_id 带在 flood.member_ids；
  2) _handle_flood_bundle 留痕时逐条落 flood_member 墓碑行（查重防重复插入），
     补采靠 source_msg_id 即可跳过，不再重判。
覆盖：
  1. 闸 A 触发时 member_ids 覆盖整包全部成员；
  2. _handle_flood_bundle 落墓碑行，_source_ids 全覆盖（补采口径）；
  3. 候选池仍只有整包 1 条（成员不产生候选）；
  4. 同一批成员重复留痕不翻倍（查重生效）。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_aggregate as A
import sc_config
import shicurator as S

OK = 0


def ok(msg):
    global OK
    OK += 1
    print(f"    ✓ {msg}")


CFG = {"aggregate": {
    "enabled": True, "gap_done": 8, "image_wait_gap": 25, "join_gap": 90,
    "max_window": 180, "max_parts": 12, "max_images": 4, "split_complete": True,
    "split_text_chars": 12, "split_similar_max": 0.55, "same_sender_only": True,
    "context_enabled": False, "context_max_msgs": 0, "context_chars": 0,
    "persist": False,
    "flood_enabled": True, "flood_min_parts": 10, "flood_distinct_max": 3,
    "flood_cooldown_min": 10,
    "same_enabled": True, "same_min_parts": 6, "same_sim_hi": 0.75,
    "same_sim_lo": 0.45, "bisect_max_calls": 4,
}}

TXTS = [
    "楼下便利店关东煮居然卖到凌晨三点还有人排队",
    "同事把打印机拆了装回去多出两个螺丝也不肯说",
    "小区门口的流浪猫今天叼了一只拖鞋回来蹲着",
    "外卖小哥说电梯坏了让我从十八楼走下去取餐",
    "地铁上一位大爷用蓝牙音箱放了一整路评书",
    "超市促销员硬塞给我三张抽奖券结果全是谢谢参与",
    "隔壁装修从早上八点开始钻墙一直钻到午饭",
    "昨天买的西瓜切开一看里面白得跟萝卜一样",
    "公交司机为了躲一只麻雀猛打方向盘全车尖叫",
    "朋友说帮我带了特产打开一看是两包泡面",
    "快递柜显示已签收可我连柜门都没摸过一下",
]


def mk(uid, text="", mid=None):
    # 带一张图：纯文字不聚合开窗（feed 只对带图消息开窗），真实连发必有图
    return {"post_type": "message", "message_type": "group", "group_id": 111,
            "user_id": uid, "message_id": mid,
            "sender": {"nickname": f"u{uid}"},
            "message": [{"type": "text", "data": {"text": text}},
                        {"type": "image", "data": {"url": f"http://x/{mid}.jpg"}}]}


def case_member_ids():
    print("\n[1] 闸 A 触发时 flood.member_ids 覆盖整包全部成员")
    agg = A.Aggregator(lambda: CFG)
    mids = list(range(4001, 4012))
    outs = []
    for i, t in enumerate(TXTS):
        outs += agg.feed(mk(1001, t, mid=mids[i]))
    outs += agg.flush_all()
    assert len(outs) == 1, f"应触发 flood 合成 1 个事件：{len(outs)}"
    ev = outs[0]
    fl = (ev.get("_agg") or {}).get("flood") or {}
    assert fl.get("parts") == 11 and fl.get("distinct") == 11, fl
    got = [int(x) for x in (fl.get("member_ids") or [])]
    assert sorted(got) == sorted(mids), f"member_ids 应覆盖全部 11 条：{got}"
    ok("member_ids 与整包成员一一对应（补采墓碑的依据）")
    return ev, fl


class FakeOB:
    def __init__(self):
        self.calls = []

    def call(self, act, data, timeout=10):
        self.calls.append((act, data))
        return {"message_id": 9000 + len(self.calls)}

    def get_group_name(self, gid):
        return f"群{gid}"


def case_tombstone(tmp, ev, fl):
    print("\n[2] _handle_flood_bundle 落墓碑行，补采 _source_ids 全覆盖")
    cfg = sc_config.defaults()
    cfg.update({
        "db_path": os.path.join(tmp, "t.db"),
        "image_dir": os.path.join(tmp, "img"),
        "log_file": os.path.join(tmp, "t.log"),
        "source_groups": [111],
        "review_group": 888,
        "image_send_delay_ms": 0,
        "max_images_publish": 9,
        "legal": {"accepted": True},
        "sensitive": dict(cfg.get("sensitive") or {}),
    })
    cfg["sensitive"].update({"self_qq": 777, "staging_channel": "both"})
    S._cfg = cfg
    S.init_db()
    ob = FakeOB()
    S.OB = ob
    try:
        S._handle_flood_bundle(ev, ev.get("_agg") or {}, 111, "测试群", 1001,
                               "搬运号", "", [], [], 0)
    finally:
        S.OB = None
    with S.db() as conn:
        tombs = conn.execute(
            "SELECT source_msg_id, status FROM raw_messages WHERE status='flood_member'"
        ).fetchall()
        bundle = conn.execute(
            "SELECT source_msg_id, status FROM raw_messages WHERE status='flood_review'"
        ).fetchall()
        cands = conn.execute(
            "SELECT id, category, status FROM candidate_pool").fetchall()
    got = sorted(int(r["source_msg_id"]) for r in tombs)
    # 第 1 条成员的 id 就是整包本体行的 source_msg_id（base=第 1 条），已由
    # flood_review 行覆盖；墓碑只补其余成员。
    want = sorted(int(x) for x in fl["member_ids"])
    head = int(ev.get("message_id") or 0)
    expect_tomb = [m for m in want if m != head]
    assert got == expect_tomb, f"墓碑应覆盖其余成员：{got} vs {expect_tomb}"
    assert all(r["status"] == "flood_member" for r in tombs)
    ok(f"墓碑行 {len(got)} 条全部带协议端消息 id（status=flood_member）")
    assert bundle and int(bundle[0]["source_msg_id"]) == int(ev.get("message_id") or 0)
    ok("整包本体行照旧（flood_review，第 1 条消息 id）")
    assert len(cands) == 1 and cands[0]["category"] == "集中搬运" \
        and cands[0]["status"] == "quarantined", [dict(c) for c in cands]
    ok("候选池仍只有整包 1 条（成员不产生候选、不进判定）")
    known = S._source_ids(111)
    missing = [m for m in want if m not in known]
    assert not missing, f"补采 _source_ids 应全覆盖成员：缺 {missing}"
    ok("补采口径 _source_ids 全覆盖 → 这批消息不会再被当漏采重判")

    print("\n[3] 同一批成员重复留痕不翻倍")
    S.OB = ob
    try:
        S._handle_flood_bundle(ev, ev.get("_agg") or {}, 111, "测试群", 1001,
                               "搬运号", "", [], [], 0)
    finally:
        S.OB = None
    # 第二次调用时整包本体行会撞 msg_hash UNIQUE（既有行为，外层 try 兜住只记日志），
    # 关键是墓碑行不会被重复插入。
    with S.db() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM raw_messages WHERE status='flood_member'"
        ).fetchone()["n"]
    assert n == len(expect_tomb), f"查重应生效，墓碑仍 {len(expect_tomb)} 条，实际 {n}"
    ok("重复留痕被查重拦下（INSERT 前先 SELECT）")


def main():
    ev, fl = case_member_ids()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        keep = S._cfg
        try:
            case_tombstone(tmp, ev, fl)
        finally:
            S._cfg = keep
    print(f"\n全部通过（{OK} 项）")


if __name__ == "__main__":
    main()
