#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_lex —— 词表与正则的唯一来源

以前这些词散在三个文件里，改一个地方要记得另外两处也得改：
  · shicurator.AD_RE / SENSITIVE_RE / BEAUTY_RE / FUN_RE
  · sc_ocr.CATEGORY_WORDS / _AD_RE
  · sc_local.FUN_WORDS / INFO_WORDS / FRESH_WORDS / BEAUTY_WORDS / ABSTRACT_WORDS / STORY_WORDS / AD_WORDS

现在都从这儿出。配置里的 `lex.<kind>_words` 是**追加**，`lex.<kind>_extra` 是附加正则，
`lex.<kind>_no_builtin` 可以把内置词关掉只用自己的。为什么是"追加"而不是"整份替换"：

  1. 内置表会随版本更新（新梗、新骗术），整份替换等于把这些更新永久冻结在你的旧配置里；
  2. 面板上"我加了 3 个词"比"这里有 240 个词，你自己看吧"更好懂；
  3. 敏感词默认不进 config.yaml —— 分发/截图时不会把一整屏政治词带出去。

正则编译失败不抛异常：退回内置默认，并把错误原文留给面板显示（这项标红）。
"""

from __future__ import annotations

import json
import re
import threading

# ---------------------------------------------------------------- 内置词表
# 广告/引流。**不是「看到一个词就丢」** —— 那样「优惠券」「下单」「招聘」
# 这些日常词会把正常聊天一起杀掉。这里拆成四组，判定时看组合：
#
#   AD_ACTION  拉人动作：把人往私域引（加我、扫码、进群、私聊）
#   AD_PITCH   利益承诺：给好处（日结、返利、免费领、一手货源）
#   AD_RECRUIT 招聘词：同时出现两个以上才当招聘广告（正常聊天很少连着说）
#   AD_HARD    本身就是结论，单字就够（刷单返利这种行业黑话）
#
# 规则：AD_HARD 命中 → 丢；AD_ACTION + AD_PITCH 同时命中 → 丢；
#       AD_RECRUIT 命中 ≥2 个 → 丢。否则不丢。
# 所以「这个优惠券真香」不会丢，「加我微信，日结 300」才会丢。
AD_ACTION = [
    "加我", "加微信", "加个微信", "加v", "加V", "vx", "v信", "威信",
    "扫码", "扫我", "进群", "入群", "私聊我", "私聊", "点击链接", "拉群",
    "群发", "公众号", "扣1", "扣一",
]
AD_PITCH = [
    "代购", "刷单", "返利", "日结", "兼职", "免费领", "免费", "福利", "优惠券",
    "优惠", "下单", "包邮", "货源", "低价", "店铺", "招租", "出闲置", "二手",
    "引流", "代理", "qq群", "QQ群", "名额有限", "先到先得",
]
AD_RECRUIT = ["招聘", "招人", "内推", "简历", "薪资", "岗位", "面试", "试用期"]
AD_HARD = ["刷单返利", "兼职日结"]
AD_WORDS = AD_ACTION + AD_PITCH + AD_RECRUIT + AD_HARD

# 敏感词：命中即「拦截」——不下图、不进候选、不花 token、不发任何群。
# 这张表只放「转出去会出事」的东西，不放「看着不爽」的东西：
#   · 色情交易/引流（不是擦边图，是招嫖和色情平台）
#   · 赌博平台/代理
#   · 毒品
#   · 黑产诈骗
#   · 武器/暴恐/分裂/邪教
# 刻意不收的：
#   · 「颠覆」——「颠覆认知」是日常梗，收了会把大量正常内容误杀；
#   · 「暴动」——游戏/影视解说里常见；
#   · 「大麻」——「大麻花」是吃的；
#   · 「包夜」——网吧包夜。
# 这些要么靠上下文规则（sc_safety 的组合判据），要么交给模型，不在这里硬扫。
# 敏感词分两层，和广告词同一套思路：不是「见到词就处理」，而是看它是不是结论。
#
# 第一层 红线专名 —— 政治 / 分裂 / 暴恐 / 邪教。
#   这类词本身有风险，但大量正常内容里也会出现（「共产党员」「这部纪录片讲六四」
#   「台独势力又跳了」）。所以也走组合判定：
#     只命中专名              → 隔离（留档、不发、不删图，你点一下能放行）
#     专名 + 危险动作（攻击/煽动/宣扬/传播）→ 拦（删图）
#   **永远不直接放行**：隔离是下限。红线内容没有「判错就发出去」的余地，
#   组合判定在这里只决定「删不删图」，不决定「发不发」。
# 第二层 品类词 —— 平台名、玩法名、毒品名、交易词……本质上都是「一个名词」。
#   单独出现可能是影评、科普、新闻（「冰毒出现在禁毒宣传里」「百家乐怎么玩」），
#   所以要和「交易/招揽动作」组合才拦；没有动作 → 隔离（留档、不发群、不删图）。
SENSITIVE_REDLINE = [
    # 涉政 / 分裂 / 暴恐
    "共产党", "政变", "六四", "法轮功", "法轮", "台独", "港独",
    "藏独", "疆独", "东突", "圣战", "ISIS", "反华", "颠覆政权",
    # 邪教
    "邪教", "轮子功", "全能神",
]

# ---------------------------------------------------------------- 国家与正面人物
# 第三层：国家领导人 / 官方正面形象人物 / 国家象征。
# 判定和红线一样是组合判定，但强度分两档：
#
#   · 领导人、正面人物：只出现名字 → 隔离（留档不发）；配上攻击/侮辱/煽动 → 拦。
#     为什么不直接拦：名字天天出现在新闻、纪录片、作文素材里，
#     单命中就删图等于把「袁隆平去世那天全群悼念」全删了。
#   · 国家象征（国旗/国徽/天安门/国务院…）：只出现 → 不产生动作；
#     配上攻击动作才拦。国庆期间「国旗」满屏，单命中就隔离会把群刷爆。
#
# **面板和网页不显示这张表的具体名字**：一整屏人名被截图传出去，
# 比漏判一张图更麻烦。展示时用「某国家领导人 / 某正面人物 / 某国家象征」代替，
# 真要看名单，在 config.yaml 的 sensitive 段或本文件里看。
SENSITIVE_LEADER = [
    "习近平", "习近平总书记", "总书记习近平", "习主席", "习总书记", "习大大",
    "毛泽东", "毛主席", "周恩来", "周总理", "刘少奇", "朱德", "朱总司令",
    "邓小平", "邓公", "陈云",
    "江泽民", "胡锦涛", "温家宝", "温总理", "朱镕基", "李克强", "李总理",
    "李鹏", "华国锋", "叶剑英", "彭德怀", "刘伯承", "贺龙", "陈毅",
    "罗荣桓", "徐向前", "聂荣臻", "习仲勋",
    # 2026-12-28 第 5 条：名字后两字/常见简称也要算（形近音近由 variant_match 兜底）
    "泽东", "近平", "锦涛", "家宝", "克强", "泽民", "小平", "镕基", "少奇",
    "恩来", "德怀", "剑英", "国锋", "仲勋",
]
SENSITIVE_FIGURE = [
    # 官方树立的正面典型 / 功勋人物 / 烈士
    "袁隆平", "焦裕禄", "钱学森", "雷锋", "王进喜", "邓稼先", "钱三强",
    "屠呦呦", "钟南山", "张桂梅", "黄大年", "南仁东", "杨利伟", "王亚平",
    "聂海胜", "于敏", "孙家栋", "程开甲", "张富清", "黄文秀", "王继才",
    "杜富国", "陈祥榕", "祁发宝", "王焯冉", "肖思远", "毛岸英", "邱少云",
    "黄继光", "董存瑞", "刘胡兰", "孔繁森", "牛玉儒", "任长霞", "杨善洲",
    "邹碧华", "钟扬", "王顺友", "罗阳", "李保国", "张思德", "白求恩",
    "时传祥", "孟泰", "赵一曼", "杨靖宇", "张自忠", "戴安澜", "左权",
]
SENSITIVE_SYMBOL = [
    "国旗", "国徽", "国歌", "天安门", "人民英雄纪念碑", "中南海",
    "人民大会堂", "国务院", "党中央", "中央军委", "人民代表大会",
    "全国政协", "解放军", "八一军旗", "国庆阅兵", "领土完整", "国家主权",
    "一个中国", "九二共识",
    # 国家历史记忆：否认/美化这类事是硬红线，但「抗战胜利纪念」这类正常内容也多，
    # 所以放在这一层：单命中不处理，配「假的/否认/洗白/编造」才拦。
    "南京大屠杀", "抗日战争", "九一八事变", "七七事变", "抗美援朝",
]
# 展示用的替身：具体名字只在判定内部用，落库/日志/面板一律用这三个词。
FIGURE_MASK = {
    "leader": "某国家领导人",
    "figure": "某正面人物",
    "symbol": "某国家象征",
}
# 红线表里混着人名（习近平），判完也要打码，否则「不显示人名」只做了一半。
_PERSON_IN_REDLINE = set(SENSITIVE_LEADER)

# 红线专名的「危险动作」：和专名同时出现才升级成拦。
# 分四组——攻击侮辱 / 煽动号召 / 宣扬招募 / 传播扩散。
# 单独出现任何一条都只是普通词（「下载」「真相」满群都是），
# 必须和上面的专名同框才算数。
REDLINE_ACTION = {
    "attack": [
        "傻逼", "傻B", "畜生", "恶魔", "独裁", "暴君", "暴政", "昏君", "小丑",
        "卖国", "汉奸", "走狗", "傀儡", "恶棍", "去死", "滚下台", "不得好死",
        "遗臭万年", "千古罪人", "刽子手", "屠夫", "仇恨", "血债",
        # 对领导人/正面人物/国家象征的常见攻击方式（配专名才生效，
        # 单独的「侮辱」「抹黑」满群都是，不算数）
        "侮辱", "辱骂", "污蔑", "抹黑", "诋毁", "亵渎", "践踏", "焚烧",
        "撕毁", "涂污", "嘲讽", "恶搞", "戏谑", "不敬", "滚蛋", "下台",
        # 造谣/翻案类：配人名、国家象征、历史事件才生效
        "骗子", "假的", "伪造", "编造", "虚构", "抹杀", "歪曲", "否认", "洗白",
    ],
    "incite": [
        "打倒", "推翻", "颠覆", "起义", "暴动", "革命", "上街", "游行", "示威",
        "抗议", "罢工", "罢课", "造反", "夺权", "兵变", "刺杀", "暗杀",
        "炸毁", "炸掉", "袭击", "血洗", "屠杀", "清洗", "武斗", "武装",
        "组织起来", "联合起来", "联名", "请愿", "退党", "退团", "脱党",
    ],
    "recruit": [
        "加入我们", "信徒", "修炼", "弘法", "传教", "传福音", "招募", "捐款",
        "供奉", "末日", "得救", "救赎", "洗礼", "入教", "皈依", "护法",
        "转法轮", "九评", "三退", "神迹",
    ],
    "spread": [
        "翻墙", "vpn", "v p n", "境外", "禁片", "禁书", "内部文件", "机密",
        "爆料", "揭秘", "内幕", "资源", "下载", "网盘", "种子", "磁力",
        "群文件", "打包", "合集", "无删减",
    ],
}
REDLINE_ACTIONS = [w for grp in REDLINE_ACTION.values() for w in grp]
# 动作组的展示名（面板上分四行列出，用户才知道「配什么才算」）。
REDLINE_ACTION_LABEL = {
    "attack": "攻击侮辱",
    "incite": "煽动号召",
    "recruit": "宣扬招募",
    "spread": "传播扩散",
}
SENSITIVE_COMMODITY = [
    # 色情：平台名 / 交易说法（名字本身就是「去哪看」，但仍然要配交易动作才删图）
    "色情直播", "裸体直播", "招嫖", "卖淫", "嫖娼", "福利姬", "成人视频",
    "麻豆传媒", "探花视频",
    "约炮", "一夜情", "裸聊", "楼凤", "外围女", "黄片",
    # 赌博：平台说法 + 玩法名
    "博彩代理", "棋牌代理", "洗码", "百家乐", "时时彩", "六合彩", "赌球",
    "网络赌博", "网赌",
    # 毒品：单个名词（科普/新闻里常见）
    "冰毒", "海洛因", "摇头丸", "K粉", "麻古", "芬太尼", "笑气", "上头电子烟",
    # 黑产 / 诈骗
    "刷单返利", "杀猪盘", "接码平台", "卡商", "博彩引流", "洗钱",
    # 武器
    "枪支交易", "自制炸药", "买枪", "卖枪", "雷管",
]

# 对外的「敏感词总表」：只放可以展示的词。领导人和正面人物的名字**故意不进来**——
# 这张表会被面板在「在本机查看」时下发，截图传出去就是一份现成的人名清单。
SENSITIVE_WORDS = SENSITIVE_REDLINE + SENSITIVE_SYMBOL + SENSITIVE_COMMODITY

# 「交易 / 招揽动作」信号：只有和上面的品类词同时出现，才说明这是在卖/在拉人，
# 而不是在讨论。单个信号词（「价格」「服务」「群」）在闲聊里太常见，
# 所以永远不单独成立 —— 这是这套组合判定不误伤的前提。
SENSITIVE_DEAL = (
    "多少钱", "价格", "报价", "包夜", "上门", "全套", "服务", "资源", "下载",
    "链接", "网址", "二维码", "扫码", "加我", "加微信", "私聊", "联系", "代理",
    "一手", "货源", "有货", "现货", "出货", "接单", "批发", "零售", "出售",
    "供应", "免费看", "在线看", "长期", "大量", "外挂", "接码",
)
# 报道/讨论语境的信号词：用于给「隔离」写更准的理由（不影响拦不拦）。
TALK_HINTS = (
    "新闻", "报道", "记者", "历史", "电影", "电视剧", "纪录片", "小说", "游戏",
    "科普", "原理", "案例", "事件", "讨论", "观点", "讲的是", "剧情",
    "演员", "导演", "书里", "文章", "采访", "资料", "宣传", "禁毒", "反诈",
)
# 兼容旧名：以前把「话题词」单列成一张软表，现在由 COMMODITY + 组合判定接管。
SENSITIVE_SOFT = set(SENSITIVE_COMMODITY)
BEAUTY_WORDS = [
    "自拍", "写真", "图集", "图包", "壁纸", "无水印", "coser", "cosplay", "美图",
    "颜值", "套图", "福利图", "网红", "小姐姐", "美女", "私房", "泳装", "制服",
]
FUN_WORDS = [
    "笑死", "哈哈哈哈", "绷不住", "离谱", "抽象", "社死", "神评", "反转", "翻车",
    "整活", "炸裂", "逆天", "草", "牛马", "笑不活了", "什么鬼", "没想到", "结果",
    "居然", "竟然", "尴尬", "破防", "笑疯", "乐", "尬", "神还原", "麻了",
]
STORY_WORDS = [
    "结果", "然后", "后来", "最后", "没想到", "居然", "竟然", "当场", "瞬间",
    "一开口", "醒来", "回头", "第二天", "紧接着", "与此同时",
]
ABSTRACT_WORDS = [
    "拉屎", "放屁", "厕所", "马桶", "裸", "光着", "脱裤", "摔倒", "翻车", "社死",
    "尴尬", "相亲", "房东", "前任", "老板", "领导", "老师", "警察", "医院", "澡堂",
    "外卖", "快递", "考场", "婴儿", "娃", "猫", "狗", "醉酒", "打呼", "梦话", "监控",
]
FRESH_WORDS = [
    "刚刚", "今天", "昨天", "突发", "最新", "新出", "刚出", "现场", "第一时间",
    "更新", "发布", "首次", "刚刚发生", "刚刷到",
]
INFO_WORDS = [
    "原理", "教程", "科普", "步骤", "方法", "区别", "为什么", "数据", "研究", "公式",
    "参数", "配置", "实测", "对比", "结构", "机制", "历史", "来源", "定义", "结论",
]

# 性别对立：这类内容本身有流量，搬过去只会把两个群一起点着。
# 分三层判，不靠单个词：
#   强信号（贬称/宣战）命中一个就够；
#   议题词 + 攻击词 同时出现，算挑起；
#   只有议题词（正常讨论彩礼、产假、冠姓权）不拦 —— 那是社会新闻。
PITCH_STRONG = [
    "打拳", "拳师", "女拳", "男拳", "田园女权", "性别对立", "男女对立",
    "男女对喷", "男女互撕", "挑起对立", "拉踩性别", "普信男", "国男", "龟男",
    "捞女", "扶弟魔", "妈宝男", "婚驴", "生育机器", "彩礼婊",
]
PITCH_THEME = [
    "彩礼", "嫁妆", "三妻四妾", "五金六礼", "三通四达", "冠姓权", "生育",
    "生孩子", "产假", "婚后", "相亲", "AA制", "上门女婿", "女方", "男方",
    "男人", "女人", "男的", "女的", "婆婆", "丈母娘", "婚房", "工资上交",
]
PITCH_TOXIC = [
    "都一个样", "都这样", "果然", "活该", "配不上", "凭什么", "算计", "占便宜",
    "白嫖", "吸血", "蹬鼻子上脸", "不要脸", "就该", "欠", "图钱", "图房",
    "白日做梦", "想得美", "也配", "凭什么要",
]

# kind -> (中文名, 内置词表, 说明)
GROUPS = {
    "ad": ("广告词", AD_WORDS,
           "拉人动作 + 给好处同时出现才丢；单说「优惠券」「下单」不会误伤。"),
    "sensitive": ("敏感词", SENSITIVE_WORDS,
                  "三层组合判定：红线专名/黑产黑话出现即拦；品类词要配交易动作才拦，"
                  "只有词则隔离留档。这张表不开放编辑，也不写进 config.yaml。"),
    "beauty": ("美图词", BEAUTY_WORDS,
               "网红/coser/写真类。图里既没字也没梗才丢；带剧情的擦边图放行。"),
    "fun": ("笑点词", FUN_WORDS,
            "梗词表。这类词出现得越多，分数越高。"),
    "story": ("叙事词", STORY_WORDS,
              "有起承转合才叫段子，纯感叹只是情绪。"),
    "abstract": ("抽象词", ABSTRACT_WORDS,
                 "反差感的来源：把日常场景塞进尴尬处境，是搬屎业务最强的信号。"),
    "fresh": ("新鲜度词", FRESH_WORDS,
              "时间/现场类词，直接加新鲜度分。"),
    "info": ("信息量词", INFO_WORDS,
             "看完能多知道一点东西的词，直接加信息增量分。"),
    "pitch": ("性别对立强信号", PITCH_STRONG,
              "命中一个就封顶 3 分。这类内容再好笑也不搬——搬过去不是整活，是让两个群对骂。"),
}

# 面板上每张表要说清楚的三件事：命中后会发生什么、为什么要有它、什么情况该改。
# GROUPS 第三项太短，用户看完还是不知道「这词到底影响哪个分」——于是把
# 打分公式里的真实权重抄在这里（改公式时记得回来同步）。
LEX_DOC = {
    "ad": {
        "happen": "命中任意一个 → 整条直接丢弃，连图都不下载，一分钱不花。",
        "why": "「加微信」「扫码进群」「兼职日结」搬过去没有乐子、只有风险，"
               "而且它们最爱出现在九图连发的最后一张。先在本地掐掉，省钱也省心。",
        "example": "「加微信领福利，日结 300」「扫码进群看更多」",
        "tune": "正常的段子里带到了「优惠券」「兼职」这类词，把那个词删掉就行；"
                "发现新骗术（比如某种新话术）就加进来。",
    },
    "beauty": {
        "happen": "图里没字、也没有笑点词时 → 丢弃；带剧情 / 带梗的擦边图照常放行。",
        "why": "挡的是「纯网红图、coser 套图、九宫格自拍」这种没内容的刷屏；"
               "如果图里在讲事、或者配文有梗，它就不是纯美图，不该被挡。",
        "example": "「小姐姐写真九宫格」+ 图里没有任何字 → 丢；"
                   "「coser 这套衣服笑死我了」→ 有笑点词，放行。",
        "tune": "如果你就想要某类美图，把对应的词（比如「泳装」）删掉即可。",
    },
    "fun": {
        "happen": "每命中一个新词，「令人愉悦」维度 +1.45 分，最多 +4.2；"
                  "广告词会反过来 -2.5。",
        "why": "这一维决定「好不好笑」。模型看不到群友的语气，只能靠这些词判断"
               "「这段是不是在整活」。词越丰富，判得越准。",
        "example": "「笑死」「绷不住」「离谱」「逆天」「翻车」",
        "tune": "你们群有自己的黑话/梗，模型不认识 → 加进来，这一维立刻能感知到。",
    },
    "story": {
        "happen": "每命中一个词，「令人愉悦」+0.85 分，最多 +2.0。",
        "why": "有起承转合才叫段子。光喊一句「笑死」只是情绪，讲完一个反转才是内容。"
               "这些词就是「事情在往前走」的路标。",
        "example": "「结果」「然后」「没想到」「当场」「第二天」",
        "tune": "基本不用改。想让「反转类」更容易过线，可以把「然而」「谁知」加进来。",
    },
    "abstract": {
        "happen": "每命中一个词，「令人愉悦」+0.9 分，最多 +2.2。",
        "why": "抽象（反差感）是搬屎最强信号：把日常场景塞进一个不该出现的处境里。"
               "「马桶」「相亲」「房东」「社死」这些词单独看很普通，凑在一起就好笑。",
        "example": "「相亲对象在我家马桶上睡着了」",
        "tune": "你们群常出现的场景（比如「宿舍」「军训」「食堂」）可以加进来。",
    },
    "fresh": {
        "happen": "每命中一个词，「新鲜度」+0.75 分，最多 +2.2；"
                  "另外「刚刚」「今天」这类词本身也算时间信号。",
        "why": "别人还没刷到过的东西才值钱。旧梗、复读、流传图要压分——"
               "这一维就是用来区分「刚发生」和「三天前就传遍了」。",
        "example": "「刚刚」「今天」「突发」「现场」",
        "tune": "基本不用改。想更看重新鲜事，可以多加「刚刚」「突发」。",
    },
    "info": {
        "happen": "每命中一个词，「信息增量」+0.85 分，最多 +2.6。",
        "why": "看完能多知道一点东西的内容，比纯情绪更容易被转发。"
               "有原理、有数据、有对比的，模型也是靠这些词认出来的。",
        "example": "「原理」「教程」「实测」「对比」「为什么」",
        "tune": "你们群偏技术/偏生活，可以把常出现的词补进来（比如「教程」→「踩坑」）。",
    },
    "pitch": {
        "happen": "命中任意一个 → 先交本地 VLM 复核语境（开着「本地 VLM复核」总开关时）："
                  "判「转述新闻/两边都摆/玩梗反讽/正常讨论」不封顶；确认在挑起对立才封顶 3 分"
                  "（够不着投放线，等于不搬）。本地 VLM 不在时退回纯词表封顶。",
        "why": "这类内容往往很好笑，但搬到群里就是让两边对骂。"
               "所以不看分数，看到话术就先复核是不是真的在挑对立——它是唯一一张「一票否决」式的加分表。",
        "example": "「打拳」「龟男」「捞女」「普信男」",
        "tune": "不建议删。真要放宽，先删最边缘的词，观察一周再决定。",
    },
}
KINDS = tuple(GROUPS)

_LOCK = threading.Lock()
_RE_CACHE: dict = {}


def _sig(words: list, extra: str, use_builtin: bool) -> str:
    return json.dumps([use_builtin, words, extra], ensure_ascii=False, sort_keys=True)


def defaults(kind: str) -> list:
    return list(GROUPS.get(kind, ("", [], ""))[1])


def label(kind: str) -> str:
    return GROUPS.get(kind, (kind, [], ""))[0]


def words(kind: str, cfg: dict | None = None) -> list:
    """内置（可关、可逐词停用）+ 配置追加，去重保序。任何异常都退回内置，绝不让搬运停摆。

    敏感词是例外：只认内置表，不接受配置追加/停用，也不允许关掉内置。
    原因不是技术限制，是分发安全——配置里带一整屏敏感词，截图/分享就是事故；
    而关掉内置等于把安全闸门拆了。
    """
    builtin = defaults(kind)
    if kind == "sensitive":
        return [str(w).strip() for w in builtin if str(w).strip()]
    lex = (cfg or {}).get("lex") or {}
    drop = _norm_list(lex.get(f"{kind}_drop"))
    if lex.get(f"{kind}_no_builtin"):
        builtin = []
    extra = _norm_list(lex.get(f"{kind}_words"))
    out, seen = [], set()
    for w in list(builtin) + list(extra):
        w = str(w).strip()
        if not w or w in seen or w in drop:
            continue
        seen.add(w)
        out.append(w)
    return out


def _norm_list(v) -> set:
    """配置里的词表可能是一行字符串、也可能有 None，统一成去空白的集合。"""
    if isinstance(v, str):
        v = re.split(r"[,，、\n]+", v)
    if not isinstance(v, (list, tuple, set)):
        return set()
    return {str(x).strip() for x in v if str(x).strip()}


def parts(kind: str, cfg: dict | None = None) -> dict:
    """把一张表拆成面板要的三堆：内置在用 / 自己加的 / 被停用的。

    面板靠这个渲染「点开看全部词 + 逐词删改」，不再只给前 12 个样例。
    """
    builtin = [str(w).strip() for w in defaults(kind)]
    lex = (cfg or {}).get("lex") or {}
    drop = _norm_list(lex.get(f"{kind}_drop")) if kind != "sensitive" else set()
    custom = [str(w).strip() for w in _norm_list(lex.get(f"{kind}_words"))] if kind != "sensitive" else []
    no_builtin = bool(lex.get(f"{kind}_no_builtin")) if kind != "sensitive" else False
    if no_builtin:
        builtin = []
    return {
        "builtin": [w for w in builtin if w not in drop],
        "custom": [w for w in custom if w],
        "dropped": sorted(drop),
        "no_builtin": no_builtin,
    }


def pattern(kind: str, cfg: dict | None = None) -> tuple:
    """返回 (编译好的正则 或 None, (words_sig, extra))。第二项给缓存用。"""
    lex = (cfg or {}).get("lex") or {}
    if kind == "sensitive":
        # 敏感词不接受配置里的正则/追加词：用户能加的只有「更多敏感词」，那没有必要，
        # 反而会把分发出去的 config.yaml 变成一份敏感词清单。
        extra = ""
        ws = words(kind, cfg)
        key = _sig(ws, "", True)
    else:
        extra = str(lex.get(f"{kind}_extra") or "").strip()
        ws = words(kind, cfg)
        key = _sig(ws, extra, bool(lex.get(f"{kind}_no_builtin")))
    with _LOCK:
        hit = _RE_CACHE.get((kind, key))
    if hit is not None:
        return hit
    parts = [re.escape(w) for w in ws]
    if extra:
        parts.append(f"(?:{extra})")
    rx = None
    error = ""
    if parts:
        try:
            rx = re.compile("|".join(parts), re.IGNORECASE)
        except re.error as exc:
            error = f"{exc}"
    res = (rx, error)
    with _LOCK:
        _RE_CACHE[(kind, key)] = res
    return res


def regex(kind: str, cfg: dict | None = None):
    """编译好的正则；配置里有坏正则时退回只用内置词（并保留错误供面板显示）。"""
    rx, error = pattern(kind, cfg)
    if rx is not None or not error:
        return rx
    try:
        builtin = defaults(kind)
        return re.compile("|".join(re.escape(w) for w in builtin), re.IGNORECASE) if builtin else None
    except re.error:
        return None


def hits(kind: str, text: str, cfg: dict | None = None) -> list:
    """命中的词（去重，按出现顺序）。正则和词表两种来源都算。"""
    if not text:
        return []
    rx = regex(kind, cfg)
    if rx is None:
        return []
    out, seen = [], set()
    for m in rx.finditer(text):
        s = m.group(0)
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def has(kind: str, text: str, cfg: dict | None = None) -> bool:
    rx = regex(kind, cfg)
    return bool(rx and text and rx.search(text))


# 联系方式形态：`微信：abc12345` / `vx-abcd1234`。这本身就是「拉人动作」，
# 不用等「加我」两个字。但单写「微信」不算（谁都可能提）。
_CONTACT_RX = re.compile(
    r"(?:微信|weixin|vx|v信|qq|企鹅)\s*(?:号|群)?\s*[:：\-—]?\s*[A-Za-z0-9_\-]{5,}",
    re.IGNORECASE)


# ---------------------------------------------------------------- 资源包信号
# 为什么单独一类：多张真人图 + 磁力/网盘/番号，基本就是「资源包」，
# 自动搬出去风险大（内容不可控、可能是整部片子），让人在审核群里看一眼更稳。
# 这里只负责「像不像资源包」，转不转审核群由调用方决定。
PACK_STRONG = (
    "magnet:", "magnet：", "ed2k://", "thunder://", "迅雷链接",
    "pan.baidu.com", "百度网盘", "夸克网盘", "阿里云盘", "提取码", "解压码",
    "解压密码", "资源合集", "合集打包", "无修", "无修正",
)
PACK_WEAK = ("资源", "下载", "番号", "无码", "有码", "破解", "全彩")
# 番号：SSIS-001 / FC2-1234567 这种。两三个字母 + 3~5 位数字。
# 会误中 COVID-19、B-52 这种，所以下面排除掉常见非番号写法。
AV_CODE = re.compile(r"\b[A-Za-z]{2,6}-\d{3,5}\b")
AV_CODE_SKIP = {"COVID-19", "B-52", "F-16", "F-22", "F-35", "SU-27", "SU-35",
                "T-72", "T-90", "M-16", "AK-47", "WIN-10", "USB-3"}


def pack_hit(text: str) -> dict:
    """像不像「资源包」：磁力 / 网盘 / 提取码 / 番号。

    返回 {hit, hits}。命中不产生动作，只用来决定「这条要不要转审核群」。
    """
    t = str(text or "")
    low = t.lower()
    hits = [w for w in PACK_STRONG if w.lower() in low]
    weak = [w for w in PACK_WEAK if w in t]
    for m in AV_CODE.finditer(t):
        code = m.group(0).upper()
        if code not in AV_CODE_SKIP:
            hits.append(m.group(0))
            break
    if not hits and weak and ("http" in low or "www." in low):
        hits = weak[:3]
    return {"hit": bool(hits), "hits": list(dict.fromkeys(hits))[:4]}


def ad_hit(text: str, cfg: dict | None = None) -> dict:
    """广告判定。**不是「命中任一词就算」** —— 那样「优惠券」「下单」「招聘」
    这些日常词会把正常聊天一起丢掉。

    规则（按顺序）：
      1. 命中 AD_HARD（行业黑话，本身就是结论）      → 丢
      2. AD_ACTION（加我/扫码/进群）+ AD_PITCH（日结/返利/货源）同时出现 → 丢
      3. AD_RECRUIT 命中 ≥2 个                        → 丢
      4. 其余                                          → 不丢

    第 2 条是关键：「加微信」单独出现不算（谁都可能说「加我微信发你」），
    必须同时给好处才算广告。
    """
    t = str(text or "")
    out = {"hit": False, "why": "", "words": []}
    if not t:
        return out
    ws = [w for w in words("ad", cfg) if w]
    live = set(ws)
    builtin = set(AD_WORDS)

    hard = [w for w in AD_HARD if w in live and w in t]
    if hard:
        out.update(hit=True, why=f"广告黑话「{hard[0]}」", words=hard)
        return out

    act = [w for w in AD_ACTION if w in live and w in t]
    pitch = [w for w in AD_PITCH if w in live and w in t]
    # 用户自己加的词归到「利益承诺」这一组：必须和拉人动作一起出现才算。
    # 不然加一个「福利」就能把整群聊天丢掉——这是最容易出的事故。
    pitch += [w for w in ws if w not in builtin and w in t and w not in pitch]
    contact = _CONTACT_RX.search(t)
    if pitch and (act or contact):
        why = (f"拉人「{act[0]}」+ 给好处「{pitch[0]}」" if act
               else f"留了联系方式 + 给好处「{pitch[0]}」")
        out.update(hit=True, why=why,
                   words=(act[:2] or [contact.group(0)[:12]]) + pitch[:2])
        return out

    rec = [w for w in AD_RECRUIT if w in live and w in t]
    if len(rec) >= 2:
        out.update(hit=True, why=f"招聘话术「{'、'.join(rec[:2])}」", words=rec[:3])
        return out
    return out


# ---------------------------------------------------------------- 拉人头 / 活动助力（2026-12-20 第 9 条）
# 网易云「邀请你为TA助力解锁十周年音乐故事」这类消息：
#   · 不是广告词表里的「加我/扫码/福利」，ad_hit 抓不到；
#   · 链接挂在常见白名单域名（y.music.163.com）下，链接审查直接豁免；
#   · 本地裁判（Qwen3B）给了 6 分「见闻」→ 本地定稿 → 已投放。
# 这类「邀请助力 / 砍一刀 / 投票集赞 / 邀请码 / 拼团助力」本质是拉人头营销，
# 不管挂在多正规的域名下都不能进搬史。
#
# 判定不靠单个词（「助力」「邀请」日常也常见，如「为梦想助力」「邀请你参加婚礼」），
# 而是三种强信号任一命中：
#   ① 活动话术：「邀请你…助力 / 帮我助力 / 砍一刀 / 邀请码 / 投票助力…」
#   ② URL 带邀请参数：?inviteCode= / &inviterUserId= / invitePurpose= / assist= / bargain= …
#   ③ 助力动作 + 利益结果：「助力…解锁/领红包/免费领/得现金」
BOOST_STRONG = (
    "砍一刀", "帮我砍", "帮我助力", "为我助力", "助我助力", "助力一下", "助力获取",
    "助力领取", "助力免费", "助力链接", "助力码", "邀请码", "填我的码", "帮忙助力",
    "帮忙砍", "帮忙投票", "投我一票", "帮我投票", "投票助力", "集赞", "求赞",
    "助力解锁", "邀请有礼", "邀新有礼", "拉新有礼",
)
BOOST_STRONG_RE = re.compile(
    r"邀请你.{0,10}(?:助力|砍价|拼单|投票|集赞|组队领|领红包|领现金|领福利|免费领"
    r"|解锁.{0,6}(?:领|福利|礼|会员|故事|音乐))"
    r"|(?:帮我|为我|助我|替我给?|给\s?[Tt][Aa]|给\s?[他她]|为\s?[Tt][Aa]).{0,4}助力"
    r"|(?:助力|砍价|投票|集赞|拼单).{0,6}(?:免费领|领现金|领红包|得现金|解锁|领取|免费拿)"
)
# URL 查询串/路径里的邀请、助力参数（只认强特征，普通 ?id= 不算）
BOOST_LINK_RE = re.compile(
    r"(?:[?&#](?:invite|inviter|invitecode|inviteruserid|invitepurpose|inviteuserid|"
    r"invitecode|invite_code|assist|bargain|referral|refcode|sharecode|share_token|"
    r"sharetoken|teamcode|groupcode|promo|invit_)[a-z0-9_]*=)"
    r"|(?:/(?:invite|assist|bargain|yaoqing)(?:[/?#]|$))",
    re.I,
)


def boost_hit(text: str) -> dict:
    """拉人头 / 活动助力判定（纯本地 0 token）。命中即丢，不进判分、不投任何群。"""
    t = str(text or "")
    out = {"hit": False, "why": "", "words": []}
    if not t:
        return out
    for w in BOOST_STRONG:
        if w in t:
            out.update(hit=True, why=f"拉人头话术「{w}」", words=[w])
            return out
    m = BOOST_STRONG_RE.search(t)
    if m:
        out.update(hit=True, why=f"活动助力话术「{m.group(0)[:18]}」", words=[m.group(0)[:18]])
        return out
    m = BOOST_LINK_RE.search(t)
    if m:
        out.update(hit=True, why=f"链接带邀请/助力参数「{m.group(0)[:18]}」",
                   words=[m.group(0)[:18]])
        return out
    return out


def boost_link_hit(url: str) -> dict:
    """单条 URL 是否带邀请/助力参数（链接审查用：白名单域名也要拦这类链接）。"""
    u = str(url or "")
    m = BOOST_LINK_RE.search(u) if u else None
    if not m:
        return {"hit": False, "why": "", "param": ""}
    return {"hit": True, "param": m.group(0)[:24], "why": f"链接带邀请/助力参数「{m.group(0)[:18]}」"}


def sensitive_groups() -> list:
    """面板展示用：敏感词按判定层分组，每组说明「为什么这层不需要凑条件」。

    顺序就是判定顺序，和 /api/lex 一起下发（只有用户点「在本机查看」才发）。
    """
    return [
        {"id": "redline", "label": "红线专名", "tag": "配危险动作才拦",
         "note": "分裂、暴恐、邪教这类表述。这些词在正常内容里也会出现（「共产党员」"
                 "「纪录片讲六四」），所以也做组合判定：只命中专名 → 隔离（留档不发、"
                 "不删图）；配上攻击/煽动/宣扬/传播动作 → 拦。"
                 "这一层永远不直接放行，隔离是下限。",
         "words": list(SENSITIVE_REDLINE),
         "actions": [{"id": k, "label": REDLINE_ACTION_LABEL.get(k, k),
                      "words": list(v)} for k, v in REDLINE_ACTION.items()]},
        # 下面两层**只给条数，不给具体名字**。这不是「藏起来不让你看」——
        # 页面上摊开一整屏人名，随便一张截图就是一份名单；要看名单，
        # 打开 config.yaml 或 sc_lex.py，那里是全的。
        {"id": "leader", "label": "国家领导人", "tag": "单命中就隔离", "masked": True,
         "count": len(SENSITIVE_LEADER),
         "note": "在任和历届领导人的名字。只出现名字 → 隔离（留档不发）；"
                 "配上攻击/侮辱/煽动/传播动作 → 拦。名字天天出现在新闻和作文素材里，"
                 "单命中就删图会把「悼念」「纪念」这类正常内容一起删掉，所以下限是隔离。",
         "words": []},
        {"id": "figure", "label": "官方正面人物", "tag": "单命中就隔离", "masked": True,
         "count": len(SENSITIVE_FIGURE),
         "note": "袁隆平、焦裕禄、钱学森这类有官方定评的正面人物和烈士。规则同上："
                 "只出现名字 → 隔离；配上攻击/侮辱/调侃/传播动作 → 拦。"
                 "具体名单不在页面显示，避免页面本身变成名单。",
         "words": []},
        {"id": "symbol", "label": "国家象征与机构", "tag": "配危险动作才拦", "masked": True,
         "count": len(SENSITIVE_SYMBOL),
         "note": "国旗、国徽、国歌、天安门、国务院、解放军这类。单命中**不处理**"
                 "（国庆期间「国旗」满屏，单命中就隔离会把群刷爆），"
                 "配上攻击/侮辱/煽动动作才拦。具体名单不在页面显示。",
         "words": []},
        {"id": "commodity", "label": "品类词", "tag": "配动作才拦",
         "note": "平台名、玩法名、毒品名、黑产说法，本质都是「一个名词」"
                 "（麻豆传媒、百家乐、冰毒、刷单返利、约炮）。单独出现可能是影评、"
                 "科普、禁毒宣传；配上「加我 / 多少钱 / 货源 / 二维码」这类交易动作才拦，"
                 "只有词 → 进隔离区，留档不发、不删图。",
         "words": list(SENSITIVE_COMMODITY)},
    ]


def sensitive_deal_words() -> list:
    """面板展示用：哪些动作词会让「品类词」升级成「拦」。"""
    return list(SENSITIVE_DEAL)


def _lone_actions(text: str, table, got) -> list:
    """动作词必须独立于命中的敏感词才算数。

    「博彩代理」里自带「代理」、「颠覆政权」里自带「颠覆」——
    这类重叠不算「配了动作」，否则一个自带动词的词会把条件自动满足。
    反向不排除：动作词里含敏感词（「转法轮」含「法轮」）照常算。
    """
    return [w for w in table if w in text and not any(w in g for g in got)]


def sensitive_level(hits) -> tuple:
    """把命中的敏感词分成 (硬, 需留档)。

    现在两层都走组合判定，所以「硬」恒为空；保留这个函数是为了兼容旧调用方。
    """

    hard, soft = [], []
    for w in hits or []:
        (soft if str(w) in SENSITIVE_SOFT else hard).append(str(w))
    return hard, soft


def sensitive_hit(text: str) -> dict:
    """敏感词判定。**和广告词一样是组合判定**，不是「见到词就删图」。

    返回 {"hit": bool, "level": "blocked"|"quarantined"|"", "why": str,
          "words": [...], "deal": [...], "layer": "redline"|"commodity"}

    level:
      blocked     → 拦（删图、不留候选）
      quarantined → 隔离（留档、不发任何群、不花 token、你点一下能放行）
      ""          → 没命中

    两层：
      红线专名 → 配「危险动作」= blocked；只有专名 = quarantined
      品类词   → 配「交易动作」= blocked；只有词   = quarantined
    """
    t = str(text or "")
    out = {"hit": False, "level": "", "why": "", "words": [],
           "raw_words": [], "deal": [], "layer": ""}
    if not t:
        return out

    # ① 红线专名（分裂/暴恐/邪教 + 少量人名）
    got = [w for w in SENSITIVE_REDLINE if w in t]
    if got:
        # 红线也走组合：专名 + 危险动作 → 拦；只命中专名 → 隔离。
        # 下限是隔离，永远不直接放行——政治类没有「判错就发出去」的余地。
        acts = _lone_actions(t, REDLINE_ACTIONS, got)
        shown = _mask_redline(got)
        if acts:
            out.update(hit=True, level="blocked", layer="redline", words=shown,
                       raw_words=got, deal=acts,
                       why="红线表述「%s」+ 危险动作「%s」" % (shown[0], acts[0]))
        else:
            out.update(hit=True, level="quarantined", layer="redline", words=shown,
                       raw_words=got,
                       why="只提到「%s」，没有攻击/煽动/宣扬/传播动作" % shown[0])
        return out

    # ② 国家领导人 / 官方正面人物：单命中就隔离（下限），配危险动作才拦。
    for layer, table in (("leader", SENSITIVE_LEADER),
                         ("figure", SENSITIVE_FIGURE)):
        got = [w for w in table if w in t]
        if not got:
            continue
        acts = _lone_actions(t, REDLINE_ACTIONS, got)
        mask = FIGURE_MASK[layer]
        if acts:
            out.update(hit=True, level="blocked", layer=layer, words=[mask],
                       raw_words=got, deal=acts,
                       why="%s + 危险动作「%s」" % (mask, acts[0]))
        else:
            out.update(hit=True, level="quarantined", layer=layer, words=[mask],
                       raw_words=got,
                       why="只提到%s，没有攻击/侮辱/煽动动作" % mask)
        return out

    # ③ 国家象征 / 国家机构：单命中**不产生动作**（国庆期间「国旗」满屏，
    #    单命中就隔离会把群刷爆），配上攻击动作才拦。不 return，
    #    继续看后面的品类词——别因为一句「国旗」把同一条里的招嫖漏掉。
    got = [w for w in SENSITIVE_SYMBOL if w in t]
    if got:
        acts = _lone_actions(t, REDLINE_ACTIONS, got)
        if acts:
            out.update(hit=True, level="blocked", layer="symbol",
                       words=[FIGURE_MASK["symbol"]], raw_words=got, deal=acts,
                       why="%s + 危险动作「%s」" % (FIGURE_MASK["symbol"], acts[0]))
            return out

    # ④ 品类词：配交易动作 → 拦；只有词 → 隔离
    got = [w for w in SENSITIVE_COMMODITY if w in t]
    if not got:
        return out
    deal = _lone_actions(t, SENSITIVE_DEAL, got)
    if deal:
        out.update(hit=True, level="blocked", layer="commodity", words=got,
                   raw_words=got, deal=deal,
                   why="品类「%s」+ 交易动作「%s」" % (got[0], deal[0]))
        return out
    out.update(hit=True, level="quarantined", layer="commodity", words=got,
               raw_words=got,
               why="只提到「%s」，没有交易动作" % got[0])
    return out


def _mask_redline(words) -> list:
    """红线表里混着人名（习近平）——展示时剔掉，只留「共产党」这类非人名。

    全是被打码的人名时，返回一个替身，免得 words 为空让调用方以为没命中。
    """
    keep = [w for w in words if w not in _PERSON_IN_REDLINE]
    return keep or [FIGURE_MASK["leader"]]


def looks_like_talk(text: str) -> bool:
    """像不像在报道/讨论（而不是在传播）。

    「电影」「新闻」这种词单独一个谁都可能提，所以要求 ≥2 个不同信号。
    现在只用于给隔离理由加一句说明，不影响拦不拦。
    """
    blob = str(text or "")
    if not blob:
        return False
    return sum(1 for w in TALK_HINTS if w in blob) >= 2


def pitch(text: str, cfg: dict | None = None) -> dict:
    """判「有没有在挑性别对立」。纯本地、0 token，返回 {level, hits, why}。

    level 0 = 不拦（正常讨论婚育、社会新闻）
    level 1 = 议题密集/带嘲讽 → 调用方封顶 4.5 分（够不着及格线）
    level 2 = 贬称/宣战话术，或议题+攻击词 → 封顶 3 分

    为什么不交给模型：模型看到「很好笑」会给 8 分，这类内容恰恰是好笑才危险——
    搬到群里就是引战。硬闸不看分数，只看话术。
    """
    t = str(text or "")
    if not t:
        return {"level": 0, "hits": [], "why": ""}
    # 强信号词走统一词表：面板可增删、可停用（内置表 + lex.pitch_words 追加 + pitch_extra 正则）
    rx = regex("pitch", cfg)
    strong = list(dict.fromkeys(m.group(0) for m in rx.finditer(t))) if rx else []
    theme = [w for w in PITCH_THEME if w in t]
    toxic = [w for w in PITCH_TOXIC if w in t]
    hits = list(dict.fromkeys(strong + theme[:4] + toxic[:4]))
    if strong:
        return {"level": 2, "hits": hits,
                "why": "性别对立强信号：" + "、".join(strong[:3])}
    if theme and toxic:
        return {"level": 2, "hits": hits,
                "why": f"性别议题+攻击词（{'、'.join(theme[:2])}／{'、'.join(toxic[:2])}）"}
    if len(theme) >= 2:
        return {"level": 1, "hits": hits,
                "why": "性别议题密集：" + "、".join(theme[:3])}
    return {"level": 0, "hits": [], "why": ""}


def test(kind: str, sample: str, cfg: dict | None = None) -> dict:
    """面板上的「测试框」：粘一段样例，告诉你命中了哪些、在哪。"""
    rx, error = pattern(kind, cfg)
    ws = words(kind, cfg)
    extra = str(((cfg or {}).get("lex") or {}).get(f"{kind}_extra") or "")
    out = {"kind": kind, "label": label(kind), "ok": True, "words": len(ws),
           "sample_len": len(sample or ""), "hits": [], "spans": [],
           "error": error, "pattern": (rx.pattern[:400] if rx else ""),
           "builtin": len(defaults(kind)),
           "extra": extra}
    if error:
        out["ok"] = False
        out["error"] = f"附加正则编译失败：{error}（已退回内置词表）"
        rx = regex(kind, cfg)
        out["pattern"] = (rx.pattern[:400] if rx else "")
    if not sample:
        return out
    if rx is None:
        out["ok"] = False
        out["error"] = out["error"] or "这个词表是空的"
        return out
    for m in rx.finditer(sample):
        out["spans"].append([m.start(), m.end()])
        if m.group(0) not in out["hits"]:
            out["hits"].append(m.group(0))
    return out


def status(cfg: dict | None = None) -> dict:
    """面板词库页用：每个词表几个词、有几条是配置加的、正则有没有坏。

    非敏感表额外给出 parts（内置在用 / 自己加的 / 被停用的三堆全部词），
    面板靠它把「点开看全部词、逐词增删改」做出来，而不是只给个样例。
    """
    out = {}
    for kind in KINDS:
        rx, error = pattern(kind, cfg)
        extra = ((cfg or {}).get("lex") or {}).get(f"{kind}_words") or []
        hidden = kind == "sensitive"
        p = parts(kind, cfg) if not hidden else {"builtin": [], "custom": [], "dropped": [], "no_builtin": False}
        out[kind] = {
            "label": label(kind),
            "hint": GROUPS[kind][2],
            # 广告词的分组：面板上要按「拉人动作 / 给好处 / 招聘 / 黑话」分开列，
            # 否则用户看到一长串词，不知道哪些单独出现就会丢、哪些要配对。
            "groups": ({"action": AD_ACTION, "pitch": AD_PITCH,
                        "recruit": AD_RECRUIT, "hard": AD_HARD}
                       if kind == "ad" else {}),
            # 这张表「命中后发生什么 / 为什么要有 / 什么情况该改」：
            # 只给一行 hint，用户看完还是不知道它影响哪个分。
            "doc": LEX_DOC.get(kind, {}),
            "builtin": len(defaults(kind)),
            "custom": 0 if hidden else len([w for w in extra if str(w).strip()]),
            "effective": len(words(kind, cfg)),
            "extra_regex": "" if hidden else str(((cfg or {}).get("lex") or {}).get(f"{kind}_extra") or ""),
            "no_builtin": False if hidden else bool(((cfg or {}).get("lex") or {}).get(f"{kind}_no_builtin")),
            "ok": not error and rx is not None,
            "error": error,
            # 敏感词不在面板展示具体内容：截图/分发时不带出一整屏敏感词
            "sample": [] if hidden else words(kind, cfg)[:12],
            "hidden": hidden,
            "parts": p,
        }
    return out


def plan(kind: str, all_words, cfg: dict | None = None) -> dict:
    """把面板编辑后的「一整张表」翻译成要写回配置的两份清单。

    面板只让用户面对一张表：看见的就是生效的。保存时这里做反推——
      · 不在内置表里的词 → 追加项（lex.<kind>_words）
      · 内置表里被删掉的词 → 停用项（lex.<kind>_drop）
    改一个内置词 = 它进停用、新词进追加，效果一样但可回退（恢复默认就回来了）。
    保存后 no_builtin 一律置 false：面板已经用停用清单表达了同样的意思，
    两个开关同时开着会让「恢复默认」之后还剩一半词不生效。
    """
    if kind == "sensitive":
        raise ValueError("敏感词表不开放编辑")
    builtin = [str(w).strip() for w in defaults(kind)]
    keep = [str(w).strip() for w in (all_words or []) if str(w).strip()]
    # 去重保序：面板里粘贴重复词不该让正则里出现两遍
    seen, clean = set(), []
    for w in keep:
        if w not in seen:
            seen.add(w)
            clean.append(w)
    bset = set(builtin)
    return {
        "custom": [w for w in clean if w not in bset],
        "drop": [w for w in builtin if w not in seen],
        "no_builtin": False,
    }



if __name__ == "__main__":
    st = status({})
    for k, v in st.items():
        print(f"{k:10} {v['label']:6} 内置 {v['builtin']:3} 生效 {v['effective']:3} "
              f"{'OK' if v['ok'] else 'BAD ' + v['error']}")
    print("\n测试：", test("ad", "加微信了解，扫码进群，日结300", {}))
    print("\n坏正则：", test("ad", "随便", {"lex": {"ad_extra": "(("}})["error"])
