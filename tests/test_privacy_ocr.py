# -*- coding: utf-8 -*-
"""2026-12-20 #1440：图内 OCR / 资料卡里的号码与昵称脱敏 + 露出个人信息的图转隔离。

现场：QQ 资料卡截图（昵称 Elster / QQ:3485009454 / ID:rimkafu512）被云端判「离谱 6 分」
发进目标群——图内号码没法抹，只能整条拦在自动投放前；OCR 文本/关键词/战报也不能原样外带。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image

import sc_bus
import sc_config
import sc_ocr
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
        "review_group": 0,
    })
    cfg.setdefault("privacy", {})
    cfg["privacy"].update({"anonymize_sender": True, "strip_qq_number": True})
    cfg.setdefault("images", {})["drop_meme"] = True
    cfg.setdefault("sensitive", {})["staging_channel"] = "none"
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


def test_scan_and_scrub():
    keep = S._cfg
    cfg = sc_config.defaults()
    cfg["privacy"] = {"anonymize_sender": True, "strip_qq_number": True}
    S._cfg = cfg
    try:
        card = ("观测者-澜 昵称：Elster QQ:3485009454（ID:rimkafu512) 已确认死亡 "
                "他的QQ空间 加好友 发消息")
        r = S.pii_scan(card)
        assert r["hit"] and r["card"] and "QQ资料卡" in r["kinds"], r
        out = S.scrub_pii(card, 0, "")
        for bad in ("观测者-澜", "Elster", "3485009454", "rimkafu512"):
            assert bad not in out, (bad, out)
        assert "已确认死亡" in out and "加好友" in out, out
        # 带前缀的 QQ 号（含「QQ号：」写法，#1441）
        r2 = S.pii_scan("违规详情 QQ号：2366411420 涉嫌传播色情")
        assert r2["hit"] and "QQ号" in r2["kinds"], r2
        assert "2366411420" not in S.scrub_pii("违规详情 QQ号：2366411420", 0, "")
        # 手机号 / 身份证 / 微信号 / 资料卡 ID
        assert S.pii_scan("联系方式 13800138000")["hit"]
        assert S.pii_scan("身份证 440301199001011234")["hit"]
        assert S.pii_scan("微信号：abc_12345")["hit"]
        assert S.pii_scan("资料卡 昵称：小鱼 ID:fish_2026 QQ空间")["hit"]
        # 没号码的普通图不误报
        assert not S.pii_scan("已确认死亡 52岁 神椿市 初音未来 理芽")["hit"]
        # 5 位以下、年份不误伤
        keep_txt = "我走了12345步，2026年再说"
        assert S.scrub_pii(keep_txt, 0, "") == keep_txt
        # 关掉开关 → 不脱敏、不拦
        cfg["privacy"]["strip_qq_number"] = False
        assert S.scrub_pii(card, 0, "") == card
    finally:
        S._cfg = keep
    print("  ok pii_scan / scrub_pii：资料卡/QQ号/手机号/身份证/微信号都认得出并抹掉")


def test_pii_image_quarantined():
    """图里露出 QQ 资料卡 → 不进判分/云端，直接落隔离区且 OCR 文本已脱敏。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        img = os.path.join(tmp, "card.jpg")
        Image.new("RGB", (600, 480), (20, 30, 40)).save(img)
        card = ("观测者-澜 昵称：Elster QQ:3485009454（ID:rimkafu512) 已确认死亡 "
                "男丨52岁 神椿市 初音未来 理芽 他的QQ空间 加好友")
        real_dl, real_recon = S.download_images, sc_ocr.recon_many
        S.download_images = lambda segs, budget: [img]
        sc_ocr.recon_many = lambda paths, cfg=None, safety_all=False: {
            "ok": True, "text": card, "text_all": card,
            "keywords": ["观测者-澜", "昵称：Elster", "Kaf", "QQ:3485009454"],
            "hash": "pii-test-hash", "chars": len(card)}
        try:
            S.process_source_event(evt(1, [
                {"type": "image", "data": {"file": "card.jpg", "url": "http://stub/card"}},
                {"type": "text", "data": {"text": "已确认死亡 我可以把我号借你反正我现在也玩不了"}}]))
        finally:
            S.download_images, sc_ocr.recon_many = real_dl, real_recon
        with S.db() as conn:
            r = conn.execute("SELECT * FROM candidate_pool ORDER BY id DESC LIMIT 1").fetchone()
            raw = conn.execute("SELECT status FROM raw_messages ORDER BY id DESC LIMIT 1").fetchone()
        assert r is not None, "应该落一条隔离候选"
        assert r["status"] == "quarantined" and r["category"] == "隐私", dict(r)
        assert int(r["score"]) == 0 and r["engine"] == "privacy", dict(r)
        assert raw and raw["status"] == "quarantined", raw
        assert "3485009454" not in (r["reason"] or ""), r["reason"]
        txt = (r["ocr_text"] or "") + "|" + (r["keywords"] or "")
        for bad in ("3485009454", "rimkafu512", "Elster", "观测者-澜"):
            assert bad not in txt, (bad, txt)
        assert "已确认死亡" in (r["ocr_text"] or "")
        # 不该走到云端/判分
        assert not (r["route"] or "").startswith("cloud"), r["route"]
        print("  ok 图内 QQ 资料卡：整条转隔离（0 token 不上云），落库 OCR/关键词已脱敏")


def main():
    test_scan_and_scrub()
    test_pii_image_quarantined()
    print("全部通过")


if __name__ == "__main__":
    main()
