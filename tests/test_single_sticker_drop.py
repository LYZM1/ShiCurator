# -*- coding: utf-8 -*-
"""2026-12-19 晚修正：单条只有协议标记表情包的消息（含动画表情）不进判定流程。

用户现场：修仙交流群单发一张动画表情包，日志是「协议标记的表情包里 1 张是动图
→ 不当静态表情包丢，进动图判定流程」，随后被风格模型判成三次元动图、推审核群。
口径：整条只有表情包（无文字、无普通图、无合并记录）→ 静态/动图都 0 token 丢弃，
不下载落盘、不 OCR、不判分、不转审核群；图文混排/多图/合并记录里的动图照常判定。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image

import sc_bus
import sc_config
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
    cfg.setdefault("images", {})["drop_meme"] = True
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


def logs_tail(n=6000):
    return "\n".join(x["text"] for x in sc_bus.recent_logs(n))


def logs_mark():
    return len(sc_bus.recent_logs(100000))


def logs_since(mark):
    return "\n".join(x["text"] for x in sc_bus.recent_logs(100000)[mark:])


def test_single_anim_sticker_dropped():
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        real_anim, real_dl = S._seg_is_animated, S.download_images
        S._seg_is_animated = lambda seg: True
        S.download_images = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("单发表情包不该下载落盘/进流程"))
        try:
            S.process_source_event(evt(1, [{
                "type": "image",
                "data": {"file": "x.gif", "sub_type": 1, "summary": "[动画表情]"}}]))
        finally:
            S._seg_is_animated, S.download_images = real_anim, real_dl
        with S.db() as conn:
            n_raw = conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0]
            n_cand = conn.execute("SELECT count(*) FROM candidate_pool").fetchone()[0]
        assert n_raw == 0 and n_cand == 0, (n_raw, n_cand)
        lg = logs_tail()
        last = lg.strip().splitlines()[-1] if lg.strip() else ""
        assert "单发表情包" in last and "动图" in last and "不进判定流程" in last, last
        print("  ok 单发动画表情包：不下载落盘、不入库、不进判定/不转审核")


def test_single_static_sticker_dropped():
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        real_dl = S.download_images
        S.download_images = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("静态表情包不该下载落盘/进流程"))
        try:
            S.process_source_event(evt(2, [{
                "type": "image",
                "data": {"file": "a.jpg", "sub_type": 1, "summary": "[表情]"}}]))
        finally:
            S.download_images = real_dl
        with S.db() as conn:
            n_raw = conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0]
        assert n_raw == 0
        lg = logs_tail()
        last = lg.strip().splitlines()[-1] if lg.strip() else ""
        assert "单发表情包" in last and "不进判定流程" in last and "是动图" not in last, last
        print("  ok 单发静态表情包：同样 0 token 丢弃")


def test_sticker_with_text_still_processed():
    """带文字的表情包（图文混排）不该被这条规则吞掉，照常进流程。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        real_dl, real_anim = S.download_images, S._seg_is_animated
        S._seg_is_animated = lambda seg: True
        S.download_images = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("reached_download"))
        try:
            try:
                S.process_source_event(evt(3, [
                    {"type": "text", "data": {"text": "这个表情包笑死我了"}},
                    {"type": "image", "data": {"file": "x.gif", "sub_type": 1,
                                               "summary": "[动画表情]"}}]))
            except RuntimeError as exc:
                assert "reached_download" in str(exc), exc
            else:
                raise AssertionError("带文字的表情包应该继续走流程（并走到下载）")
        finally:
            S.download_images, S._seg_is_animated = real_dl, real_anim
        print("  ok 图文混排里的动图：照常进流程（不被当成单发表情包丢）")



def _mk_gif(path):
    frames = [Image.new("RGB", (64, 64), c)
              for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0))]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=80, loop=0, disposal=2)


def _mk_static(path):
    Image.new("RGB", (640, 320), (30, 120, 200)).save(path)


def test_unmarked_gif_fast_path():
    """协议端没带表情标记，但文件名/地址是 .gif → 不下载，直接 0 token 丢。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        real = S.download_images
        S.download_images = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("未带标记的单发 .gif 不该下载落盘"))
        try:
            mark = logs_mark()
            S.process_source_event(evt(11, [{"type": "image", "data": {
                "file": "abc.gif", "url": "https://multimedia.nt.qq.com.cn/download?x=1"}}]))
        finally:
            S.download_images = real
        with S.db() as conn:
            n_raw = conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0]
            n_cand = conn.execute("SELECT count(*) FROM candidate_pool").fetchone()[0]
        assert n_raw == 0 and n_cand == 0, (n_raw, n_cand)
        lg = logs_since(mark)
        assert "单发表情包" in lg and "协议端未带表情标记" in lg and "不进判定流程" in lg, lg[-400:]
        print("  ok 未带标记的单发 .gif：不下载、不入库、不进判定流程")


def test_unmarked_anim_downloaded_dropped():
    """字段里看不出动图、实测下载后是多帧动图 → 同样在入库前丢弃（0 token）。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        gif = os.path.join(tmp, "x.gif")
        _mk_gif(gif)
        real_dl = S.download_images
        S.download_images = lambda segs, budget: [gif]
        try:
            mark = logs_mark()
            S.process_source_event(evt(12, [{"type": "image", "data": {
                "file": "abc.bin", "url": "http://stub/pic"}}]))
        finally:
            S.download_images = real_dl
        with S.db() as conn:
            n_raw = conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0]
            n_cand = conn.execute("SELECT count(*) FROM candidate_pool").fetchone()[0]
        assert n_raw == 0 and n_cand == 0, (n_raw, n_cand)
        lg = logs_since(mark)
        assert "单发动态图表情包" in lg and "不进判定流程" in lg, lg[-500:]
        print("  ok 无标记纯动图（实测多帧）：下载后、入库前丢弃，不判分不转审")


def test_unmarked_static_not_dropped():
    """无标记的单张静态普通图（非方图）不该被误当成动态图表情包丢掉。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        png = os.path.join(tmp, "p.png")
        _mk_static(png)
        real_dl = S.download_images
        S.download_images = lambda segs, budget: [png]
        try:
            mark = logs_mark()
            S.process_source_event(evt(13, [{"type": "image", "data": {
                "file": "abc.bin", "url": "http://stub/pic"}}]))
        finally:
            S.download_images = real_dl
        with S.db() as conn:
            n_raw = conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0]
        assert n_raw == 1, n_raw
        lg = logs_since(mark)
        assert "单发动态图表情包" not in lg and "单发表情包" not in lg, lg[-400:]
        print("  ok 无标记静态普通图：照常入库进流程，不被误丢")


def test_unmarked_gif_with_text_not_dropped():
    """带文字的无标记动图不是「纯图消息」，照常进流程。"""
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        real_dl = S.download_images
        S.download_images = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("reached_download"))
        try:
            try:
                S.process_source_event(evt(14, [
                    {"type": "text", "data": {"text": "这个动图笑死我了"}},
                    {"type": "image", "data": {"file": "abc.bin", "url": "http://stub/pic"}}]))
            except RuntimeError as exc:
                assert "reached_download" in str(exc), exc
            else:
                raise AssertionError("带文字的无标记动图应该继续走流程（并走到下载）")
        finally:
            S.download_images = real_dl
        print("  ok 带文字的无标记动图：照常进流程")


def test_helpers():
    img = {"type": "image", "data": {"file": "x.bin"}}
    assert S._agg_image_only({"message": [img]}) is True
    assert S._agg_image_only({"message": [{"type": "reply", "data": {"id": 1}}, img,
                                          {"type": "face", "data": {"id": 2}}]}) is True
    assert S._agg_image_only({"message": [img, {"type": "text", "data": {"text": "hi"}}]}) is False
    assert S._agg_image_only({"message": [{"type": "text", "data": {"text": "  "}}, img]}) is True
    assert S._agg_image_only({"message": [{"type": "at", "data": {"qq": "1"}}, img]}) is False
    assert S._agg_image_only({"message": [{"type": "forward", "data": {"id": "x"}}, img]}) is False
    assert S._agg_image_only({"message": []}) is False
    assert S._seg_looks_anim({"type": "image", "data": {"file": "a.GIF?x=1"}}) is True
    assert S._seg_looks_anim({"type": "image", "data": {"file_name": "b.gif"}}) is True
    assert S._seg_looks_anim({"type": "image", "data": {"summary": "[动画表情]"}}) is True
    assert S._seg_looks_anim({"type": "image", "data": {"file": "a.png", "summary": "图片"}}) is False
    print("  ok _agg_image_only / _seg_looks_anim 口径")


def test_normal_image_square_sticker_dropped():
    """协议端标成普通图（sub_type=0）的小方图 + 短文字，仍按尺寸判据当表情包丢。

    2026-12-20 现场：300×300 的初音表情包被协议端挂成普通图（sub_type=0），
    以前只要协议给了图片元数据就跳过尺寸判据 → 进流程、过角色识别/梗图检索/云端，
    候选池里多出一条「初音未来」低质记录。协议标记只能证明是表情包，不能证明不是。
    """
    with tempfile.TemporaryDirectory() as tmp:
        setup(tmp)
        jpg = os.path.join(tmp, "miku.jpg")
        Image.new("RGB", (300, 300), (120, 200, 220)).save(jpg)
        real_dl = S.download_images
        S.download_images = lambda segs, budget: [jpg]
        try:
            mark = logs_mark()
            S.process_source_event(evt(15, [
                {"type": "image", "data": {"file": "miku.jpg", "url": "http://stub/m",
                                           "sub_type": 0, "summary": "[图片]"}},
                {"type": "text", "data": {"text": "那红sc很多了"}},
                {"type": "text", "data": {"text": "[表情]"}}]))
        finally:
            S.download_images = real_dl
        with S.db() as conn:
            n_raw = conn.execute("SELECT count(*) FROM raw_messages").fetchone()[0]
            n_cand = conn.execute("SELECT count(*) FROM candidate_pool").fetchone()[0]
        assert n_raw == 0 and n_cand == 0, (n_raw, n_cand)
        lg = logs_since(mark)
        assert "表情包（尺寸判据" in lg and "300x300" in lg and "0 token 丢弃" in lg, lg[-500:]
        print("  ok sub_type=0 小方图表情包 + 短文字：尺寸判据兜底，0 token 丢弃")


def main():
    test_single_anim_sticker_dropped()
    test_single_static_sticker_dropped()
    test_sticker_with_text_still_processed()
    test_helpers()
    test_unmarked_gif_fast_path()
    test_unmarked_anim_downloaded_dropped()
    test_unmarked_static_not_dropped()
    test_unmarked_gif_with_text_not_dropped()
    test_normal_image_square_sticker_dropped()
    print("全部通过")


if __name__ == "__main__":
    main()
