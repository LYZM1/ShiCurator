# -*- coding: utf-8 -*-
"""回归：涉未成年新口径（2026-12-23 第 16 条）——最高优先级；
性化/裸露确认 → 拦截不存原图；报道科普打码/正常合影/纯可爱Q版/拿不准 → 隔离区人工确认、绝不自动投放。

背景是用户发来的一张截图：台版成人游戏被检方起诉的新闻，OCR 里含「未成年」
和「性」，命中 minor 硬规则，于是连原文带图一起被拦死——库里只剩一条脱敏记录，
隔离区里既看不到图，也没有任何出口。报道案件本身不是传播，但也不能自动流出去，
所以改成「进隔离区、原图保留、只有人亲手点才发」。

覆盖（2026-12-23 第 16 条口径）：
  [1] 判定：新闻体不再误命中 minor 硬规则；命中 minor 的新闻→隔离区人工确认；
      非新闻+明确性化文字/画面性化/图本身性化→拦截不存原图；二次元无性化→隔离区（不自动发）；
      新闻 + 获取渠道 → blocked；拿不准开关关掉→一刀切拦截
  [2] _verdict 集成：keep_image 与落库文案
  [3] 隔离 → 中转：逐条气泡发进中转群，状态落 staged 并记下 message_id
  [4] 中转 → 目标群：拿中转那几条合并成一张卡，不重发
  [5] 已拦截（原图已删）的不允许发中转，也不能被「放行」静默吞掉
  [6] 面板文案：说清「可发中转 / 目标群」，不是笼统的「本地隔离待处理」
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import sc_safety
import shicurator as S
from PIL import Image

NEWS = (
    "9:07:41 Gairaku 台湾 关注 @Gairaku_tw 翻译 《LostLife》台湾检方起诉了两名参与开发的开发者。"
    "该游戏因涉及对未成年少女的性暴力及残酷描写而被视为问题，检方还要求没收4.5万次下载"
    "及约1800万新台币的利润。另一方面，法院未以插画内容为由批准羁押，案件将进入司法审理程序。"
)
NOT_NEWS = "幼女裸照资源，私聊发你，十块三张，加我"


class FakeOB:
    def __init__(self):
        self.calls = []

    def call(self, act, data=None, timeout=30):
        self.calls.append((act, data or {}))
        if act in ("send_group_msg", "send_private_msg", "send_forward_msg"):
            return {"message_id": len(self.calls) + 100}
        return {}

    def acts(self):
        return [a for a, _ in self.calls]

    def get_group_name(self, gid):
        return f"群{gid}"


def make_cfg(tmp, **kw):
    cfg = sc_config.defaults()
    cfg.update({
        "db_path": os.path.join(tmp, "t.db"),
        "image_dir": os.path.join(tmp, "img"),
        "log_file": os.path.join(tmp, "t.log"),
        "targets": [{"kind": "group", "id": 111}],
        "staging_group": 999,
        "stage_first": False,
        "staging_only": False,
        "forward_mode": "plain",
        "image_send_delay_ms": 0,
        "delete_images_after_send": False,
        "dry_run": False,
        "score_threshold": 5,
        "legal": {"accepted": True},
        "categories": {"见闻": {"enabled": True, "weight": 1.0, "min_score": None}},
    })
    cfg.update(kw)
    return cfg


def seed(tmp, text=NEWS, status="quarantined", block="minor",
         defer="涉未成年·待人工复核", n_img=1, category="见闻", score=5):
    paths = []
    os.makedirs(os.path.join(tmp, "img"), exist_ok=True)
    for i in range(n_img):
        p = os.path.join(tmp, "img", f"{os.urandom(4).hex()}.png")
        Image.new("RGB", (24, 24), (20 * (i + 1), 40, 60)).save(p)
        paths.append(p)
    with S.db() as conn:
        cur = conn.execute(
            "INSERT INTO raw_messages (source_group,message_type,content_text,image_path,image_paths,"
            "video_urls,forward_nodes,source_msg_id,forward_summary,msg_hash,status,created_at,"
            "sender_name,sender_uin) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'),?,?)",
            (222, "image", text, paths[0] if paths else "",
             json.dumps(paths), "[]", "[]", None, "", os.urandom(6).hex(), "new",
             "六爻芝麻荔", "21****29"))
        raw_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO candidate_pool (raw_message_id,category,score,reason,roast,source_group,"
            "status,created_at,share,route,engine,token_saved,tags,sensitive_kind,safety_role,"
            "block_reason,defer_reason,ocr_text) "
            "VALUES (?,?,?,?,?,?,?,datetime('now','localtime'),?,?,?,?,?,?,?,?,?,?)",
            (raw_id, category, score, "主体·涉未成年 → 已隔离", "", 222, status,
             float(score), "local", "test", 0, "", "色情", "main", block, defer, NEWS))
        cid = int(cur.lastrowid)
    return cid, paths


def case_decide():
    print("\n[1] 判定矩阵：新闻报道 vs 其他")
    cfg = sc_config.defaults()
    codes = sc_safety.hard_hits(NEWS, cfg)
    print(f"    新闻体 hard hits={codes} news={sc_safety.looks_like_news(NEWS)}")
    # 2026-12-21 第 12 条：涉未成年硬规则改成明确性化词表后，
    # 「未成年少女的性暴力」这种案件报道不再误命中 minor
    assert codes == [], f"新闻报道不该命中涉未成年硬规则：{codes}"
    is_news = sc_safety.looks_like_news(NEWS)
    assert is_news is True
    # 即便被别的来源判成命中 minor，新闻体 + 仅 minor 且文字非针对性 → 按见闻正常判分，不拦
    d = sc_safety.decide("色情", "main", False, cfg, codes=["minor"], minor=True,
                         news=is_news, text_targeted=False)
    print(f"    新闻体+minor → {d['status']} / {d['why']}")
    assert d["status"] == "quarantined", f"新闻体（非针对性描述）应进隔离区人工确认，实际 {d['status']}"

    cb = sc_safety.hard_hits(NOT_NEWS, cfg)
    assert cb == ["minor"], cb
    # 非新闻 + 文字明显针对性化 → 审核群（隔离区保留原图，人工确认），不再直接删图 blocked
    db_ = sc_safety.decide("色情", "main", False, cfg, codes=cb, minor=True,
                           news=sc_safety.looks_like_news(NOT_NEWS), text_targeted=True)
    print(f"    非新闻+针对性文字 → {db_['status']} / {db_['why']}")
    assert db_["status"] == "blocked", f"非报道+明确性化文字应最高优先级拦截，实际 {db_['status']}"
    assert "疑似涉未成年（幼态/观感未成年 + 性化语境）" in db_["why"], db_["why"]

    # 图本身被视觉侧判成涉未成年（三次元、非二次元、非新闻）→ 审核群保留原图
    dv = sc_safety.decide("色情", "main", False, cfg, codes=["minor"], minor=True,
                          news=False, minor_from_image=True)
    print(f"    三次元图判 minor → {dv['status']} / {dv['why']}")
    assert dv["status"] == "blocked" and dv["code"] == "minor", f"图本身性化未成年应拦截不存原图，实际 {dv['status']}"

    # 新闻 + 图判 minor 但无视觉性化、文字也不是针对性 → 放宽按常规判分
    dv2 = sc_safety.decide("色情", "main", False, cfg, codes=["minor"], minor=True,
                           news=True, minor_from_image=True)
    print(f"    新闻 + 图判 minor（无性化）→ {dv2['status']}")
    assert dv2["status"] == "blocked" and dv2["code"] == "minor", f"图本身判性化未成年不因新闻放宽，实际 {dv2['status']}"

    # 二次元美图主体看着幼，但无视觉性化、文字无针对性 → 放宽按常规判分
    da = sc_safety.decide("色情", "main", False, cfg, codes=["minor"], minor=True,
                          news=False, anime=True)
    print(f"    二次元无性化 → {da['status']}")
    assert da["status"] == "quarantined" and "隔离区" in da["why"], f"二次元无性化应隔离人工确认、不自动发，实际 {da['status']}"

    # 画面有性化（nude）→ 不管是不是新闻/二次元都进审核群
    dvs = sc_safety.decide("色情", "main", False, cfg, codes=["minor"], minor=True,
                           news=True, visual_sexual=True)
    print(f"    画面性化 → {dvs['status']} / {dvs['why']}")
    assert dvs["status"] == "blocked" and dvs["code"] == "minor", f"二次元+画面性化不豁免、应拦截，实际 {dvs['status']}"

    dc = sc_safety.decide("色情", "main", False, cfg, codes=["channel", "minor"], minor=True,
                          news=True)
    print(f"    新闻 + 获取渠道 → {dc['status']} / {dc['why']}")
    assert dc["status"] == "blocked", "同时命中渠道时不许放宽"

    # 关掉 minor_soft_review：回到旧口径（新闻+minor → 隔离区；非新闻 → 拦死）
    cfg2 = sc_config.defaults()
    cfg2["sensitive"]["minor_soft_review"] = False
    do = sc_safety.decide("色情", "main", False, cfg2, codes=["minor"], minor=True, news=True)
    print(f"    minor_soft_review 关闭 + minor_news 开 → {do['status']}")
    assert do["status"] == "quarantined", "minor_soft_review 关掉但 minor_news 开，新闻体仍进隔离区"
    cfg2["sensitive"]["minor_news_quarantine"] = False
    do2 = sc_safety.decide("色情", "main", False, cfg2, codes=["minor"], minor=True, news=True)
    print(f"    minor_soft_review + minor_news 都关 → {do2['status']}")
    assert do2["status"] == "blocked", "两个都关掉要回到拦死的老行为"
    print("    ✓ 六条口径都对")


def case_verdict(tmp):
    print("\n[2] _verdict 集成：状态、保留图、落库文案")
    S._cfg = make_cfg(tmp)
    S.init_db()
    vd = S._verdict("见闻", {"sensitive_kind": "色情", "role": "主体"}, {}, "", NEWS)
    print(f"    status={vd['status']} code={vd['code']} keep_image={vd.get('keep_image')}")
    assert vd["status"] == "quarantined", f"应进隔离区，实际 {vd['status']}"
    assert vd.get("keep_image") is True, "隔离区必须保留原图，否则手动发无内容"

    # 非新闻 + 文字明显针对性化（幼女裸照资源）→ 2026-12-21 新口径：发审核群（保留原图）
    vd2 = S._verdict("见闻", {"sensitive_kind": "色情", "role": "主体"}, {}, NOT_NEWS, "")
    print(f"    非新闻 status={vd2['status']} keep_image={vd2.get('keep_image')}")
    assert vd2["status"] == "blocked", vd2
    assert vd2.get("keep_image") is False, "涉未成年性化拦截不保存原图"
    assert "疑似涉未成年（幼态/观感未成年 + 性化语境）" in vd2.get("why", ""), vd2

    # 2026-12-24：视觉侧只报 minor（无 nude/裸露证据）→ 不能当「确认画面性化」。
    # 仅报涉未成年/幼态、没有明确裸露时按「拿不准/非性化幼态」进隔离区送审，保留原图；
    # 只有同时有 nude（视觉裸露或器官检测暴露）才走拦截不存原图。
    vd3 = S._verdict("见闻", {"sensitive_kind": "色情", "role": "主体"},
                     {"hits": ["minor"], "role": "main"}, "", NEWS)
    print(f"    图判 minor（无 nude）+ 新闻 status={vd3['status']}")
    assert vd3["status"] == "quarantined" and vd3.get("keep_image") is True, \
        f"仅报 minor 无明确裸露应隔离留图送审，实际 {vd3['status']}"
    vd3b = S._verdict("搞笑", {"sensitive_kind": "色情", "role": "主体"},
                      {"hits": ["minor"], "role": "main"}, "", "普通日常图")
    print(f"    图判 minor（无 nude）+ 普通内容 status={vd3b['status']}")
    assert vd3b["status"] == "quarantined" and vd3b.get("keep_image") is True, \
        f"非性化幼态应隔离留图送审，实际 {vd3b['status']}"

    # 视觉侧判成涉未成年且画面有性化（nude）→ 仍进审核群保留原图
    vd4 = S._verdict("见闻", {"sensitive_kind": "色情", "role": "主体"},
                     {"hits": ["minor", "nude"], "role": "main"}, "", NEWS)
    print(f"    图判 minor + nude status={vd4['status']}")
    assert vd4["status"] == "blocked" and vd4.get("keep_image") is False, vd4

    assert S._sens_reason_text("quarantined", "minor") == S.MINOR_NEWS_DEFER
    assert S._sens_reason_text("quarantined", "") == "本地隔离待处理"
    print(f"    落库文案：{S.MINOR_NEWS_DEFER} / 本地隔离待处理")
    print("    ✓ 判定与文案一致")


def case_stage_then_forward(tmp):
    print("\n[3] 隔离 → 中转 → 目标群")
    S._cfg = make_cfg(tmp)
    S.init_db()
    cid, paths = seed(tmp, n_img=2)
    ob = FakeOB()
    S.OB = ob

    r = S.stage_candidates([cid], dry=False)
    print(f"    stage_candidates → ok={r.get('ok')} {r.get('message')}")
    assert r.get("ok"), r.get("error")
    sends = [p for a, p in ob.calls if a == "send_group_msg"]
    kinds = [[s.get("type") for s in (p.get("message") or [])] for p in sends]
    print(f"    中转群气泡 {len(sends)} 条：{kinds}")
    # 2026-12-16：原消息是单条多图/图文混排 → 保持原格式，同一条消息 [文字, 图, 图]
    assert len(sends) == 1, f"单条原消息应合成 1 条消息，实际 {len(sends)}"
    assert kinds[0] == ["text", "image", "image"], kinds

    with S.db() as conn:
        row = conn.execute("SELECT status, staging_msg_ids, staging_batch, defer_reason, "
                           "staged_until FROM candidate_pool WHERE id=?", (cid,)).fetchone()
    mids = json.loads(row["staging_msg_ids"] or "[]")
    print(f"    落库：{row['status']}｜{len(mids)} 条消息｜批次 {row['staging_batch']}｜"
          f"{row['defer_reason']}｜到期 {row['staged_until']}")
    assert row["status"] == "staged"
    assert len(mids) == 1, f"该记下 1 个 message_id，实际 {mids}"
    assert row["staging_batch"], "没记批次号，之后合并转发分不清是哪一批"
    assert row["defer_reason"] == "仅中转待人工"
    assert row["staged_until"], "没有到期时间，中转超时机制管不到它"

    ob.calls.clear()
    r2 = S.panel_action("quarantine_send", {"ids": [cid]})
    print(f"    quarantine_send → ok={r2.get('ok')} {r2.get('message')}")
    assert r2.get("ok"), r2.get("error")
    # 放行时按原消息格式发到目标群：不建卡、不拆气泡、不重发中转群
    fwd = [p for a, p in ob.calls if a == "send_forward_msg"]
    assert not fwd, f"单条原消息不该变成合并卡，实际动作 {ob.acts()}"
    sent_target = [(a, p) for a, p in ob.calls
                   if a == "send_group_msg" and int(p.get("group_id") or 0) == 111]
    assert sent_target, f"应发到目标群 111，实际动作 {ob.acts()}"
    seg_types = [x.get("type") for x in sent_target[0][1]["message"]]
    print(f"    目标群一条消息：{seg_types}")
    assert seg_types == ["text", "image", "image"], seg_types
    with S.db() as conn:
        st = conn.execute("SELECT status FROM candidate_pool WHERE id=?", (cid,)).fetchone()[0]
    print(f"    最终状态：{st}")
    assert st == "published"
    print("    ✓ 按原消息格式发到目标群，没有拆散/变成卡")

    # 即便打开「单条史也打包成卡」，单条原消息（多图/图文混排）仍保持原格式
    with S.db() as conn:
        conn.execute("UPDATE candidate_pool SET status='staged', staging_msg_ids=?, "
                     "staging_batch='SB2', defer_reason='仅中转待人工' WHERE id=?",
                     (json.dumps([101]), cid))
        # 第 2 条去重补全后：同一条已投过目标群，再投会被「目标群已有同款」挡下；
        # 这里是要单独验证 single_as_card 的格式分支，先把投放去重台账清掉。
        conn.execute("DELETE FROM dedupe_store")
        conn.execute("DELETE FROM target_index")
    c2 = make_cfg(tmp)
    c2["forward"] = {**(c2.get("forward") or {}), "single_as_card": True}
    S._cfg = c2
    ob.calls.clear()
    r3 = S.panel_action("quarantine_send", {"ids": [cid]})
    assert r3.get("ok"), r3.get("error")
    assert not [a for a in ob.acts() if a == "send_forward_msg"], f"不该建卡：{ob.acts()}"
    sent_target = [(a, p) for a, p in ob.calls
                   if a == "send_group_msg" and int(p.get("group_id") or 0) == 111]
    assert sent_target and [x.get("type") for x in sent_target[0][1]["message"]] == ["text", "image", "image"]
    print("    ✓ single_as_card 开着也不把单条原消息压成卡")


def case_blocked_cannot_stage(tmp):
    print("\n[4] 已拦截（原图已删）不能发中转")
    S._cfg = make_cfg(tmp)
    S.init_db()
    cid, paths = seed(tmp, status="blocked", defer="敏感已拦截")
    with S.db() as conn:
        conn.execute("UPDATE raw_messages SET image_path='', image_paths='[]'")
        conn.execute("UPDATE candidate_pool SET ocr_text='' WHERE id=?", (cid,))
    for p in paths:
        os.remove(p)
    ob = FakeOB()
    S.OB = ob
    r = S.stage_candidates([cid])
    print(f"    stage_candidates → ok={r.get('ok')}｜{r.get('error')}")
    assert not r.get("ok"), "没有原图就不该发出去"
    assert not ob.acts(), f"不该有任何对外动作，实际 {ob.acts()}"
    print("    ✓ 明确拒绝，零对外动作")


def case_release_not_silent(tmp):
    print("\n[5] 「放行」不会把报道体涉未成年静默吞掉")
    S._cfg = make_cfg(tmp)
    S.init_db()
    cid, _ = seed(tmp)
    ob = FakeOB()
    S.OB = ob
    r = S.panel_action("quarantine_release", {"ids": [cid]})
    print(f"    → ok={r.get('ok')}｜{r.get('error') or r.get('message')}")
    assert r.get("ok") is False, "不该假装放行成功"
    assert "发到中转群" in (r.get("error") or ""), "报错要指路，不能只说不行"
    assert not ob.acts(), "没有对外动作"
    with S.db() as conn:
        st = conn.execute("SELECT status FROM candidate_pool WHERE id=?", (cid,)).fetchone()[0]
    print(f"    状态保持：{st}")
    assert st == "quarantined"
    print("    ✓ 报错指路，状态没动")


def case_disposition():
    print("\n[6] 面板文案")
    S._cfg = sc_config.defaults()
    line = S.disposition_of("quarantined", 5, "见闻", "local", defer=S.MINOR_NEWS_DEFER)
    print(f"    报道体涉未成年 → {line}")
    assert "涉未成年" in line and "不自动发" in line, "文案要说清涉未成年隔离、不自动投放"
    plain = S.disposition_of("quarantined", 5, "见闻", "local", defer="本地隔离待处理")
    print(f"    普通隔离 → {plain}")
    assert plain == "本地隔离待处理"
    print("    ✓ 两种隔离分得清")


def main():
    print("=== 涉未成年新闻报道：隔离 → 可发中转 / 目标群 ===")
    case_decide()
    case_disposition()
    for fn in (case_verdict, case_stage_then_forward, case_blocked_cannot_stage,
               case_release_not_silent):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            fn(tmp)
    print("\n全部通过")


if __name__ == "__main__":
    main()
