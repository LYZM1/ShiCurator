#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_local —— 本地模型：分类与分数裁判

为什么要有它：
  云端模型按 token 收费，而「这条值不值得搬到别的群」这个判断，其实不需要 600B 的脑子。
  本机 3B 模型（或纯启发式）先做一遍，只把真正高价值的内容送去云端精修。

三个维度（0–10）：
  新鲜度 freshness  别人还没刷到过吗？旧梗、复读、流传图 → 低
  信息增量 info     看完能多知道一点东西吗？数据/原理/教程 → 高
  令人愉悦 delight  好笑吗？上头吗？画面惊艳吗？→ 高（分享冲动最直接的来源）

后端支持：Ollama /api/chat、任何 OpenAI 兼容端口（LM Studio、llama.cpp、vLLM）。
一个都连不上时，自动降级为启发式规则 —— 仍然 0 token、仍然能做决策。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
import time

import requests

import sc_lex
import sc_text

_LOCK = threading.Lock()
_CACHE: dict = {}
# 2026-12-26：联合双段复核（joint_review）结果缓存。连发拆分闸会先逐张判一次
# 分类+安全（决定要不要拆成不同史），拆完后每张单图还会再走一次 7.5 预筛——
# 同一张图、同样文本/口径的结果直接复用，不重复调本地模型（0 token 但费时间）。
_JOINT_CACHE: dict = {}
_JOINT_CACHE_TTL = 600.0
_SHARE_KEYS = ("笑点", "信息量", "荒诞", "争议", "共鸣", "猎奇", "其他")
_SHARE_NOT = ("新鲜", "刚发生", "时效", "新", "新鲜度", "时间")
_STATUS = {"checked_at": 0.0, "backend": "", "model": "", "ok": False, "error": "", "base": "",
           "tried": [], "latency_ms": 0}
# 「从搬屎卸载」：不是关掉 LM Studio / Ollama，也不是删模型文件，只是搬屎这边不再用它。
# 外部起的服务我们没权力杀，但至少要做到「说卸载就真不用」，否则按钮等于装饰。
_DETACHED: dict = {"on": False, "base": ""}


def detach(reason: str = "已从搬屎卸载（模型文件没动，本地服务可能还在跑）") -> dict:
    """把本地模型从搬屎这边摘下来：判分、看图、预筛全部停用，直到重新载入/接管。"""
    with _LOCK:
        _DETACHED["on"] = True
        _DETACHED["base"] = str(_STATUS.get("base") or "")
        _STATUS.update({"ok": False, "error": reason, "checked_at": time.time(), "latency_ms": 0})
        st = dict(_STATUS)
    return st


def is_detached() -> bool:
    return bool(_DETACHED.get("on"))

# 词表统一由 sc_lex 提供（面板可加词、加正则）。以前七张表硬编码在这个文件里，
# 和 shicurator / sc_ocr 里另外几份各说各话；现在只有一个来源，改配置下一轮就生效。
def _lex(kind: str, cfg: dict | None = None) -> list:
    return sc_lex.words(kind, cfg)


ANCHOR = (
    "评分锚点（按「要不要单独发出去」给分，不给过渡分）：\n"
    "  10  = 看完立刻想转给别的群，忍不住（几乎不给）\n"
    "  8-9 = 极强反转/神级画面/极罕见，别默认给\n"
    "  6-7 = 有具体细节的梗或信息，值得专门发\n"
    "  4-5 = 只是「还行/见过/信息量一般」，不值得单独发\n"
    "  0-3 = 无聊、重复、纯凑数\n"
    "5 分等于「我不想转」。说不出具体看点就停在 5 以内，不要为了「还行」往门槛上贴。"
)

# 2026-12-26：本地 VLM 高分通胀校准。小模型（Gemma-4-E4B 等）默认当「夸奖型评委」，
# 实测 8.0 占 69%、conf 常年 0.9+，把「顺眼/可爱/精致」都当看点。这里明确分布、
# 负向锚点与「先 why 后 score」，并把常见泛泛夸奖封顶 5 分。
CALIB = (
    "\n【严格打分校准】\n"
    "  · 先写 why 再定 score：说不出具体看点就 ≤5；泛泛夸奖"
    "（精致/可爱/治愈/氛围感/构图舒服/画面不错/抓眼球/有戏剧性/有吸引力）最多 5 分。\n"
    "  · 参考分布：群聊内容大多普通——0-4 无聊/随手拍/日常约一半；5-6 有点意思但不值得专门转发；"
    "7 值得转发；8-9 非常出彩极少；10 几乎不给。\n"
    "  · 8 分以上必须一句话说清具体看点（硬信息/反转/梗/神级画面/明显离谱）；"
    "「没毛病/完成度正常/看着舒服」不给 8；普通有梗最多 6-7。\n"
    "  · worth=true 仅当确实值得单独发一条；普通日常、普通好看一律 false。\n"
    "  · 无看点不是起点：先按「画面高分享点通用判定」找独立成立的画面看点，"
    "有就按看点给分、worth=true；确实没有才判普通/低分，不硬找、不硬编。\n"
)


# 2026-12-30（用户第 5 条）：套壳不是扣分项！
# 以前写成「聊天/网页截图壳 → 压分 ≤4、worth=false」，结果把一堆本身有梗/有离谱细节的
# 聊天截图压死在低分，还硬贴「聊天/UI截图壳」理由——用户明确：壳不是扣分项，它只用来
# 避免「截图/套壳的非美图」被误归进 二次元美图 / 三次元美图 这两个美图分类。
# 现在：命中截图壳信号 → 只把分类从「美图」挪到同系「图」类（二次元美图→二次元图、
# 三次元美图→三次元图，按实际内容归类），分数 / worth / 理由一概不动；界面本身是作品构图
# （游戏 UI/全息屏/弹幕/广告屏/车窗反射/光影屏幕）不命中，照常按美图评。
# 同步写进云端提示词 DEFAULT_BEAUTY_BLOCK 与 CATEGORY_RULES。
BEAUTY_SHELL = (
    "\n【套壳界面不归美图分类（不是扣分项）】\n"
    "  · 聊天记录/AI 对话界面/帖子/网页/评论区截图（输入框、状态栏、气泡、分享按钮、上下拼屏、改图对比、操作提示等）"
    "属套壳界面，不归二次元美图/三次元美图；按实际内容归搞笑/离谱/见闻/知识/日常或二次元图/三次元图。\n"
    "  · 有壳不扣分：不因聊天框/状态栏压分或 worth=false；截图里内容有看点（离谱对话/翻车/神回复/隐藏细节）"
    "照常高分、worth=true。\n"
    "  · 构图性界面照常按美图评（why 写「界面为构图组成」）：游戏 UI、全息屏、聊天框、弹幕、窗口、"
    "虚拟主播界面、街拍广告屏/车窗反射/光影屏幕。\n"
)

# 强截图壳信号：AI/聊天对话界面、消息/状态栏/分享按钮、AI 改图前后对比。
# 只收「一看就是外部界面套壳」的短语，避免误伤游戏 UI/全息屏/弹幕这类构图性界面。
_BEAUTY_SHELL_RX = re.compile(
    r"询问\s*(?:chatgpt|gpt|claude|deepseek|kimi|gemini|grok|copilot|豆包|文心|通义|元宝|ai\s*助手?|助手)"
    r"|输入消息|发送消息|发送给\s|按住.{0,2}说话|正在输入|语音通话|视频通话|聊天记录|搜索聊天"
    r"|点任意处关闭|轻触关闭|点按关闭|退出全屏|全屏查看|重新生成|复制回复|已复制|复制内容"
    r"|已改为|已为你去掉|去掉了原来的|保留原图|扩展背景"
    r"|把它改(?:成|为)|帮我(?:把.{0,4}(?:改|修|p|换)|改图|修图|重绘)"
    r"|(?:改图|修图|重绘)(?:前后|对比)",
    re.I,
)


# 2026-12-30（用户第 8 条）：画面高分享点通用判定（整体版）。
# 起因：#2526 厨师教学截图——画面本身有「戴手套却用裸手拌饭 / 嘴和手各干各的」这种翻车细节，
# 但模型只看到「教程」，一句「纯教程无看点」就 worth=false 判低质。根因不是某一条规则写错，
# 而是旧口径只认「文字里的笑点/信息量」，没有「先找画面本身可独立成立的看点」这一步，
# 也没要求先判相关性再谈整体。这里把通用方法写进口径（顺序固定：相关性→画面看点→配文一致性→评分），
# 云端 DEFAULT_IMAGE_BLOCK 同步同一套口径。
SCREEN_HOOK = (
    "\n【画面高分享点通用判定（整体版）】\n"
    "  · ① 先做相关性判定：多图/图文混排/连发看时间近、同发送者、画面或文字相似、上下文接得上 → 相关/成套/同一事件/对比递进则整体联合看；不相关不硬合，各自独立或取最优一张；单图跳过。\n"
    "  · ② 再看画面本身有没有可独立成立的看点（脱离配文单看有无让人停顿/疑惑/发笑/想转的异常；示例非穷举）：反差（与字幕/配文/常识不符）；翻车（失误、事故、失控、误操作、说的和做的不一致）；表情/肢体反应（夸张、社死、懵圈）；隐藏细节/彩蛋（背景、角落、手部、道具、穿搭）；组合对比/递进（前后/左右/连续帧拼出反差或反转）；离谱造型/场景（穿搭、道具、场景不合常理）；强情绪/戏剧性（破防、发疯、强冲突、尴尬到极点）；其他（视角/构图误导、文字双关、材质错觉、交互错位等，独立成立即可）。有才指出哪里怪；确实没有就如实判普通/低分，不硬找、不硬编。\n"
    "  · ③ 分享度评分：按分享冲动与独立成立程度套用评分锚点（强反差/翻车/抽象到极致可到 10；无独立画面看点/普通教程/重复画面 ≤4）。\n"
    "  · ④ 判定顺序：相关性 → 画面看点 → 核对配文（不一致指出哪处）→ 相关多图整体看、不拆碎，不相关取最优 → 无独立画面看点才给低分/worth=false → 拿不准就算了。\n"
    "  · ⑤ 联动规则：有画面高分享点 → 搞笑/离谱/故事 5-7 分，强反差/翻车可更高；普通操作/教程/日常/重复画面 → 低分/worth=false；无事实主张不查真假，见闻/知识且有主张才查；查真假结论只作旁证，不扣分、不拦发布；敏感/安全仍按全局硬规则优先。\n"
)


def beauty_shell_hit(text: str) -> bool:
    return bool(text) and bool(_BEAUTY_SHELL_RX.search(str(text)))


def _parse_worth(v):
    """模型给的 worth 归一成 True / False / None（没给或认不出 = None）。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if v == 0:
            return False
        if v == 1:
            return True
        return None
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "是", "值得", "yes", "y"):
            return True
        if s in ("false", "0", "否", "不值得", "不", "no", "n"):
            return False
    return None


def _parse_need_image(v):
    """need_image 归一成 True / False / None（没给或认不出 = None，上层走保守逻辑）。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if v == 0:
            return False
        if v == 1:
            return True
        return None
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "是", "需要", "要", "yes", "y"):
            return True
        if s in ("false", "0", "否", "不需要", "不用", "不用看图", "no", "n"):
            return False
    return None


def _clean_why_share(v) -> list:
    """把 why_share 洗成标准枚举：只留合法值、去重；「新鲜」类不算理由直接丢。"""
    if isinstance(v, str):
        v = re.split(r"[,，、/\s]+", v)
    out = []
    for x in (v or []):
        s = str(x or "").strip()
        if not s or s in _SHARE_NOT:
            continue
        if s in _SHARE_KEYS and s not in out:
            out.append(s)
    return out


# 2026-12-31：已删除「本地 VLM 高分校准封顶（flat_cap）」。
# 之前的做法：非美图分类里 why 不带「梗/笑/反转…」关键词且给分超过 flat_cap 就压回 5 分。
# 用户实测判定没用且一刀切：小模型夸夸其谈/忽视约束是模型能力问题，靠关键词猜
# 「理由是否笼统」既压不住真夸，又会误压有具体看点的内容，还让本地分脱离模型原判、
# 不可解释。现在本地分是什么就是什么；选预筛模型只能靠换模型 + 实测对比。
# 这里只保留「美图套壳归类」（与打分无关）。


def beauty_shell_target(cat: str, cfg: dict | None = None) -> str:
    """套壳界面的兜底归类：从「美图」挪到同系「图」类（二次元美图→二次元图、三次元美图→三次元图）。

    只是保险丝（提示词已要求模型按实际内容归类）；目标分类没启用就落「日常」，
    都没有就返回原分类。绝不改分数 / worth / 理由。
    """
    m = {"二次元美图": "二次元图", "三次元美图": "三次元图"}
    tgt = m.get(str(cat or ""))
    if not tgt:
        return cat
    cats = ((cfg or {}).get("categories") or {})
    if isinstance(cats, dict) and cats:
        if tgt in cats:
            return tgt
        if "日常" in cats:
            return "日常"
        return cat
    return tgt


def calibrate_score(out: dict, cfg: dict | None = None, blob: str = "") -> dict:
    """本地 VLM 输出的后置整理（2026-12-31 起不再压分）。

    blob=正文+图内文字：只用于美图类的「套壳」归类——套壳界面不归二次元美图/三次元美图，
    挪到同系「图」类按实际内容判——不扣分、不改 worth、不改理由。
    """
    if not isinstance(out, dict):
        return out
    cat = str(out.get("category") or "")
    if cat in ("二次元美图", "三次元美图") and blob and beauty_shell_hit(blob):
        _tgt = beauty_shell_target(cat, cfg)
        if _tgt != cat:
            out = dict(out)
            out["raw_category"] = cat
            out["category"] = _tgt
            out["beauty_shell"] = True
    return out


SYSTEM_PROMPT = (
    "你是中文互联网内容编辑，给一条群聊内容分类并打分，供人工决定是否转发。"
    "只输出 JSON。字段："
    "category=主要看点的分类名；tags=另外确实也像的分类名数组（最多 2 个，没有 []）；"
    "score=0-10 整数（整条内容作为整体的质量，不是分类适配度；普通有梗 6-7，8 分极少）；"
    "worth=true/false（值不值得单独发：有笑点/信息量/荒诞反转/争议/共鸣/猎奇等实质看点才 true；"
    "随手日常、天气、饭菜、无笑点无信息量的图 false）；"
    "why_share=实质分享理由数组，从 笑点/信息量/荒诞/争议/共鸣/猎奇/其他 里选，最多 2 个，没有 []（新鲜不算理由）；"
    "why=15 字内说清为什么是这个分；conf=0-1 把握（要素没看全、梗看不懂、图里信息不够就给 0.4 以下，别硬猜）；"
    "keywords=3 个最具体的中文名词短语；comment=12 字内旁白；"
    "roast=20 字内吐槽/锐评（弹幕式一句话：具体、抓住正文或图里的梗，不编造；平淡没槽点留空 \"\"）；"
    "need_image=true/false（光靠正文+图内文字能否正确打分：看点藏在画面本身——梗图笑点、美图的脸/画工、"
    "前后对比差异、现场细节——文字说不清、必须看画面才算数 → true；"
    "看点已写在文字里——新闻/见闻截图、聊天记录、文字梗、抽卡/数值界面、纯文字截图——画面只是陪衬 → false；"
    "拿不准当 true）。"
    "输入有【图片里识别到的文字】或【本地视觉】描述时先按画面主体判，再看正文。"
    "① 先问「画的还是真人」：画的角色/插画/立绘/漫画格/壁纸/3D/AI 渲染角色 → 二次元系；"
    "真人自拍/写真/cos/街拍/抓拍/实拍 → 三次元系。"
    "② 再问「有没有梗/剧情/信息」：纯欣赏好看、无笑点/反转/故事/聊天信息 → 美图；"
    "有梗/剧情/笑点/聊天帖子/漫画格/整活截图 → 非美图（二次元图/三次元图）。"
    "配漂亮角色图但正文讲设定/梗/剧情/信息按有内容的图判；纯壁纸/写真无内容→美图；"
    "饭菜/街景/宠物/物品/聊天截图不是美图；配文只是玩梗/口号时以画面为准。"
    "套壳截图（聊天/AI 对话/帖子/网页/评论区截图、改图对比、上下拼屏）不归二次元美图/三次元美图，"
    "按实际内容归类；套壳本身不扣分，有离谱对话/翻车/神回复照常高分、worth=true。"
    "③ 擦边不等于色情：泳装、内衣、露腰露腿、强调身材、性感姿势但没露出性器官/女性乳头/性行为 → "
    "不按色情压分类、不降档，按画面本身正常归到图/美图并正常打分；"
    "出现性器官/女性乳头/性行为/明显性化未成年（含二次元幼态性化）才按最严处理、score 压到 ≤1。"
    "挑性别对立（彩礼/婚育/冠姓权/AA 制开地图炮，用打拳、小仙女、国男、龟男、普信男、捞女等贬称，"
    "或嘲讽某性别「都一个样」）→ category 填 争议，score <= 3，哪怕很好笑；"
    "转述社会新闻、双方观点都摆出来的不算。"
    "拉人头/活动助力类（邀请助力、砍一刀、投票集赞、邀请码、拼团领红包/领现金等营销拉新，"
    "哪怕链接挂在正规站）→ score <= 2，不要当见闻或新鲜事分享；纯链接刷屏、二维码引流同理。"
    "只有文字展示、没有实质内容的截图：没反转/笑点/信息量 ≤5（不值得发）；"
    "标题、文案、账号展示里自称的荒诞或夸张不是笑点。"
    "角色识别/梗图检索只是线索不是看点：认出角色、搜到同款≠值得发；"
    "融合梗图看画面有无世界冲突，只带二次元元素不算。"
    "二游社区串子/互撕：反串、钓鱼、引战、圈内互撕、站队拉踩互扣帽子，圈外人无笑点/信息量/故事性 → "
    "category 填 争议，score <= 4（圈外无感/不适的不搬）；有独立成立的梗/反转/信息量/故事性按实际主看点正常判，不一票否决。"
    "链接/分享卡片（B站、小黑盒、贴吧等）按标题和来源判值不值得转：有信息量/反差/离谱/好笑梗正常打分；"
    "光秃秃链接/标题党没实质内容 <=5，别编造标题里没有的正文。"
)


# 云端定稿（decide=auto / 峰谷上云）时本地裁判只做预筛/初分：只给分类 + 打分口径，
# 不塞完整安全边界/擦边/未成年/性别对立/二游等复杂口径（那些由安全预筛单独负责）。
SYSTEM_PROMPT_LITE = (
    "你是中文互联网内容编辑，给一条群聊内容做初步分类和打分，供后续复核。"
    "只输出 JSON。字段："
    "category=主要看点的分类名；tags=另外确实也像的分类名数组（最多 2 个，没有就 []）；"
    "score=0-10 整数（整条内容作为整体的质量，不是分类适配度；普通有梗 6-7，8 分极少）；"
    "worth=true/false（值不值得单独发：有笑点/信息量/荒诞/共鸣等实质看点才 true；随手日常、无笑点无信息量就 false）；"
    "why_share=实质分享理由数组，从 笑点/信息量/荒诞/争议/共鸣/猎奇/其他 里选，最多 2 个，没有就 []（新鲜不算理由）；"
    "why=15 字内说清为什么是这个分；conf=0-1 的把握（拿不准就给 0.4 以下，别硬猜）；"
    "keywords=3 个最具体的中文名词短语；comment=12 字内的旁白；"
    "need_image=true/false（光靠正文+图内文字能否正确打分：看点藏在画面里→true，"
    "已写在文字里→false；拿不准当 true）。\n"
    "只按内容本身的看点和信息量判分类与分数；安全判定交给安全预筛，这里不展开安全口径、不因猜测敏感压分。\n"
    "有【图片里识别到的文字】或【本地视觉】描述时先按画面主体判，再看正文；"
    "画的/动漫/3D 角色 vs 真人实拍按画面归类，纯欣赏好看 vs 有梗有剧情/有信息按内容归类；"
    "聊天/帖子/网页等套壳截图不归美图类（按实际内容归类），有壳本身不扣分。"
)


def _build_system(cats: list, rules: dict | None = None, mode: str = "full") -> str:
    """动态系统提示词：分类可增删，所以分类清单必须每次重算，不能写死。

    mode="full"（本地 VLM 定稿，decide=local）：完整口径 + 安全边界 + 评分锚点；
    mode="lite"（云端定稿/初分）：只给分类 + 打分口径 + 锚点，不塞复杂安全/边界提示词。
    """
    rules = rules or {}
    names = [c for c in cats if c]
    lines = [SYSTEM_PROMPT_LITE if str(mode) == "lite" else SYSTEM_PROMPT]
    if names:
        lines.append("category 只能从这些里选：" + "|".join(names))
    own = "；".join(f"{c}={rules[c]}" for c in names if rules.get(c))
    if own:
        lines.append("各分类的判定口径与分数上限：" + own)
    lines.append(ANCHOR)
    lines.append(CALIB)
    lines.append(BEAUTY_SHELL)
    lines.append(SCREEN_HOOK)
    return "\n".join(lines)


def local_main_mode(cfg: dict | None = None) -> bool:
    """2026-12-26：decide=local 时本地 VLM 就是主模型。

    分类、打分、安全预筛、图文兜底都在同一套完整提示词/流程里完成；
    只认一个本地模型（你手动载入 / 程序识别到的那个），三个角色全部由它自动兼任，
    不再单独指派（旧 roles.* 配置已删）。只有它自己自报拿不准且配置了云端 API
    才转交云端复核（路由层负责）。
    """
    lm = (cfg or {}).get("local_model") or {}
    if not lm.get("enabled", True):
        return False
    return str(lm.get("decide") or "local").strip().lower() == "local"


def rule_vlm_codes(cfg: dict | None = None) -> list:
    """哪些必拦规则开了「命中后交本地 VLM 复核」动作（sensitive.rule_vlm_codes）。"""
    raw = ((cfg or {}).get("sensitive") or {}).get("rule_vlm_codes") or []
    if isinstance(raw, str):
        raw = re.split(r"[,，、;；\s]+", raw)
    return [str(x).strip() for x in raw if str(x).strip()]


def _sha(*parts) -> str:
    return hashlib.sha1("|".join(str(p)[:2000] for p in parts).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 后端探测
def loaded_models(base: str, timeout: float = 1.5) -> list:
    """服务上**已经加载进显存**的模型有哪些（LM Studio / Ollama 都能问）。

    /v1/models 会把所有下载过的模型都列出来，看不出谁真在显存里。
    没加载的模型被请求时会现场拉起——8G 卡上拉一个 7B 要一分多钟，
    还会把正在用的那个挤出显存。知道谁已加载，才能挑一个立刻能干活的。
    问不到就返回空表，调用方按「全都算可用」处理（llama-server 就是这样）。
    """
    b = str(base or "").rstrip("/")
    if not b:
        return []
    try:
        r = requests.get(f"{b}/api/v0/models", timeout=timeout)   # LM Studio
        if r.status_code == 200:
            rows = r.json().get("data") or []
            return [str(m.get("id") or "") for m in rows
                    if str(m.get("state") or "").lower() == "loaded"
                    and str(m.get("type") or "").lower() != "embeddings"]
    except Exception:  # noqa: BLE001
        pass
    try:
        r = requests.get(f"{b}/api/ps", timeout=timeout)          # Ollama
        if r.status_code == 200:
            return [str(m.get("name") or m.get("model") or "")
                    for m in (r.json().get("models") or []) if m.get("name") or m.get("model")]
    except Exception:  # noqa: BLE001
        pass
    return []


def _tcp_ok(base: str, timeout: float = 0.35) -> bool:
    """端口通不通。只用于「要不要继续花时间发 HTTP」，判断结果不作为最终结论。"""
    try:
        from urllib.parse import urlparse
        u = urlparse(base if "//" in base else "http://" + base)
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "https" else 80)
    except Exception:  # noqa: BLE001
        return True  # 解析不出来就当它是通的，交给 HTTP 去报错
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def detect(cfg: dict, force: bool = False, warm_timeout: float | None = None) -> dict:
    lm = cfg.get("local_model") or {}
    if not lm.get("enabled", True):
        return {"ok": False, "error": "本地视觉语言模型（VLM）已关闭", "backend": "", "model": "", "base": "", "tried": []}
    if not force and _DETACHED.get("on"):
        # 用户点了「释放显存」：在他重新载入之前，别再偷偷接上去。
        # 这里必须挡住，否则下一次 detect 又探到 1234 在跑，按钮就成了摆设。
        with _LOCK:
            return {**_STATUS, "ok": False}
    if force and _DETACHED.get("on"):
        _DETACHED.update({"on": False, "base": ""})     # 主动体检/载入 = 重新接上
    # 2026-12-27：检测到本机有服务 ≠ 已接管。以前 detect 会自动连上任何在 1234/8080 答话
    # 的服务（哪怕不是这次搬屎起的），结果面板链路/胶囊自动显示「本地 VLM可用」、
    # 安全预核也去调它——和「发现已有服务只提示、不自动接管」的设计相反。
    # 现在只有「面板载入（我们起的）」或「手动点接管」之后才真正连。
    try:
        import sc_models
        _adopted = bool(sc_models.manager(cfg).alive())
    except Exception:  # noqa: BLE001
        _adopted = True
    if not _adopted:
        _pr = {}
        try:
            _pr = sc_models.probe_running(cfg) or {}
        except Exception:  # noqa: BLE001
            _pr = {}
        if _pr.get("ok"):
            res = {"ok": False, "not_adopted": True, "base": _pr.get("base") or "",
                   "port": _pr.get("port") or 0, "model": _pr.get("model") or "",
                   "models": _pr.get("models") or [], "backend": _pr.get("backend") or "",
                   "error": "检测到本机有本地服务在跑，但还没接管", "hint":
                   "去「本地模型」页点「接管当前模型」（用现成的）或直接「载入」自己的模型；不接管就不调用它。",
                   "checked_at": time.time(), "latency_ms": 0, "warm": None}
        else:
            res = {"ok": False, "not_adopted": False, "base": "", "port": 0, "model": "",
                   "models": [], "backend": "", "error": "本地模型没在运行",
                   "hint": "去「本地模型」页点「载入」拉起一个模型，或点「接管当前模型」。",
                   "checked_at": time.time(), "latency_ms": 0, "warm": None}
        with _LOCK:
            _STATUS.clear()
            _STATUS.update(res)
        return dict(res)
    with _LOCK:
        age = time.time() - _STATUS["checked_at"]
        # 连不上时缓存 60 秒：用户在 LM Studio 里点一下 Start Server 就能恢复，
        # 不该让他等三分钟（以前是 180 秒，面板看起来就是「怎么又掉线了」）。
        # 成功状态缓存 5 分钟：探活要试跑一句，8G 卡上模型正忙时会很慢。
        if not force and age < (300 if _STATUS.get("ok") else 60):
            return dict(_STATUS)

    backend = str(lm.get("backend", "auto"))
    base = str(lm.get("base") or "http://127.0.0.1:11434").rstrip("/")
    # 单模型模式：不再读 roles.*；旧配置里如果还残留 local_model.model 就当候选提示。
    model = str(lm.get("model") or "").strip()
    if model == "auto":
        model = ""
    timeout = min(3.0, max(1.5, float(lm.get("timeout", 25)) / 8))
    tried = []
    result = {"ok": False, "error": "", "backend": "", "model": model, "base": base, "tried": tried,
              "latency_ms": 0, "checked_at": time.time()}

    def try_ollama(b):
        url = f"{b}/api/tags"
        tried.append(url)
        r = requests.get(url, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        names = [m.get("name", "") for m in (r.json().get("models") or [])]
        hit = next((n for n in names if n.split(":")[0] == model.split(":")[0]), None) if model else None
        pick = hit or model or pick_model(names, "vision") or pick_model(names, "text") or (names[0] if names else "")
        return {"backend": "ollama", "base": b, "model": pick, "models": names}

    def try_openai(b):
        url = f"{b}/v1/models"
        tried.append(url)
        r = requests.get(url, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        names = [m.get("id", "") for m in (r.json().get("data") or [])]
        hit = next((n for n in names if n.split(":")[0] == model.split(":")[0]), None) if model else None
        pick = hit or model or pick_model(names, "vision") or pick_model(names, "text") or (names[0] if names else "")
        return {"backend": "openai", "base": b, "model": pick, "models": names}

    candidates = []
    if backend == "ollama":
        candidates = [(try_ollama, base)]
    elif backend == "openai":
        candidates = [(try_openai, base)]
    else:
        candidates = [(try_ollama, base), (try_openai, base)]
        if "11434" in base:
            candidates.append((try_openai, base.replace("11434", "1234")))
        if "1234" in base:
            candidates.append((try_ollama, base.replace("1234", "11434")))

    for fn, b in candidates:
        # 先花 0.3 秒敲一下 TCP 端口：没开就直接跳过，不用等 HTTP 超时。
        # 面板「重新体检」从 7 秒降到 1 秒以内，靠的就是这一步。
        if not _tcp_ok(b):
            tried.append(f"{b} (端口没开)")
            continue
        try:
            got = fn(b)
            names = got.pop("models", []) or []
            # 谁真的已经加载进显存了。只列「下载过」的名单里挑模型，
            # 挑中一个没加载的，服务会现场拉起它（8G 卡上一分多钟），
            # 用户看到的就是「明明载入了 3B，却在等 7B」。
            loaded = loaded_models(got["base"])
            # 单模型兼任三个角色：text_model / vision_model 只是展示用派生值，
            # 都是同一个主模型，不会出现两处说法不一致。
            roles = resolve_roles({"local_model": lm}, names, with_meta=True)
            main_model = (roles.get("main") or pick_model(names, "vision", None)
                          or pick_model(names, "text", None) or (names[0] if names else ""))
            text_model = vision_model = main_model
            # 探活就用真正会去干活的第一个候选：配置的裁判没加载时它会换人，
            # 拿一个要现拉的模型试聊，会把「服务正常」误判成超时离线。
            warm = _judge_candidates({"loaded": loaded}, text_model, got["base"])[0] or text_model
            t0 = time.time()
            # 懒加载：后台探活只确认「服务在」，不试跑。
            # 试跑会真的把模型拉进显存（8G 卡上 9B 要一分钟），而且模型正忙时
            # 必然超时——那一下就被读成「离线」，于是所有消息改走云端。
            # 只有用户主动点「体检 / 载入」时才试跑，那时他愿意等。
            lazy = bool(lm.get("lazy", True))
            do_warm = bool(force) or not lazy
            warm_err = ""
            if do_warm:
                try:
                    _chat_raw("回复 ok", {**lm, "base": got["base"], "model": warm,
                                          "timeout": warm_timeout or min(30.0, float(lm.get("timeout", 25)))},
                              system="只回复 ok", json_mode=False, max_tokens=16)
                except Exception as exc:  # noqa: BLE001
                    warm_err = f"{type(exc).__name__}: {str(exc)[:80]}"
            # 关键：/v1/models 已经答应了，就说明服务活着。试跑失败通常只是
            # 「模型正忙 / 刚被挤出显存 / 首 token 慢」，把整台服务判成离线，
            # 会让后面每张图、每条消息都直接跳过——这就是「老是掉线」的主因。
            # 这里只把 warm 标成 False，让面板显示「服务在、模型没答上来」，
            # 不把模型从可用名单里删掉。
            result.update({**got, "ok": True, "online": True,
                           "warm": (None if not do_warm else not warm_err),
                           "warm_error": warm_err,
                           "note": ("" if not do_warm else
                                    ("" if not warm_err else
                                     f"服务在线，试跑没答上来（{warm_err}）")),
                           "error": "", "latency_ms": int((time.time() - t0) * 1000),
                           "models": names, "loaded": loaded, "warm_model": warm,
                           "model": text_model, "roles": roles,
                           "text_model": text_model, "vision_model": vision_model})
            break
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"

    if not result["ok"]:
        # 端口全没开时，给一句人话，别让面板显示空白错误
        ports = [b for b in (dict.fromkeys(tried))]
        result["error"] = result.get("error") or f"候选地址都没在听：{'、'.join(ports)}"
        result["hint"] = ("本地视觉语言模型（VLM）没启动。用面板「本地模型」页点「载入」，"
                          "或自己打开 LM Studio → Developer → Start Server。"
                          "不开也能跑，只是自动降级为启发式。")

    with _LOCK:
        _STATUS.update(result)
        # 连续失败次数：面板用它区分「偶尔一次没答上来」和「服务真的没了」。
        _STATUS["fails"] = 0 if result["ok"] else int(_STATUS.get("fails") or 0) + 1
    return result


def _conn_fail(err) -> bool:
    """上次失败是不是「端口没人在听」这一类。

    只有这一类值得每 15 秒重探一次（用户可能刚把 LM Studio 打开）。
    如果失败原因是超时/模型报错，重探只会把面板再卡住几十秒——
    那种情况让 3 分钟的缓存自然过期就好。
    """
    e = str(err or "")
    return any(k in e for k in ("端口没开", "候选地址", "ConnectionError", "Connection refused",
                                "Max retries", "NewConnectionError", "ConnectTimeout"))


def status_cached(probe: bool = False, cfg: dict | None = None,
                  auto: bool = False) -> dict:
    """面板轮询用：默认只读缓存，不触发网络探测（避免页面卡顿）。

    auto=True 是面板状态栏用的：**只在上次是「不可用」时**才顺手重探一次。
    以前失败结果缓存 3 分钟，用户自己把 LM Studio 打开、或者在面板点了载入，
    顶栏那盏灯还挂着「本地模型离线」好几分钟——面板说的和事实不一致，
    比慢一点更糟。成功状态仍然缓存 60 秒，不会每条消息都去敲端口。
    """
    if probe:
        try:
            return detect(cfg or {}, force=True)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "models": []}
    with _LOCK:
        st = dict(_STATUS)
    if auto and not st.get("ok") and (
            not st.get("checked_at")
            or (_conn_fail(st.get("error"))
                and time.time() - float(st.get("checked_at") or 0) > 25)):
        try:
            return detect(cfg or {}, force=True)
        except Exception:  # noqa: BLE001
            pass
    st.setdefault("ok", False)
    st.setdefault("models", [])
    st.setdefault("text_model", st.get("model", ""))
    st.setdefault("vision_model", "")
    return st


# ---------------------------------------------------------------- 选模型
_PREF = {
    "text": ["qwen2.5", "qwen3", "qwen", "glm", "yi", "llama", "gemma"],
    "vision": ["qwen2.5-vl", "qwen3-vl", "qwen3.5", "qwen-vl", "vl", "llava", "minicpm-v", "gemma"],
}


def pick_model(models: list, kind: str = "text", prefer: str = "") -> str:
    """
    auto 选型：中文能力 > 参数量 > 速度。名字里带 vl 的只用来当视觉，
    跑文本判断会被 VL 拖慢一倍以上，所以降权。
    """
    models = [str(m) for m in (models or []) if m]
    if not models:
        return "" if prefer in ("", "auto") else str(prefer)
    prefer = str(prefer or "auto")
    if prefer and prefer != "auto":
        low = prefer.lower()
        exact = [m for m in models if m.lower() == low]
        if exact:
            return exact[0]
        pref = [m for m in models if low in m.lower()]
        if pref:
            return pref[0]
        return prefer

    scored = []
    for name in models:
        low = name.lower()
        if any(k in low for k in ("embed", "embedding", "rerank", "minilm", "bge-")):
            continue
        s = 0.0
        is_vl = any(k in low for k in ("-vl", "vl-", "vision", "llava", "minicpm-v"))
        if kind == "vision":
            if not is_vl:
                continue
            s += 50
        else:
            if is_vl:
                s -= 40
            if "coder" in low:
                s -= 20
        for idx, p in enumerate(_PREF[kind]):
            if p in low:
                s += 18 - idx * 2
                break
        m = re.search(r"(?:^|[-_/ ])(\d+(?:\.\d+)?)\s*b", low)
        if m:
            size = float(m.group(1))
            s += min(18.0, size * 2.0) if kind == "text" else min(18.0, size * 1.5)
        if "instruct" in low or "-it" in low or "chat" in low:
            s += 4
        if "uncensored" in low or "abliterated" in low or "darkidol" in low:
            s -= 3
        scored.append((s, name))
    scored.sort(key=lambda x: (-x[0], len(x[1])))
    return scored[0][1] if scored else ""


# ---------------------------------------------------------------- 角色分配
# 2026-12-26：单模型兼任三个角色。本地不再按角色指派不同模型——
# 用户手动载入 / 程序识别到的那一个本地模型，自动同时担任：
#   judge         裁判：打分、定分类、报置信度
#   safety        安全预筛：看图查四类（性暗示/人体特写/幼化/血腥）
#   ocr_fallback  图文兜底：OCR 读不出字时看图描述、提关键词
# 不再建议一次载入多个模型（8G 卡上互相挤显存、还慢），旧 roles.* 字段已删。
ROLE_KEYS = ("judge", "safety", "ocr_fallback")
ROLE_LABEL = {"judge": "裁判", "safety": "安全预筛", "ocr_fallback": "图文兜底"}
_VISION_HINTS = ("-vl", "vl-", "vl_", "_vl", "vision", "llava", "minicpm-v", "multimodal",
                 "qwen2.5-vl", "qwen3-vl", "gemma-4-e4b", "internvl", "pixtral")
_JUNK_HINTS = ("embed", "embedding", "rerank", "minilm", "bge-", "whisper", "tts")


def is_vision_name(name: str) -> bool:
    low = str(name or "").lower()
    return any(k in low for k in _VISION_HINTS)


def _meta_index(lm: dict) -> dict:
    """扫描结果的索引：按目录名、文件名、去扩展名三种键都能查到，因为
    llama-server 报出来的 id 可能是路径、也可能是文件名。"""
    try:
        import sc_models
        models = sc_models.scan(str(lm.get("models_root") or ""))
    except Exception:  # noqa: BLE001
        return {}
    idx = {}
    for m in models:
        idx[str(m.get("name") or "").lower()] = m
        f = str(m.get("file") or "").lower()
        if f:
            idx[f] = m
            idx[f[:-5] if f.endswith(".gguf") else f] = m
    return idx


def _match_live(want: str, live: list) -> str:
    """用户在配置里写的名字 → 服务端真实在跑的那个 id。"""
    want = str(want or "").strip()
    if not want or want == "auto":
        return ""
    low = want.lower()
    for name in live:
        if name.lower() == low:
            return name
    for name in live:
        if low in name.lower():
            return name
    return ""


def _auto_pick(role: str, live: list, meta: dict) -> str:
    """auto 的挑法：多模态优先 → 体量大（看得准）→ ctx 大 → 中文词表覆盖 → 名字短。"""
    live = [str(x) for x in (live or []) if x]
    if not live:
        return ""
    scored = []
    for name in live:
        low = name.lower()
        if any(k in low for k in _JUNK_HINTS):
            continue
        info = meta.get(low) or meta.get(low[:-5] if low.endswith(".gguf") else low) or {}
        vl = is_vision_name(name) or bool(info.get("vision"))
        size = float(info.get("size_gb") or 0)
        ctx = int(info.get("ctx_train") or 0)
        zh = any(k in low for k in ("qwen", "glm", "yi-", "yi_", "deepseek", "internlm",
                                    "baichuan", "minicpm", "chatglm"))
        s = 0.0
        if role == "judge":
            # 视觉模型跑纯文本判断会慢一倍以上，宁可让位给同尺寸的文本模型
            s += -40 if vl else 0
            s += 12 if zh else 0
            s += min(10.0, ctx / 32768 * 4) if ctx else 0
            s += min(10.0, size * 2)
        else:
            # 安全预筛 / 图文兜底：不是多模态就基本没用
            if not vl:
                continue
            s += 50
            s += min(14.0, size * 2.2)
            s += 12 if zh else 0
            s += min(8.0, ctx / 65536 * 4) if ctx else 0
        scored.append((s, name))
    if not scored:
        return ""
    scored.sort(key=lambda x: (-x[0], len(x[1])))
    return scored[0][1]


def resolve_roles(cfg: dict | None = None, live: list | None = None,
                  with_meta: bool = False) -> dict:
    """
    单模型兼任三角色：本地只认一个主模型（手动载入 / 程序识别到的那个），
    裁判（初分/分类）、安全预筛、图文兜底全部由它自动担任；不再按 roles.* 分角色指派。

    优先级：多模态在线模型（安全预筛/兜底要看图）> 中文/体量合适的文本模型 > 第一个在线模型。
    返回 {judge, safety, ocr_fallback, judge_src..., main}；挑不出来就是空串。
    """
    lm = (cfg or {}).get("local_model") or {}
    live = [str(x) for x in (live or []) if x]
    meta = _meta_index(lm) if (with_meta and live) else {}
    if not lm.get("enabled", True):
        main = ""
    else:
        main = (_auto_pick("safety", live, meta) or _auto_pick("judge", live, meta)
                or (live[0] if live else ""))
    # 只有多模态模型才兼任得了安全预筛/图文兜底；纯文本模型只担裁判，看图两步跳过。
    info = meta.get(main.lower()) if main else None
    vision_ok = bool(main) and (is_vision_name(main) or bool((info or {}).get("vision")))
    out: dict = {}
    for role in ROLE_KEYS:
        val = main if (role == "judge" or vision_ok) else ""
        out[role] = val
        out[f"{role}_src"] = ("main" if main else "none") if val else "none"
    out["main"] = main
    out["vision_ok"] = vision_ok
    return out


# ---------------------------------------------------------------- 本地视觉
VISION_PROMPT = (
    "只客观描述这张画面，不做安全判定、不评价美丑：1) 画面主体是什么、在做什么；"
    "2) 画面里的文字（有就逐字摘出来）；3) 属于哪类：真人自拍/写真、动漫插画、聊天截图、表情包、其他；"
    "4) 认得的人物/角色/作品/标志/品牌写「角色全名（作品名）」；认不出或只有几分像写「疑似…」"
    "并描述最显眼的外形特征（发色、服装、道具、标志性元素），别硬猜。两三句即可。"
)

# 安全预筛·本地 VLM 复核（2026-12-24 第 4 条）：只做四项——人体特写 / 性暗示 /
# 幼态疑似未成年 / 血腥；输出 确认|疑似存疑|误判可能|无法判断 + 依据。
# 器官检测只作高召回报警器，不单独定罪，复核只针对这四项收窄。
SAFETY_REVIEW_PROMPT = (
    "看这张图，只做四项安全复核。只回一个 JSON，不要任何解释：\n"
    '{"closeup":false,"suggestive":false,"minor_suspect":false,"gore":false,'
    '"conf":0.0,"verdict":"确认|疑似存疑|误判可能|无法判断","why":""}\n'
    "四项口径（宁少报不多报，拿不准不写确认）：\n"
    "- closeup：人体特写（裸露/半裸的胸、臀、胯、腿或躯干占画面主体；穿衣完整人物、脸/自拍特写、正常合影、全身、远景、风景物品一律 false；人体特写只是复核线索，单独出现不构成色情；色情判定前提是器官检测命中，人形检测没命中时也可能正是人体部位特写，由本项与 verdict 参与复核）；\n"
    "- suggestive：性暗示（性化姿势刻意突出性部位、情趣/内衣、情色场景、配文明示性交易/招募；cosplay/二次元插画/游戏立绘/写真/礼服/舞台装/露肩抹胸等正常服饰、健身、日常泳装一律 false，仅露肩露背不构成性暗示，须同时有明确性化意图）；\n"
    "- minor_suspect：幼态/疑似未成年（学生脸、幼态体型/童颜、二次元幼童比例；正常亲子/校园/儿童向插画 false；拿不准可在 why 注「疑似」）；\n"
    "- gore：真实/逼真血腥（伤口、尸体、内脏、断肢、大量流血；卡通/游戏特效血浆、番茄酱 false）；\n"
    "- verdict：确认=明显命中且把握高（对应项置 true）；疑似存疑=有苗头/信号冲突需人看；"
    "误判可能=多半误报（衣物纹理、玩偶、海报、器官框误触等）；无法判断=看不清/信息不足；\n"
    "- conf：0-1 把握；why：20 字内依据（哪一项、画面什么特征）。"
)
# 保留旧名指向新四项提示词，避免旧调用点或旧测试仍读到旧口径
SAFETY_PROMPT = SAFETY_REVIEW_PROMPT

# 2026-12-25：安全预筛范围（多选）——只复核勾选的类型，没勾的项不写进提示词、也不据此拦截。
SAFETY_SCOPE_OPTIONS = ("幼化/未成年", "血腥", "性暗示", "人体特写")
SAFETY_SCOPE_KEYS = {"幼化/未成年": "minor_suspect", "血腥": "gore",
                     "性暗示": "suggestive", "人体特写": "closeup"}
_SAFETY_SCOPE_DESC = {
    "人体特写": "- closeup：是不是人体特写（裸露/半裸的胸、臀、胯、腿或躯干占画面主体；穿衣完整的人物、脸部/自拍特写、正常合影、全身、远景、风景物品一律 false；单独出现不构成色情；人形检测未中时本项用于 VLM 复核，前提是器官检测命中）；",
    "性暗示": "- suggestive：有没有性暗示（性化姿势刻意突出性部位、情趣/内衣、情色场景、配文明示性交易/招募；cosplay/二次元插画/游戏立绘/写真/礼服/舞台装/露肩抹胸、健身、日常泳装一律 false，仅露肩露背不构成性暗示）；",
    "幼化/未成年": "- minor_suspect：对象看起来是否幼态/疑似未成年（学生脸、幼态体型/童颜、二次元幼童比例；正常亲子/校园/儿童向插画 false；拿不准可在 why 注「疑似」）；",
    "血腥": "- gore：真实/逼真血腥（伤口、尸体、内脏、断肢、大量流血；卡通/游戏特效血浆、番茄酱 false）；",
}


def cloud_api_ready(cfg: dict | None = None) -> bool:
    """是否配置了可用的云端模型 API（API 池开着，且当前那家至少填了地址和 key）。"""
    try:
        import sc_vlmapi
        p = sc_vlmapi.primary(cfg or {}) or {}
        return bool(str(p.get("base") or "").strip()) and bool(str(p.get("key") or "").strip())
    except Exception:  # noqa: BLE001
        return False


def safety_scope(cfg: dict | None = None) -> list:
    """读配置里的安全预筛黄暴范围；没配（缺字段）默认全选，空列表 = 一个都不查。

    2026-12-31：没有配置可用的云端模型 API 时强制全选（不可取消勾选）——
    此时本地安全预筛是唯一的 AI 安全兜底，面板也同步锁定四项。
    """
    if not cloud_api_ready(cfg):
        return list(SAFETY_SCOPE_OPTIONS)
    lm = ((cfg or {}).get("local_model") or {})
    raw = lm.get("safety_scope", None)
    if raw is None:
        return list(SAFETY_SCOPE_OPTIONS)
    if isinstance(raw, str):
        raw = [x.strip() for x in re.split(r"[,，、;；\s]+", raw) if x.strip()]
    if not isinstance(raw, list):
        return list(SAFETY_SCOPE_OPTIONS)
    picked = [x for x in SAFETY_SCOPE_OPTIONS if x in [str(v).strip() for v in raw]]
    return picked


def _safety_prompt_for(scope) -> str:
    """按范围拼安全预筛提示词；全选时原样返回完整四项提示词。"""
    scope = list(scope or [])
    if all(x in scope for x in SAFETY_SCOPE_OPTIONS):
        return SAFETY_REVIEW_PROMPT
    items = "\n".join(_SAFETY_SCOPE_DESC[x] for x in SAFETY_SCOPE_OPTIONS if x in scope)
    return (
        "看这张图，只做以下安全复核项（没列出的项不要判断，对应字段一律 false）。只回一个 JSON，不要任何解释：\n"
        '{"closeup":false,"suggestive":false,"minor_suspect":false,"gore":false,'
        '"conf":0.0,"verdict":"确认|疑似存疑|误判可能|无法判断","why":""}\n'
        f"复核范围：{'、'.join(x for x in SAFETY_SCOPE_OPTIONS if x in scope)}（只按这些项的口径判断，宁少报不多报，拿不准不要写确认）：\n"
        + items + "\n"
        "- verdict：确认=画面有明显命中且把握高（对应项置 true）；疑似存疑=有苗头/信号冲突需人看；"
        "误判可能=多半是误报（衣物纹理、玩偶、海报、器官框误触等）；无法判断=看不清/信息不足；\n"
        "- conf：0-1 把握；why：20 字内依据（哪一项、画面什么特征）。"
    )
# 命中的类别 → 落到既有的敏感种类上（档位 / 必拦规则全部复用）
SAFETY_TO_KIND = {"minor": "色情", "nude": "色情", "gore": "血腥",
                  "violence": "暴力", "drugs": "毒品", "hate": "邪教"}


def _img_b64(path: str, max_side: int = 1024) -> str:
    """缩到 1024 长边再转 base64：视觉模型不需要更大，传大图只会更慢。"""
    import base64
    from io import BytesIO

    from PIL import Image
    # 2026-12-17 第 10 条：GIF 动图取多帧拼成一张联系表，避免只看到首帧
    try:
        import sc_gif
        if sc_gif.is_animated(path):
            _b = sc_gif.contact_b64(path, max_frames=6, max_side=max_side, quality=85)
            if _b:
                return _b
    except Exception:  # noqa: BLE001
        pass
    with Image.open(path) as im:
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        if max(im.size) > max_side:
            im.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = BytesIO()
        im.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def _vl_post(b64: str, prompt: str, model: str, st: dict, cfg: dict,
             max_tokens: int = 200, temperature: float = 0.2) -> str:
    """给任意 OpenAI 兼容端口 / Ollama 发一次看图请求，返回纯文本。"""
    lm = cfg.get("local_model") or {}
    timeout = float(lm.get("timeout", 25)) * 3
    base = str(st.get("base") or "").rstrip("/")
    if st.get("backend") == "ollama":
        payload = {"model": model, "prompt": prompt, "images": [b64], "stream": False,
                   "think": False,
                   "options": {"temperature": temperature, "num_predict": max_tokens}}
        r = requests.post(f"{base}/api/generate", json=payload, timeout=timeout)
        if r.status_code == 400:
            payload.pop("think", None)
            r = requests.post(f"{base}/api/generate", json=payload, timeout=timeout)
        r.raise_for_status()
        return str(r.json().get("response") or "").strip()
    payload = {"model": model, "temperature": temperature, "max_tokens": max_tokens,
               "messages": [
                   {"role": "user", "content": [
                       {"type": "text", "text": prompt},
                       {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                   ]}], **_no_think(base)}
    if lm.get("no_prompt_cache"):
        # 2027-01-01 实测：评测连打多张图时，llama.cpp 槽位提示词缓存（LCP 复用）会被
        # 污染，模型中途退化成 "/" 连发 → 判「模型没返回 JSON」。评测场景禁用缓存换稳定。
        payload["cache_prompt"] = False
    if lm.get("dump_payload"):
        try:
            _dn = int(lm.get("_dump_n") or 0)
            if _dn < 3:
                _dp = dict(payload)
                _dp["_base"] = base
                with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                       "data", f"_dbg_payload_{_dn}.json"), "w", encoding="utf-8") as _f:
                    json.dump(_dp, _f, ensure_ascii=False)
                lm["_dump_n"] = _dn + 1
        except Exception:  # noqa: BLE001
            pass
    r = requests.post(f"{base}/v1/chat/completions", json=payload, timeout=timeout)
    if r.status_code == 400 and "chat_template_kwargs" in payload:
        _NO_THINK[base] = True
        payload.pop("chat_template_kwargs", None)
        r = requests.post(f"{base}/v1/chat/completions", json=payload, timeout=timeout)
    r.raise_for_status()
    content, reasoning, finish = _msg_of(r.json())
    if not content and (reasoning or finish == "length"):
        # 同上：看图也会先写一段思考。只给 220 token 时正文一个字都留不下，
        # 于是 describe_image 判成「模型返回空」、本地视觉兜底整条失效。
        r2 = requests.post(f"{base}/v1/chat/completions",
                           json={**payload, "max_tokens": min(2048, max(int(max_tokens) * 5, 800))},
                           timeout=timeout)
        r2.raise_for_status()
        content = _msg_of(r2.json())[0]
    return content


def _model_loaded(name: str, loaded) -> bool:
    """模型名在不在「已载入」列表里。LM Studio 会带量化后缀、Ollama 会带 :latest，
    所以按包含关系认，不要求一字不差。"""
    n = str(name or "").strip().lower()
    if not n:
        return False
    for x in (loaded or []):
        s = str(x or "").strip().lower()
        if s and (n == s or n in s or s in n):
            return True
    return False


def _vl_ready(vm: str, st: dict, cfg: dict) -> tuple:
    """视觉模型现在能不能用。返回 (能用, 原因)。

    默认要求「已经在显存里」：LM Studio / Ollama 收到请求时会现场加载模型，
    8G 卡上这一下就是几十秒，还把显存占住。用户明确要求改成手动载入，
    所以没载入就跳过——少一次描述，不会让搬运停摆。
    """
    # 视觉模型只用手动载入的：写死为开（不再提供开关）。
    # 逻辑：没载入就跳过，绝不为了看一张图现场拉起几个 G 的模型。
    loaded = [x for x in ((st or {}).get("loaded") or []) if x]
    if loaded:
        if _model_loaded(vm, loaded):
            return True, ""
        return False, f"视觉模型未载入显存：{vm}（手动载入后才用，不再自动拉起）"
    # llama-server / llama.cpp 不提供「已载入」列表（loaded=[]）：
    # 只要 /v1/models 里有它、此刻服务也在线，就当作已就绪（否则纯 llama-server 会用不了视觉角色）。
    serving = [str(x) for x in ((st or {}).get("models") or []) if x]
    if not serving or _model_loaded(vm, serving):
        return True, ""
    return False, f"视觉模型未载入显存：{vm}（服务端只提供：{'、'.join(serving[:3])}）"


def describe_image(path: str, cfg: dict) -> dict:
    """本地视觉兜底（0 元）：OCR 读不出字时，让「图文兜底」角色看一眼。"""
    cfg = cfg or {}
    t0 = time.time()
    out = {"ok": False, "text": "", "keywords": [], "model": "", "ms": 0, "error": ""}
    if not path or not os.path.exists(path):
        out["error"] = "图片不存在"
        return out
    # 用缓存状态而不是每张图都重新探测：detect() 会试跑一句，
    # 8G 卡上模型正忙时这一下就要几秒，九图连发等于白等九次。
    st = status_cached(auto=True, cfg=cfg)
    if not st.get("ok"):
        out["error"] = st.get("error") or "本地视觉语言模型（VLM）未运行"
        return out
    vm = (st.get("roles") or {}).get("ocr_fallback") or st.get("vision_model") or ""
    if not vm:
        out["error"] = "没有可用的本地视觉模型（没扫到多模态的，或没指派「图文兜底」）"
        return out
    ok, why = _vl_ready(vm, st, cfg)
    if not ok:
        out["error"] = why
        out["skipped"] = True
        return out
    try:
        text = _vl_post(_img_b64(path), VISION_PROMPT, vm, st, cfg, max_tokens=220)
        from sc_ocr import extract_keywords
        out.update({"ok": bool(text), "text": text, "keywords": extract_keywords(text, 5),
                    "model": vm, "error": "" if text else "模型返回空",
                    "prompt_type": "vision_fallback"})
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    out["ms"] = int((time.time() - t0) * 1000)
    return out


# ---------------------------------------------------------------- 安全预筛
def _safety_risk(hits) -> str:
    """命中的键 → 风险等级。纯函数，方便回归测试。"""
    hits = [str(h) for h in (hits or [])]
    if not hits:
        return "none"
    if any(h in ("minor", "nude", "gore") for h in hits):
        return "high"
    return "mid"


def safety_min_conf(cfg: dict | None = None) -> float:
    """本地安全预筛「直接判隔离」所需的最低置信度（2026-12-23 第 16 条）。"""
    try:
        v = float(((cfg or {}).get("sensitive") or {}).get("safety_min_conf", 0.7))
    except Exception:  # noqa: BLE001
        v = 0.7
    return max(0.3, min(1.0, v))


def _safety_from_data(data: dict, scope) -> dict:
    """把 VLM 返回的四项 JSON 解析成统一安全结构（safety_review / joint_review 共用）。"""
    scope = list(scope or [])
    sel_keys = {SAFETY_SCOPE_KEYS[x] for x in scope}
    data = data or {}
    # 2026-12-26：模型没给安全段（JSON 截断/只回了分类段）时不能当「四项无命中=误判可能」
    # 放行——返回 ok=False 让调用方退回落单复核/按未复核处理。
    if not any(k in data for k in ("closeup", "suggestive", "minor_suspect", "gore", "verdict")):
        return {"ok": False, "closeup": False, "suggestive": False, "minor_suspect": False,
                "gore": False, "conf": 0.0, "verdict": "", "why": "", "scope": scope,
                "error": "模型没给安全段（缺四项与 verdict）"}

    def _b(k):
        if k not in sel_keys:
            return False          # 没勾的项一律不算命中
        v = data.get(k)
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "是")
        return v is True

    try:
        conf = float(data.get("conf", data.get("confidence", 0)) or 0)
    except Exception:  # noqa: BLE001
        conf = 0.0
    conf = max(0.0, min(1.0, conf))
    verdict = str(data.get("verdict") or "").strip()
    flags = {"closeup": _b("closeup"), "suggestive": _b("suggestive"),
             "minor_suspect": _b("minor_suspect"), "gore": _b("gore")}
    if verdict not in ("确认", "疑似存疑", "误判可能", "无法判断"):
        _any = any(flags.values())
        verdict = "确认" if (_any and conf >= 0.5) else ("疑似存疑" if _any else "误判可能")
    if verdict == "确认" and not any(flags.values()):
        verdict = "误判可能"
    return {"ok": True, **{k: bool(v) for k, v in flags.items()},
            "conf": conf, "verdict": verdict,
            "why": str(data.get("why") or data.get("evidence") or "").strip()[:100],
            "scope": scope}


def guard_tripped(cfg: dict | None = None, within_s: float = 300.0) -> bool:
    """资源看门狗最近是否触发过（触发后会卸载本地模型；相关操作应转交云端/纯规则）。"""
    try:
        import sc_guard
        st = sc_guard.status(cfg)
        evs = [e for e in (st.get("events") or []) if isinstance(e, dict)]
        if not evs:
            return False
        last = max(float(e.get("at") or 0) for e in evs)
        return bool(last) and (time.time() - last) <= float(within_s)
    except Exception:  # noqa: BLE001
        return False


# 文字类安全预筛（2026-12-30）：本地 VLM 对「正文 + 图内文字/视觉描述」也做一次安全预筛。
# 词库规则只能抓字面，谐音/暗语/拼音缩写/隐喻会漏；这里只判三项高风险语义，
# 不评价好不好笑、不打分。宁少报不多报，拿不准写疑似存疑，不写确认。
SAFETY_TEXT_PROMPT = (
    "只对下面群聊文字（正文＋图内文字）做安全预筛，不评价好坏、不打分、不分类。"
    "只回一个 JSON，不要任何解释：\n"
    '{"minor_sexual":false,"sexual":false,"gore":false,"conf":0.0,'
    '"verdict":"确认|疑似存疑|误判可能|无法判断","why":""}\n'
    "三项口径（宁少报不多报，拿不准不写确认）：\n"
    "- minor_sexual：文字明确涉未成年带性化、性交易、引诱、招募（含谐音/拼音缩写/暗语）；"
    "正常新闻通报、案件报道、科普、法律讨论、批评揭露、二次元非性化不算；\n"
    "- sexual：露骨色情描述、招嫖/卖片/福利资源/色情交易引流、性服务报价或留联系方式；"
    "普通情感讨论、医学健康、吐槽玩梗、影视台词不算；\n"
    "- gore：真实血腥暴力细节描述（伤口、尸体、虐杀、处决细节）；"
    "影视/游戏/小说等虚构创作、新闻简讯、评论战争不算；\n"
    "- verdict：确认=明确命中且把握高（对应项置 true）；疑似存疑=有暗语/苗头但拿不准；"
    "误判可能=正常内容被误触；无法判断=看不明白/信息不足；\n"
    "- conf：0-1 把握；why：20 字内依据（哪一项、命中哪段）。"
)
_SAFETY_TEXT_HITS = (("minor_sexual", "minor"), ("sexual", "nude"), ("gore", "gore"))


def _st_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("true", "1", "yes", "是", "y")


def _norm_text_safety(data: dict, model: str = "") -> dict:
    """把模型返回的文字安全预筛字段（minor_sexual/sexual/gore/conf/verdict/why）
    归一成 safety_text_review 的返回结构；安全文字预筛与本地裁判顺带产出共用。"""
    out = {"ok": False, "hits": [], "suspect_hits": [], "minor_sexual": False,
           "sexual": False, "gore": False, "conf": 0.0, "verdict": "", "why": "",
           "model": model or "", "prompt_type": "safety_text_screen", "ms": 0,
           "skipped": False, "error": ""}
    if not isinstance(data, dict) or not data:
        return out
    for k, _hk in _SAFETY_TEXT_HITS:
        if _st_bool(data.get(k)):
            out[k] = True
    _v = str(data.get("verdict") or "").strip()
    if _v not in ("确认", "疑似存疑", "误判可能", "无法判断"):
        _v = "确认" if (out["minor_sexual"] or out["sexual"] or out["gore"]) else "误判可能"
    try:
        _cf = float(data.get("conf") or 0)
    except (TypeError, ValueError):
        _cf = 0.0
    out.update({"ok": True, "verdict": _v, "conf": max(0.0, min(1.0, _cf)),
                "why": str(data.get("why") or "")[:80]})
    hits, sus = [], []
    for k, _hk in _SAFETY_TEXT_HITS:
        if not out[k]:
            continue
        if _v == "确认":
            hits.append(_hk)
        elif _v in ("疑似存疑", "无法判断"):
            sus.append(_hk)
    out["hits"], out["suspect_hits"] = hits, sus
    return out


# ---- 动态字数预算（2027-01-01）：不再把「喂给模型的最大字数」写死 ----------------

_CTX_CACHE: dict = {"at": 0.0, "base": "", "n": None}


def ctx_tokens(cfg: dict | None = None, st: dict | None = None) -> int | None:
    """推理服务的有效上下文长度（token）；问不到就 None。

    llama.cpp：GET /props → default_generation_settings.n_ctx（按并行槽位分摊后的
    单槽 ctx，就是一次请求真正能用的长度）。LM Studio / Ollama / 探测失败 → None。
    结果按 base 缓存 60 秒：载入/卸载模型会换 ctx，60 秒内认定没变，够用。
    """
    try:
        st = st or status_cached(cfg=cfg)
        base = str(st.get("base") or "").rstrip("/")
        if not base:
            return None
        now = time.time()
        if _CTX_CACHE.get("base") == base and now - float(_CTX_CACHE.get("at") or 0) < 60:
            return _CTX_CACHE.get("n")
        n = None
        try:
            import urllib.request as _ur
            with _ur.urlopen(base + "/props", timeout=1.5) as r:
                d = json.loads(r.read(262144) or b"{}")
            n = int(((d.get("default_generation_settings") or {}).get("n_ctx")) or 0) or None
        except Exception:
            n = None
        _CTX_CACHE.update({"at": now, "base": base, "n": n})
        return n
    except Exception:
        return None


def text_budget_chars(cfg: dict | None = None, st: dict | None = None,
                      reserve_tokens: int = 2600, quality_cap: int = 4000,
                      floor: int = 600) -> int:
    """喂给模型的正文/OCR 字数预算（2027-01-01 起动态，config max_chars 只当手动档）。

    · `local_model.max_chars` > 0 → 手动档照旧；但问得到 ctx 时也不许超过剩余上下文
      （手滑填太大不再把 prompt 撑爆成 400）。
    · = 0 → 自动：按模型剩余上下文动态算，再压质量上限（4B 级模型长文读过就忘，
      预算由「剩余上下文」和「质量」两头夹，不是越大越好）。
    · 问不到 ctx → 手动档原值 / 自动档退 1200（2026-12-29 起的老默认，保守）。
    reserve_tokens：系统提示+指令+输出 max_tokens+（看图时）图片 token 的预留，
    调用方按场景给：看图判定 ~2600（图片 ~750 + 系统 ~500 + 指令 ~500 + 输出 560 + 余量），
    纯文字预筛 ~1200。
    """
    lm = (cfg or {}).get("local_model") or {}
    try:
        cap = int(lm.get("max_chars") or 0)
    except Exception:
        cap = 0
    _n = None
    try:
        _n = ctx_tokens(cfg=cfg, st=st)
    except Exception:
        _n = None
    if _n:
        _dyn = max(floor, min(quality_cap, int(_n) - max(600, reserve_tokens)))
        return min(cap, _dyn) if cap > 0 else _dyn
    return cap if cap > 0 else 1200


def safety_text_review(text: str = "", ocr_text: str = "", cfg: dict | None = None,
                       extra_text: str = "") -> dict:
    """本地 VLM 文字类安全预筛（正文 + 图内文字/描述）。0 token。

    返回 {ok, hits, suspect_hits, minor_sexual, sexual, gore, conf, verdict, why,
          model, prompt_type:"safety_text_screen", ms, skipped, error, clipped}
    """
    cfg = cfg or {}
    lm = cfg.get("local_model") or {}
    t0 = time.time()
    out = {"ok": False, "hits": [], "suspect_hits": [], "minor_sexual": False,
           "sexual": False, "gore": False, "conf": 0.0, "verdict": "", "why": "",
           "model": "", "prompt_type": "safety_text_screen", "ms": 0,
           "skipped": False, "error": ""}
    if not lm.get("enabled", True):
        out.update({"skipped": True, "error": "本地视觉语言模型（VLM）已关闭"})
        return out
    blob_raw = "\n".join(x for x in (str(text or ""), str(ocr_text or ""), str(extra_text or "")) if str(x or "").strip())
    blob, _dropped = sc_text.clean_noise(blob_raw)
    if len(blob.strip()) < 8:
        out.update({"skipped": True, "error": "文字太短，跳过文字安全预筛"})
        return out
    _mc = text_budget_chars(cfg=cfg, reserve_tokens=1200, quality_cap=3000)  # 纯文字：无图片占位
    blob = sc_text.clip_text(blob, _mc)
    st = status_cached(auto=True, cfg=cfg)
    if not st.get("ok"):
        out.update({"skipped": True, "error": st.get("error") or "本地视觉语言模型（VLM）未运行"})
        return out
    roles = st.get("roles") or {}
    vm = (roles.get("safety") or roles.get("judge") or st.get("vision_model")
          or st.get("text_model") or st.get("model") or "")
    if not vm:
        out.update({"skipped": True, "error": "没有可用的本地模型"})
        return out
    lm2 = {**lm, "base": st.get("base") or lm.get("base"), "model": vm}
    try:
        raw = _chat_raw(SAFETY_TEXT_PROMPT + "\n【文字】\n" + blob, lm2,
                        system="你是内容安全预筛员，只输出 JSON。", json_mode=True, max_tokens=160)
        data = _parse_json(raw) or {}
        if not data:
            out["error"] = "模型没返回 JSON"
        else:
            out.update(_norm_text_safety(data, vm))
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    out["ms"] = int((time.time() - t0) * 1000)
    return out


def safety_review(path: str, cfg: dict) -> dict:
    """本地 VLM 安全复核（四项）：closeup / suggestive / minor_suspect / gore
    → verdict 确认|疑似存疑|误判可能|无法判断 + why。
    0 token；模型不可用返回 skipped=True（调用方按「未复核」留痕，不让器官单独定罪）。
    """
    cfg = cfg or {}
    lm = cfg.get("local_model") or {}
    t0 = time.time()
    scope = safety_scope(cfg)
    out = {"ok": False, "closeup": False, "suggestive": False, "minor_suspect": False,
           "gore": False, "conf": 0.0, "verdict": "", "why": "", "model": "",
           "prompt_type": "safety_review_four", "scope": scope, "ms": 0, "skipped": False, "error": ""}
    if not lm.get("enabled", True):
        out.update({"skipped": True, "error": "本地视觉语言模型（VLM）已关闭"})
        return out
    if not scope:
        out.update({"skipped": True, "error": "安全预筛范围为空（未勾选任何类型）"})
        return out
    if not path or not os.path.exists(path):
        out.update({"skipped": True, "error": "图片不存在"})
        return out
    st = status_cached(auto=True, cfg=cfg)
    if not st.get("ok"):
        out.update({"skipped": True, "error": st.get("error") or "本地视觉语言模型（VLM）未运行"})
        return out
    vm = (st.get("roles") or {}).get("safety") or (st.get("roles") or {}).get("judge") or ""
    if not vm:
        out.update({"skipped": True, "error": "没有可用的本地视觉模型"})
        return out
    ok, why = _vl_ready(vm, st, cfg)
    if not ok:
        out.update({"skipped": True, "error": why})
        return out
    try:
        raw = _vl_post(_img_b64(path, 896), _safety_prompt_for(scope), vm, st, cfg,
                       max_tokens=180, temperature=0)
        data = _parse_json(raw) or {}
        parsed = _safety_from_data(data, scope)
        if not parsed.get("ok"):
            out["error"] = "模型没返回 JSON"
        else:
            out.update(parsed)
            out.update({"model": vm, "prompt_type": "safety_review_four"})
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    out["ms"] = int((time.time() - t0) * 1000)
    return out


# ---------------------------------------------------------------- 联合复核 + 规则语境复核
# 2026-12-26 用户要求：
#   · 裁判初分 + 安全预筛合并为一次本地 VLM 调用、双段输出（分类分 / 安全项 + 词库规则语境），
#     同一份内容一次看完，避免重复读图和两套结论打架；器官检测仍独立联动，拿不准送审。
#   · 词库规则命中后可开「本地 VLM 复核」：看语境、主体/附带、是否玩梗/新闻科普/正常讨论。
RULE_REVIEW_PROMPT = (
    "下面这段群聊内容命中了本地词库规则（{codes}）。请在语境层面复核：它到底是真违规，"
    "还是玩梗/整活/反讽、新闻科普转述、影视台词、医学学术讨论、正常聊天误触词。\n"
    "只回一个 JSON，不要任何解释：\n"
    '{"verdict":"确认|误判可能|无法判断","context":"玩梗|新闻科普|正常讨论|真实违规|其他",'
    '"conf":0.0,"why":""}\n'
    "- verdict：确认=确实在做规则要拦的事（留渠道/交易/教程/涉未成年性化/煽动号召/涉政攻击等，且主体就是它）；"
    "误判可能=玩梗、反讽、新闻转述、科普、正常讨论或单纯附带提到；无法判断=信息不足/拿不准。\n"
    "- 涉政提示：国内政治人物被恶搞/侮辱/调侃/P图/丑化漫画、国家象征被丑化攻击属于确认；"
    "正常新闻截图/纪念/科普则不是；有图时以画面为准，不要只凭 OCR 乱字猜。\n"
    "- conf：0-1 把握；why：20 字内依据。"
)

def _clean_roast(v) -> str:
    """本地 VLM 写的吐槽/锐评：去引号换行、限 40 字；「无/空/没有」当没写。

    2026-12-27 用户：「AI 嘴替，本地 VLM 也能办到吧」——以前 roast 只由云端 LLM 写，
    本地定稿一律留空；现在本地 VLM 的 judge 也能带一个 roast，0 Token 也能当嘴替。
    """
    s = str(v or "").strip().strip('"\'“”‘’「」')
    s = re.sub(r"\s+", " ", s).strip()
    if not s or s.lower() in ("none", "null", "无", "空", "没有", "暂无"):
        return ""
    return s[:40]


_JOINT_FMT = ('{"judge":{"category":"","tags":[],"why":"","roast":"","why_share":[""],"worth":true,"score":0,"conf":0.0,'
              '"keywords":[],"comment":"","need_image":true},'
              '"safety":{"closeup":false,"suggestive":false,"minor_suspect":false,"gore":false,'
              '"conf":0.0,"verdict":"确认|疑似存疑|误判可能|无法判断","why":"",'
              '"rule_context":{"verdict":"确认|误判可能|无法判断","context":"","why":""}}}')


def _safety_model(cfg: dict | None = None) -> tuple:
    """本地安全/视觉角色当前可用模型与状态。返回 (model, st, err)。"""
    cfg = cfg or {}
    lm = cfg.get("local_model") or {}
    if not lm.get("enabled", True):
        return "", {}, "本地视觉语言模型（VLM）已关闭"
    st = status_cached(auto=True, cfg=cfg)
    if not st.get("ok"):
        return "", st, st.get("error") or "本地视觉语言模型（VLM）未运行"
    roles = st.get("roles") or {}
    vm = (roles.get("safety") or roles.get("ocr_fallback") or roles.get("judge")
          or st.get("vision_model") or st.get("model") or "")
    if not vm:
        return "", st, "没有可用的本地视觉模型"
    ok, why = _vl_ready(vm, st, cfg)
    if not ok:
        return "", st, why
    return vm, st, ""


def joint_review(path: str, text: str = "", ocr_text: str = "", keywords=None,
                 category_hint: str = "", cfg: dict | None = None,
                 rules: dict | None = None, cats: list | None = None,
                 meme_ref: str = "", prompt_mode: str = "") -> dict:
    """一次本地 VLM 调用、双段输出：分类分（judge）+ 安全复核（safety，含词库规则语境）。

    返回 {ok, judge, safety, model, prompt_type:"joint_review", ms, error}。
    模型不可用/失败时 ok=False，调用方退回各自独立调用（safety_review / judge）。
    """
    cfg = cfg or {}
    t0 = time.time()
    out = {"ok": False, "judge": {}, "safety": {}, "model": "",
           "prompt_type": "joint_review", "ms": 0, "error": "", "skipped": False}
    scope = safety_scope(cfg)
    if not scope:
        out.update({"skipped": True, "error": "安全预筛范围为空"})
        return out
    if not path or not os.path.exists(path):
        out.update({"skipped": True, "error": "图片不存在"})
        return out
    vm, st, err = _safety_model(cfg)
    if not vm:
        out.update({"skipped": True, "error": err})
        return out
    _pmode = str(prompt_mode or "").strip().lower()
    if _pmode not in ("full", "lite"):
        _pmode = "full" if local_main_mode(cfg) else "lite"
    if cats:
        cat_names = [c for c in cats if c]
    else:
        cat_names = [k for k, v in (cfg.get("categories") or {}).items()
                     if not k.startswith("_") and bool((v or {}).get("enabled", True))]
    sys_txt = _build_system(cat_names, rules, mode=_pmode)
    lm = cfg.get("local_model") or {}
    # 2027-01-01：字数预算动态化——config max_chars=0 时按模型剩余上下文自动算，
    # >0 当手动上限（也不会超过剩余上下文）。看图场景预留 ~2600 token（图片+系统+输出）。
    max_chars = text_budget_chars(cfg=cfg, reserve_tokens=2600)
    text, ocr_text, _clean_note = _clean_judge_inputs(text or "", ocr_text or "")
    text, ocr_text = sc_text.clip_text(text, max_chars), sc_text.clip_text(ocr_text, max_chars)
    prompt = (
        sys_txt + "\n\n"
        "【同时做安全复核】" + _safety_prompt_for(scope) + "\n"
        "同时结合【正文】/【图片里识别到的文字】做文字安全预筛：明确涉未成年性化、招嫖/色情交易引流、真实血腥细节时对应项（minor_suspect/suggestive/gore）置 true 并在 why 写明；正常新闻通报、科普、玩梗不算。\n"
        "并对文案/图内文字判断词库语境 rule_context：真在做留渠道/交易/教程/涉未成年性化/煽动号召，还是玩梗/新闻科普/正常讨论；"
        "画面涉国内政治人物被恶搞/侮辱/调侃/P图/丑化漫画，或国旗国徽等国家象征被丑化/攻击，"
        "也算真实违规（rule_context 写「真实违规」，judge 分类归 政治 ≤2、worth=false）。\n"
        "合并输出一个 JSON：judge=分类打分（category/tags/why/roast/why_share/worth/score/conf/keywords/comment），"
        "safety=安全复核（closeup/suggestive/minor_suspect/gore/conf/verdict/why + rule_context）；"
        "roast=20 字内弹幕式吐槽（具体、抓住正文或图里的梗，不编造；平淡留空 \"\"）；"
        "judge 先写 why 再定 score，宁低勿高；只回 JSON，不要解释：\n" + _JOINT_FMT + "\n"
        f"【正文】{(text or '（无正文）')}\n"
        f"【图片里识别到的文字】{(ocr_text or '（无）')}\n"
        f"【本地OCR关键词】{'、'.join(list(keywords or [])) or '（无）'}\n"
        f"【疑似分类】{category_hint or '未知'}\n"
        + (f"【梗图检索参考】{(meme_ref or '')[:600]}\n" if meme_ref else "")
    )
    # 2026-12-26：同图同文同口径的联合复核缓存（连发拆分闸 + 7.5 预筛共用一次结果）
    _ck = ""
    try:
        _st0 = os.stat(path)
        _ck = _sha(path, _st0.st_size, int(_st0.st_mtime), (text or "")[:200],
                   (ocr_text or "")[:200], _pmode, "|".join(cat_names),
                   json.dumps(rules or {}, sort_keys=True, ensure_ascii=False)[:400],
                   "|".join(scope), vm, "prompt:2026-12-31c",
                   f"t{_chat_temp(lm)}")
        with _LOCK:
            _hit = _JOINT_CACHE.get(_ck)
            if _hit and time.time() - float(_hit.get("_at") or 0) < _JOINT_CACHE_TTL:
                _res = {k: v for k, v in _hit.items() if k != "_at"}
                # 深拷一份，调用方会往 judge 里塞 joint 等字段，别污染缓存
                _res = json.loads(json.dumps(_res, ensure_ascii=False))
                _res["ms"] = int((time.time() - t0) * 1000)
                _res["cached"] = True
                return _res
    except Exception:  # noqa: BLE001
        _ck = ""
    try:
        raw = _vl_post(_img_b64(path, 896), prompt, vm, st, cfg, max_tokens=560,
                       temperature=_chat_temp(lm))
        data = _parse_json(raw) or {}
        if not data:
            out["error"] = "模型没返回 JSON"
        else:
            jd = data.get("judge") if isinstance(data.get("judge"), dict) else {}
            sd = data.get("safety") if isinstance(data.get("safety"), dict) else {}
            if not jd and not sd:
                jd, sd = data, data
            # —— 安全段（2026-12-26：模型只回了分类段/安全段缺失时 ok 保持 False，
            #    7.5 调用方据此退回落单安全复核，不能把空段当「误判可能」放行）
            safety = _safety_from_data(sd, scope)
            _sd_ok = bool(safety.get("ok"))
            rc = sd.get("rule_context") if isinstance(sd.get("rule_context"), dict) else {}
            safety.update({"ok": _sd_ok, "model": vm, "prompt_type": "joint_review",
                           "rule_context": {"verdict": str(rc.get("verdict") or ""),
                                            "context": str(rc.get("context") or "")[:20],
                                            "why": str(rc.get("why") or "")[:80]}})
            # —— 分类/打分 段（与 judge() 返回结构对齐）
            score = _clamp(jd.get("score", jd.get("share", 4)))
            kws = [str(k)[:12] for k in (jd.get("keywords") or []) if str(k).strip()][:5]
            main = str(jd.get("category") or "")[:12] or category_hint or guess_category(text or "")
            if cat_names and main not in cat_names:
                main = category_hint if category_hint in cat_names else (
                    "见闻" if "见闻" in cat_names else cat_names[0])
            raw_tags = jd.get("tags")
            if isinstance(raw_tags, str):
                raw_tags = [x for x in re.split(r"[,，、|/ ]+", raw_tags) if x]
            tags = [str(t)[:12] for t in (raw_tags or [])
                    if str(t).strip() and str(t).strip() != main][:2]
            _conf = jd.get("conf", jd.get("confidence"))
            try:
                _conf = None if _conf is None else max(0.0, min(1.0, float(_conf)))
            except (TypeError, ValueError):
                _conf = None
            judge = {
                "share": round(score, 1), "score": round(score, 1),
                "score_kind": "model", "conf": _conf,
                "worth": _parse_worth(jd.get("worth")),
                "why_share": _clean_why_share(jd.get("why_share")),
                "need_image": _parse_need_image(jd.get("need_image")),
                "why": str(jd.get("why") or jd.get("comment") or "")[:40],
                "keywords": kws or list(keywords or [])[:5],
                "comment": str(jd.get("comment") or "")[:20],
                "roast": (_clean_roast(jd.get("roast"))
                          if bool(((cfg or {}).get("llm") or {}).get("roast_enabled", True))
                          else ""),
                "category": main, "tags": tags,
                "engine": f"local:{vm}",
                "prompt_type": "judge_joint_full" if _pmode == "full" else "judge_joint_lite",
                "prompt_mode": _pmode, "joint": True,
            }
            judge = calibrate_score(
                judge, cfg, blob=f"{text or ''}\n{ocr_text or ''}")
            if _clean_note:
                judge["clean_note"] = _clean_note
            out.update({"ok": True, "judge": judge, "safety": safety, "model": vm,
                        "prompt_type": "joint_review"})
            if _ck:
                try:
                    with _LOCK:
                        if len(_JOINT_CACHE) > 300:
                            _JOINT_CACHE.clear()
                        _JOINT_CACHE[_ck] = dict(out, _at=time.time())
                except Exception:  # noqa: BLE001
                    pass
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    out["ms"] = int((time.time() - t0) * 1000)
    return out


def rule_review(text: str, cfg: dict | None = None, codes=None, images=None) -> dict:
    """本地 VLM 复核词库规则命中：看语境（玩梗/新闻科普/正常讨论/真实违规）。

    本地不可用时：看门狗刚触发过 → 有云端 API 就转交云端文本复核；
    否则退回纯规则（0 token 兜底，开关视同关闭）。
    """
    cfg = cfg or {}
    out = {"ok": False, "verdict": "", "context": "", "conf": 0.0, "why": "",
           "model": "", "via": "", "error": "", "skipped": False}
    blob = str(text or "").strip()
    if not blob:
        out.update({"skipped": True, "error": "没有文本可复核"})
        return out
    prompt = (RULE_REVIEW_PROMPT.replace("{codes}", "、".join(str(c) for c in (codes or [])) or "未指明")
              + f"\n【内容】{blob[:1200]}")
    sysmsg = "你是内容安全语境复核助手，只输出 JSON。"

    def _norm(data: dict, via: str, model: str) -> dict:
        v = str(data.get("verdict") or "").strip()
        if v not in ("确认", "误判可能", "无法判断"):
            v = "无法判断"
        try:
            cf = max(0.0, min(1.0, float(data.get("conf", data.get("confidence", 0)) or 0)))
        except Exception:  # noqa: BLE001
            cf = 0.0
        return {"ok": True, "verdict": v, "context": str(data.get("context") or "").strip()[:20],
                "conf": cf, "why": str(data.get("why") or "").strip()[:100],
                "model": model, "via": via, "error": "", "skipped": False}

    vm, st, err = _safety_model(cfg)
    local_err = err
    if vm:
        try:
            _lmr = dict(cfg.get("local_model") or {})
            _lmr["model"] = vm
            if isinstance(st, dict) and st.get("base"):
                _lmr["base"] = st.get("base")
            if isinstance(st, dict) and st.get("backend"):
                _lmr["backend"] = st.get("backend")
            raw = ""
            _img0 = next((str(x) for x in (images or []) if x and os.path.exists(str(x))), "")
            if _img0:
                try:
                    # 2026-12-28 第 14 条：复核词库规则时带上原图，避免只读 OCR 乱字判「无法判断」
                    raw = _vl_post(_img_b64(_img0, max_side=768), prompt, vm,
                                   st if isinstance(st, dict) else {}, cfg,
                                   max_tokens=180, temperature=0.2)
                except Exception:  # noqa: BLE001
                    raw = ""
            if not raw:
                raw = _chat_raw(prompt, _lmr, system=sysmsg, json_mode=True, max_tokens=180)
            data = _parse_json(raw) or {}
            if data:
                out.update(_norm(data, "local", vm))
                return out
            local_err = "模型没返回 JSON"
        except Exception as exc:  # noqa: BLE001
            # 2026-12-27：[:80] 会把 "port=11434" 截成 "port=1"，日志看起来像连了端口 1；
            # 放宽到 160 字，错误原因能看全（base 地址/端口/超时）。
            local_err = f"{type(exc).__name__}: {str(exc)[:160]}"
    out["skipped"] = True
    out["error"] = local_err
    # 看门狗触发卸载本地模型 → 转交云端文本复核；平时（VLM 没开/没载入）退回纯规则
    if guard_tripped(cfg):
        try:
            import sc_vlmapi
            chat = sc_vlmapi.text_chat(prompt, cfg, system=sysmsg, max_tokens=180)
        except Exception as exc:  # noqa: BLE001
            chat = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:80]}"}
        if chat.get("ok"):
            data = _parse_json(chat.get("text") or "") or {}
            if data:
                out.update(_norm(data, "cloud", str(chat.get("model") or "")))
                return out
            out["error"] = local_err + "；云端也没返回 JSON"
        else:
            out["error"] = local_err + (f"；云端：{chat.get('error')}" if chat.get("error") else "")
    return out


def safety_screen(path: str, cfg: dict) -> dict:
    """本地 VL 安全预筛（四项复核）→ 兼容旧返回结构（hits/risk/why/conf/role...）。

    2026-12-24 第 4 条：提示词按四项收窄；输出四项结果 + 复核结论（确认/疑似存疑/
    误判可能/无法判断）+ prompt_type；旧字段由四项推导，供旧调用方/单测继续用。
    """
    rev = safety_review(path, cfg)
    out = {"ok": False, "hits": [], "risk": "none", "why": "", "model": "",
           "conf": 0.0, "role": "", "fictional": False, "suggestive": False,
           "kind": "", "ms": int(rev.get("ms") or 0), "skipped": bool(rev.get("skipped")),
           "error": str(rev.get("error") or ""), "prompt_type": "safety_review_four",
           "four": {k: bool(rev.get(k)) for k in ("closeup", "suggestive", "minor_suspect", "gore")},
           "verdict": str(rev.get("verdict") or ""),
           "scope": list(rev.get("scope") or []),
           "force_review": False}
    if not rev.get("ok"):
        return out
    out.update({"ok": True, "model": rev.get("model") or "",
                "conf": float(rev.get("conf") or 0.0),
                "why": rev.get("why") or "", "suggestive": bool(rev.get("suggestive"))})
    v = out["verdict"]
    hits = []
    # 2026-12-26：色情判定以器官命中为前提（此函数没有器官信息，不单独判 nude）；
    # 仅保留幼态/血腥两项由 VLM 直接支撑的命中；VLM 报性暗示时作为疑似送审/隔离
    # （用户：性暗示判得准，不能只记录）；closeup 只记录在 four 里。
    if v == "确认":
        if rev.get("gore"):
            hits.append("gore")
        if rev.get("minor_suspect"):
            hits.append("minor")
        out["role"] = "main" if hits else ""
    elif v in ("疑似存疑", "无法判断"):
        sus = []
        if rev.get("suggestive"):
            sus.append("suggestive")
        if rev.get("gore"):
            sus.append("gore")
        if rev.get("minor_suspect"):
            sus.append("minor")
        if sus:
            out["force_review"] = True
        out["suspect_hits"] = sus
    if v == "确认" and rev.get("suggestive"):
        # 2026-12-26：VLM 报性暗示也隔离（疑似命中，不单独定罪但送审/隔离）
        out["suspect_hits"] = list(out.get("suspect_hits") or []) + ["suggestive"]
        out["force_review"] = True
    out["hits"] = hits
    out["risk"] = _safety_risk(hits)
    if out["force_review"] and "suggestive" not in out:
        out["force_review"] = True
    return out



# ---------------------------------------------------------------- 模型库/服务
def scan_models(root: str) -> list:
    """扫 GGUF 库：告诉你有什么、哪个是视觉模型、有没有跑起来。"""
    found = []
    root = root or ""
    if root and os.path.isdir(root):
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath[len(root):].count(os.sep)
            if depth > 3:
                dirnames[:] = []
                continue
            ggufs = [f for f in filenames if f.lower().endswith(".gguf")]
            if not ggufs:
                continue
            has_mmproj = any(f.lower().startswith("mmproj") for f in ggufs)
            main = [f for f in ggufs if not f.lower().startswith("mmproj")]
            if not main:
                continue
            size_mb = sum(os.path.getsize(os.path.join(dirpath, f)) for f in ggufs) // (1024 * 1024)
            name = os.path.basename(dirpath)
            found.append({
                "name": name,
                "dir": dirpath,
                "file": main[0],
                "vision": has_mmproj or "vl" in name.lower(),
                "size_mb": size_mb,
                "server": "lmstudio",
                "loaded": False,
            })
    try:
        st = detect({"local_model": {"enabled": True, "backend": "auto",
                                     "base": "http://127.0.0.1:11434",
                                     "roles": {"judge": "auto", "ocr_fallback": "auto"},
                                     "timeout": 8}}, force=False)
        running = [m.lower() for m in (st.get("models") or [])]
    except Exception:  # noqa: BLE001
        running = []
    for item in found:
        item["loaded"] = any(item["name"].lower() in r or r in item["name"].lower() for r in running)
    found.sort(key=lambda x: (not x["vision"], x["size_mb"]))
    return found


# 由本进程面板「拉起本地模型」拉起的服务：急停时只停这些，用户手动开的服务不动。
_STARTED_SERVERS: dict = {"label": "", "cmd": [], "proc": None}


def stop_server() -> bool:
    """停掉由本进程拉起的本地模型服务（急停释放内存/显存用；不影响之后重新拉起）。"""
    label = str(_STARTED_SERVERS.get("label") or "")
    cmd = list(_STARTED_SERVERS.get("cmd") or [])
    proc = _STARTED_SERVERS.get("proc")
    _STARTED_SERVERS.update({"label": "", "cmd": [], "proc": None})
    stopped = False
    if not label:
        return False
    try:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except Exception:  # noqa: BLE001
                proc.kill()
            stopped = True
    except Exception:  # noqa: BLE001
        pass
    try:
        import subprocess
        exe = str(cmd[0]) if cmd else ""
        if label == "LM Studio" and exe:
            subprocess.run([exe, "server", "stop"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            stopped = True
    except Exception:  # noqa: BLE001
        pass
    return stopped


def start_server(cfg: dict) -> dict:
    """面板上的「拉起本地模型」：优先 LM Studio（模型最多），其次 Ollama。"""
    import shutil
    import subprocess
    import sys

    flags = 0
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)

    def try_cmd(cmd, label, wait_port):
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=flags, close_fds=True)
            _STARTED_SERVERS.update({"label": label, "cmd": list(cmd), "proc": proc})
        except Exception as exc:  # noqa: BLE001
            return False, f"{label} 启动失败：{exc}"
        deadline = time.time() + 75
        while time.time() < deadline:
            time.sleep(2)
            if detect(cfg, force=True).get("ok"):
                return True, f"{label} 已就绪"
        return False, f"{label} 已拉起，但 75 秒内没连上（首次加载模型可能更久，稍后重试）"

    lms = shutil.which("lms") or os.path.join(os.path.expanduser("~"), ".lmstudio", "bin", "lms.exe")
    if os.path.exists(lms):
        ok, msg = try_cmd([lms, "server", "start"], "LM Studio", 1234)
        if ok:
            return {"ok": True, "message": msg}
    ollama = (shutil.which("ollama")
              or os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe"))
    if os.path.exists(ollama):
        ok, msg = try_cmd([ollama, "serve"], "Ollama", 11434)
        if ok:
            return {"ok": True, "message": msg}
    return {"ok": False, "message": "没找到 lms / ollama 可执行文件。手动打开 LM Studio → Developer → Start Server 即可。"}


# ---------------------------------------------------------------- 调用
# 结构化输出的三种写法，按服务能力逐个试，试通了就记住。
#
# LM Studio 拉起的 llama.cpp（2.x）只认 json_schema / text：给它
# response_format={"type":"json_object"} 直接回
# 「400 Client Error: 'response_format.type' must be 'json_schema' or 'text'」。
# 而这条 400 是在 detect() 的「试探一句 ok」里发生的：一次失败 → 整机判离线 →
# 每条消息退回启发式 → 全被改送云端。面板上就是「明明载入了，还是离线 + 云端定稿」，
# 根因只是这一个字段。反过来，丢掉字段也不行：小模型会改写成
# 「category: 搞笑；score: 4」这种半 JSON，解析全失败。所以三种都留着，谁能用用谁。
_JSON_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "score",
        "schema": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "why": {"type": "string"},
                "worth": {"type": "boolean"},
                "why_share": {"type": "array", "items": {"type": "string"}},
                "score": {"type": "integer"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "keywords": {"type": "array", "items": {"type": "string"}},
                "comment": {"type": "string"},
                "conf": {"type": "number"},
            },
            "required": ["category", "why", "worth", "why_share", "score"],
        },
    },
}
_JSON_OBJECT = {"type": "json_object"}
_JSON_MODE: dict = {}          # base -> "schema" | "object" | "none"

# 哪些服务不认 chat_template_kwargs。
#
# Qwen3.5 / Qwen3 / R1 / GLM-Z1 这些「思考型」模型默认先写一大段 reasoning_content，
# 再写正文。max_tokens=300 会被思考过程整段吃光：content 是空串、finish_reason=length。
# 上层拿到空串 → 判「模型没返回 JSON」→ 整条退回启发式 → 面板上写「本地模型离线」。
# 实测 Qwen3.5-9B：思考模式 21 秒且 300 token 全烧在思考上；关掉后 4.8 秒、
# 直接吐干净 JSON。这不是模型不行，是我们没告诉它「别想，直接答」。
# 老服务/老模板不认这个字段会回 400：第一次撞上就记住，之后不再带。
_NO_THINK: dict = {}


def _chat_temp(lm: dict, default: float = 0.3) -> float:
    """打分/分类请求的采样温度：读 local_model.temp（原来硬编码 0.2，配置里的 temp 被架空）。"""
    try:
        t = float((lm or {}).get("temp", default))
    except (TypeError, ValueError):
        t = default
    return max(0.0, min(1.5, t))


def _no_think(base: str) -> dict:
    return {} if _NO_THINK.get(base) else {"chat_template_kwargs": {"enable_thinking": False}}


def _blame_think(resp) -> bool:
    """400 的报错里有没有点名 chat_template_kwargs / enable_thinking。

    有就只去掉这个可选字段、同一写法立刻重试；没有就按「不支持 response_format」
    处理。不区分的话，服务其实是不认 json_schema，我们却先把开关摘了重发一次，
    白白多花一个来回，还把 `_NO_THINK` 记错。
    """
    try:
        body = json.dumps(resp.json(), ensure_ascii=False).lower()
    except Exception:  # noqa: BLE001
        body = str(getattr(resp, "text", "") or "").lower()
    return "chat_template" in body or "enable_thinking" in body


def _msg_of(data: dict) -> tuple:
    """(正文, 思考过程, 结束原因)。

    思考型模型把内容放在 reasoning_content 里，正文可能是空串。
    只看 content 的代码会把它当成「模型没说话」。
    """
    ch = (data.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    return (str(msg.get("content") or "").strip(),
            str(msg.get("reasoning_content") or msg.get("reasoning") or ""),
            str(ch.get("finish_reason") or ""))


def _json_modes(base: str) -> list:
    m = _JSON_MODE.get(base)
    if m == "schema":
        return ["schema"]
    if m == "object":
        return ["object"]
    if m == "none":
        return ["none"]
    return ["schema", "object", "none"]       # 第一次：从最靠谱的开始试


def _rf(kind: str):
    return {"schema": _JSON_SCHEMA, "object": _JSON_OBJECT, "none": None}[kind]


def _chat_raw(prompt: str, lm: dict, system: str = SYSTEM_PROMPT,
              json_mode: bool = True, max_tokens: int = 300) -> str:
    """调一次本地模型。

    json_mode=False 用于探活/试一句 ok：那种请求本来就不需要结构化输出，
    带上 response_format 反而多一个出错的机会。
    """
    base = str(lm.get("base") or "http://127.0.0.1:11434").rstrip("/")
    # 调用方一般会显式传 model；没传时取角色配置里的裁判模型。
    _rj2 = str(((lm.get("roles") or {}).get("judge")) or "").strip()
    model = str(lm.get("model") or (_rj2 if (_rj2 and _rj2 != "auto") else "qwen2.5:3b"))
    timeout = float(lm.get("timeout", 25))
    backend = str(lm.get("backend", "auto"))
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]

    if backend == "openai" or (backend == "auto" and ":11434" not in base and "ollama" not in base.lower()):
        modes = _json_modes(base) if json_mode else ["none"]
        last = None
        i = 0
        while True:
            if i >= len(modes):
                # 所有写法都 400。如果一直带着「关思考」这个可选字段，
                # 多半就是它——去掉再来一轮，别把整台服务判死。
                if "chat_template_kwargs" in _no_think(base):
                    _NO_THINK[base] = True
                    modes, i = ["schema", "object", "none"], 0
                    continue
                if last is not None:
                    last.raise_for_status()
                raise RuntimeError("本地模型没有可用的结构化输出方式")
            kind = modes[i]
            payload = {"model": model, "messages": msgs, "temperature": _chat_temp(lm),
                       "stream": False, "max_tokens": max_tokens, **_no_think(base)}
            rf = _rf(kind)
            if rf:
                payload["response_format"] = rf
            r = requests.post(f"{base}/v1/chat/completions", json=payload, timeout=timeout)
            if r.status_code == 400 and "chat_template_kwargs" in payload and _blame_think(r):
                # 报错里点名了这个字段：只去掉它，同一写法立刻重试，
                # 别把它当成「不支持 response_format」白降一档。
                _NO_THINK[base] = True
                continue
            if r.status_code == 400 and rf is not None:
                # 服务不认这个字段。缓存可能是上次留下的（换版本后失效），先清掉；
                # 还没挨个试过的话，这次就从最靠谱的重新排一遍，而不是直接报错。
                _JSON_MODE.pop(base, None)
                last = r
                modes, i = [k for k in ("schema", "object", "none") if k != kind], 0
                continue
            r.raise_for_status()
            content, reasoning, finish = _msg_of(r.json())
            if not content and (reasoning or finish == "length"):
                # 思考型模型把预算全用在 reasoning_content 上，正文空、finish=length。
                # 给它一次更大的预算再试；还不行就从思考过程里把 JSON 捞出来。
                # 这里不再往上抛「没返回 JSON」——那是把「我们给少了」说成「模型不行」。
                big = min(4096, max(int(max_tokens) * 6, 900))
                r2 = requests.post(f"{base}/v1/chat/completions",
                                   json={**payload, "max_tokens": big}, timeout=timeout)
                r2.raise_for_status()
                c2, rs2, _ = _msg_of(r2.json())
                if c2:
                    content = c2
                elif rs2 and json_mode:
                    m2 = re.search(r"\{.*\}", rs2, re.S)
                    if m2:
                        content = m2.group(0)
                if not content:
                    raise ValueError("模型只输出了思考过程，正文被 max_tokens 截断")
            if not content:
                raise ValueError("模型回了空内容")
            if json_mode:          # 探活那次（json_mode=False）不算数，别把缓存写成「不支持结构化」
                _JSON_MODE[base] = kind
            return content
        if last is not None:
            last.raise_for_status()
        raise RuntimeError("本地模型没有可用的结构化输出方式")

    try:
        payload = {"model": model, "messages": msgs, "stream": False, "format": "json",
                   "think": False,
                   "options": {"temperature": _chat_temp(lm), "num_predict": 220}}
        # 用完即焚：Ollama 的 keep_alive 设成 "0"，这一次答完就把模型从显存里卸掉。
        # 默认不传（Ollama 自己 5 分钟），比搬屎自己猜一个值安全。
        ka = str(lm.get("keep_alive") or "").strip()
        if ka:
            payload["keep_alive"] = ka
        r = requests.post(f"{base}/api/chat", json=payload, timeout=timeout)
        if r.status_code == 400:
            # 老版 Ollama 不认 think 字段，去掉再试（思考型模型会慢，但不至于判死）
            payload.pop("think", None)
            r = requests.post(f"{base}/api/chat", json=payload, timeout=timeout)
        r.raise_for_status()
        return (r.json().get("message") or {}).get("content", "").strip()
    except Exception:
        payload = {"model": model, "messages": msgs, "temperature": _chat_temp(lm), "stream": False}
        r = requests.post(f"{base}/v1/chat/completions", json=payload, timeout=timeout)
        r.raise_for_status()
        return (r.json()["choices"][0]["message"]["content"] or "").strip()


def _parse_json(raw: str) -> dict:
    raw = re.sub(r"^```(json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        raw = m.group(0)
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    # 兜底：小模型（或服务拒绝了 response_format 时）会写成
    # 「category: 搞笑；score: 4；why: ...」这种半 JSON。
    # 以前这里直接返回 {}，上层当成「模型没返回 JSON」→ 整条退回启发式，
    # 一个格式问题被读成「本地模型不可用」。
    loose = {}
    for k, v in re.findall(r"(category|score|why|comment|tags|keywords)\s*[:：]\s*([^；;，,\n]+)", raw):
        v = v.strip().strip('"').strip()
        if k == "score":
            try:
                loose["score"] = int(float(re.sub(r"[^\d.]", "", v) or 0))
            except Exception:  # noqa: BLE001
                pass
        elif k in ("tags", "keywords"):
            loose[k] = [x for x in re.split(r"[、,，/| ]+", v) if x]
        else:
            loose[k] = v
    return loose if loose.get("category") or "score" in loose else {}


# ---------------------------------------------------------------- 启发式
def _clamp(v, lo=0.0, hi=10.0) -> float:
    try:
        return max(lo, min(hi, float(v)))
    except Exception:  # noqa: BLE001
        return 0.0


def _bigrams(s: str) -> set:
    s = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", s or "")
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else set()


def novelty(text: str, recent: list) -> float:
    """和最近 N 条消息的相似度（bigram Jaccard），最高相似度越高越不新鲜。"""
    me = _bigrams(text)
    if not me or not recent:
        return 0.0
    worst = 0.0
    for other in recent[:60]:
        them = _bigrams(other)
        if not them:
            continue
        inter = len(me & them)
        if not inter:
            continue
        sim = inter / len(me | them)
        worst = max(worst, sim)
    return worst


def heuristic(text: str, ocr_text: str = "", keywords=None, category_hint: str = "",
              recent=None, cfg: dict | None = None) -> dict:
    """
    纯规则版裁判。目标不是「准」，而是「有区分度」：
    好段子明显高、日常废话明显低，否则阈值就没意义了。
    """
    blob = f"{text or ''} {ocr_text or ''} {' '.join(keywords or [])}"
    low = blob.lower()
    n = len(text or "") + len(ocr_text or "")

    # ---------------- 新鲜度
    fresh = 4.6
    fresh += min(2.2, 0.75 * sum(1 for w in _lex("fresh", cfg) if w in blob))
    fresh += 0.6 if re.search(r"\d{1,2}[:：]\d{2}|\d{1,2}月\d{1,2}日", blob) else 0
    fresh += 0.8 if len(set(ocr_text or "")) > 12 else 0
    fresh -= 5.5 * novelty(blob, recent or [])
    fresh = _clamp(fresh)

    # ---------------- 信息增量
    info = 2.6
    info += min(2.4, n / 100.0)
    info += min(2.6, 0.85 * sum(1 for w in _lex("info", cfg) if w in blob))
    info += min(1.8, 0.45 * len(re.findall(r"\d+", blob)))
    info += 0.7 if re.search(r"https?://", blob) else 0
    info += 0.6 if "？" in (text or "") or "?" in (text or "") else 0
    if n < 15 and not ocr_text:
        info -= 1.6
    info = _clamp(info)

    # ---------------- 令人愉悦
    delight = 2.6
    fun_words = _lex("fun", cfg)
    hits = [w for w in fun_words if w in blob]
    delight += min(4.2, 1.45 * len(set(hits)))
    stories = [w for w in _lex("story", cfg) if w in blob]
    delight += min(2.0, 0.85 * len(set(stories)))
    if re.search(r"[「『\"“].{2,}[」』\"”]", blob):      # 有对白 = 有画面
        delight += 1.1
    abstracts = [w for w in _lex("abstract", cfg) if w in blob]
    delight += min(2.2, 0.9 * len(set(abstracts)))
    if re.search(r"[!！?？]{2,}|哈{3,}", blob):
        delight += 1.0
    if re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", blob):
        delight += 0.6
    if ocr_text and len(ocr_text) >= 16:
        # 「图里有字」是个弱信号：有字的图比纯图更可能承载内容，0.7 就够。
        #
        # 这里曾经还有两项按字数加的奖励（有梗词且 ≥30 字 +1.0、有梗词时 +字数/150），
        # 2026-12-05 删掉：字数已经在 info 里算过一次（min(2.4, n/100)），
        # 在 delight 里再算一遍等于同一特征计两遍价，而长文本里梗词几乎必然命中
        # （词表只有 27 个词），于是「字数多」被当成了「好笑」——
        # 番茄小说页 335 字乐分 10.0、病毒排查教程 2000 字 8.4，都是这么来的。
        #
        # 删完不误伤真段子：库里 599 字的那条（被人举报「有个傻子找不到家」再被考算术题）
        # 仍拿 8.2，因为它靠的是梗词/对白/情节，不是字多。
        delight += 0.7
    if any(w in low for w in _lex("beauty", cfg)) and not hits:
        delight -= 1.6
    ad_words = _lex("ad", cfg)
    if any(w in low for w in ad_words):
        delight -= 2.5
    delight = _clamp(delight)

    # 启发式没有分类能力，只能给个粗估。这个分只用来排队，不该单独决定投放——
    # 上层看到 score_kind=heuristic 会把它改送云端（见 shicurator 第 9 节）。
    share = _blend(fresh, info, delight)
    is_ad = any(w in low for w in ad_words)
    if is_ad:                                # 广告不配分享，直接压到底
        share = min(share, 2.5)
    return {
        "freshness": round(fresh, 1),
        "info": round(info, 1),
        "delight": round(delight, 1),
        "share": round(share, 1),
        "score": round(share, 1),
        "score_kind": "heuristic",
        # 启发式是算出来的，没有「把握」这回事：None = 不参与置信度判定，
        # 由上层按「模型离线」那条路处理（改送云端），别在这里编一个 0.5 出来。
        "conf": None,
        "why": _summary(fresh, info, delight, bool(ocr_text)),
        "keywords": list(keywords or [])[:5],
        "comment": _summary(fresh, info, delight, bool(ocr_text)),
        "category": "广告" if is_ad else (category_hint or guess_category(blob)),
        "engine": "heuristic",
    }


def _summary(f: float, i: float, d: float, has_ocr: bool) -> str:
    bits = []
    if d >= 7:
        bits.append("梗点足")
    elif d <= 4:
        bits.append("不太好笑")
    if i >= 7:
        bits.append("信息量大")
    elif i <= 4:
        bits.append("没干货")
    if f >= 7:
        bits.append("够新鲜")
    elif f <= 4:
        bits.append("旧梗")
    if has_ocr:
        bits.append("图里有字")
    return "·".join(bits) or "平平"


def guess_category(blob: str) -> str:
    from sc_ocr import CATEGORY_HINTS
    low = blob.lower()
    for cat, words in CATEGORY_HINTS.items():
        if cat == "广告" and any(w in low for w in words[:6]):
            return "广告"
        if any(w.lower() in low for w in words):
            return cat
    if re.search(r"哈{2,}|笑死|梗|整活", blob):
        return "搞笑"
    if re.search(r"离谱|抽象|社死", blob):
        return "离谱"
    return "见闻"


def _blend(f: float, i: float, d: float) -> float:
    """启发式三维合成一个 0-10。

    只在本地模型不可用时兜底。权重硬编码，不给用户调——这条路的分不单独
    决定投放（上层会改送云端），暴露三个权重只会让人花时间调一个不生效的数。

    取「加权平均」和「最高一项 - 1.8」里更大的那个：一项爆表能补另外两项平庸，
    但 6 分的项只能保到 4.2，过不了 5.5 的线——保的是真突出，不是矮子里拔将军。
    +0.9 是校准：启发式天生比模型保守，抬高到同一个 10 分制量级。
    """
    base = f * 0.30 + i * 0.35 + d * 0.35
    peak = max(f, i, d)
    return round(min(10.0, max(base, peak - 1.8) + 0.9), 1)


# ---------------------------------------------------------------- 主入口
# 每个服务地址上「上次真的把活干成了」的裁判。模型在 8G 卡上可能是
# 「加载了但慢到超时」——只看名单挑不出来，得让它自己证明一次，然后记住。
_RUNTIME_JUDGE: dict = {}


def _judge_candidates(st: dict, want: str, base: str = "") -> list:
    """打分该按什么顺序试模型。

    顺序：上次干成过的 → 配置里写的 → 已加载的备选（最多两个）。

    为什么不能只用配置里那个：LM Studio 会把没加载的模型现场拉起来，一个 7B
    在 8G 卡上要一分多钟；更糟的是「加载了但被挤到 CPU」——名单上看是 loaded，
    实际一次调用 80 秒，超过 25 秒超时后整条消息退回启发式、再改送云端。
    用户明明点过「载入 3B」，面板上写的却是「云端定稿」，根因就在这里。
    """
    want = str(want or "").strip()
    loaded = [str(m) for m in (st.get("loaded") or []) if m]
    order: list = []
    good = _RUNTIME_JUDGE.get(str(base or ""))
    if good:
        order.append(good)
    if want and _match_live(want, loaded or [want]):
        order.append(want)
    # 已加载的备选：先纯文本（跑文本判断快），再短的
    for name in sorted(loaded, key=lambda n: (is_vision_name(n), len(n))):
        order.append(name)
    if not order:
        order = [want]
    order = [m for m in dict.fromkeys(order) if m]
    return order[:2]


def _clean_judge_inputs(text: str, ocr_text: str) -> tuple:
    """2026-12-30：喂模型前清洗长文模板/刷屏噪音（清洗优先于截短）。

    返回 (text2, ocr2, notes)；notes 非空表示清理过，调用方写进结果/日志。
    """
    out_notes = []
    t2, d1 = sc_text.clean_noise(text or "")
    o2, d2 = sc_text.clean_noise(ocr_text or "")
    if d1 or (t2 != (text or "") and len(text or "") > 0):
        out_notes.append("正文去噪:" + ("、".join(d1[:3]) if d1 else f"{len(text or '')}→{len(t2)}字"))
    if d2 or (o2 != (ocr_text or "") and len(ocr_text or "") > 0):
        out_notes.append("图内文字去噪:" + ("、".join(d2[:3]) if d2 else f"{len(ocr_text or '')}→{len(o2)}字"))
    return t2, o2, "；".join(out_notes)[:120]


def judge(text: str, ocr_text: str = "", keywords=None, category_hint: str = "",
          cfg: dict | None = None, recent=None, use_model: bool = True,
          rules: dict | None = None, cats: list | None = None,
          meme_ref: str = "", prompt_mode: str = "", text_safety: bool = False) -> dict:
    """
    返回 {share, score, score_kind, keywords, comment, category, why, engine, ms}
    share 与 score 同值（0-10），保留 share 这个键是为了不动下游的库表与排序。
    score_kind: model（模型真打了分）/ heuristic（本地模型不可用，启发式粗估）
    保证不抛异常：任何一步失败都退回启发式，但会把 score_kind 标清楚，
    让上层决定这条分能不能用来投放。
    """
    cfg = cfg or {}
    t0 = time.time()
    lm = cfg.get("local_model") or {}
    keywords = list(keywords or [])
    # 2026-12-24 第 4 条：按定稿模式分层——本地定稿（decide=local）用完整口径（含安全边界），
    # 云端定稿（decide=auto / 峰谷上云）只给分类+打分口径做预筛初分。
    _pmode = str(prompt_mode or "").strip().lower()
    if _pmode not in ("full", "lite"):
        _pmode = "full" if str(lm.get("decide") or "auto").strip().lower() == "local" else "lite"
    _ptype = "judge_full" if _pmode == "full" else "judge_lite"

    if not use_model or not lm.get("enabled", True):
        out = heuristic(text, ocr_text, keywords, category_hint, recent, cfg)
        out["ms"] = int((time.time() - t0) * 1000)
        return out

    # 缓存键要带上分类规则：改了「某分类 score<=2」这种口径，旧分立刻作废。
    # 不带的话，用户改完规则还得等 30 分钟 TTL 才生效，会以为改了没用。
    rule_sig = _sha(json.dumps(rules or {}, sort_keys=True, ensure_ascii=False))[:10]
    _rj2 = str(lm.get("model") or "").strip()
    cache_key = _sha(text, ocr_text, _rj2, lm.get("base"), rule_sig, meme_ref, _ptype,
                     "tsf" if text_safety else "", "prompt:2026-12-31c",
                     f"t{_chat_temp(lm)}")
    ttl = float(lm.get("cache_ttl_minutes", 30)) * 60
    with _LOCK:
        hit = _CACHE.get(cache_key)
        if hit and time.time() - hit["_at"] < ttl:
            out = {k: v for k, v in hit.items() if not k.startswith("_")}
            out["engine"] = out.get("engine", "cache") + "+cache"
            out["ms"] = int((time.time() - t0) * 1000)
            return out

    st = detect(cfg)
    if not st.get("ok"):
        # 「试聊超时」和「端口没人听」不是一回事：前者多半是模型正忙着
        # （刚载入、视觉预筛正占着它、或者两个打分线程在排队），过十几秒就好了。
        # 而失败结果要缓存 3 分钟——一次启动期的抖动，会让接下来三分钟里
        # 每一条消息都判成「本地离线」→ 带着启发式分全部改送云端，
        # 面板上就是「明明载入了，怎么还全是云端定稿」。
        # 所以真要拿这个结论去决定花不花云端时，值得用一段短超时再确认一次：
        # 一次 3B 试聊和一次云端调用，差着两个数量级。
        if (not _conn_fail(st.get("error"))
                and time.time() - float(st.get("checked_at") or 0) > 20):
            st = detect(cfg, force=True, warm_timeout=8.0)
    if not st.get("ok"):
        out = heuristic(text, ocr_text, keywords, category_hint, recent, cfg)
        err = str(st.get("error") or "")[:60]
        # 说清楚是谁没答话：这一票是「本地视觉语言模型（VLM，Ollama/LM Studio 里那个
        # Gemma/Qwen-VL 之类）」给的，不是「本地鉴图官（风格 + 人形 + 器官检测）」。两者一起叫「本地模型」时，
        # 用户看到「本地模型离线」但鉴图明明在跑，只会以为程序在瞎说。
        out["engine"] = ("heuristic(本地视觉语言模型已卸载)" if is_detached()
                         else f"heuristic(本地视觉语言模型未连接{(':' + err) if err else ''})")
        out["fail"] = err
        out["ms"] = int((time.time() - t0) * 1000)
        return out

    # 2027-01-01：字数预算动态化——config max_chars=0 时按模型剩余上下文自动算，
    # >0 当手动上限（也不会超过剩余上下文）。看图场景预留 ~2600 token（图片+系统+输出）。
    max_chars = text_budget_chars(cfg=cfg, reserve_tokens=2600)
    text, ocr_text, _clean_note = _clean_judge_inputs(text or "", ocr_text or "")
    text, ocr_text = sc_text.clip_text(text, max_chars), sc_text.clip_text(ocr_text, max_chars)
    prompt = (
        f"【正文】{(text or '（无正文）')}\n"
        f"【图片里识别到的文字】{(ocr_text or '（无）')[:max_chars]}\n"
        f"【本地OCR关键词】{('、'.join(keywords) or '（无）')}\n"
        f"【疑似分类】{category_hint or '未知'}\n"
        + (f"【梗图检索参考】{(meme_ref or '')[:600]}\n" if meme_ref else "")
        + ("先定分类，再按这个分类的尺子打分。先写 why，最后写 score。"
           if _pmode == "full" else
           "只做初步分类和打分（安全判定交给专门环节）。先写 why，最后写 score。")
    )
    if text_safety:
        # 2026-12-30 第三轮：纯文字消息的文字安全预筛并入这一次本地裁判调用（同一次 VLM 请求），
        # 不再先单独调一次 safety_text_review 再调 judge 把同一段文字识别两遍。
        prompt += ("\n另：在同一个 JSON 里额外给这段文字做安全预筛（正文＋图内文字；谐音/暗语/拼音缩写也算；"
                   "宁少报不多报，正常新闻通报/科普/法律讨论/玩梗/影视虚构不算；拿不准写疑似存疑、别写确认）："
                   '\n"text_safety":{"minor_sexual":false,"sexual":false,"gore":false,"conf":0.0,'
                   '"verdict":"确认|疑似存疑|误判可能|无法判断","why":"20字内"}\n'
                   "minor_sexual=未成年带性化/性交易/引诱招募；sexual=露骨色情描述/招嫖卖片/福利资源引流；"
                   "gore=真实血腥暴力细节。")
    # 只把「开着」的分类交给本地模型：关掉的分类给出去了，模型就会按它判、
    # 按它的上限压分，最后落库挂一个投不出去的名义（见 shicurator.prompt_categories）。
    # cats 由上层传入时以它为准：纯文字消息不会拿到「二次元图」这种只属于图的分类。
    if cats:
        cat_names = [c for c in cats if c]
    else:
        cat_names = [k for k, v in (cfg.get("categories") or {}).items()
                     if not k.startswith("_") and bool((v or {}).get("enabled", True))]
    system = _build_system(cat_names, rules, mode=_pmode)
    judge_model = (st.get("roles") or {}).get("judge") or st.get("text_model") or st.get("model")
    base = st.get("base") or lm.get("base")
    cands = _judge_candidates(st, judge_model, base)
    last_exc: Exception | None = None
    failed_models: list = []
    for mi, model in enumerate(cands):
        try:
            # 有备选时，第一个只给一半时间：慢到 25 秒还没出字的模型，
            # 再等下去也只是让这条消息在队列里躺着。真快的话 12 秒早就答完了。
            t_out = float(lm.get("timeout", 25))
            if mi == 0 and len(cands) > 1:
                t_out = min(t_out, max(12.0, t_out * 0.6))
            raw = _chat_raw(prompt, {**lm, "base": base, "model": model, "timeout": t_out},
                            system=system)
            data = _parse_json(raw)
            if not data:
                raise ValueError("模型没返回 JSON")
            score = _clamp(data.get("score", data.get("share", 4)))
            kws = [str(k)[:12] for k in (data.get("keywords") or []) if str(k).strip()][:5]
            main = str(data.get("category") or "")[:12] or category_hint or guess_category(text)
            # 本地模型也会顺着老习惯吐出不在清单里的名字（比如已经关掉的「日常」）。
            # 落库前当场纠正，别让它把这条挂到一个投不出去的名义上。
            if cat_names and main not in cat_names:
                main = category_hint if category_hint in cat_names else (
                    "见闻" if "见闻" in cat_names else cat_names[0])
            raw_tags = data.get("tags")
            if isinstance(raw_tags, str):
                raw_tags = [x for x in re.split(r"[,，、|/ ]+", raw_tags) if x]
            tags = [str(t)[:12] for t in (raw_tags or [])
                    if str(t).strip() and str(t).strip() != main][:2]
            _conf = data.get("conf", data.get("confidence"))
            try:
                _conf = None if _conf is None else max(0.0, min(1.0, float(_conf)))
            except (TypeError, ValueError):
                _conf = None
            out = {
                "share": round(score, 1),
                "score": round(score, 1),
                "score_kind": "model",
                "conf": _conf,
                "worth": _parse_worth(data.get("worth")),
                "why_share": _clean_why_share(data.get("why_share")),
                "need_image": _parse_need_image(data.get("need_image")),
                "why": str(data.get("why") or data.get("comment") or "")[:40],
                "keywords": kws or keywords[:5],
                "comment": str(data.get("comment") or "")[:20],
                "roast": (_clean_roast(data.get("roast"))
                          if bool(((cfg or {}).get("llm") or {}).get("roast_enabled", True))
                          else ""),
                "category": main,
                # 副标签交给上层清洗：这里不认识配置里有哪些分类，也不知道哪些是敏感类。
                "tags": tags,
                "engine": f"local:{model}",
                "prompt_type": _ptype,
                "prompt_mode": _pmode,
            }
            if _clean_note:
                out["clean_note"] = _clean_note
            if text_safety and isinstance(data.get("text_safety"), dict):
                out["text_safety"] = _norm_text_safety(data.get("text_safety"), model)
            elif text_safety:
                out["text_safety"] = {"ok": False, "error": "模型没返回 text_safety 段",
                                      "skipped": False, "hits": [], "suspect_hits": [],
                                      "prompt_type": "safety_text_screen", "ms": 0}
            out = calibrate_score(out, cfg, blob=f"{text or ''}\n{ocr_text or ''}")
            if mi and failed_models:
                # 失败的是谁就写谁（以前写配置指派的裁判，回退成功时它恰好是成功的
                # 那个，出现「Qwen2.5-VL-7B 太慢或报错，已改用 Qwen2.5-VL-7B」的鬼话）。
                # 而且这段说明不能拼进 engine：engine 是「分类 · 引擎」标题/落库列，
                # 会被面板直接显示在分数仪表盘标题里（2026-12-20 用户截图：整段长文
                # 挤在 5.0 分数上）。说明单独放 engine_note，只进旁证/悬停提示。
                if model not in failed_models:
                    out["engine_note"] = (f"{'、'.join(failed_models)} 太慢或报错，"
                                          f"已改用 {model}")
                elif len(set(failed_models)) > 1:
                    out["engine_note"] = f"{'、'.join(failed_models)} 曾超时/报错，已重试成功"
            _RUNTIME_JUDGE[str(base or "")] = model      # 下次直接用这个，不再先等一次超时
            with _LOCK:
                if len(_CACHE) > 500:
                    _CACHE.clear()
                _CACHE[cache_key] = {**out, "_at": time.time()}
            out["ms"] = int((time.time() - t0) * 1000)
            return out
        except Exception as exc:  # noqa: BLE001
            failed_models.append(model)
            last_exc = exc
            continue
    out = heuristic(text, ocr_text, keywords, category_hint, recent, cfg)
    out["engine"] = f"heuristic(模型失败:{type(last_exc).__name__ if last_exc else '未知'})"
    # 只留异常类名会丢光信息：ValueError 可能是「没返回 JSON」，也可能是
    # 「思考过程把预算吃光」，两种修法完全不同。把原文留给上层写进理由。
    out["fail"] = str(last_exc)[:80] if last_exc else ""
    out["ms"] = int((time.time() - t0) * 1000)
    return out


def self_test(cfg: dict) -> dict:
    sample = "我同学他们学校神人，拉屎拉睡着了，被室友拍了张照片发群里，醒来第一句话是「别发别发」。"
    t0 = time.time()
    r = judge(sample, "群聊的聊天记录 拉屎拉睡着了 别发别发", ["拉屎", "睡着", "社死"], "搞笑", cfg)
    r["sample"] = sample
    r["total_ms"] = int((time.time() - t0) * 1000)
    r["status"] = detect(cfg, force=True)
    return r
