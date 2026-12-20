# -*- coding: utf-8 -*-
"""2026-12-20 合并聊天记录多节点只判第一张图 / 游戏聊天截图被当游戏界面压 3 分。

覆盖：
  [1] 小图过滤改为面积/短边口径：455×84 横向文字条保留；90×90 图标、320×18 细条丢弃
  [2] compress_forward 对「只有图片的节点」写 [图片] 占位，合并记录不再只剩最后一句配文
  [3] 提示词口径：合并记录/多图按整条判（别只按第一张图）；游戏界面封顶只看
      画面主体是不是游戏UI，聊天记录/帖子/文字等非游戏UI画面不封顶
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sc_config
import shicurator as S


def test_small_image_rule():
    assert not S._image_too_small(455, 84), "455×84 文字条不该丢"
    assert not S._image_too_small(420, 62)
    assert not S._image_too_small(128, 128)
    # 363×38 是一行字条（面积 1.3 万、短边 38）：宁可多留一张，也不丢合并记录里的内容
    assert not S._image_too_small(363, 38)
    for w, h in ((90, 90), (70, 59), (42, 44), (320, 18), (20, 500), (160, 160)):
        if (w, h) == (160, 160):
            assert not S._image_too_small(w, h)
            continue
        assert S._image_too_small(w, h), (w, h)
    print("  ok 小图过滤：455×84 文字条保留；图标/细条仍丢弃")


def test_forward_placeholders():
    old_cfg, old_ob = S._cfg, S.OB
    S._cfg = sc_config.normalize(sc_config.defaults())
    payload = {"messages": [
        {"sender": {"nickname": "群友A", "user_id": 1},
         "message": [{"type": "image", "data": {"summary": "[图片]", "url": "http://x/1.jpg"}}]},
        {"sender": {"nickname": "群友A", "user_id": 1},
         "message": [{"type": "image", "data": {"summary": "[图片]", "url": "http://x/2.jpg"}}]},
        {"sender": {"nickname": "群友A", "user_id": 1},
         "message": [{"type": "text", "data": {"text": "这就是魔兽世界，全世界最尊重大龄群体的游戏"}}]},
    ]}

    class FakeOB:
        def call(self, act, data, timeout=30):
            assert act == "get_forward_msg", act
            return payload

    S.OB = FakeOB()
    try:
        txt, imgs, _vids, nodes = S.compress_forward({"type": "forward", "data": {"id": "f1"}})
        assert len(imgs) == 2 and len(nodes) == 3, (len(imgs), len(nodes))
        assert "群友1：[图片]×2" in txt, txt
        assert "这就是魔兽世界" in txt, txt
        assert txt.count("[图片]") == 1 and "×2" in txt, txt
    finally:
        S._cfg, S.OB = old_cfg, old_ob
    print("  ok 合并记录图片节点保留 [图片] 占位，文本顺序不丢")


def test_prompt_rules():
    assert "合并聊天记录" in S.DEFAULT_IMAGE_BLOCK and "别只按第一张图" in S.DEFAULT_IMAGE_BLOCK
    for blk in (S.CATEGORY_RULES["二次元图"], S.DEFAULT_BEAUTY_BLOCK):
        assert "不封顶" in blk and "不是游戏UI本身" in blk and "聊天记录" in blk, blk
    print("  ok 提示词口径：合并记录整条判 + 游戏聊天截图不算游戏界面")


def main():
    test_small_image_rule()
    test_forward_placeholders()
    test_prompt_rules()
    print("全部通过")


if __name__ == "__main__":
    main()
