# -*- coding: utf-8 -*-
"""回归：两个「自动段落」看不见、改不动，以及提示词越堆越长。

用户实测（2026-11-29 23:47）：面板「内置提示词（高级）」里，模板末尾只有
`{beauty_block}` 和 `{screenshot_block}` 两个花括号——正文写在 _prompt_ctx 里，
面板既显示不出来也改不了。想调一句「什么样的图算美图」的措辞，只能改代码。

同时那份提示词已经 3230 字，其中大量是同一句话说了两遍：
  · beauty_block 说「真人 → 三次元，画的 → 二次元」，screenshot_block 第 1 条又说一遍
  · beauty_block 说「配文不能改判性」，screenshot_block 第 5 条逐字重复
  · CATEGORY_RULES 的「三次元图」开头「只指真人颜值照：网红、博主、coser 的
    自拍、写真」，跟 CATEGORY_HELP 的 legend 一字不差

覆盖：
  [1] 两段默认内容写进提示词（不是花括号）
  [2] 配置里填了就整段替换，模板不用动
  [3] {plain} 在自定义文本里也会换成实际分类名
  [4] 没开美图分类 → 美图段为空（不占位、不留空行）
  [5] 纯文字消息不注入影视截图段
  [6] 去重之后判定要素一个没少（逐条点名的清单）
  [6b] 去重后同一句只出现一次（新鲜段/多图段/people 提示不再重复）
  [7] 总字数有上限：再往里堆东西会先撞到这条
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import shicurator as S

# 提示词字数预算：只防「同一句话说了两遍」这种无意识堆积，不是精确配额。
# 2600 卡得太死——加一段「笑点怎么抄」（135 字）就撞线，逼着人去压缩真正有用的口径。
# 3200 的意思是「还能再写六七百字」，超了先问自己「这句跟现成的重复吗」。
# 2026-12-14 调到 3700：新增「画面安全」段（约 430 字）——所有图片都要逐个看有没有性内容，
# 以前只有一句「sensitive_kind 填实际出现的敏感属性」，截图/表情包/商品页基本没做鉴黄。
# 2026-12-14 晚调到 3860：用户指出「一张命中就整条标」得先有「这几张是一回事」这个前提，
# 多图无关时只能点名那张、不许连坐。第 ⑤ 条拆成两段（同一段内容 / 互不相干），多约 100 字。
# 2026-12-15 调到 4100：补单条消息多图原子性、链接卡片只看标题、低质日常/融合梗图压分、
# 二次元美图/三次元美图分类区分（约 190 字）。这几条都是用户明确要的判定口径。
# 2026-12-16 调到 4200：加「只有标题/链接、无正文无图时不许编造内容」一句（约 100 字）——
# 云端把 B 站视频的标题脑补成剧情描述（「男子憋笑挑战…」）就是这么来的，用户第 13 条点名。
# 2026-12-18 调到 4600（第 1 条：低质不转发、不限制强模型）：
#   本次已到 4476 字——新增 worth / why_share 输出契约 + 「新鲜只是时间属性、不是分享理由」
#   一整段（约 200 字）+ 评分锚点改成「值不值得发」口径 + 低质程序不转发说明（约 80 字）。
#   这三处都是用户明确要的判定口径，不是重复堆话。
# 2026-12-19 精简（用户只让做去重/精简，不把分类上限迁代码）：
#   模板：worth 段与「新鲜不是理由」并段、多图三段并一段、删 role 的 side 举例与锚点尾句重复；
#   safety_block：633 → 539（③并④、⑤⑥并为一条④、去掉归类举例长列）；
#   json_format 的 reason 去掉「（融合梗图写人物是谁）」重复括号（认人段仍写明
#   「名字只进 reason」）。
#   beauty_block 末句「配文写二次元…」保留：无图时模板不能出现图类名，而且
#   test_offline_image_escalation 要「实拍→二次元」「插画→见闻」两个方向都在。
#   同配置 4476 → 4244 字（-232），语义规则一条没少，case_nothing_lost 全绿。
# 2026-12-19 方案 1+2+3（压缩 + 按需拼装 + 缓存友好）：
#   模板/图例/口径/自动段收紧措辞，画面优先与多图判法移到 {image_block}（只对有图注入）；
#   today / source_group 仍只在末尾补充规则里展开。同配置 4244 → 约 3500 字，预算收到 3700。
# 2026-12-21：新增二游社区互喷口径、分享卡片按标题+来源判断口径、影视截图「不等于扣分项」新段，
# 实测同配置 4771 字（HEAD 旧版约 4600 字，原 3700 预算早已过期）。这里按当前实测留 ~5% 余量，
# 后续再加提示词前仍须先查重、能用已有句表达就别新开一段。
PROMPT_CHAR_BUDGET = 5000

OK = 0


def ok(msg):
    global OK
    OK += 1
    print(f"    ✓ {msg}")


def mkcat(enabled=True, weight=1.0, min_score=5, **kw):
    d = {"enabled": enabled, "weight": weight, "min_score": min_score}
    d.update(kw)
    return d


def make_cfg(tmp, categories=None, llm=None):
    cfg = sc_config.defaults()
    cfg["db_path"] = os.path.join(tmp, "t.db")
    cfg["image_dir"] = os.path.join(tmp, "img")
    os.makedirs(cfg["image_dir"], exist_ok=True)
    if categories is not None:
        cfg["categories"] = categories
    if llm:
        cfg.setdefault("llm", {}).update(llm)
    return cfg


BASE_CATS = {
    "搞笑": mkcat(True, 1.0, 6),
    "见闻": mkcat(True, 1.0, 5),
    "二次元图": mkcat(True, 1.0, 7),
    "三次元图": mkcat(True, 1.0, 7),
    "影视截图": mkcat(True, 0.6, 7),
}


def case_defaults_are_inlined(tmp):
    print("\n[1] 默认段落是正文，不是花括号")
    S._cfg = make_cfg(tmp, categories=dict(BASE_CATS))
    p = S.build_system_prompt("某群", has_images=True)
    assert "{beauty_block}" not in p, "占位符没被替换：面板上看到的花括号就是这个"
    assert "{screenshot_block}" not in p
    assert "拍的还是画的" in p, "图类段正文没进提示词"
    assert "【影视画面本身不是扣分项，副标签「影视截图」也不扣分】" in p, "影视截图段正文没进提示词"
    ok("两段都在提示词里展开成了正文")


def case_custom_overrides(tmp):
    print("\n[2] 配置里填了就整段替换，模板一个字都不用动")
    S._cfg = make_cfg(tmp, categories=dict(BASE_CATS), llm={
        "prompt_beauty_block": "我这儿的规矩：只有 coser 正片算美图，其余全按 见闻。",
        "prompt_screenshot_block": "有黑边的图一律当 影视截图，最多 3 分。",
    })
    p = S.build_system_prompt("某群", has_images=True)
    assert "只有 coser 正片算美图" in p
    assert "有黑边的图一律当 影视截图" in p
    assert "拍的还是画的" not in p, "自定义之后内置那版还留着 → 两套口径打架"
    assert "【影视画面不等于扣分项】" not in p
    ok("自定义生效，内置整段退场")


def case_plain_var(tmp):
    print("\n[3] {plain} 跟着「日常」开关走")
    cats = dict(BASE_CATS)
    cats["日常"] = mkcat(True, 1.0, 5)
    S._cfg = make_cfg(tmp, categories=cats, llm={
        "prompt_beauty_block": "不是美图的，按 {plain} 判。",
    })
    p1 = S.build_system_prompt("某群", has_images=True)
    assert "按 日常/见闻 判" in p1, p1[-300:]

    cats2 = dict(BASE_CATS)          # 没有「日常」
    S._cfg = make_cfg(tmp, categories=cats2, llm={
        "prompt_beauty_block": "不是美图的，按 {plain} 判。",
    })
    p2 = S.build_system_prompt("某群", has_images=True)
    assert "按 见闻 判" in p2, p2[-300:]
    ok("{plain} → 日常/见闻 或 见闻，看分类开关")


def case_beauty_off(tmp):
    print("\n[4] 没开美图分类：段为空，不留空行")
    S._cfg = make_cfg(tmp, categories={
        "搞笑": mkcat(True, 1.0, 6),
        "见闻": mkcat(True, 1.0, 5),
        "影视截图": mkcat(True, 0.6, 7),
    })
    p = S.build_system_prompt("某群", has_images=True)
    assert "画面主体是不是人" not in p
    assert "\n\n\n" not in p, "空段落留下了连续空行"
    ok("没开美图就不注入，排版也没塌")


def case_no_image(tmp):
    print("\n[5] 纯文字消息不注入影视截图段")
    S._cfg = make_cfg(tmp, categories=dict(BASE_CATS))
    p = S.build_system_prompt("某群", has_images=False)
    assert "影视特征优先于美图" not in p, "一段没有画面的文字收到「画面有黑边就归类」"
    assert "影视截图" not in p, "纯文字候选里不该出现只属于图的分类"
    ok("无图 = 无画面规则，也无可选的图类分类")


def case_nothing_lost(tmp):
    print("\n[6] 去重之后，判定要素一个没少")
    S._cfg = make_cfg(tmp, categories=dict(BASE_CATS))
    p = S.build_system_prompt("某群", has_images=True)
    must = [
        ('"category"', "JSON 契约"),
        ("sensitive_kind", "敏感标注"),
        ("role", "主体/附带内容"),
        ("fictional", "虚构豁免"),
        ("评分锚点", "分数刻度"),
        ("值不值得发来给分", "评分锚点是「值不值得发」"),
        ('"worth"', "worth / why_share JSON 契约"),
        ("新鲜度只作辅助", "新鲜只是时间属性，不是分享理由"),
        ("worth=false 且没有实质分享理由", "低质不转发的口径"),
        ("邪教相关", "邪教的特例"),
        ("判定口径", "各分类自己的上限"),
        ("不许为了过审改分类", None),
        ("画面主体就是裸露时 role 必须是 main", None),
        ("标了 side 不等于放行", None),
        ("配文是口号", "配文不作数"),
        ("融合梗图单独看", "融合梗图两个方向"),
        ("真人照片摆进虚构世界", "真人摆进虚构世界也算"),
        ("宽幕/黑边", "影视特征清单"),
        ("按内容给低分", "没看点的过场对白才低分"),
        ("影视画面本身不是扣分项", "影视画面/副标签都不扣分"),
        ("影视截图只当副标签", "有独立看点的影视截图不扣分"),
    ]
    missing = [k for k, _ in must if k not in p]
    assert not missing, "精简时把这些弄丢了：" + "、".join(missing)
    ok(f"{len(must)} 个判定要素全在")


def case_no_duplicates(tmp):
    print("\n[6b] 去重后同一句只出现一次（防回涨）")
    S._cfg = make_cfg(tmp, categories=dict(BASE_CATS))
    p = S.build_system_prompt("某群", has_images=True)
    assert p.count("新鲜度只作辅助") == 1, "新鲜不是分享理由那段重复了"
    assert p.count("单条消息的多图/图文混排整条判") == 1, "多图整条判重复了"
    assert "融合梗图写人物是谁" not in p, "reason 括号提示与「认人」段重复"
    assert p.count("不能把实拍照变成二次元图") == 1, "配文不改画面判性重复了"
    assert "画面主体就是裸露时 role 必须是 main" in p
    assert p.count("互不相干的几张") == 1, "safety 多图无关那段重复了"
    assert "role 填 side" in p, "无关多图照实填 role=side 的兜底口径丢了"
    ok("重复句只留一处，安全兜底句都还在")


def case_length_budget(tmp):
    print("\n[7] 总字数有上限，防止再堆回去")
    S._cfg = make_cfg(tmp, categories=dict(BASE_CATS))
    p = S.build_system_prompt("某群", has_images=True)
    n = len(p)
    print(f"    当前 {n} 字（精简前同配置约 3000+）")
    assert n < PROMPT_CHAR_BUDGET, (
        f"涨到 {n} 字了（预算 {PROMPT_CHAR_BUDGET}）：新加规则前先看看有没有跟现成的重复；"
        f"确实需要就调 PROMPT_CHAR_BUDGET，并在这里写清为什么")
    ok(f"{n} 字，在 {PROMPT_CHAR_BUDGET} 的预算内")


def case_image_block_on_demand(tmp):
    print("\n[8] {image_block} 只在有图时注入（方案 2：按需拼装）")
    S._cfg = make_cfg(tmp, categories=dict(BASE_CATS))
    img = S.build_system_prompt("某群", has_images=True)
    txt = S.build_system_prompt("某群", has_images=False)
    assert "多图先判成不成套" in img
    assert "多图先判成不成套" not in txt, "纯文字消息不该带多图判法"
    assert "配文是口号" not in txt, "纯文字消息不该带「按画面主体分类」"
    assert "{image_block}" not in img and "{image_block}" not in txt
    ok("有图才注入画面优先/多图判法，无图模板不留花括号")


def case_cache_order(tmp):
    print("\n[9] 会变的日期/群名只在末尾展开（方案 3：缓存友好）")
    S._cfg = make_cfg(tmp, categories=dict(BASE_CATS),
                      llm={"system_prompt": "今天 {today}，来自 {source_group}。\n其它固定补充规则。"})
    p1 = S.build_prompt_parts("群A", has_images=True)
    p2 = S.build_prompt_parts("群B", has_images=True)
    assert p1["builtin"] == p2["builtin"], "稳定前缀不能随群名变"
    assert "群A" not in p1["builtin"] and "群B" not in p2["builtin"]
    assert "群A" in p1["extra"] and "群B" in p2["extra"]
    kinds = [s["kind"] for s in p1["segments"]]
    assert kinds.index("extra") > kinds.index("builtin"), "补充规则必须排在稳定前缀之后"
    ok("builtin 前缀逐字稳定，日期/群名只在最后一段")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        case_defaults_are_inlined(tmp)
        case_custom_overrides(tmp)
        case_plain_var(tmp)
        case_beauty_off(tmp)
        case_no_image(tmp)
        case_nothing_lost(tmp)
        case_no_duplicates(tmp)
        case_length_budget(tmp)
        case_image_block_on_demand(tmp)
        case_cache_order(tmp)
    print(f"\n全部通过（{OK} 项）")


if __name__ == "__main__":
    main()
