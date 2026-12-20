# -*- coding: utf-8 -*-
"""2026-12-20 分类去重口径：
- 严格分类（默认二次元图）保持老口径：图片相似且文字相似才去重（护漫画分镜换台词）
- 其他分类：图片相似 或 文字相似（宽松包含）任一命中即去重
- 去重仓/目标索引记录分类；历史是二次元图时同样严格；历史分类未知按非严格
- 长截图嵌套同一段文字（包含度 ≥0.7）算文字相似；短配文不参与
"""
import json
import os
import random
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PIL import Image, ImageDraw

import sc_config
import shicurator as S


def mk_img(path, seed, size=(160, 160)):
    rnd = random.Random(seed)
    im = Image.new("RGB", size, "white")
    dr = ImageDraw.Draw(im)
    for _ in range(12):
        x0, y0 = rnd.randrange(size[0]), rnd.randrange(size[1])
        x1, y1 = rnd.randrange(x0, size[0]), rnd.randrange(y0, size[1])
        col = tuple(rnd.randrange(256) for _ in range(3))
        dr.rectangle([x0, y0, x1, y1], fill=col)
    im.save(path, quality=92)


def main():
    old = S._cfg
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"),
                    "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log"),
                    "dedupe_target": True, "dedupe_fuzzy": True,
                    "dedupe_fuzzy_scan": 3000, "dedupe_store_enabled": True,
                    "dedupe_store_days": 30})
        assert cfg["dedupe_strict_categories"] == ["二次元图"], cfg.get("dedupe_strict_categories")
        assert cfg["dedupe_any_text_min"] == 20
        assert cfg["vision"]["vl_when_short_text"] is True
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()
        try:
            # 三张图：A 与 A2 近似（同图重压缩）；B 完全无关
            pa, pa2, pb = (os.path.join(tmp, x) for x in ("a.png", "a2.jpg", "b.png"))
            mk_img(pa, 101)
            Image.open(pa).save(pa2, quality=85)
            mk_img(pb, 202)
            fa = S.image_fingerprints(pa)
            fa2 = S.image_fingerprints(pa2)
            assert S._img_fp_similar(fa2, fa["md5"], fa["dh16"], json.dumps(fa["dh16s"]), fa["dh8"])

            base_ocr = ("30年前想象中的2026年：AI会攻克癌症，人类能活到200岁。现实中的2026年："
                        "内裤解开的物理引擎完美实现了") * 2
            long_ocr = base_ocr + " 下面是另一条帖子的评论区：李晴川 梁化祥 沙二涵 陆焰之瞳 吃饭的时候爸爸说吞噬一切吧"
            short1 = "哈哈哈哈这也太离谱了"
            short2 = "笑死我了真的假的啊"

            # ---------- _text_similar_loose ----------
            assert S._text_similar_loose(base_ocr, long_ocr, 20), "长截图嵌同一段推文应算文字相似（包含度≥0.7）"
            assert not S._text_similar_loose(short1, short2, 20), "短配文不参与相似"
            assert not S._text_similar_loose(base_ocr, "今天天气不错我们去公园散步买杯奶茶吧", 20)

            with S.db() as conn:
                # ---------- target_has_dup ----------
                S.index_one(conn, "", pa, 1, "sent", "group:1", ocr_text=base_ocr, category="二次元图")
                # 1) 新条目同样是二次元图：同图不同字 → 不去重（严格 AND）
                assert not S.target_has_dup(conn, "", pa2, "group:1", ocr=long_ocr, category="二次元图")
                # 2) 历史条目是二次元图：即便新条目误判成搞笑，也按严格口径保护换台词变体
                assert not S.target_has_dup(conn, "", pa2, "group:1", ocr=long_ocr, category="搞笑")
                # 2b) 同图同字：严格口径下照样命中
                assert S.target_has_dup(conn, "", pa2, "group:1", ocr=base_ocr, category="二次元图")
                # 3) 历史是见闻（非严格）→ 同图不同字（新搞笑）图片相似即去重；新二次元图则仍严格
                S.index_one(conn, "", pa, 2, "sent", "group:6", ocr_text=base_ocr, category="见闻")
                assert S.target_has_dup(conn, "", pa2, "group:6", ocr=long_ocr, category="搞笑")
                assert not S.target_has_dup(conn, "", pa2, "group:6", ocr=long_ocr, category="二次元图")
                # 4) 不同图同字：新二次元图不去重（严格 AND）；新搞笑则文字相似去重
                S.index_one(conn, "", pb, 7, "sent", "group:7", ocr_text=long_ocr, category="见闻")
                assert not S.target_has_dup(conn, "", pa, "group:7", ocr=long_ocr, category="二次元图")
                assert S.target_has_dup(conn, "", pa, "group:7", ocr=base_ocr, category="搞笑")

                # 另一目标：历史分类未知（别人发的）→ 非严格
                S.index_one(conn, "", pa, 3, "history", "group:2", ocr_text=base_ocr, category="")
                assert S.target_has_dup(conn, "", pa2, "group:2", ocr=long_ocr, category="搞笑"), \
                    "历史分类未知按非严格：图片相似即去重"

                # 另一目标：历史是见闻，候选搞笑：同图不同字 → OR 去重
                S.index_one(conn, "", pa, 4, "sent", "group:3", ocr_text=base_ocr, category="见闻")
                assert S.target_has_dup(conn, "", pa2, "group:3", ocr=long_ocr, category="搞笑")

                # 另一目标：历史是二次元图，候选是搞笑（同一漫画分镜被误判成搞笑）→ 仍按严格保护
                S.index_one(conn, "", pa, 5, "sent", "group:4", ocr_text=base_ocr, category="二次元图")
                assert not S.target_has_dup(conn, "", pa2, "group:4", ocr=long_ocr, category="搞笑"), \
                    "历史是二次元图时也要保护换台词变体"

                # 另一目标：不同图 + 文字宽松相似（长截图里嵌同一段）→ 非严格去重
                S.index_one(conn, "", pa, 6, "sent", "group:5", ocr_text=base_ocr, category="见闻")
                assert S.target_has_dup(conn, "", pb, "group:5", ocr=long_ocr, category="搞笑")
                # 短配文 / 无关文字不去重
                assert not S.target_has_dup(conn, "", pb, "group:5", ocr=short1, category="搞笑")
                assert not S.target_has_dup(conn, "", pb, "group:5", ocr="今天天气不错我们去公园散步买杯奶茶吧", category="搞笑")

                # ---------- dedupe_store_hit / add ----------
                S.dedupe_store_add(conn, "", [pa], [base_ocr], target="group:9", category="见闻")
                # 同图不同字：非严格 → 图片相似就去重
                r = S.dedupe_store_hit(conn, "", [pa2], [long_ocr], target="group:9", category="搞笑")
                assert r and "同款图片" in r, r
                # 同图不同字：严格分类 → 不去重
                assert not S.dedupe_store_hit(conn, "", [pa2], [long_ocr], target="group:9", category="二次元图")
                # 不同图 + 文字宽松相似（包含）→ 非严格去重
                r = S.dedupe_store_hit(conn, "", [pb], [long_ocr], target="group:9", category="搞笑")
                assert r and "文字" in r, r
                # 同图同字：严格分类也去重
                r = S.dedupe_store_hit(conn, "", [pa2], [base_ocr], target="group:9", category="二次元图")
                assert r, r

                # ---------- dedupe_store_remember_cid 记录分类 ----------
                conn.execute("INSERT INTO raw_messages (id,source_group,message_type,content_text,image_path,image_paths,created_at) "
                             "VALUES (1,100,'image','',?,'[]','2026-12-20 19:00:00')", (pa,))
                conn.execute("INSERT INTO candidate_pool (id,raw_message_id,category,score,status,ocr_text) "
                             "VALUES (77,1,'见闻',8,'published',?)", (base_ocr,))
                S.dedupe_store_remember_cid(conn, 77, target="group:10")
                row = conn.execute("SELECT category, body_text FROM dedupe_store WHERE kind='img' AND target='group:10'").fetchone()
                assert row and row["category"] == "见闻", row
                # 另一目标：历史是严格分类（见闻记录的这条是严格？不，见闻=非严格）。
                # 再记一条二次元图的：同图不同字对严格新条目/严格历史都不去重
                conn.execute("INSERT INTO candidate_pool (id,raw_message_id,category,score,status,ocr_text) "
                             "VALUES (78,1,'二次元图',7,'published',?)", (base_ocr,))
                S.dedupe_store_remember_cid(conn, 78, target="group:11")
                assert not S.dedupe_store_hit(conn, "", [pa2], [long_ocr], target="group:11", category="搞笑"), \
                    "历史条目是二次元图时按严格口径"
        finally:
            S._cfg = old
    print("  ok 分类去重：严格（二次元图）保持图+文双闸门；其余图片相似/文字相似任一命中即去重；分类落库")
    print("全部通过")


if __name__ == "__main__":
    main()
