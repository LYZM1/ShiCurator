# -*- coding: utf-8 -*-
"""2026-12-27 去重补丁回归：待投互查 + 短文字门槛统一 + 跨类型互通 + 撤回作废。

覆盖：
  1) 文字去重门槛统一：20–49 字的整段文字以前进不了去重仓、换来源群又能重发一遍；
  2) 待投指纹表 pending_fp + 待投互查 pending_dup_hit：两条同款同时待投时能认出来；
     严格分类（二次元图）保护「同图换台词」，非严格分类图片/文字任一相似即重复；
     灰区（相似度 0.62~判定线之间）只记 extra.dup_gray 不拦；
  3) save_candidate 落库即写指纹 + 新条目命中待投重复 → status='dup_pending'；
  4) 入库精确快筛 pending_exact_hit（正文 / 图内文字 / 图片文件一致即 0 token 跳过）；
  5) handled_hit 8–19 字短内容精确命中（以前写得进仓却查不到）；
  6) OneBot 群撤回事件 group_recall → 未投放候选标 withdrawn，已发布的不动。
"""
import os
import random
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PIL import Image, ImageDraw

import sc_config
import shicurator as S

OK_N = 0


def chk(cond, msg):
    global OK_N
    if cond:
        OK_N += 1
        print("  [ OK ]", msg)
    else:
        print("  [FAIL]", msg)
        raise AssertionError(msg)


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


def ins_raw(rid, group, text="", img="", paths="[]", mid=0):
    with S.db() as conn:
        conn.execute(
            "INSERT INTO raw_messages (id, source_group, message_type, content_text, image_path, "
            "image_paths, source_msg_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (rid, group, "text" if text else "image", text, img, paths, mid or None,
             S.now_str()))


def add_cand(raw_id, category, text, ocr="", status="pending"):
    return S.save_candidate(
        raw_id, 100, category=category, score=8, reason="r", roast="", local={},
        keywords=[], ocr_text=ocr, route="local", engine="本地模型", status=status)


def cand_row(cid):
    with S.db() as conn:
        return conn.execute("SELECT status, defer_reason, extra FROM candidate_pool WHERE id=?",
                            (cid,)).fetchone()


def main():
    old = S._cfg
    with tempfile.TemporaryDirectory() as tmp:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"),
                    "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log"),
                    "dedupe_target": True, "dedupe_fuzzy": True,
                    "dedupe_store_enabled": True, "dedupe_store_days": 0,
                    "dedupe_store_text_min": 50, "dedupe_any_text_min": 20,
                    "source_groups": [100, 200]})
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()

        # ---------- 1. 文字门槛统一 ----------
        en, days, tmin = S._ds_opts()
        chk(tmin == 20, f"_ds_opts 文字门槛统一为 min(50,20)=20（实际 {tmin}）")
        short_txt = "楼下便利店老板说今天关东煮免费，排队的队伍从门口一直拐到了马路对面"
        chk(20 <= len(short_txt) < 50, f"测试文本 {len(short_txt)} 字，落在 20–49 之间")
        with S.db() as conn:
            n = S.dedupe_store_add(conn, short_txt, [], [], target="group:9", category="见闻")
            chk(n >= 1, "20–49 字纯文字现在能进 dedupe_store（以前 add 返回 0）")
            hit = S.dedupe_store_hit(conn, short_txt + "啊", [], [], target="group:9",
                                     category="见闻")
            chk(bool(hit) and "文字" in hit, f"20–49 字纯文字改一个字也能命中：{hit}")

        # ---------- 2. pending_fp + 待投互查 ----------
        txt_a = ("昨天下午三点左右，小区门口那家开了十几年的早点铺突然贴出告示说要关门了，"
                 "老板说房租涨了一倍实在撑不住，街坊邻居都挺舍不得的，毕竟这家的豆腐脑和油条是真的好吃。")
        ins_raw(1, 100, text=txt_a)
        cid1 = add_cand(1, "见闻", txt_a)
        chk(cand_row(cid1)["status"] == "pending", f"首条待投落库为 pending（#{cid1}）")
        with S.db() as conn:
            fp_rows = conn.execute("SELECT kind, h FROM pending_fp WHERE cid=?", (cid1,)).fetchall()
        chk(any(r["kind"] == "txt" for r in fp_rows), "首条落库即写 pending_fp 文字指纹")

        # 2a) 同人前后脚发的近似文字（改几个字）→ 命中待投重复
        txt_b = txt_a.replace("下午三点", "下午四点半") + "，可惜了"
        with S.db() as conn:
            hit = S.pending_dup_hit(conn, txt_b, "", [], category="见闻")
        chk(hit and not hit.get("gray") and hit["cid"] == cid1, f"近似文字命中待投 #{cid1}：{hit}")
        # 2b) 不相关的内容不误杀
        other = "今天股市又跌了，我的自选基金一片绿，看来这个月又要吃土了，还是老老实实上班吧"
        with S.db() as conn:
            chk(not S.pending_dup_hit(conn, other, "", [], category="见闻"), "不相关文字不误杀")
        # 2c) 灰区（相似但没到判定线）只给 gray，不拦
        gray_b = "".join(("改" if (i % 6 == 0 and i > 0) else c) for i, c in enumerate(txt_a))
        _sim = S._text_sim_score(txt_a, gray_b, 20)
        chk(not S._text_similar_loose(txt_a, gray_b, 20) and 0.62 <= _sim < 0.85,
            f"构造灰区样本：sim={_sim:.3f} 未达判定线")
        with S.db() as conn:
            ghit = S.pending_dup_hit(conn, gray_b, "", [], category="见闻")
        chk(ghit.get("gray") and ghit["cid"] == cid1, f"灰区只返回 gray 标记：{ghit}")
        # 2d) 太短的文字不参与（< any_min）
        with S.db() as conn:
            chk(not S.pending_dup_hit(conn, "哈哈哈这也太离谱了吧", "", [], category="见闻"),
                "短文本（<20 字）不参与模糊判重")

        # 2e) 严格分类（二次元图）：同图换台词 → 不算重复；同图同字 → 重复
        pa, pa2, pb = (os.path.join(tmp, x) for x in ("a.png", "a2.jpg", "b.png"))
        mk_img(pa, 101)
        Image.open(pa).save(pa2, quality=85)
        mk_img(pb, 202)
        ocr_a = "第一格：今天吃什么好呢？第二格：要不还是点外卖吧，实在懒得做饭了，谁爱做谁做去"
        ocr_b = "第一格：今天吃什么好呢？第二格：还是去吃火锅吧，正好新开那家店打折，别说我没提醒你"
        ins_raw(3, 100, img=pa, paths='["%s"]' % pa.replace("\\", "\\\\"))
        cid2 = add_cand(3, "二次元图", "", ocr_a)
        chk(cand_row(cid2)["status"] == "pending", "漫画 A 落库 pending")
        with S.db() as conn:
            # 同图换台词（严格分类）→ 不算重复
            h_strict = S.pending_dup_hit(conn, "", ocr_b, [pa2], category="二次元图")
            chk(not h_strict, f"二次元图 同图换台词不误杀：{h_strict}")
            # 同图同字 → 重复
            h_strict2 = S.pending_dup_hit(conn, "", ocr_a, [pa2], category="二次元图")
            chk(h_strict2 and not h_strict2.get("gray") and h_strict2["cid"] == cid2,
                f"二次元图 同图同字 → 待投重复：{h_strict2}")
            # 不同图同字（严格分类）→ 不算重复
            h_strict3 = S.pending_dup_hit(conn, "", ocr_a, [pb], category="二次元图")
            chk(not h_strict3, f"二次元图 不同图同字不误杀：{h_strict3}")
            # 历史条目本身是二次元图：新条目判成搞笑也按严格口径保护（与 dedupe_store 口径一致）
            h_prot = S.pending_dup_hit(conn, "", ocr_b, [pa2], category="搞笑")
            chk(not h_prot, f"历史是二次元图 → 新条目判搞笑仍按严格保护：{h_prot}")
        # 非严格分类：同图不同字（图片相似就够）→ 重复
        pc, pc2 = (os.path.join(tmp, x) for x in ("c.png", "c2.jpg"))
        mk_img(pc, 303)
        Image.open(pc).save(pc2, quality=85)
        ins_raw(8, 100, img=pc, paths='["%s"]' % pc.replace("\\", "\\\\"))
        cid_ns = add_cand(8, "见闻", "", ocr_a)
        with S.db() as conn:
            h_loose = S.pending_dup_hit(conn, "", ocr_b, [pc2], category="搞笑")
            chk(h_loose and not h_loose.get("gray") and h_loose["cid"] == cid_ns,
                f"非严格分类 同图不同字 → 待投重复：{h_loose}")

        # ---------- 3. save_candidate 集成：第二条相似文字自动标 dup_pending ----------
        ins_raw(4, 200, text=txt_b)
        cid3 = add_cand(4, "见闻", txt_b)
        r3 = cand_row(cid3)
        chk(r3["status"] == "dup_pending" and f"#{cid1}" in (r3["defer_reason"] or ""),
            f"save_candidate 第二条 → dup_pending（{r3['defer_reason']}）")
        chk('"dup_pending"' in (r3["extra"] or ""), "extra 里记下与谁重复")
        with S.db() as conn:
            chk(not conn.execute("SELECT 1 FROM pending_fp WHERE cid=?", (cid3,)).fetchone(),
                "被判重复的条目不写待投指纹（不挤占后续比对）")
        # 灰区落库：保留 pending + 写指纹 + extra.dup_gray
        ins_raw(5, 200, text=gray_b)
        cid4 = add_cand(5, "见闻", gray_b)
        r4 = cand_row(cid4)
        chk(r4["status"] == "pending" and '"dup_gray"' in (r4["extra"] or ""),
            "灰区条目保留 pending、extra 记 dup_gray（只记不拦）")
        with S.db() as conn:
            chk(conn.execute("SELECT 1 FROM pending_fp WHERE cid=?", (cid4,)).fetchone() is not None,
                "灰区条目照常写待投指纹")

        # ---------- 4. 入库精确快筛 pending_exact_hit ----------
        chk(S.pending_exact_hit(txt_a, "", []) == cid1, "精确同文 → 命中待投 #1")
        chk(S.pending_exact_hit("", ocr_a, [pa2]) in (cid2, cid1),
            "图片指纹相同（重压缩）→ 命中待投")
        chk(S.pending_exact_hit(other, "", []) == 0, "不同内容 → 不命中")

        # ---------- 5. handled_hit 短内容精确命中 ----------
        short_h = "小区停电通知明天上午九点到十一点"
        nn = S._ocr_norm_text(short_h)
        with S.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO dedupe_store (hash,kind,dh,b0,b1,b2,b3,md5,dh16,dh16s,"
                "ocr_text,target,preview,created_at,category,body_text) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("t:" + S.norm_hash(nn), "txt", "", "", "", "", "", "", "", "", None,
                 S._HANDLED_TARGET, nn[:60], S.now_str(), "", nn))
        chk(S.handled_hit("", short_h), "8–19 字已处理内容精确命中（以前永远查不到）")
        chk(not S.handled_hit("", short_h + "啊啊"), "短内容多两个字不命中（<20 字不做模糊）")
        chk(not S.handled_hit("", "今晚吃什么好呢"), "无关短内容不误杀")

        # ---------- 6. 群撤回事件 group_recall ----------
        ins_raw(6, 100, text="撤回测试的原文内容，等会儿就要被撤回了哦", mid=55501)
        cid_w = add_cand(6, "见闻", "撤回测试的原文内容，等会儿就要被撤回了哦")
        ins_raw(7, 100, text="撤回测试的原文内容，这条已经发出去了不会被退回", mid=55502)
        cid_p = add_cand(7, "见闻", "撤回测试的原文内容，这条已经发出去了不会被退回")
        with S.db() as conn:
            conn.execute("UPDATE candidate_pool SET status='published' WHERE id=?", (cid_p,))
        # 非源群的撤回不处理
        S._handle_group_recall({"group_id": 999, "message_id": 55501})
        chk(cand_row(cid_w)["status"] == "pending", "非源群的撤回事件不处理")
        S._handle_group_recall({"group_id": 100, "message_id": 55501})
        rw = cand_row(cid_w)
        chk(rw["status"] == "withdrawn" and "撤回" in (rw["defer_reason"] or ""),
            f"源群撤回 → 未投放候选标 withdrawn（{rw['defer_reason']}）")
        S._handle_group_recall({"group_id": 100, "message_id": 55502})
        chk(cand_row(cid_p)["status"] == "published", "已发布候选不受撤回事件影响（走人工 /撤）")

        # 清理：不在待投状态的指纹行被删
        with S.db() as conn:
            S._pending_fp_cleanup(conn)
            chk(not conn.execute("SELECT 1 FROM pending_fp WHERE cid IN (?,?,?)",
                                 (cid_w, cid_p, cid3)).fetchone(),
                "_pending_fp_cleanup 清掉已不在待投的指纹行")
            chk(conn.execute("SELECT 1 FROM pending_fp WHERE cid=?", (cid1,)).fetchone() is not None,
                "仍在待投的指纹行保留")

        # ---------- 7. handle_event 接入 notice ----------
        S.handle_event({"post_type": "notice", "notice_type": "group_recall",
                        "group_id": 100, "message_id": 55502})
        chk(cand_row(cid_p)["status"] == "published",
            "handle_event 收到 notice 不崩、转发给撤回处理")

        S._cfg = old
    print(f"\nALL OK ({OK_N} checks)")


if __name__ == "__main__":
    main()
