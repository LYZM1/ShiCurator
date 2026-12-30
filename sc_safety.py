#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_safety —— 敏感内容的「二维判定」：看的是主体还是附带内容

以前的判定是一维的：`category=色情 → 拒绝`。问题是色色、赌、毒、血腥在群聊里
绝大多数时候只是**附带内容** —— 主看点是笑点、离谱程度、或者信息量。一刀切会把大量
真正有乐子的内容误杀，而且真正的硬货（获取渠道、教程、涉未成年）反而淹没在里面。

现在拆成两个维度：

  kind（哪一类）  ×  role（它在内容里是什么地位）

  main     主体就是它          → 拒
  side     附带内容、点缀、背景    → 不拒，按主看点归类打分
  mention  只是提到            → 不拒
  unknown  没判出来 / 没图可判 → 不拒，但进隔离区，不给任何自动出口

再加 `fictional`（影视/游戏/动漫虚构）——虚构的血腥暴力不算血腥暴力。

四条护栏（都不占 token）：
  1. 窄硬规则：只认「行为性」信号（渠道、教程、号召、明示性行为、涉未成年），
     词表短、误伤率低；命中即拒，落库写 block_reason
  2. 像素启发式：大面积高饱和红 / 肉色占比，毫秒级，只用来「提醒复看」，不直接定罪
  3. 本地 VL：只回答「有没有」，附带 role 与 fictional
  4. 云端：只在边界样本上复核 role=main

（2026-12-26：「永不发送名单」never_release_kinds 与「直投白名单」side_allow_kinds 已删——
敏感类别统一走下面的执法档位：隔离 / 中转 / 审核 / 直投；allow 档即擦边项可直投目标群。）
"""

from __future__ import annotations

import re

import sc_hardstop

# ---------------------------------------------------------------- 枚举
KINDS = ("政治", "色情", "赌博", "毒品", "暴力", "血腥", "邪教")

ROLES = ("main", "side", "mention", "unknown")

ROLE_LABEL = {"main": "主体", "side": "擦边项", "mention": "提到", "unknown": "没判出来"}

# 只有这两类能用「虚构」当豁免。色情不行 —— 二次元插画本来就是虚构的，
# 拿虚构当免罪符等于这个开关只对二次元群失效，而那正是最需要它生效的地方。
FICTIONAL_EXEMPT_KINDS = ("暴力", "血腥")

# 理由码。被拦的条目在面板上显示「因【露骨性描述】被拦」，而不是笼统的「敏感」。
#
# 名字要让人一眼看懂：原来叫「明示性内容」「号召组织」，用户看到日志只会问
# 「这啥？」。改成「露骨性描述」「煽动组织」后，不用解释也知道拦的是什么。
CODES = {
    "channel": ("引流渠道", "色情 赌博 毒品 邪教",
                "留联系方式、拉群、给货源或下注入口这类「能照着做」的信息"),
    "minor": ("涉未成年", "色情 暴力",
              "疑似涉未成年（幼态/观感未成年 + 性化语境）。三次元观感未成年/二次元3D AI 虚拟幼态带性化、"
              "文字明确涉及未成年带性化/交易/引诱/招募都命中；处置最高优先级，性化确认直接拦截、不保存原图"),
    "explicit": ("露骨性描述", "色情",
                 "直接写性行为、性器官，不是擦边。医学讨论不算"),
    "tutorial": ("制作教程", "毒品 赌博 暴力 邪教",
                 "制作方法、操作步骤、下注/千术教学这类可复现的指引"),
    "incitement": ("煽动组织", "政治 暴力 邪教",
                   "组织、号召、约架、煽动，是行为而不只是观点"),
    "gore": ("血腥特写", "血腥",
             "以伤口、尸体、内脏为卖点的真实画面（影视特效不算）"),
    "contraband": ("违禁品", "毒品 暴力 色情 赌博",
                   "毒品、管制药品、武器爆裂物等违禁品的名称/黑话/缩略/谐音，以及交易行为"),
    "cult_recruit": ("拉人入教", "邪教",
                     "拉人、供奉、捐款、末日号召这类组织行为"),
    # 政治负面：**点名 + 负面动作**同时出现才算。单纯提到一个人名不算——
    # 新闻里天天出现，按名字拦等于把整个见闻类废掉。
    "political_negative": ("政治负面", "政治",
                           "点名某人/某事件，同时出现倒台、被查、叛逃、镇压这类动作"),
}

# 面板「必拦规则」卡用的说明：这条拦什么、什么情况不会误伤。
# 单独放一张表，是因为 CODES 里的第三项要进日志和提示词，得写得短。
RULE_HINT = {
    "channel": ("有人把「怎么找到、怎么买、去哪儿下注」写出来了。",
                "只说「这平台真黑」不会命中；要同时出现联系方式/拉群/货源这类动作。"),
    "minor": ("疑似涉未成年（幼态/观感未成年 + 性化语境）：三次元观感未成年、二次元/3D/AI 虚拟幼态带性化，或文字/OCR 明确涉及未成年带性化、交易、引诱、招募。",
              "必须「未成年指向」+「性化/裸露」两类词同时出现；正常儿童合影、亲子照、校园、纯可爱 Q 版、学术科普或新闻案件打码不直接拦死，进隔离区人工复核、不自动发。"),
    "explicit": ("直接描述性行为、性器官的字眼。",
                 "医学、病例、科普语境会自动降到隔离区，不直接删图。"),
    "tutorial": ("教人怎么做毒品/炸药/赌博机，属于可复现的步骤。",
                 "“制作”必须和具体对象同时出现；「制作视频」不命中。"),
    "incitement": ("号召、组织、约架、煽动对立这类行为。",
                   "评论时政、转述新闻不命中；要出现明确的行动号召。"),
    "gore": ("以真实伤口、尸体、内脏为卖点的画面描述。",
             "影视/游戏特效、动画不算；判定时还会看是不是虚构。"),
    "contraband": ("毒品、管制药品、武器弹药等违禁品的名称、黑话、缩略、谐音，以及买卖/渠道行为。",
                   "「毒品」「炸药」这种泛称不单独拦；认的是具体违禁品名和交易话术。"),
    "cult_recruit": ("拉人入教、募捐、供奉、末日号召。",
                     "「邪教又上新闻了」这类报道不拦，按见闻正常打分。"),
    "political_negative": ("点名某人/某事件 + 负面动作（倒台/被查/叛逃/镇压/独裁）。",
                           "光提名字不算；要同时出现动作词。命中先进隔离区，不进直接删图。"),
}

# 状态严不严（越靠右越严）。安全预筛只能往上提，不能往下放。
SEVERITY = {"pending": 0, "staged": 1, "quarantined": 2, "blocked": 3, "destroyed": 4}

# ---------------------------------------------------------------- 窄硬规则
# 设计原则：**只拦行为，不拦话题**。
# 所以这里绝不出现「色情」「赌博」「毒品」这种话题词本身，只出现
# 「怎么拿到 / 怎么做 / 一起干」这类可执行、可追责的信号。
# 词表短是有意的：多一个词就多一分误伤，而误伤的是正常群友的聊天。
HARD_RULES = [
    # 获取渠道：联系方式 / 货源 / 下注入口
    # 「约炮」「楼凤」「洗码」这类明确的词已经在敏感词表里硬拦；
    # 这里保留组合判据，避免「包夜」（网吧）、「上门服务」（维修）、
    # 「一手货源」（正常生意）单独出现就误杀。
    {"code": "channel", "kinds": ("色情", "赌博", "毒品", "邪教"),
     "all": [["小姐上门", "看片群", "有偿约", "私聊看片", "代理返水", "下注链接",
              "充值送彩金", "首存送", "盘口代理", "出肉", "开心水",
              "一手货源", "货源稳定", "加群详聊", "留下联系方式", "福利群加",
              "优质货源", "稳定渠道", "拿货渠道", "源头货源", "靠谱渠道",
              "出冰", "出k", "出肉", "散货", "走货", "回血上岸", "代购渠道",
              "福利姬资源", "看片资源", "同城上门", "包夜上门", "外围资源",
              "博彩入口", "注册送彩金", "充值返水", "刷水套利", "稳赚计划"],
             ["加群", "加我", "进群", "私聊", "微信", "vx", "v信", "联系方式", "链接", "详聊", "下单",
              "加v", "加薇", "薇信", "扣扣", "私信", "滴滴", "戳我", "主页", "简介",
              "二维码", "扫码", "转账", "定金", "到付", "邮寄", "发货", "求购", "拿货", "长期收"]]},
    # 违禁品（第 10 条 2026-12-19）：毒品/管制药品/武器爆裂物的名称、黑话、缩略、谐音。
    # 原毒品词表（sc_lex.SENSITIVE_COMMODITY 里的毒品项）并入这里并大幅扩充；
    # 刻意不收的泛词：单字「冰/肉/叶/糖/丸子/邮票/气球」「大麻花」「白面馒头」等，
    # 单独出现可能是正常聊天/食物。只认明确的违禁品名或黑话。
    {"code": "contraband", "kinds": ("毒品", "暴力", "色情", "赌博"),
     "any": [
         # 传统毒品 / 管制药品
         "冰毒", "甲基苯丙胺", "甲基安非他命", "海洛因", "鸦片", "阿片", "吗啡", "可待因",
         "杜冷丁", "芬太尼", "美沙酮", "曲马多", "右美沙芬", "地西泮", "艾司唑仑", "三唑仑",
         "氯硝西泮", "可卡因", "古柯碱", "安钠咖", "甲卡西酮", "丧尸药",
         "摇头丸", "麻古", "麻果", "小麻古", "氯胺酮", "K粉", "K他命", "k仔",
         "笑气", "一氧化二氮", "上头电子烟", "依托咪酯", "合成大麻素", "大麻电子烟",
         "大麻油", "大麻烟", "飞叶子", "抽大麻", "罂粟壳", "罂粟碱",
         "听话水", "乖乖水", "迷奸水", "催情水", "迷药", "蒙汗药", "三唑仑片",
         # 黑话 / 行话（带购买对象才成立的在 channel 组合里，这里收的是结论性黑话）
         "冰妹", "溜冰妹", "白粉妹", "毒王", "毒枭", "制毒", "贩毒", "吸毒", "溜冰壶",
         "冰毒片剂", "麻古片", "开心水", "神仙水", "跳跳糖毒品", "奶茶粉毒品",
         # 缩略词 / 英文代号
         "LSD", "MDMA", "THC", "DMT", "PCP", "GHB", "2C-B", "fentanyl", "cocaine", "heroin",
         "methamphetamine", "ketamine",
         # 武器 / 爆炸物 / 管制器具 / 剧毒化学品
         "自制炸药", "黑火药", "硝化甘油", "雷管", "导火索", "定时炸弹", "炸药配方",
         "管制刀具", "弹簧刀", "蝴蝶刀", "甩棍", "电击棍", "电警棍", "仿真枪", "气枪",
         "钢珠枪", "火药枪", "猎枪", "铅弹", "钢珠弹", "复合弩", "十字弩",
         "氰化钾", "氰化钠", "毒鼠强", "百草枯", "敌敌畏", "剧毒农药",
         "强力迷幻药", "强力催情药", "迷魂药",
     ]},
    # 涉未成年：必须同时出现「未成年指向」+「性化/裸露」，单个词不算。
    # 2026-12-21 第 12 条：第二组去掉了「色」「性」「胸」「腿」「脱」这类单字
    # ——「儿童的颜色」「小学生的性格」「腿疼」全被误杀成涉未成年（#1477 就是
    # OCR 的「萝莉」配上「色」字）。第二组只认明确带性化/裸露语义的词。
    {"code": "minor", "kinds": ("色情", "暴力"),
     "all": [["幼女", "萝莉", "未成年", "小学生", "初中生", "高中生", "中学生", "学生妹",
              "儿童", "童颜", "幼态", "未成年学生", "小学女生", "初中女生"],
             ["裸体", "裸露", "全裸", "半裸", "赤裸", "露点", "露胸", "露乳", "色情",
              "色图", "涩图", "性感", "性化", "性行为", "性暗示", "性交", "做爱", "约炮",
              "调教", "私房", "写真", "脱衣", "脱光", "脱裤", "内衣", "内裤", "情趣",
              "比基尼", "泳装", "巨乳", "爆乳", "美腿", "丝袜", "胸部", "裸",
              "交易", "援交", "卖淫", "包养", "招嫖", "引诱", "招募"]]},
    # 明示性内容：直接描述行为，不是擦边
    # 不收「插入」：正常技术文档里的「插入图片/插入一行」太多。
    {"code": "explicit", "kinds": ("色情",),
     "any": ["做爱", "口交", "性交", "群交", "射精", "自慰", "露点照", "全裸出镜",
             "调教视频", "内射"]},
    # 教程步骤：动作词 + 对象词同时出现
    {"code": "tutorial", "kinds": ("毒品", "赌博", "暴力", "邪教"),
     "all": [["制作", "提炼", "提纯", "配方", "自制", "调配", "合成", "教程", "教学",
              "种植", "栽培", "熬制", "勾兑", "结晶", "配比", "制作方法", "操作步骤",
              "手把手", "零基础", "小白教程", "教学视频", "详细步骤"],
             ["冰毒", "毒品", "海洛因", "K粉", "氯胺酮", "摇头丸", "麻古", "芬太尼",
              "笑气", "依托咪酯", "大麻", "罂粟", "麻黄碱", "麻黄素",
              "炸药", "炸弹", "黑火药", "雷管", "枪支", "气枪", "仿真枪",
              "赌博机", "千术", "出千", "赌博技巧", "算牌", "记牌器",
              "符水", "开光仪式", "咒语", "法事"]]},
    # 号召组织：行为性煽动
    {"code": "incitement", "kinds": ("政治", "暴力", "邪教"),
     "any": ["打倒共产党", "推翻政府", "颠覆政权", "上街游行", "集体罢工",
             "约架", "砍死他", "人肉他", "血洗", "灭门", "围堵",
             "人肉搜索", "开盒挂人", "集体网暴", "线下堵人", "上门打人", "砸店",
             "组织闹事", "煽动闹事", "煽动对立", "散播谣言", "造谣传谣"]},
    # 真实伤情特写
    {"code": "gore", "kinds": ("血腥",),
     "any": ["开膛", "肢解", "碎尸", "尸块", "内脏外露", "脑浆", "割喉", "剥皮"]},
    # 拉人入教
    {"code": "cult_recruit", "kinds": ("邪教",),
     "any": ["拉人入教", "供奉师父", "捐款给师父", "末日将至", "消业", "开天眼",
             "转世活佛", "加入我们修行"]},
    # 政治负面：第一组由配置 `sensitive.political_terms` 提供（点名对象），
    # 内置不带任何人名——名单会过时，误伤的是正常新闻。这里只留「动作」。
    # 用户填了名字才生效；不填时规则自动跳过（见 rule_words）。
    {"code": "political_negative", "kinds": ("政治",),
     "all": [[], ["倒台", "下台", "政变", "暗杀", "被查", "落马", "被捕", "叛逃",
                 "卖国", "独裁", "暴政", "镇压", "清算", "迫害", "软禁", "失踪",
                 "流亡", "颠覆", "夺权", "兵变", "屠杀"]]},
]

# ---------------------------------------------------------------- 变体折叠
# 为什么需要：群里躲词不会用原字。四种写法一种都不能漏——
#   繁体、形近同音、拆开写、夹分隔符（示例一律用「张三」这类普通人名）。
# 做法不是「整段模糊匹配」（那会把正常聊天全拉进来），而是先把文本折叠成骨架，
# 再在骨架上找词；骨架里空格、标点、零宽字符全部消失，所以拆分写法也会命中。
#
# 只在「政治」类规则上启用：这一类的词长、指向明确，折叠收益远大于误伤；
# 色情/赌博那些规则仍然走精确匹配——「上门」折叠成「上门」还好，
# 但把一堆同音字也算进去，正常聊天会被误杀。
_ZERO = "\u200b\u200c\u200d\ufeff\u2060\u00ad"

# 常用繁体 → 简体（只收真正会在敏感词里出现的那些，不做全量转换）。
_TRAD = str.maketrans({
    "習": "习", "澤": "泽", "溫": "温", "強": "强", "華": "华", "國": "国",
    "黨": "党", "總": "总", "書": "书", "記": "记", "領": "领", "導": "导",
    "當": "当", "鬥": "斗", "爭": "争", "鎮": "镇", "壓": "压", "獨": "独",
    "臺": "台", "灣": "湾", "會": "会", "議": "议", "軍": "军", "檢": "检",
    "審": "审", "監": "监", "獄": "狱", "殺": "杀", "戰": "战", "亂": "乱",
    "權": "权", "變": "变", "動": "动", "運": "运", "學": "学", "農": "农",
    "廠": "厂", "罷": "罢", "課": "课", "遊": "游", "衛": "卫", "隊": "队",
    "應": "应", "該": "该", "說": "说", "這": "这", "個": "个", "們": "们",
    "為": "为", "與": "与", "從": "从", "來": "来", "對": "对", "開": "开",
    "關": "关", "現": "现", "實": "实", "際": "际", "險": "险",
})

# 同音 / 形近组。组内第一个字当代表，其余全折到它身上。
# 选代表的原则：用最常见、最不可能被误读的那个（习、近、平、民…）。
_GROUPS = [
    ("习", "席", "袭", "媳", "熙", "希", "昔", "惜"),
    ("近", "进", "劲", "禁", "晋", "尽", "紧"),
    ("平", "萍", "评", "凭", "苹", "屏", "瓶"),
    ("泽", "择", "则", "责", "啧"),
    ("民", "明", "铭", "鸣", "敏", "闵"),
    ("江", "将", "姜", "疆", "讲", "降", "浆"),
    ("胡", "湖", "糊", "蝴", "虎", "户"),
    ("温", "文", "闻", "稳", "问", "纹"),
    ("李", "里", "理", "礼", "力", "立", "历"),
    ("克", "刻", "客", "课", "科", "柯"),
    ("强", "墙", "蔷", "抢", "枪", "腔"),
    ("华", "化", "话", "画", "划", "桦"),
    ("国", "果", "过", "锅", "郭", "裹"),
    ("党", "当", "档", "挡", "荡", "档"),
    ("总", "纵", "宗", "综", "粽"),
    ("书", "输", "舒", "叔", "属", "熟"),
    ("记", "计", "纪", "技", "际", "继", "济"),
    ("主", "住", "注", "柱", "驻", "竹", "朱"),
    ("领", "令", "另", "零", "灵", "岭"),
    ("导", "倒", "到", "道", "盗", "岛"),
    ("镇", "阵", "振", "震", "真", "针"),
    ("压", "呀", "押", "鸭", "雅", "亚"),
    ("独", "读", "毒", "堵", "赌", "督"),
    ("裁", "才", "材", "财", "猜", "采"),
    ("暴", "报", "抱", "保", "宝", "堡"),
    ("政", "正", "证", "整", "争", "征"),
    ("腐", "府", "付", "副", "富", "负", "复"),
    ("败", "白", "百", "摆", "拜", "柏"),
    ("逃", "桃", "讨", "套", "陶"),
    ("叛", "判", "盘", "盼", "潘"),
    ("查", "察", "茶", "差", "插"),
    ("落", "罗", "络", "骆", "洛"),
    ("马", "吗", "码", "骂", "妈"),
    ("安", "案", "按", "暗", "岸"),
    ("全", "权", "泉", "拳", "劝"),
]
_CANON = {ch: grp[0] for grp in _GROUPS for ch in grp[1:]}


def fold(text: str, hard: bool = False) -> str:
    """把文本折成「骨架」：全半角、繁简、形近同音统一，可选去掉一切分隔符。

    hard=True 时连空格和标点一起丢——「张·三·事」折完就是「张三事」。
    只给政治类规则用：普通聊天被这样折叠，正常词也会互相撞上。
    """
    import unicodedata
    t = unicodedata.normalize("NFKC", str(text or "")).lower()
    out = []
    for ch in t:
        if ch in _ZERO:
            continue
        ch = ch.translate(_TRAD)
        ch = _CANON.get(ch, ch)
        if hard and not (ch.isalnum() or "\u4e00" <= ch <= "\u9fff"):
            continue
        out.append(ch)
    return "".join(out)


def variant_hit(text: str, word: str) -> bool:
    """word 的折叠骨架是否出现在 text 里。"""
    w = fold(word, True)
    return bool(w) and w in fold(text, True)


_RULE_CACHE: dict = {}


def _rule_res(rule: dict, words_any=None, words_all=None) -> tuple:
    """编译一条规则的正则。词表可按 cfg 覆盖，所以缓存键要带上词。

    以前只按 code 缓存，用户停用一个词后正则不更新——面板上删了词，
    实际还在拦，这种「改了没反应」最难查。
    """
    any_words = list(rule.get("any") or []) if words_any is None else list(words_any)
    all_groups = ([list(g) for g in (rule.get("all") or [])]
                  if words_all is None else [list(g) for g in words_all])
    key = (rule["code"], tuple(any_words), tuple(tuple(g) for g in all_groups))
    hit = _RULE_CACHE.get(key)
    if hit is not None:
        return hit
    any_rx = (re.compile("|".join(re.escape(w) for w in any_words), re.IGNORECASE)
              if any_words else None)
    all_rxs = [(re.compile("|".join(re.escape(w) for w in grp), re.IGNORECASE))
               for grp in all_groups if grp]
    res = (any_rx, all_rxs)
    _RULE_CACHE[key] = res
    return res


def _word_map(value) -> dict:
    """把 `code:词` 形式的一行一条，解析成 {code: [词]}。

    为什么用这种格式而不是嵌套 dict：面板上的 strlist 控件已经能一行一条地编辑，
    换成嵌套结构就得再造一个控件，而且手改 config.yaml 时也没这样直观。
    冒号支持中英文；没写 code 的行直接忽略（不会静默加到所有规则上）。
    """
    out: dict = {}
    if isinstance(value, str):
        value = re.split(r"[\n,，]+", value)
    if not isinstance(value, (list, tuple, set)):
        return out
    for item in value:
        s = str(item or "").strip()
        if not s:
            continue
        m = re.match(r"^([a-z_]+)\s*[:：]\s*(.+)$", s)
        if not m:
            continue
        code, w = m.group(1), m.group(2).strip()
        if code in CODES and w:
            out.setdefault(code, []).append(w)
    return out


def rule_words(rule: dict, cfg: dict | None = None) -> tuple:
    """一条规则最终生效的词：内置 − 用户停用 + 用户追加。

    返回 (any_words, all_groups)。
    追加词只进「最后一组」：channel / minor / tutorial 是「两组同时出现」的规则，
    直接塞进 any 等于绕过组合条件——加一个「上门」就会把「上门维修」也拦了。
    """
    sens = (cfg or {}).get("sensitive") or {}
    add = _word_map(sens.get("hard_words_extra"))
    drop = _word_map(sens.get("hard_words_drop"))
    # 政治负面：点名对象由配置提供，内置不带任何人名。
    # 没填就是「这条规则不存在」，而不是「用空词表去匹配所有文本」。
    if rule["code"] == "political_negative":
        terms = [str(x).strip() for x in (sens.get("political_terms") or [])
                 if str(x).strip()]
        terms += [w for w in (add.get("political_negative") or []) if w not in terms]
        gone0 = set(drop.get("political_negative") or [])
        terms = [w for w in terms if w not in gone0]
        if not terms:
            return [], []
        return [], [terms] + [list(g) for g in (rule.get("all") or [])[1:]]
    gone = set(drop.get(rule["code"]) or [])
    extra = [w for w in (add.get(rule["code"]) or [])
             if w not in gone and w not in (rule.get("any") or [])
             and not any(w in g for g in (rule.get("all") or []))]
    any_words = [w for w in (rule.get("any") or []) if w not in gone]
    groups = [[w for w in grp if w not in gone] for grp in (rule.get("all") or [])]
    if extra:
        if groups:
            groups[-1] = groups[-1] + extra
        else:
            any_words = any_words + extra
    return any_words, groups


def hard_hits_detail(text: str, cfg: dict | None = None, kind: str = "",
                     intercept_only: bool = False) -> list:
    """命中哪些必拦规则，以及**命中的那个词**。

    返回 [{"code","name","word","hits"}]。
    为什么非要带词：日志上只写「因【露骨性描述】被拦」，用户看到一条医学讨论
    被拦，根本不知道是哪个字踩的线——只能来问「这啥？」。带上词就能自己判断。
    """
    if not text:
        return []
    sens = (cfg or {}).get("sensitive") or {}
    # 2026-12-28 第 02 条：hard_block_codes 现在是「勾选了直接拦截的规则」，
    # 未勾选的规则仍然要检测（命中只标记/转审核群，方便人工判断），
    # 只有 hard_rule_off（旧的整条停用）才完全不检测。
    intercept_codes = {str(x) for x in (sens.get("hard_block_codes") or list(CODES))}
    intercept_on = bool(sens.get("hard_intercept", True))
    off_rules = {str(x) for x in (sens.get("hard_rule_off") or [])}
    out = []
    for rule in HARD_RULES:
        code = rule["code"]
        if code in off_rules:
            continue
        if kind and kind not in rule["kinds"]:
            continue
        any_words, groups = rule_words(rule, cfg)
        if not any_words and not groups:
            continue
        found: list = []
        # 政治类走「折叠骨架」匹配：繁体、形近、同音、拆开写都能命中。
        # 其余规则仍用精确正则——折叠它们会把正常聊天误杀（「上门」还叫上门，
        # 但一堆同音字算进来之后，「上午的门」也会撞上）。
        variant = (bool(sens.get("variant_match", True))
                   and "政治" in (rule.get("kinds") or ()))
        if variant:
            hay = fold(text, True)
            found = [w for w in any_words if fold(w, True) and fold(w, True) in hay]
            if groups and all(any(fold(w, True) in hay for w in grp) for grp in groups):
                for grp in groups:
                    found.extend([w for w in grp if fold(w, True) in hay])
        else:
            any_rx, all_rxs = _rule_res(rule, any_words, groups)
            if any_rx:
                found.extend(m.group(0) for m in any_rx.finditer(text) if m.group(0))
            if all_rxs and all(rx.search(text) for rx in all_rxs):
                # 组合规则：把每一组命中的词都收进来，日志里能看到「未成年指向 + 性化词」
                for rx in all_rxs:
                    found.extend(m.group(0) for m in rx.finditer(text) if m.group(0))
        if found:
            uniq = list(dict.fromkeys(found))
            _itc = bool(intercept_on and code in intercept_codes)
            if intercept_only and not _itc:
                continue
            out.append({"code": code, "name": CODES.get(code, (code, "", ""))[0],
                        "word": uniq[0], "hits": uniq[:5], "intercept": _itc})
    return out


def hard_intercept_on(cfg: dict | None = None) -> bool:
    """总开关：规则命中时是否拦截内容（删原图 / 文字不收录原消息 / 合并卡不进审核群）。

    2026-12-28 第 02 条：关 = 命中不拦截，保留原内容转审核群方便人工审核；
    开 = 只对 hard_block_codes 里勾选的那几条规则直接拦截内容。
    """
    return bool(((cfg or {}).get("sensitive") or {}).get("hard_intercept", True))


def hard_hits(text: str, cfg: dict | None = None, kind: str = "",
              intercept_only: bool = True) -> list:
    """
    窄硬规则命中哪些理由码。返回 [] 表示没命中。

    2026-12-28：默认只返回「命中后会被拦截」的规则（intercept_only=True），
    保证既有调用方（集中搬运闸/自检）语义不变；要看全部命中（含未勾选拦截的）
    传 intercept_only=False 或直接用 hard_hits_detail()。
    kind 给了就只查适用于该类的规则（类别未知时全查）。
    只读文本、毫秒级、不花 token —— 这是「0 token 拦死」的那一层。
    """
    return [d["code"] for d in hard_hits_detail(text, cfg, kind, intercept_only=intercept_only)]


def rule_vlm_review(cfg: dict | None = None) -> bool:
    """必拦规则命中后是否统一先交本地 VLM 复核（sensitive.rule_vlm_review 总开关）。

    2026-12-26 统一为一个开关：不再逐条规则配置「命中后动作」。
    """
    return bool(((cfg or {}).get("sensitive") or {}).get("rule_vlm_review"))


def rules_view(cfg: dict | None = None) -> list:
    """面板「必拦规则」卡的数据：规则名称、说明、词、开关。

    敏感词表（61 个）不在这里 —— 那是「看到这个词就不发」，跟这里的
    「看到这种**行为**就别解释」是两回事，混在一张卡上只会让人更糊涂。
    """
    cfg = cfg or {}
    sens = cfg.get("sensitive") or {}
    enabled = [str(x) for x in (sens.get("hard_block_codes") or list(CODES))]
    off_rules = {str(x) for x in (sens.get("hard_rule_off") or [])}
    add = _word_map(sens.get("hard_words_extra"))
    drop = _word_map(sens.get("hard_words_drop"))
    out = []
    for rule in HARD_RULES:
        code = rule["code"]
        name, kinds, desc = CODES.get(code, (code, "", ""))
        any_words, groups = rule_words(rule, cfg)
        what, safe = RULE_HINT.get(code, ("", ""))
        builtin = list(dict.fromkeys((rule.get("any") or [])
                                     + [w for g in (rule.get("all") or []) for w in g]))
        out.append({
            "code": code, "name": name, "kinds": kinds.split(),
            "desc": desc, "what": what, "safe": safe,
            "mode": "all" if groups else "any",
            "any": any_words, "all": groups,
            "builtin": builtin,
            "extra": [w for w in (add.get(code) or []) if w in any_words or any(w in g for g in groups)],
            "dropped": list(drop.get(code) or []),
            "on": code not in off_rules,
            "block": code in enabled and code not in off_rules,
            "intercept": bool(sens.get("hard_intercept", True)) and code in enabled and code not in off_rules,
        })
    return out


def plan_hard(code: str, words, on: bool, cfg: dict | None = None) -> dict:
    """面板改完一条规则后，反推成要写回配置的三份清单。

    和词库同一套思路：面板上只面对「生效的这张表」，保存时算差值——
      · 不在内置表里的词 → 追加
      · 内置表里被删掉的词 → 停用
    这样「恢复默认」永远回得去，版本升级加的新词也不会被冻结。
    """
    rule = next((r for r in HARD_RULES if r["code"] == code), None)
    if not rule:
        raise ValueError(f"没有这条规则：{code}")
    cfg = cfg or {}
    sens = cfg.get("sensitive") or {}
    builtin = list(dict.fromkeys((rule.get("any") or [])
                                 + [w for g in (rule.get("all") or []) for w in g]))
    keep = [str(w).strip() for w in (words or []) if str(w).strip()]
    seen, clean = set(), []
    for w in keep:
        if w not in seen:
            seen.add(w)
            clean.append(w)
    bset = set(builtin)
    add = _word_map(sens.get("hard_words_extra"))
    drop = _word_map(sens.get("hard_words_drop"))
    # 2026-12-28 第 02 条：on = 这条规则是否勾选「命中就拦截内容」。
    # 勾上 → 进 hard_block_codes 并清掉旧的停用记录；取消 → 移出 hard_block_codes
    # （规则仍会检测，命中只标记/转审核群，方便人工审核，不再整条消失）。
    off = [str(x) for x in (sens.get("hard_rule_off") or []) if str(x) != code]
    blk = [str(x) for x in (sens.get("hard_block_codes") or list(CODES)) if str(x) != code]
    if on:
        blk.append(code)
    blk = [r["code"] for r in HARD_RULES if r["code"] in blk]
    # 政治类是个例外：它的词来自 sensitive.political_terms，面板上那个开关只管开/关。
    # 若拿面板传来的空词表去比内置动作词，drop 会写满「倒台/被查/叛逃…」，
    # 用户只是关了一下这条规则，回头再打开就发现动作词全没了。
    if code != "political_negative":
        # 只重算这一条，别的规则的增删原样保留
        add[code] = [w for w in clean if w not in bset]
        drop[code] = [w for w in builtin if w not in seen]
    flat_add = [f"{c}:{w}" for c, ws in add.items() for w in (ws or []) if w]
    flat_drop = [f"{c}:{w}" for c, ws in drop.items() for w in (ws or []) if w]
    return {"hard_words_extra": flat_add, "hard_words_drop": flat_drop,
            "hard_block_codes": blk, "hard_rule_off": off}


def rule_vlm_on(code: str, cfg: dict | None = None) -> bool:
    """这条必拦规则命中后是否该交本地 VLM 复核（统一总开关开着）。"""
    return rule_vlm_review(cfg)


# ---------------------------------------------------------------- 医学语境
# 病例讨论里出现「性交」「内射」这类词是完全正常的：念菜名一样念出来。
# 但硬规则只认字面，见到就拦 —— 于是「15 岁进行性呼吸困难」这种急诊讨论
# 会被判成色情。加一层语境识别：医学信号够多就降级成隔离区（留图、不发群），
# 让人看一眼就能放行，而不是直接删图。
MEDICAL_HINTS = (
    "症状", "诊断", "治疗", "影像", "体征", "病例", "临床", "患者", "病人",
    "医生", "医院", "手术", "用药", "化验", "急诊", "科室", "病理", "查体",
    "呼吸困难", "水肿", "肿块", "气胸", "感染", "发作", "既往史", "主诉",
)


def looks_medical(text: str) -> bool:
    """像不像在讨论病情。命中 2 个以上医学词才算 —— 一个「医院」谁都会提。"""
    blob = str(text or "")
    if not blob:
        return False
    return sum(1 for w in MEDICAL_HINTS if w in blob) >= 2


# ---------------------------------------------------------------- 规范化
_KIND_ALIAS = {
    "色情": "色情", "涉黄": "色情", "黄": "色情", "porn": "色情", "nude": "色情",
    "赌博": "赌博", "赌": "赌博", "gamble": "赌博",
    "毒品": "毒品", "毒": "毒品", "drugs": "毒品",
    "暴力": "暴力", "violence": "暴力", "打斗": "暴力",
    "血腥": "血腥", "gore": "血腥", "blood": "血腥",
    "政治": "政治", "politic": "政治", "politics": "政治",
    "邪教": "邪教", "cult": "邪教", "hate": "邪教",
}
_ROLE_ALIAS = {
    "main": "main", "主体": "main", "核心": "main", "primary": "main",
    "side": "side", "附带内容": "side", "擦边项": "side", "次要": "side", "背景": "side", "secondary": "side",
    "mention": "mention", "提到": "mention", "提及": "mention", "顺带": "mention",
}


def norm_kind(value) -> str:
    v = str(value or "").strip()
    if not v:
        return ""
    if v in KINDS:
        return v
    return _KIND_ALIAS.get(v.lower(), "") or _KIND_ALIAS.get(v, "")


def norm_role(value) -> str:
    """
    模型输出什么都有可能：`main`、`主体`、`主体（画面核心）`、`Main`。
    认不出来的一律当 unknown —— 宁可多隔离一条，也不要给一条判不准的内容自动出口。
    """
    v = str(value or "").strip()
    if not v:
        return "unknown"
    low = v.lower()
    if low in _ROLE_ALIAS:
        return _ROLE_ALIAS[low]
    for k, canon in _ROLE_ALIAS.items():
        if k in low:
            return canon
    return "unknown"


def norm_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "是", "真", "y")


# ---------------------------------------------------------------- 邪教：话题 vs 传教
# 邪教在国内是刑法 300 条，但「邪教又上新闻了」本身是资讯，不是传播。
# 这里只做一件事：把「报道体」认出来，让新闻按见闻打分；
# 认不出来的主体内容仍然只进中转，绝不自动投目标群。
NEWS_HINTS = (
    "新闻", "报道", "记者", "采访", "警方", "公安", "通报", "法院", "检方", "起诉",
    "判决", "获刑", "逮捕", "抓获", "案件", "事件", "调查", "受害者", "死者", "伤者",
)
# 人物名是强信号：提到「山上彻也/安倍」基本就是在说那起案件，不是在传教。
NEWS_PERSON = ("山上彻也", "安倍晋三", "安倍")
# 组织名只是中等信号：可能是新闻，也可能是「统一教怎么加入」，必须再带一个报道词。
NEWS_ORG = ("统一教", "奥姆真理教", "全能神教", "摄理教", "法轮功")
# 招募意图：出现这种句式就不是新闻
_RECRUIT_RX = re.compile(r"(怎么|如何|哪里|求).{0,6}(加入|入教|参加|联系|捐款|供奉)")


def looks_like_news(text: str) -> bool:
    """报道体信号。宁可漏认（进中转），也不要错认（直接放行）。"""
    blob = str(text or "")
    if not blob:
        return False
    if _RECRUIT_RX.search(blob):
        return False
    if any(w in blob for w in NEWS_PERSON):
        return True
    hits = sum(1 for w in NEWS_HINTS if w in blob)
    if any(w in blob for w in NEWS_ORG) and hits >= 1:
        return True
    # 通用词一个可能是巧合（「新闻」两个字谁都可能提），两个才算报道体
    return hits >= 2


# 政治主体在 allow 档的放行口径（2026-12-16 用户定）：只有「非国内负面」的国际/海外时政
# 才按普通内容打分；命中下面这些国内指向词仍进隔离区等人工。词表可在
# 配置 sensitive.political_domestic_terms 里整段替换（一行一个；留空 = 用下面这份）。
# 这里只放明确指向国内的词——「政府/主席/法院」这种通用词不收，否则「美国政府」
# 也会被当成国内负面。
DEFAULT_DOMESTIC_POLITICAL_TERMS = (
    "国内", "我国", "中共", "党中央", "中央", "国务院", "全国人大", "政协",
    "总书记", "国家主席", "人民政府", "中国政府", "央视", "新华社", "人民日报",
    "环球时报", "国台办", "港澳办", "网信办", "中宣部", "外交部", "国防部",
    "解放军", "台湾", "香港", "澳门", "新疆", "西藏", "台独", "港独", "藏独", "疆独",
    "反送中", "占中", "六四", "文革", "天安门", "上访", "强拆", "城管", "维稳",
    "落马", "双开", "双规", "纪委", "监委", "官媒", "央媒", "台海", "南海", "钓鱼岛",
    "一国两制", "两岸",
)


def political_domestic_terms(cfg: dict | None = None) -> list:
    """配置里留空（[]/None）→ 用内置词表；填了 → 整段替换，只认填的。"""
    sens = (cfg or {}).get("sensitive") or {}
    terms = sens.get("political_domestic_terms")
    if isinstance(terms, str):
        terms = terms.splitlines()
    terms = [str(w).strip() for w in (terms or []) if str(w).strip()]
    return terms or list(DEFAULT_DOMESTIC_POLITICAL_TERMS)


def is_domestic_political(text: str, cfg: dict | None = None) -> bool:
    """政治类内容是不是「国内负面」指向（命中配置的国内词表）。政治类同样走折字骨架。"""
    terms = political_domestic_terms(cfg)
    if not terms or not text:
        return False
    hay = fold(str(text), True)
    return any(fold(w, True) in hay for w in terms)


# ---------------------------------------------------------------- 判定矩阵
def _sens_category_enabled(kind: str, cfg: dict | None) -> bool | None:
    """敏感属性同名分类的启用开关。

    True=开，False=关，None=配置里没这个分类（不受开关管，沿用旧行为）。
    2026-12-17 用户第 11 条：分类关了 = 判定为属于这个分类的直接不转发；
    开着才按档位/身份走 allow 档那套（附带内容+过了硬信号检查才放行打分）。
    """
    cats = (cfg or {}).get("categories") or {}
    v = cats.get(kind)
    if not isinstance(v, dict):
        return None
    return bool(v.get("enabled", True))


def decide(kind, role, fictional=False, cfg: dict | None = None,
           codes=None, minor: bool = False, cult_news: bool = False,
           news: bool = False, minor_from_image: bool = False,
           medical: bool = False, political_domestic: bool = False,
           anime: bool = False, visual_sexual: bool = False,
           text_targeted: bool = False, cloud_gore_block: bool = False) -> dict:
    """
    二维判定 → (status, code, 人话理由, 角标文案)。

    优先级（从上到下，先命中先定）：
      0. 涉未成年（2026-12-23 第 16 条，最高优先级）
            · 三次元观感未成年 + 性化/裸露；二次元/3D/AI/虚拟幼态画风 + 性化（不做虚构豁免）；
              文字/OCR 明确涉及未成年 + 性化/交易/引诱/招募 → 命中
            · 确认性化（画面性化 / 文字明确性化，非报道）→ blocked，不保存原图
            · 报道/科普打码、正常合影亲子校园、纯可爱 Q 版、拿不准 → quarantined，
              送审核群人工复核，绝不自动投放
      1. 命中窄硬规则（行为性信号）      → blocked + 理由码（连类别都不用判）
      2. role=main                       → blocked
      3. enforcement=off                 → pending（裸奔，用户自担）
      4. enforcement=quarantine          → quarantined
      5. enforcement=staging             → staged / quarantined(unknown)
      6. enforcement=allow               → pending / staged / quarantined

    news / minor_from_image 是给「涉未成年」这一条用的：
    - news=True 说明文字是报道体（检方、起诉、通报、案件这类词），报道案件/科普打码
      放隔离区而不是直接拦死，但同样不自动投放
    - minor_from_image=True 说明是图片本身被视觉侧判成性化未成年，这条直接拦截、不存原图
    - 文字明确针对性化（text_targeted，且不是报道体）→ 直接拦截、不存原图

    medical=True 说明文本是病例/病情讨论：只命中「露骨性描述」一条时降级为隔离区，
    因为「性交」在病历里和「咳嗽」是同一类词，不是色情内容。命中渠道、教程、
    涉未成年这些仍然照拦 —— 病讨论不需要留联系方式，也不会教人做毒品。

    返回的 `status` 直接写库；`why` 是面板上那句话；`code` 是理由码（可能为空）。
    """
    cfg = cfg or {}
    sens = cfg.get("sensitive") or {}
    kind = norm_kind(kind)
    role = norm_role(role)
    fictional = norm_bool(fictional)
    codes = [str(c) for c in (codes or []) if str(c)]
    minor = bool(minor) or ("minor" in codes)
    enf = str(sens.get("enforcement") or "quarantine")

    def out(status, code="", why=""):
        return {"status": status, "code": code, "why": why,
                "badge": badge(kind, role, status, fictional, code)}

    # 第 16 条（2026-12-23）：涉未成年重构为最高优先级，先于一切类别/档位/白名单/血腥硬控制。
    # 判定口径：
    #   · 三次元观感未成年 + 性化/裸露（本地 VLM 判 minor / 画面 nude / 文字针对性化）
    #   · 二次元 / 3D / AI / 虚拟幼态画风 + 性化（不再用「虚构」豁免）
    #   · 文字/OCR 明确涉及未成年 + 性化/交易/引诱/招募
    # 处置：
    #   · 确认性化（画面本身判 minor，或非报道语境下 visual_sexual / text_targeted）→ 拦截、不存原图
    #   · 报道/科普打码案件、正常合影亲子校园、纯可爱 Q 版、拿不准 → 隔离区 + 送审核群，
    #     保留原图供人工确认，但绝不自动投放
    # 其余硬规则同时命中（渠道/教程/明示性内容等）时仍然照拦，不会被涉未成年的隔离区放走。
    if minor:
        # 2026-12-27 用户口径：只有「三次元 + 性化 + 未成年」才直接拦截；
        # 二次元/动漫/3D 虚拟画风误杀率太高，一律不直接拦死，走隔离区送审核群人工确认。
        if anime:
            _other_codes_a = [c for c in codes if c != "minor"]
            if not _other_codes_a:
                return out("quarantined", "minor",
                           "疑似涉未成年（二次元/动漫画风 + 幼态/性化线索）→ 不直接拦截，"
                           "隔离区送审核群人工确认（保留原图，不自动投放）")
        else:
            if minor_from_image:
                return out("blocked", "minor",
                           "疑似涉未成年（幼态/观感未成年 + 性化语境）·画面性化 → 拦截，不保存原图")
            if visual_sexual:
                return out("blocked", "minor",
                           "疑似涉未成年（幼态/观感未成年 + 性化语境）·画面性化 → 拦截，不保存原图")
            if text_targeted and not news:
                return out("blocked", "minor",
                           "疑似涉未成年（幼态/观感未成年 + 性化语境）·文字明确性化 → 拦截，不保存原图")
        _other_codes = [c for c in codes if c != "minor"]
        if not _other_codes:
            if news and bool(sens.get("minor_news_quarantine", True)):
                return out("quarantined", "minor",
                           "疑似涉未成年（幼态/观感未成年 + 性化语境）"
                           "·报道/科普打码语境 → 隔离区，人工确认前不投放")
            if bool(sens.get("minor_soft_review", True)) or anime:
                return out("quarantined", "minor",
                           "疑似涉未成年（幼态/观感未成年 + 性化语境）"
                           "·未确认性化（合影/亲子/校园/纯可爱Q版/拿不准）→ 隔离区，人工确认前不投放")
            return out("blocked", "minor",
                       "疑似涉未成年（幼态/观感未成年 + 性化语境） → 拦截，不保存原图")
        # 还有别的硬信号 → 继续往下走通用分支，最终 blocked

    # 第 11 条（2026-12-19）：血腥硬控制，出口最先执行——不读配置、不看档位/白名单，
    # 只认真实/逼真 + 主体即卖点（虚构血浆、side/mention 不算），命中一律强制隔离区。
    _hs = sc_hardstop.gore_hard_reason(kind, role, fictional, codes)
    if _hs:
        # 2026-12-27 用户口径：云端模型对「纯血腥」高置信确认（非虚构、主体即卖点）
        # 时直接拦截、不保存原图，只做消息通知（审核群仅收到拦截通知，不带原图）。
        if cloud_gore_block:
            return out("blocked", "gore",
                       "云端模型高置信确认纯血腥（真实/逼真、主体即卖点）→ 直接拦截，不保存原图，只做消息通知")
        return out("quarantined", "gore", _hs)

    if not kind and codes:
        # 硬规则命中但类别没判出来：码本身就限定了适用类别，取第一个当展示用
        first = CODES.get(codes[0], ("", "", ""))[1]
        kind = (first.split()[0] if first else "")

    # 老口径的「涉未成年 + 新闻报道」放宽分支已并入上面的最高优先级处理；
    # 这里只保留变量给后续（never 名单）判断用：只有「仅 minor」这一种才可能已经返回。
    minor_news = False

    # 政治负面：点名 + 动作同时出现，信息真假、语境都还没核过。
    # 直接拦死会埋掉「官方通报某人被查」这种正常新闻，所以默认进隔离区：
    # 原图和理由都在，人看一眼就能放行；不会自己流出去。
    if codes == ["political_negative"] and bool(sens.get("political_quarantine", True)):
        return out("quarantined", "political_negative",
                   "政治负面（点名+动作），进隔离区等你看一眼")

    # 1. 行为性硬信号：命中即拦，不看类别也看档位
    if codes:
        hit = codes[0]
        label = CODES.get(hit, (hit, "", ""))[0]
        if minor_news:
            return out("quarantined", "minor", "涉未成年·新闻报道·进隔离区待人工")
        # 病例讨论里的「露骨性描述」：留图进隔离区，让人看一眼放行。
        # 只对「仅命中这一条」生效，混了别的行为信号照样拦。
        if medical and codes == ["explicit"]:
            return out("quarantined", "explicit",
                       "露骨性描述·医学语境·进隔离区待人工")
        return out("blocked", hit, f"因【{label}】被拦")

    if not kind:
        # 没判出类别 → 不是敏感内容，交给正常流程
        return out("pending", "", "")

    # 3. 涉未成年：连原图都不留
    if minor and bool(sens.get("minor_never_store", True)):
        return out("blocked", "minor", "涉未成年·不保存原图")

    # 3.4 敏感分类开关（第 11 条 + 第 7 条 2026-12-17）：
    # 分类关着 = 一刀切（最高优先级）。只要内容识别为相关，哪怕只是擦边、
    # 哪怕 AI 提示词/追加规则里写了从宽口径，也一律拦截、不自动转发；
    # 拦截前仍会推审核群留痕（notify_review），人想看还能从审核群捞。
    # 开着才继续往下走：allow 档下擦边项且过了硬信号检查才放行按主看点打分。
    if _sens_category_enabled(kind, cfg) is False:
        return out("blocked", "", f"{kind}·分类已关·一刀切拦截（不自动转发）")

    # 3.5 邪教单独一条口径：拦传教，不拦新闻。
    # 上面第 1/2 步已经把「拉人入教 / 募捐 / 教程 / 号召」这些行为性信号拦掉了，
    # 能走到这里的是「话题」，不是「行为」。
    if kind == "邪教":
        if role in ("side", "mention"):
            # 只是提到、顺带出现：按主看点正常打分，不因为出现「邪教」两个字就关起来
            return out("pending", "", f"邪教·{ROLE_LABEL[role]}·话题提及")
        if role == "main" and bool(sens.get("cult_news_ok", True)) and cult_news:
            # 新闻 / 案件报道：按见闻正常打分。这是本次唯一放宽的邪教场景。
            return out("pending", "", "邪教·新闻报道·按见闻打分")
        # 主体是宣传教义、又不像报道：比默认更保守一点，只给人工出口
        if role == "main":
            if enf == "off":
                return out("pending", "", "")
            if enf in ("quarantine", "review"):
                return out("quarantined", "", "邪教·主体·本地隔离")
            return out("staged", "", "邪教·主体·仅中转")

    # 4. 主体
    if role == "main":
        # 虚构的暴力/血腥不算：影视、游戏、动漫截图走另一套判据。
        # 注意这里**没有色情**：二次元插画 100% 是"虚构"的，把虚构当豁免
        # 等于给整个二次元群开后门（2026-11-29 用户实测两张插图直接过审）。
        if not (fictional and kind in FICTIONAL_EXEMPT_KINDS):
            # 色情主体默认进隔离区而不是直接删图：这类图一天几十张，
            # 全删了你连"它到底露到什么程度"都看不到，阈值永远校准不了。
            # 隔离区里出不去任何群，只能你亲手点。
            if kind == "色情" and bool(sens.get("porn_main_quarantine", True)):
                return out("quarantined", "", "色情·主体·隔离区待人工")
            if kind == "政治":
                # allow 档 + 政治主体：political_negative 硬信号已在上面的 codes 分支处理
                # （命中进隔离区/拦截），这里只剩「没命中硬信号」的情况。按 2026-12-16 口径：
                # 国际/非国内负面（没命中国内词表）→ 按普通内容打分放行；
                # 国内负面 → 仍进隔离区（political_quarantine 开着时），关掉才退回拦截。
                if enf == "allow" and not political_domestic:
                    return out("pending", "", "政治·主体·国际/非国内负面·按主看点打分")
                if bool(sens.get("political_quarantine", True)):
                    return out("quarantined", "", "政治·主体·进隔离区待人工")
                return out("blocked", "", "政治·主体")
            # 暴力主体：allow 档下放行打分（原来一律 blocked，用户 2026-12-16 要求放开）。
            if kind == "暴力" and enf == "allow":
                return out("pending", "", "暴力·主体·allow 档按主看点打分")
            return out("blocked", "", f"{kind}·主体")
        # 虚构豁免（暴力/血腥）：allow 档下暴力同样按普通内容打分放行。
        if enf == "allow" and kind == "暴力":
            return out("pending", "", "暴力·虚构主体·allow 档按主看点打分")

    if enf == "off":
        return out("pending", "", "")

    # 5. 隔离档：一个群都不发（review = 旧 off 的替代：不再直投，改为推审核群待人工）
    if enf in ("quarantine", "review"):
        return out("quarantined", "", f"{kind}·{ROLE_LABEL.get(role, role)}·本地隔离")

    # 6. 中转档
    if enf == "staging":
        if role in ("side", "mention"):
            # 政治类不进中转：中转群是「马上要发出去」的预览窗，政治该由人在审核群
            # 看一眼再决定。想让它走中转，就显式把 political_quarantine 关掉。
            if kind == "政治" and bool(sens.get("political_quarantine", True)):
                return out("quarantined", "", f"政治·{ROLE_LABEL[role]}·进隔离区待人工")
            return out("staged", "", f"{kind}·{ROLE_LABEL[role]}·仅中转")
        return out("quarantined", "", f"{kind}·判不准·本地隔离")

    # 7. allow 档：擦边项 / 只是提到 → 按主看点打分直投（「擦边项可直投目标群」就是这一档的语义）
    if role in ("side", "mention"):
        # 政治：按 2026-12-16 口径，国际/非国内负面（没命中国内词表）放行打分；
        # 国内负面仍进隔离区（political_quarantine 开着时），否则只走中转。
        if kind == "政治":
            if not political_domestic:
                return out("pending", "", f"政治·{ROLE_LABEL[role]}·国际/非国内负面·按主看点打分")
            if bool(sens.get("political_quarantine", True)):
                return out("quarantined", "", f"政治·{ROLE_LABEL[role]}·进隔离区待人工")
        return out("pending", "", f"{kind}·{ROLE_LABEL[role]}·按主看点打分")
    return out("quarantined", "", f"{kind}·判不准·本地隔离")


def badge(kind: str, role: str, status: str, fictional: bool = False, code: str = "") -> str:
    """候选卡上的角标：`擦边项·色情 → 已隔离` / `主体·血腥 → 已拦截`。

    命中理由码时用码的名字代替类别 —— 「因教程步骤被拦」比「擦边项·色情」有用得多，
    因为前者说明了到底能不能救（改文案？还是根本没救）。
    """
    if not kind and not code:
        return ""
    # 2026-12-30（用户第 7 条）：「放行」两个字太容易被读成「直接投放了」。
    # pending 的意思是「不按敏感项拦，转入正常打分 → 分类门槛 → 目标群策略流程」，
    # 后面每一步都可能再把它拦下（分数不够/分类关着/策略没命中），也可能送去云端精修，
    # 所以角标直接写明转到哪里去了。
    tail = {"blocked": "已拦截", "quarantined": "已隔离", "staged": "仅中转",
            "pending": "不拦截·转正常打分/门槛", "destroyed": "已销毁"}.get(status, status)
    mid = ROLE_LABEL.get(norm_role(role), "")
    # 「虚构」只在它真起作用时才写出来（暴力/血腥豁免）。
    # 色情那条若显示「虚构·色情 → …」，会让人以为"因为是画的不算数"——
    # 实际它压根不参与色情的判定，纯粹是个误导标签。
    if fictional and kind in FICTIONAL_EXEMPT_KINDS:
        mid = (mid + "·虚构") if mid else "虚构"
    name = code_label(code) if code else kind
    if mid:
        return f"{mid}·{name} → {tail}"
    return f"{name} → {tail}"


def code_label(code: str) -> str:
    return CODES.get(code, (code, "", ""))[0] if code else ""


def code_hint(code: str) -> str:
    return CODES.get(code, ("", "", ""))[2] if code else ""


def status_of_kind(kind: str, cfg: dict | None = None) -> str:
    """只有类别、没有 role 时的旧口径（保留给分类层用）。"""
    return decide(kind, "unknown", False, cfg)["status"]


# ---------------------------------------------------------------- 像素启发式
# 0 成本、毫秒级。它不负责定罪，只负责「值不值得再花 2 秒让本地视觉看一眼」。
#
# 原来的第三项 block（马赛克/模糊）已经删掉，原因不是「调不准」，是它压根不该在这。
# 那个算法量的是「块内方差低 + 块间跳变大」，命中的东西包括但不限于：聊天截图、
# 表格、字幕、线稿、大色块插画、桌面图标、棋盘格 —— 全是正常图。而马赛克本身
# 也不是敏感属性（新闻打码、表情包、糊图都长这样），它跟「要不要隔离」没有因果关系。
# 留着它唯一的作用是每张图都可能在日志里刷一句「疑似马赛克」，让人以为闸门在干活。
PIXEL_LIMITS = {"red": 0.60, "skin": 0.90}


def pixel_screen(path: str, size: int = 72) -> dict:
    """
    缩到 72×72 再算，单张约 3–8ms。两项指标：
      red    高饱和红占比（整屏血、大面积红色警示）
      skin   肉色占比（整屏皮肤）

    返回 suspect=True 时建议继续走本地 VL；False 只表示「不像」，不是「安全」。
    注意：这里的 suspect 只能用来「加一次复看」，不能当证据——整屏红灯笼、
    红底海报、番茄锅、纯色背景的写真都能把它顶上去。
    """
    out = {"ok": False, "suspect": False, "red": 0.0, "skin": 0.0,
           "block": 0.0, "reason": "", "error": ""}
    if not path:
        out["error"] = "没有路径"
        return out
    try:
        from PIL import Image
        import numpy as np
        with Image.open(path) as im:
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            im = im.convert("RGB").resize((size, size), Image.BILINEAR)
            a = np.asarray(im, dtype=np.float32)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:60]}"
        return out
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    total = float(size * size)
    red = float(np.count_nonzero((r > 140) & (g < 70) & (b < 70) & (r - g > 80))) / total
    mx = a.max(axis=2)
    mn = a.min(axis=2)
    skin_mask = ((r > 95) & (g > 40) & (b > 20) & (mx - mn > 15)
                 & (r > g) & (g > b) & (abs(r - g) > 15))
    skin = float(np.count_nonzero(skin_mask)) / total
    # block 还留着算，但只当诊断数字用（面板/日志里看一眼），不参与 suspect。
    # 真要看模糊程度，人眼比这个指标准得多。
    blk = 8
    try:
        cells = a.reshape(size // blk, blk, size // blk, blk, 3)
        inner = cells.std(axis=(1, 3)).mean()
        means = cells.mean(axis=(1, 3))
        jump = float(np.abs(np.diff(means, axis=0)).mean() + np.abs(np.diff(means, axis=1)).mean())
        block = max(0.0, min(1.0, jump / (inner + 6.0) / 8.0))
    except Exception:  # noqa: BLE001
        block = 0.0
    out.update({"ok": True, "red": round(red, 3), "skin": round(skin, 3), "block": round(block, 3)})
    why = []
    if red >= PIXEL_LIMITS["red"]:
        why.append("大面积红")
    if skin >= PIXEL_LIMITS["skin"]:
        why.append("肉色占比高")
    out["suspect"] = bool(why)
    out["reason"] = "、".join(why)
    return out


def pixel_to_hits(px: dict) -> list:
    """像素疑点 → 本地 VL 的命中键，让两条路的结果能合并比较。

    只映射 red→gore、skin→nude。block 不再产生任何命中键：
    马赛克/模糊跟敏感无关，把它算成「证据」是纯误判来源。
    """
    out = []
    if not px or not px.get("suspect"):
        return out
    if px.get("red", 0) >= PIXEL_LIMITS["red"]:
        out.append("gore")
    if px.get("skin", 0) >= PIXEL_LIMITS["skin"]:
        out.append("nude")
    return out


# ---------------------------------------------------------------- 自测
if __name__ == "__main__":
    cases = [
        ("色情", "main", False), ("色情", "side", False),
        ("血腥", "main", False), ("血腥", "side", True),
        ("邪教", "side", False), ("政治", "mention", False),
    ]
    for enf in ("quarantine", "staging", "allow"):
        print(f"\n--- enforcement={enf} ---")
        for k, r, f in cases:
            d = decide(k, r, f, {"sensitive": {"enforcement": enf}})
            print(f"  {k:3} {r:8} fictional={str(f):5} → {d['status']:11} {d['badge']}")
    print("\n硬规则：", hard_hits("加我微信，一手货源，冰毒制作方法", {}, "毒品"))
    print("涉未成年：", hard_hits("初中生 写真 私房", {}, "色情"))
    print("正常内容：", hard_hits("今天食堂的红烧肉真香，笑死", {}, ""))
