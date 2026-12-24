# -*- coding: utf-8 -*-
"""回归：载入了本地模型却还是「离线 + 云端定稿」，以及评论区被当成影视截图。

用户实测（2026-11-30 22:45）：
  「载入后，面板的本地模型状态未更新」→ 顶栏挂着「本地模型离线」，
    候选卡写着「云端定稿」，改了显存阈值也没用。
  「评论区会被误判成影视截图」→ B 站动态的评论列表被钉成影视截图。

两层根因，都不是「模型不行」：

  [400] LM Studio（新版 llama.cpp）只认 response_format=json_schema / text。
        探活那次请求带的是 json_object，服务直接回
        「400 Client Error: 'response_format.type' must be 'json_schema' or 'text'」。
        detect() 因此判离线 → 每条消息退回启发式（看不见图）→ 全部改送云端。
        面板上就是「明明载入了还是离线 + 云端定稿」。
  [慢]  配置里写死的裁判是个 7B，在 8G 卡上和 3B VL 挤在一起时一次调用 80 秒，
        超过 25 秒超时 → 同样退回启发式 → 同样改送云端。
        于是补一条：只认「上次真干成过」的模型，超时就换已加载的，并记住。

覆盖：
  [1] json_object 被 400 时自动换 json_schema，成功后记住，下次不再白试
  [2] 探活（json_mode=False）不许把「结构化输出方式」的缓存写成 none
  [3] 模型吐「category: 搞笑；score: 4」这种半 JSON 也能解析
  [4] 裁判候选：没加载的不先用；干成过的排第一
  [5] 面板状态：端口刚开就自己重探，推理超时不折腾面板
  [6] 评论区版面（左对齐 + 时间戳/回复）= 文字列表，不是弹幕
  [7] 文字列表 + 深色上下边 → 不再判成影视截图
  [8] 模型说是影视截图，但版面是文字列表 → 改判 见闻，不锁名
  [9] 卡片上写清「本地判了几分、为什么还上云」（本地 5.0 → 云端 7 / 规则初筛 3.7）
  [10] 本地证据已经判死/必进隔离的图，不再白花一次云端
  [11] 思考型模型的预算被 reasoning 吃光时自动加预算重试，不读成「模型不会」
  [12] 服务不认 enable_thinking 时去掉字段重试并记住，不每次撞 400
  [13] 「本地模型离线」按真实原因说：超时 / 思考截断 / 没启动
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import sc_local
import sc_screen
import shicurator as S

OK = 0


def ok(msg):
    global OK
    OK += 1
    print(f"  ok  {msg}")


class FakeResp:
    def __init__(self, code, payload=None):
        self.status_code = code
        self._payload = payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def fake_requests(handler):
    """把 sc_local 里的 requests.post 换成 handler，返回调用记录。"""
    calls = []

    def post(url, json=None, timeout=None):  # noqa: A002
        calls.append(json or {})
        return handler(json or {}, len(calls))

    sc_local.requests = types.SimpleNamespace(
        post=post,
        get=lambda *a, **k: FakeResp(500),
    )
    return calls


# ---------------------------------------------------------------- [1]
def case_json_schema_fallback():
    print("\n[1] 服务不认 json_schema 时自动换 json_object，并记住")
    real = sc_local.requests
    try:
        base = "http://127.0.0.1:1234"
        sc_local._JSON_MODE.clear()

        def handler(payload, n):
            rf = payload.get("response_format") or {}
            if rf.get("type") == "json_schema":
                return FakeResp(400, {"error": "'response_format.type' must be 'json_object' or 'text'"})
            return FakeResp(200, {"choices": [{"message": {"content": '{"category":"搞笑","score":7}'}}]})

        calls = fake_requests(handler)
        got = sc_local._chat_raw("打分", {"base": base, "model": "m"}, system="s")
        print(f"    第一次：{len(calls)} 次请求，返回 {got}")
        assert "搞笑" in got, got
        assert len(calls) == 2, "撞了 400 就该换一种写法再发一次"
        assert sc_local._JSON_MODE.get(base) == "object", sc_local._JSON_MODE

        n_before = len(calls)
        sc_local._chat_raw("打分", {"base": base, "model": "m"}, system="s")
        print(f"    第二次：{len(calls) - n_before} 次请求")
        assert len(calls) - n_before == 1, "记住了还每次先撞一次 400，等于每次多花两个来回"
        ok("400 自动降档 + 记忆，不再每次都白试")

        # 缓存里记的写法后来失效了（服务升级/换版本）：不许直接报错
        sc_local._JSON_MODE[base] = "schema"
        calls.clear()
        got = sc_local._chat_raw("打分", {"base": base, "model": "m"}, system="s")
        print(f"    缓存失效后：{len(calls)} 次请求，返回 {got}")
        assert "搞笑" in got and sc_local._JSON_MODE.get(base) == "object", sc_local._JSON_MODE
        ok("缓存里的写法失效时会重新挨个试，不会把好服务判成坏的")
    finally:
        sc_local.requests = real
        sc_local._JSON_MODE.clear()


# ---------------------------------------------------------------- [2]
def case_probe_does_not_poison_cache():
    print("\n[2] 探活那次（json_mode=False）不许把缓存写成 none")
    real = sc_local.requests
    try:
        base = "http://127.0.0.1:9"
        sc_local._JSON_MODE.clear()
        fake_requests(lambda p, n: FakeResp(200, {"choices": [{"message": {"content": "ok"}}]}))
        sc_local._chat_raw("回复 ok", {"base": base, "model": "m"}, system="只回复 ok",
                           json_mode=False, max_tokens=16)
        print(f"    探活后缓存 = {sc_local._JSON_MODE}")
        assert base not in sc_local._JSON_MODE, "探活把正式调用也带成了「不支持结构化输出」"
        ok("探活不污染正式调用的结构化输出方式")
    finally:
        sc_local.requests = real
        sc_local._JSON_MODE.clear()


# ---------------------------------------------------------------- [3]
def case_loose_json():
    print("\n[3] 半 JSON 也能解析")
    raw = "category: 搞笑；tags: 三次元图, 看剧；score: 4; why: 同事间日常；keywords: 办公室, 同事"
    got = sc_local._parse_json(raw)
    print(f"    → {got}")
    assert got.get("category") == "搞笑" and got.get("score") == 4, got
    assert isinstance(got.get("tags"), list) and got["tags"], got
    # 真 JSON 仍然走原路
    assert sc_local._parse_json('{"category":"见闻","score":6}')["score"] == 6
    # 什么都没有就不要瞎编一个
    assert sc_local._parse_json("好的，我明白了") == {}
    ok("小模型的半 JSON 不再被当成「模型没返回 JSON」")


# ---------------------------------------------------------------- [4]
def case_judge_candidates():
    print("\n[4] 裁判候选顺序：没加载的不先用，干成过的排第一")
    st = {"loaded": ["qwen2.5-vl-3b-instruct", "qwen2.5-7b-instruct"]}
    sc_local._RUNTIME_JUDGE.clear()
    got = sc_local._judge_candidates(st, "qwen2.5-vl-3b-instruct", "b1")
    print(f"    已加载 & 配置一致 → {got}")
    assert got[0] == "qwen2.5-vl-3b-instruct", got

    # 配了个压根没加载的（8G 卡上现拉 7B 要一分多钟）：先让已加载的干活
    got = sc_local._judge_candidates({"loaded": ["qwen2.5-vl-3b-instruct"]},
                                     "llama-3.1-8b", "b2")
    print(f"    配置的没加载 → {got}")
    assert got[0] == "qwen2.5-vl-3b-instruct", got
    assert "llama-3.1-8b" not in got, "现拉一个没加载的模型，就是把一条消息卡死一分多钟"

    # 记住上次干成的：7B 名单里在，但上次超时了，换成 3B 之后要排在前面
    sc_local._RUNTIME_JUDGE["b3"] = "qwen2.5-vl-3b-instruct"
    got = sc_local._judge_candidates({"loaded": ["qwen2.5-vl-3b-instruct", "qwen2.5-7b-instruct"]},
                                     "qwen2.5-7b-instruct", "b3")
    print(f"    上次 7B 超时过 → {got}")
    assert got[0] == "qwen2.5-vl-3b-instruct", got
    sc_local._RUNTIME_JUDGE.clear()
    ok("候选顺序按「能不能立刻干活」排，不按配置硬来")


# ---------------------------------------------------------------- [5]
def case_status_auto_probe():
    print("\n[5] 面板状态栏：端口刚开能自己发现，别等三分钟缓存")
    import time as _t
    real = sc_local.detect
    calls = []
    try:
        sc_local.detect = lambda cfg=None, force=False: (calls.append(force) or
                                                         {"ok": True, "checked_at": _t.time()})
        sc_local._STATUS.update({"ok": False, "error": "候选地址都没在听：http://127.0.0.1:1234 (端口没开)",
                                 "checked_at": _t.time() - 60})
        st = sc_local.status_cached(cfg={}, auto=True)
        print(f"    上次是端口没开 → 重探 {len(calls)} 次，现在 ok={st['ok']}")
        assert calls and st["ok"] is True, (calls, st)

        # 上次是超时/模型报错：别每 12 秒再卡一次，等缓存自然过期
        calls.clear()
        sc_local._STATUS.update({"ok": False, "error": "ReadTimeout: 推理超时",
                                 "checked_at": _t.time() - 60})
        sc_local.status_cached(cfg={}, auto=True)
        print(f"    上次是超时 → 重探 {len(calls)} 次")
        assert not calls, "面板状态栏每 12 秒重探一次要 30 秒的推理，页面会以为卡死了"
        ok("该重探的才重探：端口通了立刻亮灯，推理超时不折腾面板")
    finally:
        sc_local.detect = real


def _comment_boxes():
    """B 站动态评论区：一列左对齐的文字，带时间戳和「回复」。"""
    texts = ["AAA 发布了动态", "22小时前 河南", "回复", "这瓜我吃了三天", "11-30 21:12",
             "楼主说得对", "回复", "展开 3 条回复", "5小时前", "赞同", "确实", "举报"]
    boxes = []
    for i, t in enumerate(texts):
        y = 0.10 + i * 0.065
        boxes.append({"text": t, "box": [0.08, y, 0.86, y + 0.03]})
    return boxes


def _danmaku_boxes():
    """真弹幕：左右乱起、宽度不一、纵向铺满。"""
    texts = ["哈哈哈哈", "这也太真实了", "前方高能", "awsl", "笑不活了", "什么鬼",
             "打卡", "第一次看", "泪目", "来了来了", "up主加油", "好家伙"]
    xs = [0.62, 0.12, 0.45, 0.78, 0.05, 0.33, 0.88, 0.20, 0.55, 0.70, 0.15, 0.40]
    boxes = []
    for i, (t, x) in enumerate(zip(texts, xs)):
        y = 0.06 + i * 0.07
        boxes.append({"text": t, "box": [x, y, x + 0.16, y + 0.028]})
    return boxes


def case_text_list_vs_danmaku():
    print("\n[6] 评论区版面 ≠ 弹幕")
    tl = sc_screen._text_list(_comment_boxes())
    print(f"    评论区 → {tl}")
    assert tl["ok"] is True, tl
    dm = sc_screen._danmaku(_comment_boxes(), None)
    print(f"    同一屏的弹幕判定 → ok={dm['ok']}")
    assert dm["ok"] is False, "评论区 12 框、纵跨 83%、字还小，老判据三项全中"

    dm2 = sc_screen._danmaku(_danmaku_boxes(), None)
    print(f"    真弹幕 → ok={dm2['ok']} spread={dm2['spread']}")
    assert dm2["ok"] is True, "真弹幕不能被误杀，否则视频截图又会漏出去"

    # OCR 把版面切碎了、看不出左对齐：靠「回复/展开」这类字样兜底
    messy = [{"text": t, "box": [x, y, x + 0.2, y + 0.03]}
             for t, x, y in (("这瓜保熟", 0.1, 0.2), ("回复", 0.7, 0.3), ("展开 3 条回复", 0.55, 0.45),
                             ("楼主说得对", 0.2, 0.6), ("举报", 0.85, 0.7))]
    tl2 = sc_screen._text_list(messy)
    print(f"    切碎的版面 → {tl2}")
    assert tl2["ok"] is True and "列表字样" in tl2["why"], tl2

    # 连发的第二张图没有坐标：只剩 OCR 全文这一条线索
    tl3 = sc_screen._text_list([], "楼主 说得对 回复 展开 3 条回复 举报")
    print(f"    无坐标、只有全文 → {tl3}")
    assert tl3["ok"] is True and "无坐标" in tl3["why"], tl3
    # 纯版面兜底：一张 X 推文截图，一个「回复/展开」都没有，只有一整块左对齐正文。
    # 2026-12-05 实测：10 框、纵跨 88%、中位字高 0.052，被老判据当成满屏弹幕，
    # 于是「没有可转述的台词」直接压死。真弹幕的左侧对齐率实测只有 0.15~0.27。
    tweet = [{"text": t, "box": [x, y, x + w, y + 0.07]} for t, x, y, w in (
        ("hsn.bot", 0.106, 0.018, 0.10), ("@hsn8086xe·20小時", 0.243, 0.021, 0.26),
        ("由@hsn8086自動發送", 0.141, 0.079, 0.27),
        ("口角真的很奇怪，因为有人足够信任你", 0.120, 0.440, 0.83),
        ("才会把一根由柔软肌肉和动脉组成的高", 0.120, 0.547, 0.84),
        ("度敏感的无骨肉棒插进一个本质上是由", 0.118, 0.642, 0.84),
        ("轴质刀片制成的捕熊夹", 0.119, 0.740, 0.49),
        ("3,186", 0.536, 0.896, 0.06), ("25萬", 0.698, 0.891, 0.09),
        ("勺口", 0.893, 0.887, 0.08))]
    tl4 = sc_screen._text_list(tweet)
    dm4 = sc_screen._danmaku(tweet, None)
    print(f"    推文整块正文 → 列表={tl4['ok']}（{tl4['why']}） 弹幕={dm4['ok']}")
    assert tl4["ok"] is True and "左对齐文字块" in tl4["why"], tl4
    assert dm4["ok"] is False, "推文正文又被当成满屏弹幕了"

    ok("左对齐文字列表不再冒充弹幕，真弹幕照旧")


# ---------------------------------------------------------------- [6]
def case_screen_veto():
    print("\n[7] 评论区截图 + 深色上下边 → 不判影视截图")
    import tempfile
    from PIL import Image

    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "bili.png")
    im = Image.new("RGB", (1600, 1000), (60, 62, 70))
    for y in range(0, 80):                      # 上下各 8% 近黑边，模拟深色背景
        for x in range(0, 1600, 4):
            im.putpixel((x, y), (8, 8, 10))
            im.putpixel((x, 999 - y), (8, 8, 10))
    im.save(path)

    cfg = sc_config.defaults()
    cfg["screenshot"]["mode"] = "needs_punchline"
    recon = {"boxes": _comment_boxes(), "text": " ".join(b["text"] for b in _comment_boxes())}
    r = sc_screen.screen(path, recon, cfg)
    print(f"    hit={r['hit']} text_list={r['text_list']} hits={r['hits']} why={r['why']}")
    assert r["text_list"] is True, r
    assert r["hit"] is False, "评论区截图又被判成影视截图了"
    ok("版面判据否决了「满屏弹幕 + 黑边」这条误伤路径")


# ---------------------------------------------------------------- [7]
def case_lock_renames():
    print("\n[8] 模型说是影视截图，但版面是文字列表 → 改判 见闻")
    S._cfg = sc_config.defaults()
    ss = {"hit": False, "text_list": True, "hits": [], "why": "文字列表截图"}
    cat, locked, why = S._screenshot_lock("影视截图", "评论区一片玩梗，气氛很好", ss)
    print(f"    → {cat} / locked={locked} / {why}")
    assert cat == "见闻" and locked is False, (cat, locked)
    # 真剧照（本地命中）照旧锁死
    ss2 = {"hit": True, "text_list": False, "hits": ["黑边 5%/5%"], "why": "影视截图"}
    cat2, locked2, _ = S._screenshot_lock("影视截图", "", ss2)
    assert cat2 == "影视截图" and locked2 is True, (cat2, locked2)
    ok("评论区截图不再顶着影视截图的名头发出去，真剧照不受影响")


def case_route_why():
    print("\n[9] 卡片要能说清「本地在跑，为什么还上云」")
    # ① 本地真判了 5.0，正好踩谷时门槛 5.0 → 上云，这是配置在起作用
    why1 = S._route_why({"route": "api", "reason": "谷时5折，5.0 分达到 5.0 门槛，顺手精修"},
                        {"share": 5.0, "engine": "local:Qwen2.5-VL-3B"}, 7)
    print(f"    ① {why1}")
    assert "本地裁判（VLM） 5.0 分" in why1 and "云端定稿 7 分" in why1, why1
    assert "5.0 门槛" in why1, why1

    # ② 本地模型压根没答上来：必须说成「规则初筛」，别让人以为模型判了 3.7
    why2 = S._route_why({"route": "api",
                         "reason": S._local_fail_why(
                             {"engine": "heuristic(模型失败:ReadTimeout)", "ms": 25016}, True)},
                        {"share": 3.7, "engine": "heuristic(模型失败:ReadTimeout)"}, 6)
    print(f"    ② {why2}")
    assert "规则初筛（本地 VLM 未连） 3.7 分" in why2, why2
    assert "离线" not in why2, "超时说成离线，用户会对着一台正在跑的服务找断电原因"
    assert "超时" in why2, why2

    # ③ 落库的 engine 只说「云端」，所以本地那一票要单独存进 extra
    ev = S._evidence(None, None, None,
                     local={"share": 5.0, "score": 5.0, "score_kind": "model",
                            "engine": "local:Qwen2.5-VL-3B", "ms": 2100, "category": "二次元图"},
                     route_why=why1)
    print(f"    ③ extra={ev}")
    assert ev["local"]["engine"].startswith("local:") and ev["local"]["ms"] == 2100, ev
    assert ev["route_why"] == why1, ev
    # 没旁证时不要凭空生一个空 local 段（老库里那些行不需要）
    assert "local" not in S._evidence(None, None, None), "空 local 会覆盖掉「没有证据」这个事实"
    ok("本地分/粗估/路由原因都能落到卡片上")


def case_pre_verdict():
    print("\n[10] 已经判死/必进隔离的图，不再白花一次云端")
    S._cfg = sc_config.defaults()
    S._cfg.update({"targets": [{"kind": "group", "id": 111}], "score_threshold": 5})
    # 2026-12-17 新口径：分类关着=一刀切拦截；本用例测的是「开着时」的隔离/拦截分流
    for _k in ("色情", "暴力", "血腥", "政治"):
        S._cfg.setdefault("categories", {}).setdefault(_k, {})["enabled"] = True
    local = {"category": "二次元图", "share": 5.0, "sensitive_kind": "", "role": "",
             "engine": "local:Qwen2.5-VL-3B"}
    # 裸露 → 角色被强制提成主体 → 主体·色情 → 隔离区，云端给多少分都出不去
    vd = S._pre_verdict(local, {"hits": ["nude"], "role": ""}, "二次元图", "", "文字", 2)
    print(f"    nude → {vd['status']} / {vd['badge']}")
    assert vd and vd["status"] == "quarantined" and vd["role"] == "main", vd
    # 涉未成年（2026-12-21 第 12 条新口径）：仅命中 minor 时不再直接删图拦截，
    # 拿不准 → 隔离区（保留原图、推审核群人工确认）；只有图内文字等明确性化才拦。
    vd2 = S._pre_verdict(local, {"hits": ["minor"], "role": "side"}, "二次元图", "", "", 1)
    # 2026-12-24 新口径：仅报 minor（无明确裸露/性化证据）→ 按非性化幼态/拿不准进隔离区，
    # 保留原图推审核群人工确认，不再一刀切拦截删图
    assert vd2 and vd2["status"] == "quarantined" and vd2["minor"] is True, vd2
    assert "疑似涉未成年" in vd2.get("why", ""), vd2
    assert vd2.get("keep_image") is True, "仅 minor 无裸露不能拦截删原图"
    # 正常图（预筛什么都没报）：该上的云照上，不能被这条省成「本地粗判」
    assert S._pre_verdict(local, {"hits": [], "role": ""}, "二次元图", "", "", 1) is None
    # 「只是提到」级别的敏感字眼仍可发 → 不跳过，让云端看一眼分类
    assert S._pre_verdict({"category": "见闻", "share": 6.0}, {"hits": ["hate"], "role": "mention"},
                          "见闻", "", "", 1) is None
    ok("判死的省一次云端，没判死的一张不少")


def case_thinking_model():
    print("\n[11] 思考型模型：预算被 reasoning 吃光时自己加预算，别读成「模型不会」")
    real = sc_local.requests
    try:
        base = "http://127.0.0.1:1234"
        sc_local._JSON_MODE.clear()
        sc_local._NO_THINK.clear()
        state = {"n": 0}

        def handler(payload, n):
            state["n"] = n
            mt = int(payload.get("max_tokens") or 0)
            kw = (payload.get("chat_template_kwargs") or {}).get("enable_thinking")
            if n == 1:
                assert kw is False, f"第一次就该关思考，实际 {kw}"
                assert mt == 300, mt
                # 真实返回：正文空、思考写满 300 token、finish_reason=length
                return FakeResp(200, {"choices": [{
                    "message": {"content": "", "reasoning_content": "嗯，用户让我判断……"},
                    "finish_reason": "length"}]})
            assert mt > 300, f"重试要给更大预算，实际 {mt}"
            return FakeResp(200, {"choices": [{
                "message": {"content": '{"category":"二次元图","score":7}', "reasoning_content": ""},
                "finish_reason": "stop"}]})

        calls = fake_requests(handler)
        got = sc_local._chat_raw("打分", {"base": base, "model": "Qwen3.5-9B"}, system="s")
        print(f"    请求 {len(calls)} 次，返回 {got}，重试 max_tokens={calls[-1].get('max_tokens')}")
        assert "二次元图" in got, got
        assert len(calls) == 2, "空正文应当自动加预算重试一次，而不是直接判模型失败"
        ok("思考占满预算时自动重试，判分不再退化成启发式")
    finally:
        sc_local.requests = real
        sc_local._JSON_MODE.clear()
        sc_local._NO_THINK.clear()


def case_no_think_unsupported():
    print("\n[12] 服务不认 enable_thinking：去掉字段重试，并记住别每次都撞 400")
    real = sc_local.requests
    try:
        base = "http://127.0.0.1:1234"
        sc_local._JSON_MODE.clear()
        sc_local._NO_THINK.clear()

        def handler(payload, n):
            if "chat_template_kwargs" in payload:
                return FakeResp(400, {"error": "unknown field chat_template_kwargs"})
            return FakeResp(200, {"choices": [{
                "message": {"content": '{"category":"搞笑","score":6}'}, "finish_reason": "stop"}]})

        calls = fake_requests(handler)
        got = sc_local._chat_raw("打分", {"base": base, "model": "m"}, system="s")
        print(f"    第一次：{len(calls)} 次请求，返回 {got}，记住={sc_local._NO_THINK.get(base)}")
        assert "搞笑" in got, got
        assert sc_local._NO_THINK.get(base) is True, sc_local._NO_THINK

        n0 = len(calls)
        sc_local._chat_raw("打分", {"base": base, "model": "m"}, system="s")
        print(f"    第二次：{len(calls) - n0} 次请求")
        assert len(calls) - n0 == 1, "记住了还每次先撞一次 400，等于每条消息多花一个来回"
        ok("可选字段被拒不影响判分，也不会每次重犯")
    finally:
        sc_local.requests = real
        sc_local._JSON_MODE.clear()
        sc_local._NO_THINK.clear()


def case_fail_why():
    print("\n[13] 「本地模型离线」不再是无条件写死，按真实原因说")
    cases = [
        ({"engine": "heuristic(模型失败:ReadTimeout)", "ms": 25016}, "超时", ["离线"]),
        ({"engine": "heuristic(模型失败:ValueError)",
          "fail": "模型只输出了思考过程，正文被 max_tokens 截断"}, "思考", ["离线"]),
        ({"engine": "heuristic(本地模型离线)"}, "没在运行", []),
        ({"engine": "heuristic(模型失败:ValueError)", "fail": "模型没返回 JSON"}, "JSON", []),
    ]
    for local, must, must_not in cases:
        why = S._local_fail_why(local, True)
        print(f"    {local.get('engine')} → {why}")
        assert must in why, (local, why)
        for w in must_not:
            assert w not in why, f"{local} 被说成了「{w}」：{why}"
        assert "改送云端看图" in why, why
    # 本地真判了就别编理由
    assert S._local_fail_why({"engine": "local:Qwen3.5-9B"}, True) == ""
    ok("超时 / 思考截断 / 没启动 三种原因分得清")


def main():
    case_json_schema_fallback()
    case_probe_does_not_poison_cache()
    case_loose_json()
    case_judge_candidates()
    case_status_auto_probe()
    case_text_list_vs_danmaku()
    case_screen_veto()
    case_lock_renames()
    case_route_why()
    case_pre_verdict()
    case_thinking_model()
    case_no_think_unsupported()
    case_fail_why()
    print(f"\n全部通过（{OK} 项）")


if __name__ == "__main__":
    main()
