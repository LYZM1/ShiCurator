# -*- coding: utf-8 -*-
"""回归：F 批的投放闸门 + P 批的隐私去标识。

覆盖测试清单里此前没有自动化的几条：
  F-1  stage_first 开着但中转为空 → 一条都不发（宁可停，不能悄悄直投）
  F-2  forward_mode=direct 但源消息不是合并卡 → 不直转（否则带出原作者）
  F-3  plain 模式带图 → 文字一条、图片一条
  P-3  anonymize 抹昵称与正文里的号码，且不误伤 5 位以内的日常数字
  P-5  合并转发里同一个人的编号固定（不会同一人两个号）
  P-8  privacy 段只有三个键；旧的顶层 anonymize 会迁过去
  F-4  导出的 config.yaml 里搜不到任何敏感词
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import sc_lex
import shicurator as S


class FakeOB:
    def __init__(self, forwards=None):
        self.calls = []
        self.forwards = forwards or {"nodes": []}

    def call(self, act, data=None, timeout=30):
        self.calls.append((act, data or {}))
        if act == "get_forward_msg":
            return {"messages": self.forwards.get("nodes", [])}
        if act in ("send_group_msg", "send_private_msg", "send_forward_msg"):
            return {"message_id": len(self.calls) + 100}
        if act in ("forward_group_single_msg", "forward_friend_single_msg"):
            return {"message_id": 999}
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
        "staging_only": False,
        "stage_first": True,
        "forward_mode": "plain",
        "image_send_delay_ms": 0,
        "max_images_publish": 3,
        "delete_images_after_send": False,
        "dry_run": False,
        "score_threshold": 5,
        "max_per_source_per_day": 50,
        "max_publish_per_day": 50,
        "legal": {"accepted": True},
        "categories": {"搞笑": {"enabled": True, "weight": 1.0, "min_score": None}},
        "publish": {"scheduled": {"enabled": False, "windows_text": ["00:00-23:59"],
                                  "quiet_text": []}},
    })
    cfg.update(kw)
    return cfg


def seed(text="一条测试内容", fwd_nodes="[]", source_msg_id=None, image_path="",
         status="pending", category="搞笑", score=8):
    with S.db() as conn:
        cur = conn.execute(
            "INSERT INTO raw_messages (source_group,message_type,content_text,image_path,image_paths,"
            "video_urls,forward_nodes,source_msg_id,forward_summary,msg_hash,status,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'))",
            (222, "text", text, image_path, json.dumps([image_path] if image_path else []), "[]",
             fwd_nodes, source_msg_id, "", os.urandom(6).hex(), "new"))
        raw_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO candidate_pool (raw_message_id,category,score,reason,roast,source_group,"
            "status,created_at,share,route,engine,token_saved,tags) "
            "VALUES (?,?,?,?,?,?,?,datetime('now','localtime'),?,?,?,?,?)",
            (raw_id, category, score, "测试", "", 222, status, float(score), "local", "test", 0, ""))
        return int(cur.lastrowid)


class LogSpy:
    """接住 log()：测试里日志既进文件也进控制台，直接抓函数最省事。"""

    def __init__(self):
        self.lines = []
        self._orig = S.log

    def __enter__(self):
        S.log = lambda msg: self.lines.append(str(msg))
        return self

    def __exit__(self, *exc):
        S.log = self._orig
        return False

    def text(self):
        return "\n".join(self.lines)


def case_stage_first_without_group(tmp):
    print("\n[F-1] stage_first 开着但没填中转群 → 暂停投放")
    S._cfg = make_cfg(tmp, staging_group=0)
    S.init_db()
    seed()
    ob = FakeOB()
    S.OB = ob
    with LogSpy() as spy:
        ok = S.publish_one(quiet=True)
    print(f"    publish_one → {ok}｜动作 {ob.acts()}")
    assert not ok, "没有中转群就不该发成功"
    assert not ob.acts(), f"不该有任何对外动作，实际 {ob.acts()}"
    print("    日志：", spy.text()[:80])
    assert "暂停投放" in spy.text(), "日志没说清为什么停"
    print("    ✓ 一条都没发，日志说明了原因")


def case_direct_skips_plain(tmp):
    print("\n[F-2] direct 模式 + 普通消息 → 不直转")
    S._cfg = make_cfg(tmp, stage_first=False, staging_only=False, forward_mode="direct")
    S.init_db()
    seed(text="普通消息，不是合并卡", fwd_nodes="[]", source_msg_id=12345)
    ob = FakeOB()
    S.OB = ob
    S.publish_one(quiet=True)
    acts = ob.acts()
    print(f"    动作 {acts}")
    assert "forward_group_single_msg" not in acts, "普通消息直转会带出原发送者昵称"
    assert "send_group_msg" in acts, "该退回普通发送"
    print("    ✓ 没直转，按普通消息发出去")


def case_plain_with_image(tmp):
    print("\n[F-3] 没有中转群时 plain 逐条发 → 文字一条、图片一条")
    # 只有不配中转群时才会走「逐张发图」那条路；配了中转群一律先打包成卡片
    S._cfg = make_cfg(tmp, staging_group=0, stage_first=False, staging_only=False,
                      forward_mode="plain")
    S.init_db()
    os.makedirs(S._cfg["image_dir"], exist_ok=True)
    img = os.path.join(S._cfg["image_dir"], "t.png")
    from PIL import Image
    Image.new("RGB", (32, 32), (200, 30, 30)).save(img)
    seed(text="带图的正文", image_path=img)
    ob = FakeOB()
    S.OB = ob
    S.publish_one(quiet=True)
    sends = [p for a, p in ob.calls if a == "send_group_msg"]
    print(f"    send_group_msg × {len(sends)}")
    for p in sends:
        segs = p.get("message") or []
        kinds = [s.get("type") for s in segs] if isinstance(segs, list) else ["<str>"]
        print("      ", kinds)
    assert len(sends) >= 2, f"文字和图片该分两条，实际 {len(sends)} 条"
    assert "send_forward_msg" not in ob.acts(), "plain 不该建卡"
    print("    ✓ 文字与图片分别发出，没建卡")


def case_anonymize(tmp):
    print("\n[P-3] 抹昵称与号码，不误伤日常数字")
    S._cfg = make_cfg(tmp, privacy={"anonymize_sender": True, "strip_qq_number": True,
                                    "keep_raw_source_text": False})
    cases = [
        ("张三说他明天不来", 123456789, "张三", "某群友说他明天不来"),
        ("私聊我 QQ:123456789", 123456789, "张三", "私聊我 某群友"),
        ("群号 987654321 速进", 123456789, "张三", "某群友 速进"),
        ("我今天走了 12345 步", 123456789, "张三", "我今天走了 12345 步"),
        ("2026 年的第一场雪", 123456789, "张三", "2026 年的第一场雪"),
    ]
    for src, sender, nick, want in cases:
        got = S.anonymize(src, sender, nick)
        flag = "OK  " if got == want else "FAIL"
        print(f"    {flag}「{src}」→「{got}」")
        assert got == want, f"期望「{want}」，实际「{got}」"
    # 关掉匿名后昵称要回来
    S._cfg["privacy"]["anonymize_sender"] = False
    back = S.anonymize("张三说他明天不来", 123456789, "张三")
    print(f"    关掉匿名 →「{back}」")
    assert "张三" in back, "关掉开关后昵称应该回来"
    # 号码开关也关掉
    S._cfg["privacy"]["strip_qq_number"] = False
    keep = S.anonymize("群号 987654321 速进", 1, "")
    print(f"    关掉号码抹除 →「{keep}」")
    assert "987654321" in keep
    print("    ✓ 两个开关各自独立生效")


def case_alias_per_person(tmp):
    print("\n[P-5] 合并转发里同一个人的编号固定")
    S._cfg = make_cfg(tmp, privacy={"anonymize_sender": True, "strip_qq_number": True,
                                    "keep_raw_source_text": False})
    nodes = [
        {"sender": {"user_id": 501, "nickname": "老王"},
         "message": [{"type": "text", "data": {"text": "第一句"}}]},
        {"sender": {"user_id": 502, "nickname": "小李"},
         "message": [{"type": "text", "data": {"text": "第二句"}}]},
        {"sender": {"user_id": 501, "nickname": "老王"},
         "message": [{"type": "text", "data": {"text": "又是我"}}]},
    ]
    ob = FakeOB({"nodes": nodes})
    S.OB = ob
    text, imgs, vids, out_nodes = S.compress_forward({"type": "forward", "data": {"id": "abc"}})
    print("    压缩结果：")
    for line in text.splitlines():
        print("      ", line)
    # 2026-11-29：统一叫「群友N」。以前这里写「用户N」，跟节点名「群友N」
    # 对不上，同一个气泡里能看到「群友1：用户1：…」。
    assert "群友1：第一句" in text and "群友2：第二句" in text and "群友1：又是我" in text, text
    assert "用户" not in text, "不该再出现「用户N」"
    assert "老王" not in text and "501" not in text, "昵称/QQ 号不该出现在卡片里"
    print("    ✓ 同一个人始终是「群友1」")


def case_privacy_schema(tmp):
    print("\n[P-8] privacy 段只有三个键，旧键会迁移")
    cfg = sc_config.defaults()
    keys = sorted((cfg.get("privacy") or {}).keys())
    print("    默认键：", keys)
    assert keys == ["anonymize_sender", "keep_raw_source_text", "strip_qq_number"], keys
    # 旧配置：顶层 anonymize=true，privacy 里没写
    raw = {"anonymize": True, "privacy": {"strip_qq_number": True}}
    norm = sc_config.normalize(raw)
    got = norm["privacy"]["anonymize_sender"]
    print(f"    旧 anonymize=true → privacy.anonymize_sender={got}")
    assert got is True, "旧开关没有迁移过来"
    raw2 = {"anonymize": False, "privacy": {"anonymize_sender": True}}
    norm2 = sc_config.normalize(raw2)
    print(f"    旧 fals + 新 true → {norm2['privacy']['anonymize_sender']}")
    assert norm2["privacy"]["anonymize_sender"] is True, "两者任一为开就该为开"
    print("    ✓ 只剩一个开关，旧值不丢")


def case_no_sensitive_words(tmp):
    print("\n[F-4] 导出的 config.yaml 里没有敏感词")
    cfg = sc_config.defaults()
    path = os.path.join(tmp, "dump.yaml")
    sc_config.save(cfg, path)
    with open(path, "r", encoding="utf-8") as fh:
        dumped = fh.read()
    words = [w for w in sc_lex.defaults("sensitive") if len(w) >= 2]
    # 只看真正的配置值：注释里为了解释「邪教怎么处理」会提到某个词，那不是词表泄漏
    # 敏感细分类别名（政治/色情/.../邪教）是审核通知模式的标签，不是敏感词表泄漏
    body = "\n".join(ln for ln in dumped.splitlines()
                     if not ln.lstrip().startswith("#") and "sensitive_kinds" not in ln)
    # 只报条数和序号，不把词本身打出来（终端/日志里也不该出现这些东西）
    leaked = [i for i, w in enumerate(words) if w in body]
    print(f"    抽查内置敏感词 {len(words)} 个 → 配置值里命中 {len(leaked)} 个"
          + (f"（序号 {leaked[:5]}）" if leaked else ""))
    assert words, "敏感词表读空了，这个用例等于没跑"
    assert not leaked, f"有 {len(leaked)} 个敏感词写进了配置文件（序号 {leaked[:5]}）"
    for key in ("sensitive_words", "extra_sensitive"):
        assert key not in dumped, f"配置里不该出现 {key}"
    print("    ✓ 一个都没漏，配置里也没有承载敏感词的字段")


def main():
    print("=== F 批投放闸门 + P 批隐私 ===")
    for fn in (case_stage_first_without_group, case_direct_skips_plain, case_plain_with_image,
               case_anonymize, case_alias_per_person, case_privacy_schema, case_no_sensitive_words):
        # Windows 上 sqlite 连接要等 GC 才关，临时目录可能删不掉，不影响结论
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            fn(tmp)
    print("\n全部通过")


if __name__ == "__main__":
    main()
