# -*- coding: utf-8 -*-
"""2026-12-20：哈希去重仓「0 = 永久保留」+ 永久仓查重性能。

覆盖：
  [1] dedupe_store_days=0：_ds_opts 不把 0 当缺省改成 7；cleanup 不删任何记录
  [2] 写进 2020 年的老记录照样命中（图片/图文/文字），reason 说「此前」而不是「N 天内」
  [3] 图片候选走 dedupe_b16 分桶表：删掉桶表记录后普通查询查不到；回填后又查得到
  [4] days>0 的老行为保留：过期清理同时清掉 b16 桶，避免孤儿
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
    for _ in range(10):
        x0, y0 = rnd.randrange(size[0]), rnd.randrange(size[1])
        x1, y1 = rnd.randrange(x0, size[0]), rnd.randrange(y0, size[1])
        dr.rectangle([x0, y0, x1, y1], fill=tuple(rnd.randrange(256) for _ in range(3)))
    im.save(path)


def run(days, tmp):
    old = S._cfg
    cfg = sc_config.normalize(sc_config.defaults())
    cfg.update({
        "db_path": os.path.join(tmp, f"t{days}.db"),
        "image_dir": os.path.join(tmp, "img"),
        "log_file": os.path.join(tmp, f"t{days}.log"),
        "dedupe_store_enabled": True, "dedupe_store_days": days,
        "dedupe_store_text_min": 20, "dedupe_any_text_min": 20,
        "dedupe_fuzzy_scan": 3000,
    })
    cfg.setdefault("ocr", {})["enabled"] = False
    os.makedirs(cfg["image_dir"], exist_ok=True)
    S._cfg = cfg
    S.init_db()
    try:
        en, d, tmin = S._ds_opts()
        assert en and d == days and tmin == 20, (en, d, tmin)
        p1 = os.path.join(tmp, f"a{days}_0.png")
        p2 = os.path.join(tmp, f"a{days}_1.jpg")
        p3 = os.path.join(tmp, f"a{days}_2.png")
        mk_img(p1, 11)
        Image.open(p1).save(p2, quality=90)   # 同一张图重压缩：md5 不同、dHash 近
        mk_img(p3, 99)
        ocr = "图里是一段足够长的文字内容用来做去重测试的啊"
        txt = "这是一段超过二十个字的正文内容用来做永久去重仓的文字相似测试"
        with S.db() as conn:
            n = S.dedupe_store_add(conn, txt, [p1], [ocr], target="group:1", category="搞笑")
            assert n >= 3, n
            nb = conn.execute("SELECT COUNT(*) c FROM dedupe_b16").fetchone()["c"]
            assert nb >= 4, nb    # 16 段里可能有多段重复（纯色块图），去重后至少 4 段
            # 把所有记录改成 2020 年（远超任何天数窗口）
            conn.execute("UPDATE dedupe_store SET created_at='2020-01-01 00:00:00'")
            r = S.dedupe_store_hit(conn, "", [p2], [ocr], target="group:1", category="搞笑")
            if days == 0:
                assert r and "同款图片" in r and "此前" in r and "天内" not in r, r
            else:
                assert r == "", f"7 天窗口不该命中 2020 年的记录：{r}"
            r2 = S.dedupe_store_hit(conn, txt, [], [], target="group:1", category="搞笑")
            assert (r2 and "同款文字" in r2 and "此前" in r2) if days == 0 else (r2 == ""), r2
            # 其他目标不串
            assert not S.dedupe_store_hit(conn, "", [p2], [ocr], target="group:2", category="搞笑")
            # 非严格分类文字相似（换张无关图）也能命中（仅永久仓）
            r3 = S.dedupe_store_hit(conn, txt + "，笑死", [p3], [""], target="group:1", category="见闻")
            assert (r3 and ("此前" in r3 or "7 天内" in r3)) if days == 0 else (r3 == ""), r3
            # 永久仓：删掉 b16 桶就能证明图片候选确实走桶表（严格分类不走文字兜底）；
            # 7 天仓此时记录已过期，另行验证 b16 回填与命中（先恢复 created_at）
            if days != 0:
                conn.execute("UPDATE dedupe_store SET created_at=datetime('now','localtime')")
                conn.execute("UPDATE dedupe_b16 SET band=band")
            conn.execute("DELETE FROM dedupe_b16")
            r_miss = S.dedupe_store_hit(conn, "", [p2], [ocr], target="group:1", category="二次元图")
            assert r_miss == "", f"没有桶表不该命中图片：{r_miss}"
            # 回填后又命中
            assert S._dedupe_b16_backfill(conn) == nb
            assert S.dedupe_store_hit(conn, "", [p2], [ocr], target="group:1", category="二次元图")
            # 清理：永久不删；有期限时删过期并同步清桶
            if days != 0:
                conn.execute("UPDATE dedupe_store SET created_at='2020-01-01 00:00:00'")
            before = conn.execute("SELECT COUNT(*) c FROM dedupe_store").fetchone()["c"]
            cleaned = S.dedupe_store_cleanup(conn)
            if days == 0:
                assert cleaned == 0
                assert conn.execute("SELECT COUNT(*) c FROM dedupe_store").fetchone()["c"] == before
            else:
                assert cleaned > 0
                assert conn.execute("SELECT COUNT(*) c FROM dedupe_store").fetchone()["c"] == 0
                assert conn.execute("SELECT COUNT(*) c FROM dedupe_b16").fetchone()["c"] == 0
    finally:
        S._cfg = old


def main():
    with tempfile.TemporaryDirectory() as tmp:
        run(0, tmp)
        run(7, tmp)
    # 配置项：0 是合法值，默认就是 0（永久）
    cfg = sc_config.normalize(sc_config.defaults())
    assert cfg["dedupe_store_days"] == 0, cfg["dedupe_store_days"]
    f = [x for _, x in sc_config.all_fields() if x["path"] == "dedupe_store_days"][0]
    assert f["min"] == 0 and f["default"] == 0, f
    n = sc_config.normalize({"dedupe_store_days": 0})
    assert n["dedupe_store_days"] == 0, n["dedupe_store_days"]
    print("  ok 永久去重仓（days=0）：不清理、不设时间窗、老记录照样命中；b16 分桶+回填；过期清理同步清桶")
    print("全部通过")


if __name__ == "__main__":
    main()
