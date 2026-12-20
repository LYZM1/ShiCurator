# -*- coding: utf-8 -*-
"""第 4 / 13 条：图文去重按分类分口径 + 纯文字按文字去重 + 按目标群交叉去重。
严格分类（二次元图）保持「图片+文字都像才去重」；其他分类图片或文字任一相似即去重。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PIL import Image, ImageDraw

import shicurator as S


def mk_img(path, mode):
    im = Image.new("RGB", (64, 64), "white")
    dr = ImageDraw.Draw(im)
    if mode == 1:
        dr.rectangle([0, 0, 31, 63], fill="black")
    elif mode == 2:
        for y in range(0, 64, 8):
            dr.rectangle([0, y, 63, y + 3], fill="black")
    else:
        dr.ellipse([8, 8, 56, 56], fill="black")
    im.save(path)


def main():
    old = S._cfg
    import sc_config
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log"),
                    "dedupe_store_enabled": True, "dedupe_store_days": 7,
                    "dedupe_store_text_min": 20, "dedupe_target": True,
                    "dedupe_fuzzy": True})
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()
        p1, p2 = os.path.join(tmp, "a.png"), os.path.join(tmp, "b.png")
        mk_img(p1, 1); mk_img(p2, 2)
        h1, h2 = S.dhash(p1), S.dhash(p2)
        assert S.hamming(h1, h2) > 5, (h1, h2)
        A, B = "group:111", "group:222"
        long_txt = "这是一段足够长的纯文字消息，用来看按文字去重是不是正常工作，一二三四五六七八九十。"

        with S.db() as conn:
            # 1) 图文（严格分类 二次元图）：发到 A 的图（带同段文字）→ A 命中；B 不命中（交叉群）
            S.dedupe_store_add(conn, long_txt, [p1], [long_txt], target=A, category="二次元图")
            assert S.dedupe_store_hit(conn, long_txt, [p1], [long_txt], target=A, category="二次元图")
            assert not S.dedupe_store_hit(conn, long_txt, [p1], [long_txt], target=B, category="二次元图")
            # 2) 严格分类：图不同但文字一模一样 → 不去重（保护二次元同图换台词/不同图同配文）
            assert not S.dedupe_store_hit(conn, long_txt, [p2], [long_txt], target=A, category="二次元图")
            # 2b) 非严格分类（历史也是见闻）：图不同但文字相似 → 去重（宽松包含）
            C = "group:333"
            S.dedupe_store_add(conn, long_txt, [p1], [long_txt], target=C, category="见闻")
            assert S.dedupe_store_hit(conn, long_txt, [p2], [long_txt], target=C, category="搞笑")
            assert not S.dedupe_store_hit(conn, long_txt, [p2], [long_txt], target=C, category="二次元图"), \
                "严格分类（新条目二次元图）仍要求图片也相似"
            # 3) 纯文字：按文字去重（按目标）
            S.dedupe_store_add(conn, long_txt, [], [], target=A)
            assert S.dedupe_store_hit(conn, long_txt, [], [], target=A)
            assert not S.dedupe_store_hit(conn, long_txt, [], [], target=B)
            # 4) target_has_dup：严格分类有图只看图；纯文字才看文字
            conn.execute("INSERT OR REPLACE INTO target_index (hash,target,kind,preview,msg_id,dhash,created_at,category,body_text) "
                         "VALUES (?,?,?,?,?,?,datetime('now','localtime'),?,?)",
                         ("h_text", A, "sent", long_txt[:60], 1, h1, "二次元图", long_txt))
            assert S.target_has_dup(conn, long_txt, p1, A, h1, category="二次元图") is True
            assert S.target_has_dup(conn, long_txt, p2, A, h2, category="二次元图") is False, "严格分类图不同即使文字相同也不该算重复"
            assert S.target_has_dup(conn, long_txt, p1, B, h1, category="二次元图") is False, "按目标群分开判"
            assert S.target_has_dup(conn, long_txt, "", A, category="见闻") is True, "纯文字仍按文字相似度去重"
        print("全部通过")
    S._cfg = old


if __name__ == "__main__":
    main()
