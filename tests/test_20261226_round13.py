# -*- coding: utf-8 -*-
"""2026-12-26 第十五轮回归：
  1. 「脱敏原文」短标签替换旧的长标签（原文（命中词已打码））；
  2. 美图截图壳 vs 构图性界面：聊天/AI对话截图壳压分 ≤4，构图性界面（游戏UI/全息屏/弹幕）不压；
  3. 本地校准器不再强改 worth=False —— 修复 #2061「理由说值得分享 / 卡片写低质无实质理由」自相矛盾。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import shicurator as S  # noqa: E402
import sc_local as L  # noqa: E402

ok_n = 0


def chk(cond, msg):
    global ok_n
    if cond:
        ok_n += 1
        print("  [ OK ]", msg)
    else:
        print("  [FAIL]", msg)


print("== 1. 脱敏原文 短标签 ==")
src = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
js = open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read()
chk("脱敏原文：" in src, "shicurator.py 审核消息/依据用「脱敏原文：」")
chk("原文（命中词已打码）" not in src and "原文（命中词已打码）" not in js,
    "旧长标签「原文（命中词已打码）」已从代码/前端移除")
chk("脱敏原文：${full}" in js and "仅留脱敏片段" in js,
    "隔离区卡片前缀「脱敏原文：」、说明用「仅留脱敏片段」")

print("== 2. 美图截图壳 vs 构图性界面 ==")
cfg = {"local_model": {"flat_cap": 5.0}}
# #2057 真实 OCR：AI 改图对话截图
blob_shell = ("5G 把它改成横图，圆圈去掉然后填满背景，16：9画幅 已改为16：9横版，"
              "去掉了原来的金色圆形边框，并向左右扩展背景，保留原图人物、粉色玫瑰、"
              "羽翼和柔和的紫粉色画风。 询问ChatGPT")
chk(L.beauty_shell_hit(blob_shell), "AI 对话改图截图 OCR 命中截图壳信号（#2057 反例）")
chk(L.beauty_shell_hit("输入消息 发送 按住说话 聊天记录"), "聊天界面元素命中截图壳信号")
chk(L.beauty_shell_hit("询问 DeepSeek 已复制"), "AI 对话界面命中截图壳信号")
chk(not L.beauty_shell_hit("游戏UI 全息屏 弹幕 角色立绘 光影 霓虹街景 车窗反射"),
    "构图性界面（游戏UI/全息屏/弹幕/车窗反射）不命中截图壳")
chk(not L.beauty_shell_hit("二次元少女 粉色玫瑰 紫色长发 樱花背景 壁纸"), "普通美图描述不命中")

r = L.calibrate_score({"category": "二次元美图", "score": 8.0, "share": 8.0,
                       "worth": True, "why": "画面构图精美，角色形象在线"},
                      cfg, blob=blob_shell)
chk(r.get("score") == 4.0 and r.get("beauty_shell") is True,
    f"美图 + 截图壳 → 压到 4 分并标 beauty_shell（得 {r.get('score')}）")
chk("截图壳" in str(r.get("why") or ""), "理由标注「聊天/UI截图壳，非纯美图」")

r2 = L.calibrate_score({"category": "二次元美图", "score": 8.0, "share": 8.0,
                        "worth": True, "why": "构图精美 全息屏光效"},
                       cfg, blob="游戏UI 全息屏 弹幕 角色半身立绘")
chk(r2.get("score") == 8.0 and not r2.get("beauty_shell"),
    "构图性界面（游戏UI/全息屏/弹幕）照常按美图评、不压分")

print("== 3. 校准器不再强改 worth=False（#2061 自相矛盾修复）==")
r3 = L.calibrate_score({"category": "见闻", "score": 8.0, "share": 8.0, "worth": True,
                        "why": "现象级IP的预告片信息量大，值得分享。",
                        "why_share": []}, cfg, blob="")
chk(r3.get("score") == 5.0 and r3.get("calibrated") is True, "泛泛夸奖高分被校准压到 5 分")
chk(r3.get("worth") is True, "校准不再强行把 worth 改成 False（保持模型原判）")
chk(not S.is_low_quality(r3), "校准后不再叠一次「低质（worth=false，无实质分享理由）」")
w3 = str(r3.get("why") or "")
chk("值得分享" not in w3 and "校准压到 5 分" in w3 and "未给出具体看点" in w3,
    f"理由改成「理由笼统…未给出具体看点→校准压到 5 分」，不再与结论打架：{w3}")
# 原来「引号里任意短语算看点」会让「配文“你站在哪一边？”」绕过校准（#2064 8.0 漏网）
r4 = L.calibrate_score({"category": "二次元图", "score": 8.0, "share": 8.0, "worth": True,
                        "why": "画面是游戏角色（二次元）的战斗/摆拍截图，配文“你站在哪一边？”引发了强烈的站队"},
                       cfg, blob="")
chk(r4.get("score") == 5.0 and r4.get("calibrated") is True,
    "只引用配文/引号短语不再当看点：8.0 → 校准压到 5.0（#2064 漏网修复）")
r5 = L.calibrate_score({"category": "二次元图", "score": 8.0, "share": 8.0, "worth": True,
                        "why": "图里的人把收款码贴反了，反转很好笑"}, cfg, blob="")
chk(r5.get("score") == 8.0, "真有具体看点（反转/好笑）的 8.0 仍不压")
# 真 worth=false 且无理由的仍被判低质
chk(S.is_low_quality({"worth": False, "why_share": []}), "真 worth=false 无实质理由仍判低质")
chk(not S.is_low_quality({"worth": False, "why_share": ["信息量"]}), "worth=false 但有信息量理由不算低质")

print("== 4. 提示词口径（本地 + 云端，同步分发版）==")
sys_l = L._build_system(["二次元美图", "见闻"], {"二次元美图": "拼画质"}, mode="lite")
sys_f = L._build_system(["二次元美图", "见闻"], {"二次元美图": "拼画质"}, mode="full")
chk("截图壳" in sys_l and "构图" in sys_l and "询问" in sys_l,
    "本地 VLM lite 提示词含「截图壳 vs 构图性界面」口径")
chk("截图壳" in sys_f, "本地 VLM full 提示词含同口径")
chk("截图壳" in S.DEFAULT_BEAUTY_BLOCK and "构图" in S.DEFAULT_BEAUTY_BLOCK
    and "界面为构图组成" in S.DEFAULT_BEAUTY_BLOCK,
    "云端美图段含截图壳/构图性界面口径与理由标注要求")
chk("截图壳" in S.CATEGORY_RULES["二次元美图"] and "截图壳" in S.CATEGORY_RULES["三次元美图"],
    "云端分类口径（二次元/三次元美图）含截图壳压分")
chk("截图壳" in S.CATEGORY_HELP["二次元美图"] and "截图壳" in S.CATEGORY_HELP["三次元美图"],
    "分类说明（提示词图例）标明非聊天/网页截图壳")
chk(len(S.DEFAULT_BEAUTY_BLOCK) <= 842, f"美图段长度 {len(S.DEFAULT_BEAUTY_BLOCK)} ≤ 842")
sh = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
chk("beauty_shell_hit" in sh and "[beauty-shell]" in sh and 'category in ("二次元美图", "三次元美图")' in sh,
    "落地兜底：打分流水线对美图类检查截图壳信号并压到 4 分")

print("== 5. 本地已确认隔离/拦截不再花云端 token（#2064 修复）==")
# VLM 确认性暗示 → 走 suspect_hits，但 verdict=确认、suggestive=True：
# 结论已定死「隔离待人工」，_pre_verdict 应返回 quarantined（被 9.-3 拦下、不送云端）。
sf_confirmed = {
    "hits": [], "suspect_hits": ["nude"], "force_review": True,
    "confirmed_suspect": True, "role": "main",
    "layers": [{"img": 1, "vlm": {"verdict": "确认", "suggestive": True,
                                  "closeup": True, "minor_suspect": False, "gore": False}}],
    "details": [{"img": 1, "hits": ["nude"], "why": "性化倾向"}],
}
local = {"category": "三次元图", "score": 8.0, "share": 8.0, "worth": True,
         "why": "画面精美", "score_kind": "model"}
vd = S._pre_verdict(local, sf_confirmed, "三次元图", "", "右侧角色服装姿态性化", 1)
chk(vd is not None and vd.get("status") == "quarantined",
    f"VLM 确认性暗示 → _pre_verdict 判隔离（quarantined），本地定死、不送云端（得 {None if vd is None else vd.get('status')}）")

# VLM 疑似存疑/无法判断 → 真拿不准，仍交云端复核（_pre_verdict 返回 None）。
sf_uncertain = {
    "hits": [], "suspect_hits": ["nude"], "force_review": True,
    "confirmed_suspect": False, "role": "main",
    "layers": [{"img": 1, "vlm": {"verdict": "疑似存疑", "suggestive": True,
                                  "closeup": False, "minor_suspect": False, "gore": False}}],
    "details": [{"img": 1, "hits": ["nude"], "why": ""}],
}
vd2 = S._pre_verdict(local, sf_uncertain, "三次元图", "", "右侧角色", 1)
chk(vd2 is None, "VLM 疑似存疑 → _pre_verdict 返回 None（仍交云端带图复核，不误判本地定死）")

print(f"\nALL OK ({ok_n} checks)" if ok_n else "\nFAILED")
sys.exit(0 if ok_n else 1)
