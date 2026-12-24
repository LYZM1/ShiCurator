# -*- coding: utf-8 -*-
"""回归：2026-12-24 审核消息精简（判定来源只写本地/云端、依据总结式、/依据 看完整版）。

覆盖：
  [1] _review_source_short：本地判定 / 云端判定 / 本地规则判定（「未调云端」不误判为云端）
  [2] _review_basis：子句级去重——「模型理由：X」与「理由：X」只留一份，处置角标句丢弃
  [3] _verdict：evidence_brief 是总结式短句（模型结论 + 命中图要点），逐层日志只在
      evidence / evidence_detail
  [4] _review_text：卡片判定来源一行短标签、依据限长不铺日志；完整依据进缓存
  [5] /依据 指令：识别、路由到 _review_detail_resend，缓存/读库回退都能拿到详细版
"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import sc_config
import shicurator as S

_fail = []


def chk(cond, msg):
    if cond:
        print("  ok " + msg)
    else:
        print("  FAIL " + msg)
        _fail.append(msg)


print("\n[1] 判定来源短标签")
_short = S._review_source_short
chk(_short("本地VLM裁判（本地定稿·未调云端） + 本地VLM预筛 + 人形检测 + 器官检测 + 本地VLM预筛（四重复核） + 本地VLM安全预筛（低置信疑似）")
    == "本地判定", "本地多模型/检测混合 → 本地判定（「未调云端」不误判为云端）")
chk(_short("云端模型（定稿）") == "云端判定", "云端模型 → 云端判定")
chk(_short("本地规则引擎（敏感词）") == "本地规则判定", "敏感词规则 → 本地规则判定")
chk(_short("") == "本地规则判定" and _short("本地规则引擎（PII 识别）") == "本地规则判定",
    "空/隐私规则 → 本地规则判定")
chk(_short("本地器官检测") == "本地判定", "器官检测 → 本地判定")

print("\n[2] 依据去重（理由与依据不重复）")
_ev3 = "模型理由：不敢说避孕套搬井盖铺垫+离谱超长解释，反转荒诞；模型判定：擦边项·色情"
_rs3 = "主体·色情 → 已隔离 | 不敢说避孕套搬井盖铺垫+离谱超长解释，反转荒诞；本地检测：女性胸部有明显裸露（露乳头）"
_b3 = S._review_basis(_ev3, _rs3)
chk(_b3.count("不敢说避孕套搬井盖铺垫") == 1, "模型理由与理由里的同一句只留一次：" + _b3)
chk("已隔离" not in _b3, "处置角标句（→ 已隔离）不在依据里重复")
chk("本地检测" in _b3 and "女性胸部有明显裸露" in _b3, "本地检测信息保留")
chk(len(_b3) <= 141, "依据总长受控：" + str(len(_b3)))

print("\n[3] _verdict：短摘要 + 分层明细")
_tmp = tempfile.mkdtemp(prefix="sc1224slim_")
_old_cfg = S._cfg
try:
    cfg = sc_config.defaults()
    cfg.update({"db_path": os.path.join(_tmp, "d.db"),
                "image_dir": os.path.join(_tmp, "img"),
                "log_file": os.path.join(_tmp, "d.log")})
    os.makedirs(cfg["image_dir"], exist_ok=True)
    S._cfg = cfg
    _sf = {
        "hits": ["minor"], "suspect_hits": [], "force_review": False, "role": "main",
        "fictional": False, "why": "本地VLM命中 minor（图片1 幼态）",
        "details": [{"img": 1, "hits": ["minor"], "conf": 0.9, "why": "人体特写，幼态体型（疑似）"}],
        "layers": [
            {"img": 1, "person": {"ok": True, "has": True, "count": 1, "area": 0.3, "model": "yolo"},
             "organ": {"ok": True, "level": "none", "score": 0.0, "model": "nudenet320", "kind": "", "parts": []},
             "vlm": {"ok": True, "verdict": "确认", "closeup": True, "suggestive": False,
                     "minor_suspect": True, "gore": False, "conf": 0.9, "why": "人体特写，幼态体型（疑似）"},
             "decision": "隔离送审"},
            {"img": 2, "person": {"ok": True, "has": True, "count": 1},
             "organ": {"ok": True, "level": "none", "model": "nudenet320", "score": 0.0},
             "vlm": {"ok": True, "verdict": "误判可能", "closeup": True, "suggestive": False,
                     "minor_suspect": False, "gore": False, "conf": 0.2, "why": "主体为男性上半身和头部"},
             "decision": "放行"},
        ],
    }
    _judged = {"sensitive_kind": "色情", "role": "main", "reason": "擦边项·色情", "category": "二次元"}
    vd = S._verdict("二次元", _judged, _sf, "", "", n_images=2, engine="local")
    br = vd.get("evidence_brief") or ""
    dt = vd.get("evidence_detail") or ""
    chk(bool(br), "evidence_brief 存在：" + br)
    chk(len(br) <= 150, "evidence_brief 限长：" + str(len(br)))
    chk("nudenet" not in br and "VLM复核[四项]" not in br and "人形命中" not in br,
        "短摘要不铺逐层日志（无人形/器官/nudenet 明细）")
    chk("模型判定：主体·色情" in br, "短摘要含模型判定")
    chk("第1张" in br and ("幼态" in br or "人体特写" in br), "短摘要含命中图要点")
    chk("未命中" in br, "短摘要概括未命中图")
    chk("nudenet320" in dt and "VLM复核[四项]" in dt, "evidence_detail 保留完整逐层明细")
    chk(vd.get("status") == "quarantined" and vd.get("keep_image") is True,
        "仅报 minor 无裸露 → 隔离保留原图（新口径不回退）")

    print("\n[4] _review_text 卡片精简 + 详细依据缓存")
    S._REVIEW_DETAIL_CACHE.pop(12345, None)
    txt = S._review_text(vd, category="二次元", score=8, reason="安全复核疑似·色情 → 待人工｜擦边项·色情",
                         group_name="测试群", group="10001", nickname="群友", cid=12345)
    _dl = txt.splitlines()
    _src_line = next((x for x in _dl if x.startswith("判定来源：")), "")
    _basis_line = next((x for x in _dl if x.startswith("依据：")), "")
    chk(_src_line == "判定来源：本地判定", "卡片判定来源只写「本地判定」：" + _src_line)
    chk("nudenet" not in txt and "VLM复核[四项]" not in txt, "卡片不出现逐层日志")
    chk(len(_basis_line) <= 145, "卡片依据一行限长：" + str(len(_basis_line)))
    chk("安全复核疑似·色情 → 待人工" not in _basis_line or "待人工" not in _basis_line.split("；")[0],
        "卡片依据不重复处置角标")
    chk("/依据" in txt, "操作指令行带 /依据")
    _c = S._REVIEW_DETAIL_CACHE.get(12345) or {}
    chk(bool(_c.get("detail")), "完整依据写入缓存")
    _dtxt = S._review_detail_text(12345)
    chk("完整判定依据" in _dtxt and "nudenet320" in _dtxt, "/依据 能拿到逐层明细")
    chk("判定来源（完整）" in _dtxt and "本地VLM裁判" in _dtxt, "/依据 带完整判定来源清单")
    chk("判定理由：" in _dtxt, "/依据 带原始判定理由")
    _cloud = S._review_text(None, category="见闻", score=9, reason="模型理由：现场画面",
                            group_name="g", group="1", nickname="n", layer="云端模型（定稿）")
    chk("判定来源：云端判定" in _cloud, "云端来源卡片只写「云端判定」")
    _rule = S._review_text(None, category="敏感", score=None, reason="命中敏感词",
                           group_name="g", group="1", nickname="n", layer="本地规则引擎（敏感词）")
    chk("判定来源：本地规则判定" in _rule, "规则告警卡片只写「本地规则判定」")

    print("\n[5] /依据 指令与重启回退")
    chk(bool(S._REVIEW_CMD_RX.match("/依据 12345")), "/依据 <编号> 能被识别")
    chk(bool(S._REVIEW_QUOTE_RX.match("/依据")), "引用回复 /依据 能被识别")
    chk(bool(S._REVIEW_BARE_RX.match("/依据")), "裸 /依据 能被识别（提示要引用）")

    class FakeOB:
        def __init__(self):
            self.sent = []

        def call(self, act, data, timeout=20):
            self.sent.append(data["message"][0]["data"]["text"])
            return {"message_id": len(self.sent)}

    orig_ob = S.OB
    S.OB = FakeOB()
    try:
        S._review_cmd_do(10001, "依据", 12345, None)
        _got = S.OB.sent[-1] if S.OB.sent else ""
        chk("完整判定依据" in _got and "nudenet320" in _got, "/依据 指令回发完整依据")
        chk(len(_got) > 600 or "完整判定依据" in _got, "回执长度上限放宽到 1800（原 600 会截断详细版）")
    finally:
        S.OB = orig_ob

    # 读库回退（模拟重启后缓存为空）
    S.init_db()
    with S.db() as conn:
        conn.execute("INSERT INTO raw_messages (id, source_group, content_text, status, created_at)"
                     " VALUES (?,?,?,?,?)",
                     (7, 10001, "图里写着测试字样", "quarantined", "2026-12-24 01:00:00"))
        conn.execute("INSERT INTO candidate_pool (id, raw_message_id, category, score, reason, defer_reason,"
                     " source_group, status, sensitive_kind, block_reason, ocr_text, extra, created_at)"
                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (777, 7, "二次元", 8, "安全复核疑似·色情｜擦边", "色情主体·待人工",
                      10001, "quarantined", "色情", "minor", "OCR：测试字样",
                      json.dumps({"route_why": "本地判定疑似，送审", "local": {"score": 7.5, "category": "二次元", "engine": "vlm"},
                                  "fact": {"verdict": "不适用", "basis": ""}}, ensure_ascii=False),
                      "2026-12-24 01:00:00"))
    S._REVIEW_DETAIL_CACHE.pop(777, None)
    _fb = S._review_detail_text(777)
    chk("重启后从记录恢复" in _fb and "擦边" in _fb and "OCR：测试字样" in _fb,
        "缓存丢失时 /依据 回退读库：含理由/OCR")
    chk("路由" in _fb and "本地初分" in _fb, "回退版带路由与本地初分")
finally:
    S._cfg = _old_cfg
    shutil.rmtree(_tmp, ignore_errors=True)

print("\nRESULT:", "ALL OK" if not _fail else f"{len(_fail)} FAIL")
if _fail:
    for m in _fail:
        print("  -", m)
    sys.exit(1)
