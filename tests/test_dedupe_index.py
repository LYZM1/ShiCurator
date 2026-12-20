# -*- coding: utf-8 -*-
"""2026-12-20 第 3/4/7 条：去重参数精简 + 图片指纹索引加速等价性 + 近似比对缓存。

- _ImgIndex 与逐行 _img_dup_against 完全等价（含 md5 / 16x16 分桶 / 旧 8x8 行 / OCR 双闸门）
- 16x16 dHash 抗重压缩；透明图有白/黑双底；同图不同字/同字不同图都不算重复
- _jaccard_hit（长度预筛）与 _jaccard 等价；target_has_dup 近似匹配照常命中
- normalize 迁移旧键（博查 key → 搜索 API 列表；通用 key/默认模型名 → 行内补全）
- 去重精简项已删除；兜底重扫不再限制历史图片张数；索引新鲜度用内置 300 秒常量
"""
import json
import os
import random
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PIL import Image, ImageDraw

import sc_config
import sc_vlmapi as VA
import shicurator as S


def mk_img(path, seed, mode="RGB", size=(128, 128)):
    rnd = random.Random(seed)
    im = Image.new(mode, size, (255, 255, 255, 255) if mode == "RGBA" else "white")
    dr = ImageDraw.Draw(im)
    for _ in range(8):
        x0, y0 = rnd.randrange(size[0]), rnd.randrange(size[1])
        x1, y1 = rnd.randrange(x0, size[0]), rnd.randrange(y0, size[1])
        col = tuple(rnd.randrange(256) for _ in range(3))
        if mode == "RGBA" and rnd.random() < 0.5:
            col = col + (rnd.randrange(60, 256),)
        dr.rectangle([x0, y0, x1, y1], fill=col)
    if mode == "RGBA":
        # 挖一块全透明区域，确保白底/黑底版本确实不同
        dr.rectangle([0, 0, size[0] // 2, size[1] // 2], fill=(0, 0, 0, 0))
    im.save(path, quality=92) if path.endswith(".jpg") else im.save(path)


def brute_hit(fp, ocr, known, rows):
    for r in rows:
        if S._img_dup_against(
                fp, ocr, known,
                str(r.get("md5") or ""), str(r.get("dh16") or ""), r.get("dh16s"),
                str(r.get("dhash") or r.get("dh") or ""),
                r.get("ocr_text"), r.get("ocr_text") is not None):
            return True
    return False


def rand_dh(rnd, n=64):
    return "".join(rnd.choice("0123456789abcdef") for _ in range(n))


def flip_bits(h, rnd, k):
    v = int(h, 16)
    for _ in range(k):
        v ^= 1 << rnd.randrange(256)
    return f"{v:064x}"


def test_img_index_equivalence():
    rnd = random.Random(20261220)
    rows = []
    # 120 条随机历史行：混合 16x16 单/双底、旧 8x8、md5-only、NULL OCR
    for i in range(120):
        h = rand_dh(rnd)
        row = {"md5": rand_dh(rnd, 32) if rnd.random() < 0.7 else "",
               "dh16": h if rnd.random() < 0.9 else "",
               "dh16s": json.dumps([h, rand_dh(rnd)] if rnd.random() < 0.25 else [h])
               if rnd.random() < 0.9 else "",
               "dhash": rand_dh(rnd, 16), "ocr_text": rnd.choice([None, "", "图里文字内容测试"]),
               "dh": rand_dh(rnd, 16)}
        if i % 11 == 0:      # 旧数据：只有 8x8 dHash
            row.update({"md5": "", "dh16": "", "dh16s": "", "ocr_text": None})
        rows.append(row)
    idx = S._ImgIndex(rows)
    hits = 0
    for j in range(150):
        if rnd.random() < 0.65:
            base = rows[rnd.randrange(len(rows))]
            hs = S._parse_dh16s(base.get("dh16s"), base.get("dh16") or "")
            if hs:
                cand_h = [flip_bits(rnd.choice(hs), rnd, rnd.randrange(0, 6))]
            elif base.get("dhash") or base.get("dh"):
                cand_h = []
            else:
                cand_h = [rand_dh(rnd)]
            fp = {"md5": base["md5"] if rnd.random() < 0.2 else rand_dh(rnd, 32),
                  "dh16": cand_h[0] if cand_h else "",
                  "dh16s": cand_h,
                  "dh8": base.get("dhash") or base.get("dh") or ""}
            if not fp["dh16s"] and not fp["dh8"] and not fp["md5"]:
                fp["md5"] = rand_dh(rnd, 32)
        else:
            fp = {"md5": rand_dh(rnd, 32), "dh16": rand_dh(rnd), "dh16s": [rand_dh(rnd)],
                  "dh8": rand_dh(rnd, 16)}
        ocr = rnd.choice(["", "图里文字内容测试", "完全另一段字", "图里文字内容测试!"])
        known = rnd.random() < 0.8
        want = brute_hit(fp, ocr, known, rows)
        got = idx.hit(fp, ocr, known)
        assert got == want, (j, got, want, fp, ocr, known)
        hits += 1 if got else 0
    assert hits > 5, "样本里应有命中，才能证明索引真的在筛"
    # 人工兜底：旧 8x8 行（只有 dhash）汉明 ≤5 命中，>5 不命中
    old = {"md5": "", "dh16": "", "dh16s": "", "dhash": "ffffffffffffffff", "ocr_text": None}
    idx2 = S._ImgIndex([old])
    fp_close = {"md5": "", "dh16s": [], "dh8": f"{int('ffffffffffffffff', 16) ^ 3:016x}"}
    fp_far = {"md5": "", "dh16s": [], "dh8": "0000000000000000"}
    assert brute_hit(fp_close, "", False, [old]) and idx2.hit(fp_close, "", False)
    assert not brute_hit(fp_far, "", False, [old]) and not idx2.hit(fp_far, "", False)
    # 兼容 dedupe_store 的旧列名 dh（不是 dhash）
    store_row = {"md5": "", "dh16": "", "dh16s": "", "dh": "ffffffffffffffff", "ocr_text": None}
    assert S._ImgIndex([store_row]).hit(fp_close, "", False)
    print("  ok _ImgIndex 与逐行判定等价（命中 %d 次；旧 8x8 / dh 列名都覆盖）" % hits)


def test_image_fingerprints():
    with tempfile.TemporaryDirectory() as tmp:
        png, jpg, rgba = (os.path.join(tmp, x) for x in ("a.png", "a.jpg", "t.png"))
        mk_img(png, 7)
        Image.open(png).save(jpg, quality=88)
        mk_img(rgba, 9, mode="RGBA")
        f1, f2, ft = (S.image_fingerprints(p) for p in (png, jpg, rgba))
        assert f1["md5"] != f2["md5"], "重压缩后 md5 应不同"
        assert f1["dh16s"] and f2["dh16s"]
        assert S.hamming_hex(f1["dh16"], f2["dh16"]) <= S.DH16_MAX, (f1["dh16"], f2["dh16"])
        assert len(ft["dh16s"]) == 2 and ft["dh16s"][0] != ft["dh16s"][1], ft["dh16s"]
        # 同图同字命中；同图不同字不命中；同字不同图不命中
        row = {"md5": f1["md5"], "dh16": f1["dh16"], "dh16s": json.dumps(f1["dh16s"]),
               "dhash": f1["dh8"], "ocr_text": "同一张图里的文字内容"}
        idx = S._ImgIndex([row])
        assert idx.hit(f2, "同一张图里的文字内容", True)
        assert not idx.hit(f2, "同一张图里的完全不同的文字", True), "图似字不像不该去重"
        other = {"md5": "0" * 32, "dh16": "0" * 64, "dh16s": ["0" * 64],
                 "dhash": "0" * 16, "ocr_text": "同一张图里的文字内容"}
        assert not S._ImgIndex([other]).hit(f2, "同一张图里的文字内容", True), "字像图不像也不该去重"
    print("  ok 16x16 dHash 抗重压缩、透明图双底、图/字双闸门")


def test_shingles_and_target_dup():
    rnd = random.Random(7)
    base = "今天在群里看到一个特别离谱的事情大家笑得肚子疼必须转发一下"
    pairs = [(base, base), (base, base + "笑死"),
             ("这是一段完全无关的文字内容讲的是别的事情", base)]
    for _ in range(60):
        t = "".join(rnd.choice("天地玄黄宇宙洪荒日月盈昃辰宿列张") for _ in range(rnd.randrange(5, 45)))
        pairs.append((base, t))
    for a, b in pairs:
        sa, sb = S._shingles(a), S._shingles_frozen(b)
        want = S._jaccard(sa, sb) >= 0.8
        got = S._jaccard_hit(sa, sb)
        assert got == want, (a, b, want, got)
    assert S._jaccard_hit(S._shingles(base), S._shingles_frozen(base + "笑死"))

    old = S._cfg
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log"), "dedupe_target": True,
                    "dedupe_fuzzy": True, "dedupe_fuzzy_scan": 3000})
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()
        try:
            with S.db() as conn:
                conn.execute("INSERT INTO target_index (hash,target,kind,preview,msg_id,dhash,created_at) "
                             "VALUES (?,?,?,?,?,?,datetime('now','localtime'))",
                             ("h1", "group:1", "sent", base, 1, ""))
                assert S.target_has_dup(conn, base + "笑死", "", "group:1")
                assert not S.target_has_dup(conn, "今天天气真不错我们去公园散步吧顺便买杯奶茶", "", "group:1")
                assert not S.target_has_dup(conn, base + "笑死", "", "group:2"), "按目标群分开判"
        finally:
            S._cfg = old
    print("  ok _jaccard_hit 与 _jaccard 等价 + target_has_dup 近似匹配")


def test_config_migration_and_removed_fields():
    cfg = sc_config.defaults()
    for k in ("key_fallback", "default_model"):
        assert k not in cfg["vlm_api"], k
    for k in ("target_history_max_pages", "target_history_max_images",
              "target_index_stale_s", "target_history_force_pages"):
        assert k not in cfg, k
    for k in ("bocha_api_key",):
        assert k not in cfg["fact_check"], k
    assert cfg["fact_check"]["search_apis"] == []
    assert cfg["dedupe_fuzzy_scan"] == 3000

    raw = {"fact_check": {"bocha_api_key": "bk-old"},
           "vlm_api": {"items": ["https://a.example/v1 | m1",
                                  "https://b.example/v1 | sk-abcdef1234567890",
                                  "X | https://c.example/v1 | m2 | sk-ccc"],
                       "key_fallback": "fk-old", "default_model": "dm-old"}}
    n = sc_config.normalize(raw)
    assert n["fact_check"]["search_apis"] == ["https://api.bochaai.com/v1/web-search | bk-old"], n["fact_check"]
    rows = {r["base"]: r for r in VA.parse(n)}
    assert rows["https://a.example/v1"]["model"] == "m1" and rows["https://a.example/v1"]["key"] == "fk-old", rows
    assert rows["https://b.example/v1"]["model"] == "dm-old" and rows["https://b.example/v1"]["key"] == "sk-abcdef1234567890", rows
    assert rows["https://c.example/v1"]["model"] == "m2" and rows["https://c.example/v1"]["key"] == "sk-ccc", rows
    assert "key_fallback" not in n["vlm_api"] and "default_model" not in n["vlm_api"]
    # 已有 search_apis 时不被旧博查 key 覆盖
    n2 = sc_config.normalize({"fact_check": {"bocha_api_key": "old", "search_apis": ["https://x.example | new"]}})
    assert n2["fact_check"]["search_apis"] == ["https://x.example | new"], n2["fact_check"]
    print("  ok 旧键迁移（博查 key → 搜索 API 列表；通用 key/默认模型名 → 行内补全）+ 冗余项已删")


class FakeOB:
    def call(self, act, data, timeout=30):
        if act in ("get_group_msg_history", "get_group_history"):
            return {"messages": [{"message_id": 100 + i, "message_seq": 100 + i,
                                  "message": [{"type": "image", "data": {
                                      "file": f"{i}.png", "url": f"http://stub/{i}.png"}}]}
                                 for i in range(6)]}
        return {}

    def get_group_name(self, gid):
        return "测试群"


def test_refresh_no_image_cap():
    old = S._cfg
    old_ob, old_fetch, old_ok = S.OB, S._fetch_tmp_image, S._HISTORY_ACTION_OK
    old_seen = dict(S._INDEX_SEEN)
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log"), "target_history_count": 200})
        cfg.setdefault("ocr", {})["enabled"] = False
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()
        paths = []
        for i in range(6):
            p = os.path.join(tmp, f"h{i}.png")
            mk_img(p, 100 + i)
            paths.append(p)
        S.OB = FakeOB()
        S._HISTORY_ACTION_OK = True
        S._fetch_tmp_image = lambda seg: paths.pop(0)
        try:
            n = S._refresh_target_index(count=200, max_pages=1, group_id=555)
            assert n == 6, n
            with S.db() as conn:
                rows = conn.execute("SELECT md5,dh16,dh16s FROM target_index WHERE target='group:555'").fetchall()
            assert len(rows) == 6 and all(r["md5"] and r["dh16"] and r["dh16s"] for r in rows), rows
            # 索引新鲜度：内置 300 秒，不再读已删除的 target_index_stale_s（0=不检查）
            S._INDEX_SEEN.clear()
            assert S._target_index_stale("group:555")
            import time as _t
            S._INDEX_SEEN["group:555"] = (_t.time(), True)
            assert not S._target_index_stale("group:555")
            S._INDEX_SEEN["group:555"] = (_t.time() - 301, True)
            assert S._target_index_stale("group:555")
        finally:
            S.OB, S._fetch_tmp_image, S._HISTORY_ACTION_OK = old_ob, old_fetch, old_ok
            S._INDEX_SEEN.clear(); S._INDEX_SEEN.update(old_seen)
            S._cfg = old
    print("  ok 历史新消息图片全部解析（不再限 30 张）+ 索引新鲜度内置 300 秒")


def main():
    test_img_index_equivalence()
    test_image_fingerprints()
    test_shingles_and_target_dup()
    test_config_migration_and_removed_fields()
    test_refresh_no_image_cap()
    print("全部通过")


if __name__ == "__main__":
    main()
