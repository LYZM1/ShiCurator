# -*- coding: utf-8 -*-
"""「消息进没进来」这条链路上，以前会无声消失的几种情况。

用户反馈（2026-11-29）：「我在 607551762 源群发的消息老是有漏读的，不会被筛选，
日志里也没相关信息，啥情况，其他源群会不会也有。」

查下来不是一处，是几个分支各自 `return` 一句话都不留：
  1. json 段（bilibili/商品/新闻分享卡片）谁都读不到 → 正文空、图也没有 → 空消息；
  2. 真的有图片段、但 URL 过期/要鉴权，下载失败 → 同样变成空消息；
  3. 「[表情]」这种占位文本被长度门槛先拦掉，报的还是「纯文字太短」；
  4. 同一条消息里两张一样的图，第一张入库、第二张和自己撞上 → 整条丢；
  5. 同一个 message_id 又来一遍，去重静默返回。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_bus
import sc_config
from PIL import Image

import shicurator as S

GID = 607551762


class FakeOB:
    alive = True

    def call(self, act, data, timeout=30):
        return {}

    def get_group_name(self, gid):
        return "测试群"


def setup(tmp):
    cfg = sc_config.defaults()
    cfg.update({
        "db_path": os.path.join(tmp, "d.db"),
        "image_dir": os.path.join(tmp, "img"),
        "log_file": os.path.join(tmp, "d.log"),
        "legal": {"accepted": True},
        "source_groups": [GID],
        "staging_group": 7000,
        "targets": [{"kind": "group", "id": 8000}],
    })
    os.makedirs(cfg["image_dir"], exist_ok=True)
    S._cfg = cfg
    S.init_db()
    S.OB = FakeOB()
    S._seen_event_ids.clear()
    return cfg


def evt(mid=1, segs=None, user=11):
    return {"post_type": "message", "message_type": "group", "group_id": GID,
            "user_id": user, "message_id": mid,
            "message": segs or [], "sender": {"user_id": user, "nickname": "老王"}}


def drops_of(reason):
    """本次进程里各群该原因的丢弃总数。"""
    return sum(int((v or {}).get(reason) or 0) for v in sc_bus.drops().values())


def logs_tail(n=4000):
    return "\n".join(x["text"] for x in sc_bus.recent_logs(n))


def test_card_segment_has_text():
    """分享卡片不再是空消息：标题要能读出来。"""
    import json
    card = {"type": "json", "data": {"data": json.dumps({
        "app": "com.tencent.miniapp_01",
        "prompt": "[分享] 猫和老鼠",
        "meta": {"detail_1": {"title": "猫和老鼠", "desc": "经典动画"},
                 "news": {"title": "旧版字段"}},
    }, ensure_ascii=False)}}
    assert S.seg_text([card]) == "猫和老鼠（经典动画）", S.seg_text([card])


def test_card_goes_into_pipeline():
    """卡片消息要落库、进打分，而不是被当成空消息丢掉。"""
    import json
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        card = {"type": "json", "data": {"data": json.dumps(
            {"prompt": "[分享] 猫和老鼠 第一集 经典动画合集"}, ensure_ascii=False)}}
        S.process_source_event(evt(1, [card]))
        with S.db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT content_text, status FROM raw_messages")]
        assert rows, "卡片消息应该落库"
        assert "猫和老鼠" in rows[0]["content_text"], rows


def test_pure_face_is_reported():
    """纯表情：不搬是对的，但要在日志和计数里留下「为什么」。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        before = drops_of("只有占位文字")
        S.process_source_event(evt(1, [{"type": "face", "data": {"id": "1"}}]))
        assert drops_of("只有占位文字") == before + 1, sc_bus.drops()
        assert "只有占位文字" in logs_tail(), logs_tail()


def test_short_text_is_reported():
    """短文字被老门槛拦掉时，日志要说明是哪条门槛。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        before = drops_of("纯文字太短")
        S.process_source_event(evt(1, [{"type": "text", "data": {"text": "笑死"}}]))
        assert drops_of("纯文字太短") == before + 1, sc_bus.drops()
        assert "纯文字只有 2 字" in logs_tail(), logs_tail()


def test_image_download_failure_is_loud():
    """有图片段、但图没下来：这是真问题，每次都要喊，不能静默。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        before = drops_of("图片没下载下来")
        S.process_source_event(evt(1, [{"type": "image", "data": {
            "file": "x.jpg", "url": "http://127.0.0.1:1/none.jpg"}}]))
        assert drops_of("图片没下载下来") == before + 1, sc_bus.drops()
        assert "图片没下载下来" in logs_tail(), logs_tail()


def test_same_image_twice_in_one_message():
    """同一条消息里挂了两张一样的图：第一张入库、第二张不能把整条打死。"""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = setup(tmp)
        p = os.path.join(cfg["image_dir"], "same.png")
        # 用非方图：方图 + 无正文会被「表情包」判据先丢掉，测不到图片去重这一层
        Image.new("RGB", (640, 320), (30, 120, 200)).save(p)
        real = S.download_images
        S.download_images = lambda segs, budget: [p, p]
        try:
            before = drops_of("图片近似重复")
            S.process_source_event(evt(1, [
                {"type": "image", "data": {"file": "a.jpg"}},
                {"type": "image", "data": {"file": "b.jpg"}}]))
            assert drops_of("图片近似重复") == before, "不该被自己撞掉"
            with S.db() as conn:
                n = conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0]
            assert n == 1, "这条应该照常入库"
            assert "同一条消息里有重复图" in logs_tail(), logs_tail()
        finally:
            S.download_images = real


def test_duplicate_event_is_reported():
    """同一个 message_id 又来一遍：去重之外还要留一行，别让人以为消息蒸发了。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        e = evt(99)
        assert S._event_known(e) is False
        before = drops_of("同一条消息收到两次")
        assert S._event_known(e) is True
        assert drops_of("同一条消息收到两次") == before + 1, sc_bus.drops()
        assert "同一条消息收到两次" in logs_tail(), logs_tail()


def test_own_message_is_reported():
    """自己发的消息（self_id == user_id）也要留一句，不无声 return。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        e = evt(5, [{"type": "text", "data": {"text": "这是一条测试文本，够长了吧"}}])
        e["self_id"] = 11
        before = drops_of("自己发的消息")
        S.process_source_event(e)
        assert drops_of("自己发的消息") == before + 1, sc_bus.drops()
        assert "自己发的消息" in logs_tail(), logs_tail()


def test_target_only_group_is_reported():
    """只投放不采集的目标群来了消息：要给「目标群不采集」的反馈。"""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = setup(tmp)
        cfg["targets"] = [{"kind": "group", "id": 8000}]
        cfg["target_groups"] = [8000]
        S._cfg = cfg
        e = {"post_type": "message", "message_type": "group", "group_id": 8000,
             "user_id": 22, "message_id": 6,
             "message": [{"type": "text", "data": {"text": "目标群里的普通聊天"}}],
             "sender": {"user_id": 22, "nickname": "路人"}}
        before = drops_of("目标群不采集")
        S.process_source_event(e)
        assert drops_of("目标群不采集") == before + 1, sc_bus.drops()
        assert "目标群不采集" in logs_tail(), logs_tail()


def test_non_source_group_is_reported():
    """不在源群清单里的群：要留「非源群消息」的丢弃记录。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        e = evt(7, [{"type": "text", "data": {"text": "一条来自陌生群的消息"}}])
        e["group_id"] = 123456
        before = drops_of("非源群消息")
        S.process_source_event(e)
        assert drops_of("非源群消息") == before + 1, sc_bus.drops()
        assert "非源群消息" in logs_tail(), logs_tail()


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"全部通过（{len(tests)} 组）")


if __name__ == "__main__":
    main()
