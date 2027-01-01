# -*- coding: utf-8 -*-
"""2027-01-01 低质/知识闸「复核放行」测试：双向豁免，通用不一刀切。"""
import io
import sys

sys.path.insert(0, r"D:/Ai/_0jingjing/banshi_workbuddy")
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import shicurator as S

N = 0


def ok(name, cond, detail=""):
    global N
    N += 1
    assert cond, f"FAIL {name}: {detail}"
    print(f"  [{N:02d}] OK {name}")


# 1. 默认配置：开、门槛 6.0
S._cfg["share"] = {}
ok("appeal 默认开启", S._share_appeal_enabled() is True)
ok("appeal 默认门槛 6.0", S._share_appeal_min_score() == 6.0)

# 2. 配置可关、可调
S._cfg["share"] = {"appeal_enabled": False, "appeal_min_score": 7.5}
ok("appeal 可关", S._share_appeal_enabled() is False)
ok("appeal 门槛可调", S._share_appeal_min_score() == 7.5)
S._cfg["share"] = {}

# 3. _appeal_passes：None / worth=false / 无实质理由 → False；实质理由 → True
ok("None 不过", S._appeal_passes(None) is False)
ok("worth=false 不过", S._appeal_passes({"worth": False, "why_share": ["笑点"]}) is False)
ok("只有「其他」不过", S._appeal_passes({"worth": True, "why_share": ["其他"]}) is False)
ok("「笑点」通过", S._appeal_passes({"worth": True, "why_share": ["笑点"]}) is True)
ok("「共鸣+其他」通过", S._appeal_passes({"worth": True, "why_share": ["共鸣", "其他"]}) is True)
ok("「信息量」通过（低质闸口径：信息量算实质）",
   S._appeal_passes({"worth": True, "why_share": ["信息量"]}) is True)

# 4. _share_appeal：正文全空 → 不发调用直接 None
r = S._share_appeal("", "   ", {"worth": False, "score": 4})
ok("正文全空不复核", r is None)

# 5. 正常 JSON → 归一化（score 越界截断、why_share 清洗、evidence 截断）
def _fake_chat(prompt, system, timeout=0.0, max_tokens=0):
    assert "【正文】" in prompt and "【图内文字】" in prompt
    assert "复核员" in system
    return '{"worth": true, "why_share": ["笑点", "新鲜", "其他"], "score": 88, "evidence": "' + "梗" * 80 + '"}'


_old = S._link_cloud_chat
S._link_cloud_chat = _fake_chat
try:
    r = S._share_appeal("正文内容", "OCR内容", {"worth": False, "score": 4}, group_name="G", raw_id=1)
finally:
    S._link_cloud_chat = _old
ok("JSON 归一化 worth", r.get("worth") is True, r)
ok("score 截到 0-10", r.get("score") == 10.0, r)
ok("why_share 只留合法值", set(r.get("why_share")) <= {"笑点", "信息量", "荒诞", "争议", "共鸣", "猎奇", "其他"}, r)
ok("evidence 截断 60 字", len(r.get("evidence")) <= 60, r)

# 6. 云端挂了 → None（维持原判）
def _boom(*a, **k):
    raise RuntimeError("云端全部不可用：HTTPError")


S._link_cloud_chat = _boom
try:
    r = S._share_appeal("正文", "OCR", {"worth": False, "score": 4})
finally:
    S._link_cloud_chat = _old
ok("云端挂 → None 维持原判", r is None)

# 7. 输出不可解析 → None
S._link_cloud_chat = lambda *a, **k: "我觉得挺好的啊"
try:
    r = S._share_appeal("正文", "OCR", {"worth": False, "score": 4})
finally:
    S._link_cloud_chat = _old
ok("不可解析 → None", r is None)

# 8. 两处闸都接了复核：源码断言
src = open(r"D:/Ai/_0jingjing/banshi_workbuddy/shicurator.py", encoding="utf-8").read()
ok("低质闸接复核", "复核放行（定稿分够高" in src and "is_low_quality(_lq_src)" in src)
ok("知识闸接复核", "_SHARE_APPEAL_FUN" in src and "复核找到了具体梗点" in src)
ok("复核失败维持原判路径存在", "复核维持（没给出内容里实际存在的分享点）" in src)
ok("知识闸只认娱乐向理由", src.count("_appeal_passes(_appeal) and any(x in _SHARE_APPEAL_FUN") >= 1)

# 9. 知识闸信息量不放行：信息量不在娱乐向集合里
ok("信息量不算娱乐向", "信息量" not in S._SHARE_APPEAL_FUN)

# 10. 配置面板四处一致：config.yaml 有键、sc_config 有定义
cfg_yaml = open(r"D:/Ai/_0jingjing/banshi_workbuddy/config.yaml", encoding="utf-8").read()
sc_src = open(r"D:/Ai/_0jingjing/banshi_workbuddy/sc_config.py", encoding="utf-8").read()
ok("config.yaml 有 appeal_enabled", "appeal_enabled: true" in cfg_yaml)
ok("config.yaml 有 appeal_min_score", "appeal_min_score: 6.0" in cfg_yaml)
ok("sc_config 有 appeal_enabled", 'share.appeal_enabled' in sc_src)
ok("sc_config 有 appeal_min_score", 'share.appeal_min_score' in sc_src)

print(f"\nALL {N} CHECKS PASSED")
