#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sc_strategy —— 个性化配置策略：把参数一键预配置成某套「玩法」的策略包

这**不是新的配置项**：每一次套用只是把一组参数值写进面板草稿，
用户仍然点底部「保存」热更新，之后每一项都能在左栏单独再改。
所以策略定义里只有 path -> value / 分类权重，不新增 config 字段。

构成：
  · 主策略（单选，4 个）：定「钱和资源」的基调（云端享受者 / 太湖之光 / 端水大师 / 风险绝缘体）
  · 副策略（多选，17 个）：省钱、鉴图、省资源、宽松、严格、聚合、偏爱、嘴替、
    梗图考据、链接洁癖、查真假闸门……
  · 冲突矩阵：互斥的两项不能同时选；文案要具体、带点抽象幽默，不是一句「冲突」
  · 守卫（guards）：套用后如果用户手改出与策略承诺相反的值，
    前端会在左栏字段旁和策略页同时标出冲突，并引导「恢复策略值 / 保留手改（风险确认）」
  · 沙盘：前端按最终参数粗估「本地资源 / Token / 审核群负载 / 合规风险」四项

原则：
  1. 策略永不触碰连接、群号、目标、密钥、管理员、路径、端口、提示词正文；
  2. 冲突表对称：A 写了与 B 冲突，B 也一定写了与 A 冲突，文案一致；
  3. 两个不冲突的副策略若改了同一个 path，值必须一致（否则就是隐性冲突，测试会抓）；
  4. 主 × 副不冲突时，副策略可以覆盖主策略的同名项（副策略更具体），沙盘会列出旧值→新值。

入口：catalog() 被 /api/bootstrap 塞进 strategies 字段；resolve() 供测试/脚本用。
"""
from __future__ import annotations

import copy

import sc_config
import sc_safety

# --------------------------------------------------------------------------
# 公共参数块（只放判定 / 成本 / 资源 / 聚合 / 投放节奏，不碰连接与隐私路径）
# --------------------------------------------------------------------------
_BALANCED_BASE = {
    "local_model.enabled": True,
    "local_model.decide": "local",
    "vision.use_local_vl": True,
    "vision.policy": "auto",
    "vision.max_images": 1,
    "vision_triage.enabled": True,
    "vision_triage.publish_checked_only": True,
    "offpeak.enabled": True,
    "offpeak.cloud_policy": "offpeak_only",
    "offpeak.peak_api_min_share": 7.5,
    "offpeak.offpeak_api_min_share": 5.0,
    "offpeak.defer_to_offpeak": True,
    "offpeak.defer_max_hours": 12.0,
    "llm_max_images": 3,
    "llm.roast_enabled": True,
    "llm.fact_check": False,
    "score_threshold": 5,
    "funny.min_delight": 2.0,
    "share.border_band": 0.0,
    "dedupe_target": True,
    # 最新版新增：梗图联网考据 / 链接审查漏斗 / 查真假闸门 / 连发未达门槛是否刷审核群
    "vision.meme_search": True,
    "link_policy.expand_short_links": True,
    "link_policy.local_review_enabled": True,
    "link_policy.cloud_review_enabled": False,
    "link_policy.unknown_action": "review",
    "link_policy.on_unreachable": "review",
    "image_link_gate.mode": "risky",
    "fact_check.gate_enabled": False,
    "fact_check.local_search": True,
    "fact_check.cloud_fallback": False,
    "fact_check.annotate_skip": True,
    "review_under_threshold": False,
    # 2026-12-23：最低送云端分移入「本地模型」分节配置；新增连发两道省 token 闸与短配文本地补描述
    "offpeak.api_floor": 4.5,
    "aggregate.flood_enabled": True,
    "aggregate.same_enabled": True,
    "vision.vl_when_short_text": True,
    # 2026-12-23 第 12/13/15/16/20 条：连发条数/时长默认不设上限、热聊刷屏判断、审核通知默认全量、
    # 已投放轻量保留 60 天 / 审计 365 天、索引上限与慢查询阈值
    "aggregate.max_parts": 0,
    "aggregate.max_window": 0,
    "review.default_mode": "full",
    "review.sensitive_kinds": ["政治", "色情", "暴力", "血腥", "毒品", "赌博", "邪教", "涉未成年"],
    "hot_chat_deferral.screen_guard": True,
    "hot_chat_deferral.normal_max_screens": 2.0,
    "hot_chat_deferral.flood_threshold_screens": 3.0,
    "hot_chat_deferral.overflow_action": "card",
    "published_light_days": 60,
    "published_audit_days": 365,
    "target_index.max_rows": 30000,
    "target_index.slow_ms": 400.0,
}

_STRICT_CORE = {
    "sensitive.enforcement": "quarantine",
    "sensitive.never_release_kinds": ["色情", "毒品", "赌博", "血腥"],
    "sensitive.side_allow_kinds": [],
    "sensitive.political_quarantine": True,
    "sensitive.minor_news_quarantine": True,
    "sensitive.porn_main_quarantine": True,
    "sensitive.cult_news_ok": True,
    "sensitive.review_images": True,
    "sensitive.review_video": True,
    "sensitive.allowlist": True,
    "sensitive.hard_block_codes": [
        "channel", "contraband", "minor", "explicit", "tutorial",
        "incitement", "gore", "cult_recruit", "political_negative",
    ],
    "sensitive.hard_rule_off": [],
    "sensitive.safety_min_conf": 0.7,
    # 第 16 条涉未成年新口径：报道/科普打码、正常合影亲子校园、纯可爱 Q 版进隔离区人工确认，绝不自动投放
    "sensitive.minor_soft_review": True,
    "review.default_mode": "full",
    "review.sensitive_kinds": ["政治", "色情", "暴力", "血腥", "毒品", "赌博", "邪教", "涉未成年"],
}

_ALL_HARD_CODES = list(_STRICT_CORE["sensitive.hard_block_codes"])

# --------------------------------------------------------------------------
# 策略定义
# --------------------------------------------------------------------------
MAIN = [
    {
        "id": "cloud_lover",
        "kind": "main",
        "name": "云端享受者 · 云端模型全时待命",
        "slogan": "本地模型？那是什么，能吃吗？云端 API 池直连，显卡风扇表示今天不上班。",
        "detail": (
            "本地 VLM 直接放假，判断图片交给云端：每次都会看图、最多带 2 张；"
            "「什么时候送云端」改成随时，峰谷挂起关掉；AI 吐槽拉满；"
            "梗图联网检索也一起关（本地不出描述，云端自己看图认）。"
            "本地鉴图（风格 / 人形 / 双轨器官检测）照常跑，只是不占本地显存；"
            "超图（>10 张）、三次元动图、真人成批等安全转审照旧，云端付钱也买不穿红线。"
        ),
        "suits": (
            "电脑还要打 3A、显卡忙着渲染游戏场景的富哥富姐；"
            "看到「本地模型」四个字就犯困、但看到 Token 余额还热乎的人；"
            "适合主打一个「给云端充钱就是给赛博女友刷火箭」的氪金玩家；真要说短板，是云端 API 限流、欠费或抽风时只能干瞪眼（断网/协议端掉线时本地云端本来就一起歇，不算这一档的锅）。"
        ),
        "values": {
            "local_model.enabled": False,
            "vision.use_local_vl": False,
            "vision.meme_search": False,
            "offpeak.enabled": True,
            "offpeak.cloud_policy": "anytime",
            "offpeak.peak_api_min_share": 2.0,
            "offpeak.offpeak_api_min_share": 2.0,
            "offpeak.api_floor": 2.0,
            "offpeak.defer_to_offpeak": False,
            "vision.policy": "always",
            "vision.max_images": 2,
            "llm_max_images": 3,
            "llm.roast_enabled": True,
            "vision_triage.enabled": True,
            "vision_triage.publish_checked_only": True,
            "score_threshold": 5,
            "funny.min_delight": 2.0,
            "share.border_band": 0.0,
        },
        "cats": {},
        "guards": [
            {"path": "offpeak.cloud_policy", "bad": ["offpeak_only"],
             "why": "主策略「云端享受者 · 云端模型全时待命」说好随时让云端待命，你却改回只在谷时——云端池听了都想请假。"},
            {"path": "offpeak.defer_to_offpeak", "bad": [True],
             "why": "主策略说随时烧 Token，你却让峰时内容挂起等谷时——云端享受者当场破功。"},
        ],
    },
    {
        "id": "taihu",
        "kind": "main",
        "name": "神威太湖之光 · 本地模型拉满",
        "slogan": "本地 OCR、SigLIP、器官检测全开，懒加载用完就卸，峰谷调度拉满，谷时才让云端出血。",
        "detail": (
            "本地模型全量接管：风格 / 人形 / 双轨器官检测全开，梗图先本地描述再走免费搜索考据，"
            "本地定稿、能本地判就不上云；峰时门槛抬到 9 分、谷时 7.5 分，"
            "AI 吐槽与查真假关掉省输出，陌生链接云端复核关掉省 Token；"
            "本地模型懒加载，空闲 2 分钟就下班；最低送云端分抬到 7 分，本地拿不准也不轻易花云端钱。"
        ),
        "suits": (
            "电费不要钱、Token 一分都不想给、钱包是铁公鸡转世的赛博仓鼠；"
            "机器有大显存、愿意让风扇唱《孤勇者》的人；"
            "适合看云端账单会心绞痛、宁可把 CPU 烤成电磁炉也要本地拉满的硬核玩家。"
        ),
        "values": {
            "local_model.enabled": True,
            "local_model.decide": "local",
            "local_model.lazy": True,
            "vision.use_local_vl": True,
            "vision.policy": "auto",
            "vision.max_images": 1,
            "llm_max_images": 1,
            "vision_triage.enabled": True,
            "vision_triage.scan_all": True,
            "vision_triage.publish_checked_only": True,
            "vision_triage.style_enabled": True,
            "vision_triage.person_enabled": True,
            "vision_triage.organ_enabled": True,
            "vision_triage.fold_same_series": True,
            "vision.meme_search": True,
            "vision.meme_search_use_api": False,
            "link_policy.cloud_review_enabled": False,
            "vision_triage.fold_min": 10,
            "vision_triage.fold_similar": 10,
            "vision_triage.max_images": 6,
            "vision_triage.sample_max": 6,
            "vision_triage.idle_release_s": 120.0,
            "offpeak.enabled": True,
            "offpeak.cloud_policy": "offpeak_only",
            "offpeak.peak_api_min_share": 9.0,
            "offpeak.offpeak_api_min_share": 7.5,
            "offpeak.api_floor": 7.0,
            "offpeak.defer_to_offpeak": True,
            "vision_triage.release_after": False,
            "llm.roast_enabled": False,
            "llm.fact_check": False,
            "score_threshold": 5,
            "funny.min_delight": 2.0,
            "share.border_band": 0.0,
        },
        "cats": {},
        "guards": [
            {"path": "local_model.enabled", "bad": [False],
             "why": "「神威太湖之光」靠本地模型全量运转，把本地模型总闸关了等于拔掉太湖之光的电源。"},
            {"path": "vision.use_local_vl", "bad": [False],
             "why": "本地 VLM 兜底被关了，太湖之光少了半颗大脑，只能靠规则硬猜。"},
        ],
    },
    {
        "id": "balanced",
        "kind": "main",
        "name": "赛博端水大师 · 均衡白嫖",
        "slogan": "本地也沾点，云端也摸点；峰时攒批装死，谷时偷偷花钱。不极端不痛快，像自助餐只拿两片生菜。",
        "detail": (
            "出厂基准：本地定稿、云端只在谷时出手，峰时门槛 7.5 / 谷时 5；"
            "图片自动判断、每次带 1 张，最多 3 张文字带图；AI 吐槽开着、查真假先关；"
            "给点小钱办点小事，谁也不得罪。"
        ),
        "suits": (
            "嘴上说省钱、实际不想折腾的大多数普通乐子人；"
            "不想研究参数、不想被账单背刺、也不想错过乐子的端水体；"
            "适合「你说得都对，但让我先摆一会儿」的赛博中庸选手，万金油但不极端。"
        ),
        "values": dict(_BALANCED_BASE),
        "cats": {},
        "guards": [],
    },
    {
        "id": "risk_hater",
        "kind": "main",
        "name": "风险绝缘体 · 安全优先",
        "badge": "★ 出厂默认推荐",
        "slogan": "器官检测、安全预筛、规则引擎全开，敏感一律送审核群，擦线宁可多看一遍。审核群滴滴滴，人工变成赛博流水线质检员。",
        "detail": (
            "成本走均衡档，但敏感全部上锁：执法档位隔离、色情/毒品/赌博/血腥直接拦死、"
            "直投白名单清空、必拦规则全开、图内链接走本地预筛＋云端复核：高风险直接拦截跳过、"
            "低风险或没结论/抓不到一律转审、无风险才进判分；涉未成年按第 16 条最高优先级处理"
            "（三次元观感未成年/二次元3D AI虚拟幼态带性化、文字涉未成年带性化直接拦截不存原图；"
            "报道科普打码/正常合影/纯可爱Q版进隔离区人工确认、绝不自动投放）；国内负面一律隔离；"
            "审核群默认 📋 审核消息（带指令带原内容）、带原图带视频、真人成批 2 张就送；"
            "隐私默认脱敏、原始聊天文本不落盘；本地安全预筛置信度门槛 0.7，双轨器官检测、"
            "超图（>10 张）与三次元动图同样整条转审；已投放 60 天轻量留存、去重索引超 3 万条自动清最早。"
        ),
        "suits": (
            "怕封号胜过怕麻烦的赛博惜命人；群里躺着长辈、同事或暗恋对象，"
            "不想因为一张图当众社死或收传票的人；"
            "愿意拿审核群滴滴滴和手动放行换「稳稳的幸福」，宁可错杀一千、绝不放过一条。"
        ),
        "values": {
            **_BALANCED_BASE,
            **_STRICT_CORE,
            "share.border_band": 1.0,
            "review.real_batch": True,
            "review.real_batch_min": 2,
            "sensitive.safety_vl_max_images": 9,
            "privacy.anonymize_sender": True,
            "privacy.strip_qq_number": True,
            "privacy.keep_raw_source_text": False,
            "link_policy.cloud_review_enabled": True,
            "link_policy.unknown_action": "review",
            "link_policy.on_unreachable": "review",
            "image_link_gate.unknown_risky": True,
        },
        "cats": {},
        "guards": [
            {"path": "sensitive.enforcement", "bad": ["allow", "staging", "review"],
             "why": "「这种风险我是碰都不碰的」只认隔离档；把执法档位往外挪，等于亲手把红线掰弯。"},
        ],
    },
]

SUBS = [
    {
        "id": "offpeak_saver",
        "kind": "sub",
        "name": "谷时省钱强化 · 半夜才花钱",
        "slogan": "太阳下山了，我才开始搬屎；白天装死，半夜诈尸打工，云端只在谷时出血。",
        "detail": (
            "只在谷时送云端、峰时高门槛 9 分，够格的挂起攒到谷时，最长等 24 小时；"
            "谷时门槛 7.5 分，钱包只在不该醒的时候醒。"
        ),
        "suits": (
            "白天基本不在电脑前、晚上才想起来看乐子的夜猫子；"
            "愿意用「晚点看」换「少花钱」的延迟满足党；"
            "还有电费便宜、Token 很贵的精打细算型搬屎工。"
        ),
        "values": {
            "offpeak.enabled": True,
            "offpeak.cloud_policy": "offpeak_only",
            "offpeak.peak_api_min_share": 9.0,
            "offpeak.offpeak_api_min_share": 7.5,
            "offpeak.defer_to_offpeak": True,
            "offpeak.defer_max_hours": 24.0,
        },
        "cats": {},
        "guards": [
            {"path": "offpeak.cloud_policy", "bad": ["anytime"],
             "why": "「谷时省钱强化」要求只在谷时送云端，改成随时送等于把省钱开关直接掰断。"},
        ],
    },
    {
        "id": "local_deep_vision",
        "kind": "sub",
        "name": "本地深度鉴图 · 显存燃烧",
        "slogan": "图图必查，显存嗷嗷叫，电脑变成赛博火炉。",
        "detail": (
            "每张图都不采样、逐张过本地鉴图：风格、人形、双轨器官检测（含第二意见、送检前裁纯色边）全开，"
            "同套图折叠后每批最多精读 6 张；梗图识别也开着（本地描述 + 免费搜索考据）；"
            "GIF 动图中段取 3 帧逐帧看，三次元动图有把握直接转审。"
        ),
        "suits": (
            "显卡闲置到发慌、显存多到不知道干嘛的硬件富哥富姐；"
            "被「一张擦边图混过去」坑过、宁愿电脑热到能煎蛋也要每张图看清楚的强迫症；"
            "还有本地模型不跑满就浑身难受的赛博仓鼠。"
        ),
        "values": {
            "vision_triage.enabled": True,
            "vision_triage.scan_all": True,
            "vision_triage.publish_checked_only": True,
            "vision_triage.style_enabled": True,
            "vision_triage.person_enabled": True,
            "vision_triage.organ_enabled": True,
            "vision_triage.max_images": 6,
            "vision.meme_search": True,
        },
        "cats": {},
        "guards": [
            {"path": "vision_triage.scan_all", "bad": [False],
             "why": "「本地深度鉴图」要求每张图都过一遍，改成抽样就会漏图，还叫什么深度。"},
        ],
    },
    {
        "id": "minimal_resource",
        "kind": "sub",
        "name": "极简省资源 · 风扇静音",
        "slogan": "电脑是拿来用的，不是拿来烤红薯的；能少跑一个模型，风扇就少嚎一声。",
        "detail": (
            "本地鉴图改成抽样看 3 张、同套图折叠只精读一张、人形/器官检测线程各降到 1、"
            "空闲 30 秒退进程、每批结束立刻释放模型；梗图联网检索关掉（少一次搜索等待），本地模型懒加载。"
        ),
        "suits": (
            "核显 / 轻薄本 / 老伙计，风扇一转整个宿舍都知道你在干嘛的苦主；"
            "打游戏和搬屎要抢同一张显卡的人；"
            "适合「能跑就行，别卡我」的节能环保型赛博市民，主打一个安静如鸡。"
        ),
        "values": {
            "vision_triage.scan_all": False,
            "vision_triage.sample_max": 3,
            "vision_triage.fold_same_series": True,
            "vision_triage.fold_min": 6,
            "vision_triage.person_threads": 1,
            "vision_triage.organ_threads": 1,
            "vision_triage.idle_release_s": 30.0,
            "vision_triage.release_after": True,
            "vision.meme_search": False,
            "local_model.lazy": True,
        },
        "cats": {},
        "guards": [
            {"path": "vision_triage.scan_all", "bad": [True],
             "why": "「极简省资源·风扇静音」靠抽样省资源，你又改成每张图都过一遍，风扇又要起飞了。"},
        ],
    },
    {
        "id": "loose_pass",
        "kind": "sub",
        "name": "宽松放行 · 差不多得了",
        "slogan": "差不多得了，能发就发，主打一个松弛感；分低一点怎么了，过日子嘛。",
        "detail": (
            "及格线降到 4 分、最低送云端分同步降到 4 分、搞笑乐分下限降到 1.5、擦线复核带清零；"
            "执法档位放宽到「擦边项可直投目标群」——但直投白名单不替你勾，想放哪类自己加。"
        ),
        "suits": (
            "小群自娱自乐、都是自己人，发错一条大不了撤回；"
            "看腻了审核群 99+、不想当赛博质检员的佛系搬屎人；"
            "适合主打「乐子第一，安全随缘」的松弛感选手——群里有外人/领导/未成年请三思。"
        ),
        "values": {
            "score_threshold": 4,
            "offpeak.api_floor": 4.0,
            "funny.min_delight": 1.5,
            "share.border_band": 0.0,
            "sensitive.enforcement": "allow",
        },
        "cats": {},
        "guards": [],
    },
    {
        "id": "strict_review",
        "kind": "sub",
        "name": "严格审核 · 赛博锦衣卫",
        "slogan": "宁可错杀一千，不可放过一条；审核群就是我的赛博法庭，群友陪审团速来。",
        "detail": (
            "执法档位隔离，色情/毒品/赌博/血腥直接拦死，直投白名单清零，必拦规则全开，"
            "涉未成年按第 16 条最高优先级判定（性化/裸露确认即拦截不存原图；报道科普打码、正常合影、"
            "纯可爱Q版进隔离区人工确认、绝不自动投放），国内负面一律隔离；擦线复核带拉到 1 分，"
            "审核群默认 📋 审核消息（带指令带原内容）、带原图带视频、真人成批 2 张就送；"
            "双轨器官检测与本地安全预筛按 0.7 置信度算硬证据，超图（>10 张）/三次元动图同样整条转审。"
        ),
        "suits": (
            "群规比命硬、号比脸重要的谨慎型群主；"
            "经历过「一张图把群送走」的心理阴影患者；"
            "适合把审核群当赛博法庭、享受群友陪审团逐条过堂的锦衣卫人格。"
        ),
        "values": {
            **_STRICT_CORE,
            "share.border_band": 1.0,
            "review.real_batch": True,
            "review.real_batch_min": 2,
            "sensitive.safety_vl_max_images": 9,
        },
        "cats": {},
        "guards": [
            {"path": "sensitive.enforcement", "bad": ["allow", "staging", "review"],
             "why": "「严格审核·赛博锦衣卫」只认隔离档；换了档位，锦衣卫当场下岗。"},
        ],
    },
    {
        "id": "agg_aggressive",
        "kind": "sub",
        "name": "连发激进聚合 · 攒一拨再判",
        "slogan": "你发的是一套，我懂，别装了。",
        "detail": (
            "同一个人连着发的内容尽量合成一组判（看成套，不看原创史）：自带完整内容也不拆，配文 30 字才独立，"
            "不设条数 / 时长上限，这一梭子发完再一起看（最多 20 张图）；"
            "关掉「连发密集转审」闸——那闸一口气超 10 条不同内容会把整包直接送审，就不合起来判了；"
            "重复串仍只判一次、共用代表分。"
        ),
        "suits": (
            "群里人均刷屏艺术家、一套图能分十条发；"
            "看不得「下半套」单独上云的整活爱好者；"
            "适合相信「对方发的一看就是一套，别拆散人家」的懂王型搬屎工。"
        ),
        "values": {
            "aggregate.enabled": True,
            "aggregate.split_complete": False,
            "aggregate.max_images": 20,
            "aggregate.join_gap": 120.0,
            "aggregate.split_text_chars": 30,
            "aggregate.flood_enabled": False,
            "aggregate.same_enabled": True,
            "aggregate.max_parts": 0,
            "aggregate.max_window": 0,
        },
        "cats": {},
        "guards": [
            {"path": "aggregate.split_complete", "bad": [True],
             "why": "「连发激进聚合」要把一套内容合起来判，你又让它遇完整内容就拆——刚焊好的又给拆了。"},
            {"path": "aggregate.flood_enabled", "bad": [True],
             "why": "「连发激进聚合」要把一梭子合起来判；把「连发密集转审」闸打开，超过 10 条不同内容会被整包送去审核群、一条都不判。"},
        ],
    },
    {
        "id": "agg_conservative",
        "kind": "sub",
        "name": "宁拆不合 · 逐条清点",
        "slogan": "拆开看，一条一条数清楚，谁也别想蒙混过关。",
        "detail": (
            "遇到自带完整内容的消息就拆条、不再硬凑一组；配文 12 字以上就独立，"
            "组内最多 4 张图（不设条数 / 时长上限），图文齐全后 3 秒就发、只图无文等 5 秒；"
            "关掉「连发密集转审」与「重复串只判一次」两道省 token 闸，每条各判各的、各发各的。"
        ),
        "suits": (
            "被「把两条不相关的消息焊成一组」气过的人；"
            "追求边界清楚、一条是一条的秩序党；"
            "还有群里发图快如机关枪、怕一锅炖串味的精细型搬屎工。"
        ),
        "values": {
            "aggregate.enabled": True,
            "aggregate.split_complete": True,
            "aggregate.max_images": 4,
            "aggregate.gap_done": 3.0,
            "aggregate.image_wait_gap": 5.0,
            "aggregate.same_sender_only": True,
            "aggregate.flood_enabled": False,
            "aggregate.same_enabled": False,
        },
        "cats": {},
        "guards": [
            {"path": "aggregate.split_complete", "bad": [False],
             "why": "「宁拆不合·逐条清点」要逐条拆开，你又让它合并——说好的一条一条数清楚呢？"},
            {"path": "aggregate.flood_enabled", "bad": [True],
             "why": "「宁拆不合·逐条清点」要逐条判；打开「连发密集转审」闸，一口气超 10 条会被整包送审核群，没人逐条清点了。"},
            {"path": "aggregate.same_enabled", "bad": [True],
             "why": "「宁拆不合·逐条清点」要求一条是一条、各判各的；把「重复串只判一次」打开，后面几条会直接共用第一条的分。"},
        ],
    },
    {
        "id": "image_first",
        "kind": "sub",
        "name": "纯图偏爱 · 图图是命",
        "slogan": "图图是命，字字是配菜；图不好看，说啥都白搭。",
        "detail": (
            "每次都让云端看图、最多带 2 张，图文混排以画面为准；纯文字段子识别关掉，"
            "表情包直接丢；图类分类（二次元/三次元图与美图）权重上调。"
        ),
        "suits": (
            "二次元浓度超标、收图收到手机爆的图包收藏家；"
            "觉得「千言万语不如一张图」的视觉系乐子人；"
            "适合群友都在发图、你却在发小作文会显得格格不入的搬屎工。"
        ),
        "values": {
            "vision.policy": "always",
            "vision.max_images": 2,
            "llm_max_images": 3,
            "text_only.enabled": False,
            "images.drop_meme": True,
        },
        "cats": {
            "二次元美图": {"weight": 1.6},
            "三次元美图": {"weight": 1.4},
            "二次元图": {"weight": 1.4},
            "三次元图": {"weight": 1.0},
        },
        "guards": [
            {"path": "text_only.enabled", "bad": [True],
             "why": "「纯图偏爱·图图是命」把纯文字段子识别关了，你又把它打开——图党和字党总得死一个。"},
            {"path": "vision.policy", "bad": ["never"],
             "why": "纯图偏爱却选择从不让云端看图，那图图靠意念审美吗？"},
        ],
    },
    {
        "id": "text_first",
        "kind": "sub",
        "name": "文本段子优先 · 字字珠玑",
        "slogan": "字才是灵魂，图只是配菜；段子不响，图再大也是白搭。",
        "detail": (
            "开启文本段子识别（只收文本段子、最低 30 字、纯文字上云门槛 4 分），表情包直接丢；"
            "见闻 / 知识 / 故事 / 搞笑 / 离谱权重上调。"
        ),
        "suits": (
            "语录党、段子手、贴吧抽象文字十级学者；"
            "觉得「好图千篇一律，神回万里挑一」的文字系乐子人；"
            "适合群里图少字多、靠金句撑起一片天的搬屎工。"
        ),
        "values": {
            "text_only.enabled": True,
            "text_only.mode": "copypasta_only",
            "text_only.min_chars": 30,
            "text_only.cloud_min_share": 4.0,
            "images.drop_meme": True,
        },
        "cats": {
            "见闻": {"weight": 1.2},
            "知识": {"weight": 1.2},
            "故事": {"weight": 1.3},
            "搞笑": {"weight": 1.3},
            "离谱": {"weight": 1.4},
        },
        "guards": [
            {"path": "text_only.enabled", "bad": [False],
             "why": "「文本段子优先·字字珠玑」的灵魂就是文本段子识别，关掉它等于把嘴封了只剩图。"},
        ],
    },
    {
        "id": "ai_mouth",
        "kind": "sub",
        "name": "AI 嘴替 · 吐槽+查真假",
        "slogan": "搬屎配解说，赛博嘴替在线锐评；顺便帮你查查这瓜保不保真。",
        "detail": (
            "云端写吐槽文案开着，见闻/知识达门槛时让云端顺手判一次真假（第 5 条：结论只当旁证，不影响发不发）；"
            "多花一点输出 token，换一条自带弹幕效果的史；不联网搜证据——要辅证链接请选「查真假旁证」。"
        ),
        "suits": (
            "只搬不评觉得少点味、想让每条史都自带弹幕的带梗搬屎工；"
            "吃瓜必须吃全套、看到「据说」就手痒想查证的考据党；"
            "适合 Token 余额还撑得住、就想听 AI 锐评两句并顺手看个真假的乐子人。"
        ),
        "values": {
            "llm.roast_enabled": True,
            "llm.fact_check": True,
            "fact_check.gate_enabled": False,
            "fact_check.local_search": True,
            "fact_check.cloud_fallback": False,
        },
        "cats": {},
        "guards": [
            {"path": "llm.roast_enabled", "bad": [False],
             "why": "「AI 嘴替」被你闭麦了，吐槽和锐评都没了。"},
            {"path": "llm.fact_check", "bad": [False],
             "why": "「AI 嘴替」顺带查真假，你把查证关了，吃瓜只吃一半？"},
        ],
    },
    {
        "id": "mute_mode",
        "kind": "sub",
        "name": "静音省钱 · 闭嘴模式",
        "slogan": "闭嘴是最好的省钱；少说两句，Token 都省下来了。",
        "detail": "云端吐槽关掉、查真假关掉、多图挑图关掉；只发内容不带嘴，输出长度砍一大截。",
        "suits": (
            "只看内容、不听 AI 瞎逼逼的高冷型搬屎工；"
            "Token 余额见底、API 账单比命还长的极限省钱党；"
            "适合觉得「吐槽是画蛇添足，原汁原味才够抽象」的纯享版玩家。"
        ),
        "values": {
            "llm.roast_enabled": False,
            "llm.fact_check": False,
            "llm.keep_images": False,
            "fact_check.gate_enabled": False,
            "fact_check.local_search": False,
            "fact_check.cloud_fallback": False,
        },
        "cats": {},
        "guards": [
            {"path": "llm.roast_enabled", "bad": [True],
             "why": "「静音省钱·闭嘴模式」要求闭嘴，你却把吐槽又打开了。"},
            {"path": "llm.fact_check", "bad": [True],
             "why": "「静音省钱」要求少说两句，查真假一开又得多花 Token。"},
        ],
    },
    {
        "id": "meme_scholar",
        "kind": "sub",
        "name": "梗图考据 · 本地描述+免费搜索",
        "slogan": "梗图看不懂？先让本地视觉报一下画面，再免费联网搜一搜出处，最后才让裁判下笔。",
        "detail": (
            "开梗图识别：本地视觉模型描述画面（文字太薄时补一次描述），用描述+短配文"
            "抽词走免费搜索链（cn.bing → 360 → 百度，0 元、不要 API Key）搜人物/作品/出处，"
            "把前几条标题摘要作为「梗图检索参考」交回本地裁判再判。"
            "不花 Token、不发图片；搜不到就当没搜过。"
        ),
        "suits": (
            "群里天天刷融合梗图、本地判官却一脸懵的梗图搬运工；"
            "不想为认个梗再开付费搜索 API、又嫌纯本地模型见识少的省钱党；"
            "适合「认得出就认，认不出别硬编」的赛博考据派。"
        ),
        "values": {
            "vision.meme_search": True,
            "vision.meme_search_max_results": 3,
            "vision.meme_search_use_api": False,
        },
        "cats": {},
        "guards": [
            {"path": "vision.meme_search", "bad": [False],
             "why": "「梗图考据」靠的就是本地描述→免费搜索→再判，你把梗图识别关了，考据直接停摆。"},
        ],
    },
    {
        "id": "link_paranoid",
        "kind": "sub",
        "name": "链接洁癖 · 全链接本地+云端双审",
        "slogan": "链接点开之前谁知道是天堂还是劝退；连白名单也过一遍本地和云端模型，干净的才放行。",
        "detail": (
            "所有链接（连白名单域名也送审）都走链接审查：本地 VLM 抓页面预筛 + 云端复核双保险；"
            "判无风险 → 正常判分、够门槛直发；低风险 / 抓不到 / 没结论 → 转审核群；"
            "高风险 → 直接拦截跳过（不推审）；拉人头/邀请助力参数、黑名单一票否决、短链先展开再判照常。"
        ),
        "suits": (
            "群里什么链接都有人点、三天两头冒可疑短链的群主；"
            "连 B 站 / 知乎这类白名单链接也想让模型看一眼内容的谨慎派；"
            "适合「链接=薛定谔的猫」信徒：先开箱验证，确认干净再放行。"
        ),
        "values": {
            "link_policy.unknown_action": "review",
            "link_policy.on_unreachable": "review",
            "link_policy.cloud_review_enabled": True,
            "link_policy.expand_short_links": True,
            "link_policy.local_review_enabled": True,
            "image_link_gate.mode": "all",
            "image_link_gate.unknown_risky": True,
        },
        "cats": {},
        "guards": [
            {"path": "link_policy.unknown_action", "bad": ["publish"],
             "why": "「链接洁癖」要求没结论的陌生链接一律转审，你改成直接放行——洁癖当场破功。"},
            {"path": "link_policy.on_unreachable", "bad": ["publish"],
             "why": "「链接洁癖」要求抓不到网页也转审，你改成放行——打不开的网页才最可疑。"},
        ],
    },
    {
        "id": "fact_gate",
        "kind": "sub",
        "name": "查真假旁证 · 吃瓜先求真",
        "slogan": "见闻知识先联网搜一圈证据再下结论；判不实只附证据辟谣，不拦路也不装懂。",
        "detail": (
            "见闻/知识（含政治带见闻属性、主副标签组合、知识与其他分类并存等事实属性是主看点或重要属性）"
            "过门槛后自动查一次真假（默认免费搜索链 cn.bing → 360 → 百度，0 元；本地判不了不强行上云）；"
            "只抓事件主体/核心主张，禁止抓普通词硬查；纯玩梗/吐槽/聊天拼接无明确主张判「无法判断/不适用查真假」；"
            "结论只当旁证，判可信/判不实都照常发，不扣分、不转审；"
            "统一标来源类型（免费搜索/API 搜索/云端搜索），辅证链接随候选、审核群、日志与目标群引用回复一起发出，"
            "找不到写「未找到可验证链接」；隔离后人工放行前也会补查一次；"
            "查不出结果时标注「未核验 + 原因」，不编造来源；搞笑/离谱/美图永不触发。"
        ),
        "suits": (
            "群里多半是「据说/网传」资讯、搬出去第二天怕被打脸的资讯型搬运工；"
            "想让每条见闻都带上可点辅证链接、群友能自己点开核对的较真派；"
            "适合「吃瓜先求真」的赛博鉴谣官——只多花几秒，不会拦你的内容。"
        ),
        "values": {
            "llm.fact_check": True,
            "fact_check.gate_enabled": True,
            "fact_check.categories": ["见闻", "知识"],
            "fact_check.local_search": True,
            "fact_check.cloud_fallback": False,
            "fact_check.annotate_skip": True,
        },
        "cats": {},
        "guards": [
            {"path": "fact_check.gate_enabled", "bad": [False],
             "why": "「查真假旁证」靠的就是这道联网查真假闸门；关掉它，结论和辅证链接都不会出现。"},
            {"path": "llm.fact_check", "bad": [False],
             "why": "「查真假旁证」连云端判真假一并打开；关掉它，见闻/知识连最初的真假判断都没有。"},
        ],
    },
    {
        "id": "review_quiet",
        "kind": "sub",
        "name": "审核群降噪 · 只提醒/静默",
        "slogan": "审核群 99+ 看不过来？能一行提醒就不甩整包，能静默留痕就不敲锣。",
        "detail": (
            "审核通知默认模式改成 🔔 消息提醒（一行提醒，不带指令、不带原图原文），"
            "可进审核群的敏感细分保持全选；需要完整审核消息的类型在面板「审核通知模式」卡片里单独改回 📋。"
            "仍会拦截/隔离，只是不再把整包原图原文往审核群刷。"
        ),
        "suits": (
            "审核群已经 99+、手机上被刷到不想看的人；"
            "大部分条目你自己在面板里处理、只需要知道「又有东西进来了」的轻量复核派；"
            "注意：静默/提醒模式下审核群不能引用回复 /发 /丢，要操作请回面板。"
        ),
        "values": {
            "review.default_mode": "ping",
        },
        "cats": {},
        "guards": [
            {"path": "review.default_mode", "bad": ["full"],
             "why": "「审核群降噪」主打只提醒不刷包，你又改回 📋 完整审核消息，降噪当场破功（要完整消息请按类型单独设）。"},
        ],
    },
    {
        "id": "hot_chat_guard",
        "kind": "sub",
        "name": "热聊避让 · 刷屏改合并卡",
        "slogan": "群里正聊得欢，机器人先蹲一会儿；真到非发不可，也别拿一屏半的图糊人脸上。",
        "detail": (
            "开启目标群热聊避让（120 秒 / 8 条算热聊，最长压 600 秒）；到上限仍热聊时做刷屏判断："
            "预计占用 ≤2 屏正常发，≥3 屏先合并成一张合并转发卡再发（仍超阈值可按配置改继续延后或送审核群）。"
            "按每个目标群独立计时，统计时排除机器人自己的消息。"
        ),
        "suits": (
            "目标群 GG 天天刷屏、机器人一插卡就被嫌吵的活跃群；"
            "发长图文/多图时怕糊屏、宁可等两分钟或压成一张卡的人；"
            "想在不漏发的前提下尽量不像刷屏机器人的群主。"
        ),
        "values": {
            "hot_chat_deferral.enabled": True,
            "hot_chat_deferral.window_seconds": 120,
            "hot_chat_deferral.min_messages": 8,
            "hot_chat_deferral.max_delay_seconds": 600,
            "hot_chat_deferral.screen_guard": True,
            "hot_chat_deferral.normal_max_screens": 2.0,
            "hot_chat_deferral.flood_threshold_screens": 3.0,
            "hot_chat_deferral.overflow_action": "card",
        },
        "cats": {},
        "guards": [
            {"path": "hot_chat_deferral.screen_guard", "bad": [False],
             "why": "「热聊避让·刷屏改合并卡」靠刷屏判断决定是否合并卡；关掉它，热聊一到点就直接硬发。"},
        ],
    },
    {
        "id": "storage_slim",
        "kind": "sub",
        "name": "轻存储 · 自动瘦身",
        "slogan": "投出去的图不用留成传家宝：删原图、留元数据，索引太胖就清最早的。",
        "detail": (
            "已投放记录立刻删本地原图与大字段、只留轻量元数据（默认 60 天后压成审计字段、365 天后清理）；"
            "去重索引上限 30000 条、单次查询超过 400ms 触发优化/压缩/清理最早索引，并在日志与面板留痕；"
            "未投放过期仍按 30 天清理并删图。去重靠 target_index，不受已投放瘦身影响。"
        ),
        "suits": (
            "硬盘不大、data/images 越囤越胖的人；"
            "跑了一两个月发现面板去重索引查询越来越慢的长期用户；"
            "不需要回看历史原图、只关心统计与审计的省空间派。"
        ),
        "values": {
            "published_light_days": 60,
            "published_audit_days": 365,
            "candidate_retention_days": 30,
            "target_index.max_rows": 30000,
            "target_index.slow_ms": 400.0,
        },
        "cats": {},
        "guards": [
            {"path": "published_light_days", "bad": [0, 3650],
             "why": "「轻存储·自动瘦身」靠自动压成审计字段省空间；把保留期设成永久就永远不瘦身了。"},
        ],
    },
]

# --------------------------------------------------------------------------
# 冲突矩阵：每条写清「为什么不能一起选」，互斥是双向的
# --------------------------------------------------------------------------
_CONFLICTS = [
    ("cloud_lover", "offpeak_saver",
     "「云端享受者 · 云端模型全时待命」要随时让云端待命，又选了「谷时省钱强化 · 半夜才花钱」让它只在半夜上班——"
     "云端池听了都想请假。一个要随时烧钱、一个要谷时才出血，留一个吧。"),
    ("cloud_lover", "minimal_resource",
     "你都已经把本地模型放假了，还来选「极简省资源」——省了个寂寞。"
     "风扇表示：我本来就没转，你搁这儿静音谁呢？"),
    ("taihu", "minimal_resource",
     "左手「神威太湖之光 · 本地模型拉满」全开本地模型、右手喊「极简省资源 · 风扇静音」——"
     "左手踩油门右手拉手刹，机箱建议你俩先打一架。"),
    ("taihu", "ai_mouth",
     "「神威太湖之光 · 本地模型拉满」讲究本地全包、一分 Token 不出；「AI 嘴替 · 吐槽+查真假」却要云端开口锐评查真假——"
     "一个要闭嘴省钱、一个要开口烧钱，先留一个。"),
    ("local_deep_vision", "minimal_resource",
     "一个说「图图必查、每张都看」，一个说「抽样三张、线程降到一、能省则省」——"
     "显卡和风扇当场吵起来，只能选一个。"),
    ("loose_pass", "strict_review",
     "一个说「差不多得了，能发就发」，一个说「宁可错杀一千，不放过一条」——"
     "审核群和直投先打起来了，这俩八字不合，请只留一个。"),
    ("agg_aggressive", "agg_conservative",
     "一个要把连发焊成一整组、最长攒 5 分钟，一个要逐条拆开、3 秒就发——"
     "你俩对「一套」的理解差了十条街。"),
    ("image_first", "text_first",
     "图党和字党在面板里互殴：一个说图图是命，一个说字才是灵魂——总得死一个，选边站吧。"),
    ("ai_mouth", "mute_mode",
     "一个要让 AI 开口吐槽 + 查真假，一个让 AI 闭嘴省钱——同一张嘴不能同时又开又关，"
     "建议让赛博嘴替先歇会儿。"),
    ("risk_hater", "loose_pass",
     "嘴上说着「这种风险我是碰都不碰的」，反手选了「宽松放行·差不多得了」——"
     "这波属于赛博精神分裂，系统已拒绝套用。"),
    ("cloud_lover", "meme_scholar",
     "「云端享受者」把本地 VLM 直接放假、梗图识别也关了，却又要「梗图考据」靠本地描述去搜——"
     "没米下锅；要么让本地模型回岗，要么别指望它认梗。"),
    ("meme_scholar", "minimal_resource",
     "一个要梗图识别开着联网搜梗、一个要极简省资源把梗图检索关掉省时间——"
     "要考据还是要安静，挑一个吧。"),
    ("ai_mouth", "fact_gate",
     "「AI 嘴替」让云端顺手判个真假，「查真假旁证」还要联网搜证据并列来源——两个都开等于同一条见闻查两遍，"
     "多花一份 token 和时间；「查真假旁证」已经包含云端之外的完整流程，只留一个更干净。"),
    ("mute_mode", "fact_gate",
     "「静音省钱」把查真假关得干干净净，「查真假旁证」偏偏全靠查真假找证据——"
     "一个要闭嘴一个要查证，留一个吧。"),
    ("risk_hater", "review_quiet",
     "「风险绝缘体」要审核群把每一条拦截/隔离都完整推送、方便引用回复 /发 /丢；"
     "「审核群降噪」却只肯发一行提醒——一个要全量留证、一个嫌刷屏，这俩没法一起当值。"),
    ("strict_review", "review_quiet",
     "「严格审核·赛博锦衣卫」讲究审核群逐条过堂、带指令带原味；"
     "「审核群降噪」只发一行提醒——锦衣卫连案卷都被收走了，还审什么。"),
]

_CONFLICT_MAP: dict = {}
for _a, _b, _txt in _CONFLICTS:
    _CONFLICT_MAP.setdefault(_a, {})[_b] = _txt
    _CONFLICT_MAP.setdefault(_b, {})[_a] = _txt

DEFAULT_MAIN = "risk_hater"
DEFAULT_SUBS = ["strict_review"]

ALL_BY_ID = {s["id"]: s for s in MAIN + SUBS}

# 策略绝不能碰的字段（连接、群号、密钥、路径、端口、管理员、提示词正文）
_FORBIDDEN_PREFIXES = (
    "snowluma_", "vlm_api.", "local_model.roles.", "panel.", "data.", "legal",
)
_FORBIDDEN_EXACT = {
    "source_groups", "ignore_senders", "targets", "staging_group", "review_group",
    "review_admin", "admin_qq", "db_path", "image_dir", "log_file",
    "sensitive.self_qq", "sensitive.staging_channel", "sensitive.staging_group_max_members",
    "local_model.base", "local_model.model", "local_model.vision_model",
    "local_model.models_root", "local_model.port", "local_model.override_file",
    "sensitive.political_terms", "sensitive.political_domestic_terms",
    "mode.keywords", "sensitive.hard_words_extra", "sensitive.hard_words_drop",
    "llm.system_prompt", "llm.system_prompt_builtin",
}


class StrategyError(ValueError):
    """策略组合不合法（ID 不存在 / 类型不对 / 互相冲突）。"""


def strategy_list() -> list:
    return list(MAIN) + list(SUBS)


def get(strategy_id: str) -> dict:
    return ALL_BY_ID[strategy_id]


def conflict_text(a: str, b: str) -> str:
    return str(_CONFLICT_MAP.get(a, {}).get(b) or "")


def conflicts_of(strategy_id: str) -> list:
    return sorted(_CONFLICT_MAP.get(strategy_id, {}).keys())


def resolve(main_id: str, sub_ids=()) -> dict:
    """把「主策略 + 副策略列表」解析成最终 values / cats；有冲突直接抛 StrategyError。"""
    sub_ids = list(sub_ids or [])
    if main_id not in ALL_BY_ID or ALL_BY_ID[main_id].get("kind") != "main":
        raise StrategyError(f"主策略不存在：{main_id}")
    seen = set()
    for sid in sub_ids:
        if sid not in ALL_BY_ID or ALL_BY_ID[sid].get("kind") != "sub":
            raise StrategyError(f"副策略不存在：{sid}")
        if sid in seen:
            raise StrategyError(f"副策略重复选择了：{sid}")
        seen.add(sid)
    selected = [main_id] + [s["id"] for s in SUBS if s["id"] in seen]
    for i in range(len(selected)):
        for j in range(i + 1, len(selected)):
            a, b = selected[i], selected[j]
            txt = conflict_text(a, b)
            if txt:
                raise StrategyError(
                    f"「{ALL_BY_ID[a]['name']}」与「{ALL_BY_ID[b]['name']}」冲突：{txt}")
    values, cats = {}, {}
    for sid in selected:
        st = ALL_BY_ID[sid]
        values.update(copy.deepcopy(st.get("values") or {}))
        for cat, rule in (st.get("cats") or {}).items():
            cats.setdefault(cat, {}).update(copy.deepcopy(rule))
    return {"values": values, "cats": cats}


def catalog() -> dict:
    """给面板 /api/bootstrap 用的 JSON 结构（深拷贝，调用方随便改）。"""
    def _pack(st: dict) -> dict:
        return {
            "id": st["id"],
            "kind": st["kind"],
            "name": st["name"],
            "badge": st.get("badge", ""),
            "slogan": st.get("slogan", ""),
            "detail": st.get("detail", ""),
            "suits": st.get("suits", ""),
            "values": copy.deepcopy(st.get("values") or {}),
            "cats": copy.deepcopy(st.get("cats") or {}),
            "conflicts": dict(_CONFLICT_MAP.get(st["id"], {})),
            "guards": copy.deepcopy(st.get("guards") or []),
        }

    return {
        "main": [_pack(s) for s in MAIN],
        "subs": [_pack(s) for s in SUBS],
        "default": {"main": DEFAULT_MAIN, "subs": list(DEFAULT_SUBS)},
        "conflict_pairs": [
            {"a": a, "b": b, "why": txt} for a, b, txt in _CONFLICTS
        ],
    }


# --------------------------------------------------------------------------
# 校验（tests/test_strategy.py 调用；selfcheck 也可调用）
# --------------------------------------------------------------------------
def _field_types_ok(f: dict, v) -> str:
    """返回空串 = 合法；否则返回原因。"""
    t = f.get("type")
    path = f.get("path", "")
    if t == "bool":
        return "" if isinstance(v, bool) else f"应为 bool，实际 {type(v).__name__}"
    if t == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            return f"应为 int，实际 {v!r}"
    elif t in ("float", "int"):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return f"应为数字，实际 {v!r}"
    elif t == "select":
        if v not in (f.get("options") or []):
            return f"{v!r} 不在可选项 {f.get('options')} 里"
        return ""
    elif t == "multiselect":
        if not isinstance(v, list):
            return "应为列表"
        if path in ("sensitive.never_release_kinds", "sensitive.side_allow_kinds"):
            bad = [x for x in v if str(x) not in sc_safety.KINDS]
            if bad:
                return f"未知敏感类别 {bad}（合法：{list(sc_safety.KINDS)}）"
        return ""
    elif t in ("strlist", "intlist"):
        if not isinstance(v, list):
            return "应为列表"
        if t == "intlist" and any(isinstance(x, bool) or not isinstance(x, int) for x in v):
            return "应为整数列表"
        if t == "strlist" and any(not isinstance(x, str) for x in v):
            return "应为字符串列表"
        return ""
    elif t in ("str", "text", "password", "time"):
        return "" if isinstance(v, str) else f"应为字符串，实际 {type(v).__name__}"
    elif t == "targetlist":
        return "" if isinstance(v, list) else "应为目标列表"
    return ""

    # 数值范围另查（return "" 之后再走范围检查）


def _range_ok(f: dict, v) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return ""
    lo, hi = f.get("min"), f.get("max")
    if lo is not None and v < lo:
        return f"{v} 小于下限 {lo}"
    if hi is not None and v > hi:
        return f"{v} 大于上限 {hi}"
    return ""


def validate() -> list:
    """全量校验策略定义；返回问题列表（空 = 通过）。"""
    problems: list = []
    fields = {f["path"]: f for _, f in sc_config.all_fields()}
    cats0 = sc_config.defaults().get("categories") or {}
    ids = [s["id"] for s in MAIN + SUBS]
    if len(ids) != len(set(ids)):
        problems.append("策略 id 有重复")

    names = [s["name"] for s in MAIN + SUBS]
    if len(names) != len(set(names)):
        problems.append("策略名称有重复")
    for s in MAIN + SUBS:
        sid = s["id"]
        kind = s.get("kind")
        if kind not in ("main", "sub"):
            problems.append(f"{sid}: kind 非法 {kind!r}")
        for k in ("name", "slogan", "detail", "suits"):
            if not str(s.get(k) or "").strip():
                problems.append(f"{sid}: 缺 {k}")
        if "阳痿" in str(s.get("name")) or "阳痿" in str(s.get("slogan")):
            problems.append(f"{sid}: 仍残留旧命名「阳痿」")
        if not dict(s.get("values") or {}) and not dict(s.get("cats") or {}):
            problems.append(f"{sid}: 一个参数都没设")
        # 参数合法性
        for path, v in (s.get("values") or {}).items():
            f = fields.get(path)
            if not f:
                problems.append(f"{sid}: 未知参数路径 {path}")
                continue
            if path in _FORBIDDEN_EXACT or path.startswith(_FORBIDDEN_PREFIXES):
                problems.append(f"{sid}: 触碰了禁止策略修改的字段 {path}")
            why = _field_types_ok(f, v)
            if why:
                problems.append(f"{sid}.{path}: {why}")
                continue
            why = _range_ok(f, v)
            if why:
                problems.append(f"{sid}.{path}: {why}")
        # 分类修改合法性
        for cat, rule in (s.get("cats") or {}).items():
            if cat not in cats0:
                problems.append(f"{sid}: 分类不存在 {cat}")
                continue
            if not isinstance(rule, dict):
                problems.append(f"{sid}: 分类 {cat} 修改不是对象")
                continue
            for k, v in rule.items():
                if k not in ("weight", "min_score", "enabled"):
                    problems.append(f"{sid}: 分类 {cat} 不许修改 {k}")
                if k == "weight" and not (isinstance(v, (int, float)) and 0 <= v <= 2):
                    problems.append(f"{sid}: 分类 {cat} 权重越界 {v}")
                if k == "min_score" and not (isinstance(v, int) and 0 <= v <= 10):
                    problems.append(f"{sid}: 分类 {cat} 门槛越界 {v}")
                if k == "enabled" and not isinstance(v, bool):
                    problems.append(f"{sid}: 分类 {cat} enabled 应为 bool")
        # 守卫合法性
        for i, g in enumerate(s.get("guards") or []):
            gp = g.get("path")
            f = fields.get(gp)
            if not f:
                problems.append(f"{sid}.guards[{i}]: 未知路径 {gp}")
                continue
            if not g.get("why"):
                problems.append(f"{sid}.guards[{i}]: 缺 why")
            if gp not in (s.get("values") or {}):
                problems.append(f"{sid}.guards[{i}]: 守卫路径 {gp} 不在本策略 values 里")
            cur = (s.get("values") or {}).get(gp)
            for bv in (g.get("bad") or []):
                why = _field_types_ok(f, bv)
                if why:
                    problems.append(f"{sid}.guards[{i}]: bad 值 {bv!r} 非法：{why}")
                if cur == bv:
                    problems.append(f"{sid}.guards[{i}]: 策略自己的值就在 bad 里")

    # 冲突表对称 / id 合法 / 文案非空
    main_ids = {s["id"] for s in MAIN}
    sub_ids = {s["id"] for s in SUBS}
    for a, b, txt in _CONFLICTS:
        if a not in ALL_BY_ID or b not in ALL_BY_ID:
            problems.append(f"冲突表引用了不存在的策略：{a} / {b}")
            continue
        if a == b:
            problems.append(f"策略 {a} 不能和自己冲突")
        if a in main_ids and b in main_ids:
            problems.append(f"主策略之间由单选天然互斥，不需要写进冲突表：{a}/{b}")
        if not str(txt).strip():
            problems.append(f"冲突 {a}/{b} 缺文案")
        if conflict_text(a, b) != txt or conflict_text(b, a) != txt:
            problems.append(f"冲突 {a}/{b} 不对称")
    for sid in ALL_BY_ID:
        for other in conflicts_of(sid):
            if conflict_text(sid, other) != conflict_text(other, sid):
                problems.append(f"冲突文案不对称：{sid}/{other}")

    # 任意两个不冲突的副策略：同键必须同值（否则隐性冲突）
    for i, s1 in enumerate(SUBS):
        for s2 in SUBS[i + 1:]:
            if conflict_text(s1["id"], s2["id"]):
                continue
            v1, v2 = s1.get("values") or {}, s2.get("values") or {}
            for k in set(v1) & set(v2):
                if v1[k] != v2[k]:
                    problems.append(
                        f"副策略 {s1['id']} 与 {s2['id']} 未声明冲突但同键 {k} 异值："
                        f"{v1[k]!r} vs {v2[k]!r}")
            c1, c2 = s1.get("cats") or {}, s2.get("cats") or {}
            for cat in set(c1) & set(c2):
                for k in set(c1[cat]) & set(c2[cat]):
                    if c1[cat][k] != c2[cat][k]:
                        problems.append(
                            f"副策略 {s1['id']} 与 {s2['id']} 未声明冲突但分类 {cat}.{k} 异值")

    # 默认方案必须合法且不冲突
    try:
        r = resolve(DEFAULT_MAIN, DEFAULT_SUBS)
        v = r["values"]
        if v.get("sensitive.enforcement") != "quarantine":
            problems.append("默认方案执法档位不是隔离档")
        if v.get("sensitive.side_allow_kinds"):
            problems.append("默认方案直投白名单应为空")
        if v.get("sensitive.never_release_kinds") != ["色情", "毒品", "赌博", "血腥"]:
            problems.append("默认方案 never_release_kinds 不符合预期")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"默认方案解析失败：{exc}")

    # 每个互斥对都必须真的 resolve 失败
    for a, b, _ in _CONFLICTS:
        sa = ALL_BY_ID.get(a)
        sb = ALL_BY_ID.get(b)
        if not sa or not sb:
            continue
        try:
            if sa["kind"] == "main":
                resolve(a, [b])
            elif sb["kind"] == "main":
                resolve(b, [a])
            else:
                resolve(DEFAULT_MAIN, [a, b] + [x for x in DEFAULT_SUBS if x not in (a, b)])
            problems.append(f"冲突 {a}/{b} 竟然能一起 resolve 成功")
        except StrategyError:
            pass
    return problems


if __name__ == "__main__":
    issues = validate()
    if issues:
        print("策略校验失败：")
        for x in issues:
            print(" -", x)
        raise SystemExit(1)
    print(f"主策略 {len(MAIN)} 个 · 副策略 {len(SUBS)} 个 · 冲突 {len(_CONFLICTS)} 对 · 校验通过")
