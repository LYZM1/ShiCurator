# 搬屎系统全流程图与三策略执行顺序方案

> 2026-12-26（第 6 轮）· 只出方案不动代码
> 对应代码：`shicurator.py`（主流程 `process_source_event` / `publish_one` / `scheduler_loop`）、`sc_aggregate.py`（连发聚合）、`sc_local.py`（本地 VLM 裁判/安全）、`sc_safety.py`（敏感判定）、`sc_link*.py`（链接）、`sc_pricing.py`（峰谷）、`sc_strategy.py`（策略预设）、`sc_config.py`（参数）。
> 说明：同类词条/黑名单/名单类不逐条罗列，但**每一类分支、每一种处置**都列出。

---

## 0. 图例

| 记号 | 含义 |
|---|---|
| `[0t]` | 0 token（不调云端）即可完成的判定 |
| `[¥]` | 会消耗云端 API token |
| `[VL]` | 调本地 VLM（本机 Gemma 等，用户本机实测 3–11 s/张） |
| `[CV]` | 本地 OpenCV/ONNX 模型（风格/人形/器官检测，纯 CPU） |
| `[网]` | 联网检索（搜索 API/抓网页，不烧 LLM token） |
| `丢弃` | 整条跳过，不落候选、不进审核群、不投任何群 |
| `拦截` | 落库 `blocked`，不自动投，**不推审核群**（只在日志/面板可见） |
| `隔离` | 落库 `quarantined`，不自动投，**推审核群**等人工 放行/丢弃 |
| `转审` | 推审核群人工决定（`review`） |
| `待投` | 落库 `pending`，等攒批/时段/热聊/策略后自动发 |
| `低分` | 落库 `rejected_low`（低于分类门槛），改门槛后 `resweep` 可捞回 |

**处置的三种最终去向**：`allow`（允许发布流程）/ `review`（转人工）/ `block`（拦截）/ `quarantine`（隔离，带原图入审核群）。敏感判定统一由 `sc_safety.decide(...)` 给出 `mode`，`disposition_of()` 把 `mode+score+category` 映射成 `sens_status`。

---

## 1. 全景总图

```
QQ 协议端（SnowLuma / NapCat / OneBot v11）
   │  WebSocket 群消息事件
   ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 0：入口分流与聚合                                                │
│  ① 机器人自己的消息 / 目标群回执 / 审核群指令 → 旁路（见 2.11）         │
│  ② 源群消息 → sc_aggregate 连发聚合（同人/同群/时间窗）                 │
│       · 单条直出（parts=1）                                           │
│       · 连发攒包（parts>1）→ 闸 A：flood（条数>上限 且 互异）→ 整包转人工 │
│  ③ 补采 backfill_sources（启动/定时翻历史）→ 同一条流程（标「补采」）     │
└─────────────────────────────────────────────────────────────────────┘
   ▼  事件 evt（segments / sender / group / message_id / _agg / 时间）
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 1：预处理与 0-token 硬丢（决定「要不要进判定链」）                 │
│  1.1 黑名单发送者 → 丢弃 [0t]                                         │
│  1.2 空消息（无文本/图/卡）→ 丢弃 [0t]                                 │
│  1.3 flood 整包 → _handle_flood_bundle：原样拼卡转审 [0t]              │
│  1.4 连发不同史拆分闸 _maybe_split_burst [VL]  ← 2026-12-26 新增       │
│       纯图连发、正文为空、≥2 张图、非合并记录/非 flood/非已拆：          │
│       逐张联合复核 → 按「分类 + 图内是否有实质文字(≥12 字)」切组 →       │
│       异型拆成 N 个独立子事件各自重入本流程；同型/任一张判不出 → 不拆     │
│  1.5 表情包兜底 meme_check（小方图+短正文，协议端没标 sub_type 的）→ 丢弃│
│  1.6 合并转发/聊天记录解析：展开 fwd_seg、统计节点/图/文；              │
│       内层 XML 预览卡（m_resid 空）→ nested_xml_action=review 转审 /   │
│       preview 仅发第一层+标题                                         │
│  1.7 纯文字闲聊闸：正文 < 纯文字门槛（默认 50 字）且非段子/资讯体 → 丢弃  │
│  1.8 视频内容 → 跳过自动搬运，转人工（日志「发现视频内容」）            │
│  1.9 单发纯表情包/动态图表情包（无文字）→ 丢弃 [0t]                     │
└─────────────────────────────────────────────────────────────────────┘
   ▼  需要判定的内容（有图 或 文字够门槛 或 合并记录）
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 2：0-token 侦察（7.x，全部本地/本地规则；能早退就早退）            │
│  7.0  关键词模式：命中关注词 → 直接本地定稿（route=local，不调云端）     │
│  7.1  图内写广告 → 丢弃 [0t]                                          │
│  7.1b 图内「助力/砍一刀/填邀请码」→ 丢弃 [0t]                          │
│  7.15 图内文字敏感词/硬规则：                                          │
│         · 硬规则码命中 → 逐条开关的本地 VLM 复核语境 → 拦截/隔离/转审    │
│         · 仅普通敏感词命中 → 本地 VLM 在时先问语境（在则放行，不在按档） │
│         · 「涉未成年」单命中不在这一步删图（转 7.16/终审特殊口径）      │
│  7.16 图内露出个人号码/资料卡 → 隔离（不自动发，人工决定）              │
│  7.2  图内文字去重（OCR 文字 hash 与历史重复）→ 丢弃 [0t]               │
│  7.3  美图拦截：无字、无梗的纯美图 → 丢弃（带剧情擦边图放行）[0t]        │
│  7.34 影视截图识别（prompt_screenshot_block：影视特征优先）→ 标记 [0t]  │
│  7.34b 电商商品页截图 → 丢弃 [0t]                                     │
│  7.35 本地鉴图漏斗 [CV]：风格 → 图片分类模型 → 器官检测（双轨）        │
│  7.36 单张层筛：整批要之外单张不要的 → 单张标记                        │
│  7.37 真人图成批 / 资源包 → 只转审（不进自动搬运）                      │
│  7.4  本地视觉兜底 [VL]：OCR 读不出字 / 文字很薄（OCR<60 且配文<80）   │
│       或短配文（vl_when_short_text）时本地 VL 描述画面                  │
│  7.4x 二次元角色识别 [VL/CPU]（anime_role_enabled）                    │
│  7.5  本地安全预筛 [VL]（核心安全闸，逐张，≤ safety_vl_max_images）：   │
│        每张：人形(CV) + 器官(CV) + 联合双段 joint_review（分类打分+安全  │
│        四项一次调用；失败退 safety_review）；拆分闸已算过的直接复用      │
│        `_split_joint`；结果：确认性暗示 → 隔离待人工；              │
│        疑似/判不了 → 转审；仅人体特写无性暗示 → 记录不判色情；          │
│        人形/器官未中且 VLM 判无异常 → 放行；跨张累加 hits/suspect      │
│  7.5x-pre 图内文字脱敏（送梗图搜索、外发前用）                         │
│  7.5x 梗图识别 [网]：本地描述 → 免费搜索 → 回裁判再看（meme_search）   │
│  7.5b 美图同批多张：按张看联判分，过线的留、没过线的不跟车               │
└─────────────────────────────────────────────────────────────────────┘
   ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 3：本地打分（8.x）[VL]                                           │
│  8.0  本地模型离线 → 启发式分（只看文字，`engine=heuristic*`）          │
│  8.1  连发不再给「图文成套」加分                                        │
│  8.2  影视截图：本地压到死亡线以下（不送云端）                          │
│  8.3  搞笑类：乐分（delight）不够 `funny.min_delight` → 压线以下        │
│  8.4  低质：worth=false 且 why_share 无实质理由 → 压 min(score,4)      │
│        （2026-12-26：本地定稿同样吃这一刀）                             │
└─────────────────────────────────────────────────────────────────────┘
   ▼  local = {share, score, category, tags, worth, why_share, comment, kind}
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 4：峰谷路由（9.-x，决定 local / api / defer）                     │
│  路由总函数 sc_pricing.decide(share, cfg, provider)：五档，先命中先返回           │
│     ① 死亡线：share < reject_floor（固定死亡线，与峰谷无关）→ reject_dead（落库）│
│     ② 峰谷关闭 或 接口不在 providers_text 清单：                                    │
│          share ≥ api_floor → api；否则 reject_low                                 │
│     ③ 谷时：share ≥ 谷时门槛 → api；≥ api_floor → local；否则 reject_low           │
│     ④ 峰时：share ≥ peak_api_min_share → api；                                     │
│          else defer_to_offpeak 且 share ≥ max(谷时门槛, api_floor) → defer；        │
│          else share ≥ api_floor → local；否则 reject_low                           │
│  9.-0  all_to_cloud：本地模型没答上来（分是规则猜的）且云只在谷时 →     │
│         峰时 defer / 谷时 api（不走 decide 分档，直接按时段决定）        │
│  9.-1  纯文字额外约束：                                                │
│          · local_only（判不准的短碎片）→ 只本地；长文本/资讯体且分够    │
│            则仍送云端分类定分                                          │
│          · copypasta（复制段子）：分 < cloud_min_share → 只本地          │
│  9.-2  本地模型不可用（heuristic）→ 升级 api + force_vision（必须看图） │
│         多图包 ≥2 张 → 整包交云端按最值得的一张判（并打日志说明）        │
│  9.-2b 图片分类模型已认定「内容派/其余二次元」且本地分非猜 → 拉回 local  │
│  9.-2c 图片分类模型判「趣图/短篇_单图/思维视野」→ 必送 api             │
│  9.-3  本地安全预筛已判死 → 不再花云端（local 落库）                    │
│  9.-3b 本地预筛只报低置信疑似 → （按 safety_min_conf 口径，送审/留本地） │
│  9.-4  已确认影视截图 → 按开关不送云                                    │
│  9.-5  _local_decide_route（仅 decide=local）：api → local              │
│         除非 conf < unsure_conf（拿不准才上云）                        │
│  9.-6  只在谷时花云端（_only_offpeak_gate）：峰时 api → defer           │
│  9.-7  合并记录拆多条：整组同进同退（峰时不同步只发其中几张）             │
└─────────────────────────────────────────────────────────────────────┘
   ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 5：定稿与后处理                                                  │
│  9.0 本地判死 / 低分 → 落库（可改门槛后 resweep 捞回）→ 结束本分支      │
│  9.1 攒到谷时（defer）→ 落库 status=deferred，到期再走 9.2             │
│  9.2 云端精修 [¥]（llm_score，带最多 llm_max_images 张图，按         │
│      vision.policy 决定传不传图 / force_vision 强制传）：              │
│        · 云端回了分类/分/理由 → 用云端；
│        · 云端失败/超时/未配 key → 按配置回退本地分（仍落库）；           │
│        · 云端分与本地分差异记 route_why（如「本地 8 分 → 云端 5 分」）；│
│      本地定稿：直接用本地联合复核结果（prompt_mode=full）              │
│  9.2b 低质复判（worth=false 且无实质理由 → 压 min(score,4)）             │
│  9.24 清晰度测量（0 token）：糊图只记着，等最终分定了再压              │
│  9.25 影视截图：名义钉死 + 过场帧压分                                  │
│  9.3  名义归属：主分类够得着用主类，够不着换副标签                      │
│  10.-1 性别对立/丑化（图片/漫画/截图）→ 不发（处置见下）                │
│  10.0 写结论 category / score / tags / reason / defer_reason           │
└─────────────────────────────────────────────────────────────────────┘
   ▼  综合判定（敏感 + 分数 + 分类）
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 6：终审、落库、通知                                              │
│  6.1 _verdict / _pre_verdict：合并 sf（安全预筛）+ 文本敏感 + 等级     │
│        → sens_status ∈ allow / review / blocked / quarantined /      │
│          rejected_low（低分落库，不推审核）                            │
│  6.2 链接审查（[0t]+[网]+[¥可选]）只对「非拦截/隔离/低分 且 过了分类   │
│       门槛」的内容：_link_gate_run（本地规则预筛 + 可选云端复核）       │
│        → veto/block：拦截不推审；review：转审；ok：继续                │
│  6.3 外链资源包：过分类门槛 → 统一转审（人工 /发 /丢）；未过门槛无事    │
│  6.4 查真假旁证 [网]（见闻/知识）：不扣分、不拦发布，发布时引用回复      │
│  6.5 落库：save_candidate → candidates（cid）                         │
│        raw_messages.status 同步；extra 存 local/route/ld 证据          │
│  6.6 通知：                                                            │
│        · blocked / quarantined → 推审核群（连发整包拼卡 _notify_agg_   │
│          bundle，或单条 notify_review）；涉未成年按特殊口径（性化拦截  │
│          不存原图 purge；隔离保留原图）                                │
│        · review（敏感/审核模式为 review）→ 推审核群                    │
│        · 通过门槛的普通低分（rejected_low）→ 仅当 review_under_       │
│          threshold=true 且「连发里未达门槛的普通单条」→ 推审核群        │
│        · allow → 进「待投队列」（见阶段 7）                            │
└─────────────────────────────────────────────────────────────────────┘
   ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 7：攒批与调度（scheduler_loop，3 s 一跳）                         │
│  调度循环并列任务：                                                    │
│   ① 时段切换检测（峰↔谷）：进谷 → 把峰时 defer 的按规则重新送云端      │
│   ② staged_tick：检查中转群待放行消息（staging_recall 超时回收/提醒）  │
│   ③ 投放触发：                                                         │
│        · 开了定时攒批（publish.scheduled.enabled）→ scheduled_tick：   │
│          按 windows_text（如「工作日 12:00-14:00 0.5 5.5」）窗口 +    │
│          quiet_text 静音窗判断是否到批；到批才发 pending               │
│        · 没开 → digest_tick（每轮取待投候选中达标的）                   │
│   ④ 维护：索引刷新 maintain_target_index、已投放瘦身 purge_published_   │
│      batch、去重仓清理 dedupe_store_cleanup、同故事汇总 _story_sweep、  │
│      日报 daily_report、每日 04:00 清理                                │
│  攒批语义：分类在 batch_categories（如二次元美图/三次元美图）→          │
│    分 ≥ 门槛 → 进攒批待投；分 < 门槛 → rejected_low（记 defer_reason  │
│    「攒批：X 分低于门槛 Y」），改门槛或 resweep 可捞回。                │
│  候选挑选 pick_candidate：                                             │
│    · 分类轮转（category_idle，久未发的类优先）                          │
│    · 每日上限 max_publish（总）/ max_per_source（单源群）               │
│    · 擦边框 _border_skip（border_band 邻域）、同故事多图 _story_multi  │
│    · 按目标群逐个筛选（部分目标不满足 → 只投满足的目标）                │
└─────────────────────────────────────────────────────────────────────┘
   ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 8：发布前闸门与发送（publish_one）                                │
│  P0 免责声明未确认（_disclaimer_ok）→ 不发（保险丝）                   │
│  P1 可投时段（publish.windows_text / quiet_text）→ 不在窗内暂停，      │
│      候选留待投（仅自动投放；force=True 不受限）                        │
│  P2 中转群/放行模式：                                                  │
│       · stage_first（默认强制先过中转群）：先发中转群，人工点「发到    │
│         目标群」才继续；staging_only=true 且未填中转群 → 停（宁可不发） │
│       · 直投模式：直接进目标群                                          │
│  P3 目标已发索引刷新 ensure_target_index（防把别人发过的再发一遍）       │
│  P4 去重（按目标逐个判，跨群 A 群已有不影响 B 群）：                     │
│        · 图片 dHash / 文本指纹 / 源消息 hash → 已有则跳过该目标          │
│        · 全部目标都已有同款 → 整条跳过                                  │
│  P5 目标群策略 target_policy_eval(label, obj)：                         │
│        · deny_categories（拒绝分类）/ allow 分类 / min_score           │
│        · 屏蔽词 / 偏好词 / 语义规则（_policy_rule_hit + 可选 LLM 语义   │
│          命中 _policy_llm_hits）                                       │
│        · 结果：allow / skip / review（需人工）；全部目标都 review →     │
│          整条进隔离并送审；部分目标不满足 → 只投满足的                  │
│        · 语义规则不绕过任何全局安全拦截                                 │
│  P6 热聊避让 _hot_gate（按目标群独立计时）：                            │
│        · 窗口 window_seconds 内消息数 < min_messages → 放行             │
│        · 热聊中 → 留队等待，等待计时照常累积（不丢目标）                 │
│        · 等待 ≥ max_delay_seconds 且仍热聊：                            │
│            screen_guard=true → 算屏幕占用（文本行数/图片行/卡片行 ÷     │
│            lines_per_page）→ 屏数 ≥ flood_threshold_screens（默认 3）： │
│               overflow_action=card → 合并成一张合并转发卡发             │
│               overflow_action=defer → 继续延后避让                      │
│               overflow_action=review → 送审核群                         │
│            屏数 < 阈值 → 正常发                                        │
│  P7 发送形态：                                                          │
│        · 原分享卡片（B站/小黑盒等）→ 原样卡片直投；失败回退文字+链接      │
│        · 合并聊天记录卡：优先直转原卡 _direct_forward_all（保留原样式）； │
│          失败回退「重建合并转发卡」（fwd_nodes）；                          │
│        · 普通内容：气泡序列（吐槽 / 群友N：原文 / 每张图 / 视频链接），    │
│          过中转群时按单气泡或合成卡（forward_staged / _plain_send_rows） │
│        · 视频链接场景：按视频处理（本地/云端判，保守转审）                 │
│  P8 查真假 _fact_gate_run [网]：见闻/知识发布前联网补证据，随后在目标群   │
│       以引用回复附上判定（真/假/存疑/未核验）+辅证链（不扣分不拦发布）    │
│  P9 发送成功 → 记账（已发索引、去重仓、已发计数）→ purge_published_assets│
│      （发布后瘦身：删本地原图与正文大字段）                              │
└─────────────────────────────────────────────────────────────────────┘
   ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 阶段 9：旁路与人工介入                                                │
│  A 审核群指令（handle_review_cmd）：`发 #cid [目标…]` / `丢 #cid` /     │
│    `看 #cid` / `查 #cid` / `撤 #cid` / 回复身份补丁等；权限 _review_     │
│    perm_ok（管理员）；放行走 release_candidate、丢弃同步关源消息可能     │
│  B 反馈/纠错 handle_feedback：把误判/漏判反馈记为后续规则参考            │
│  C 中转群：staged 状态消息，人工「发到目标群」→ release_candidate       │
│  D 面板（127.0.0.1:8765）：改配置热更新、看候选队列/审核/隔离/统计、      │
│    手动 resweep（改门槛后捞回低分）、手动触发补采/摘要                │
└─────────────────────────────────────────────────────────────────────┘
```

---

## 2. 逐阶段分支明细（按代码落点）

### 2.1 阶段 0：入口与连发聚合

| 分支 | 条件 | 处置 |
|---|---|---|
| 机器人自己发的消息 | sender == self_qq | 不进流程（`exclude_self` 恒开） |
| 目标群 / 审核群消息 | group ∈ targets / review_group | 走审核指令/回执索引，不进源流程 |
| 单条普通消息 | `_agg.parts == 1` | 直接进阶段 1 |
| 同人连发多条 | `parts > 1` 且同源同发送者/时间窗 | 聚合为一包（一个 cid 的基础） |
| 不同人/隔太久 | 超过窗口 | 各自成事件 |
| 转发记录/合并卡 | `fwd_seg` 非空 | 先解析节点（`_xml_forward_info` / fwd_stats），进阶段 1.6 |
| 补采历史消息 | `backfill_sources` | `_hist_to_event` 转事件，同流程（日志标 `[补采]`） |

连发聚合闸（`sc_aggregate._flush`）：
- **闸 A flood**（`aggregate.flood_enabled`）：`parts > flood_min_parts` 且 `distinct > flood_distinct_max`（各条内容互异，像「集中搬运」）→ 整包调用 `_handle_flood_bundle`：不判分、不花 token、合成卡推审核群（`flood` 标记）。
- 否则 `_emit_group` → 一包一个事件（`_agg={parts,images,texts,has_text,forward,...}`），`batch` 字段只在拆子事件时出现。

### 2.2 阶段 1：预处理与 0-token 硬丢

| 序 | 分支 | 判定点 | 处置 |
|---|---|---|---|
| 1.1 | 黑名单发送者 | `skip` 日志「在黑名单」 | 丢弃（不下载/不 OCR/不判分） |
| 1.2 | 空消息 | 段类型只有表情/语音/文件/无标题卡 | 丢弃（同类 10 min 只报一次） |
| 1.3 | flood 整包 | `_agg.flood` | `_handle_flood_bundle`：整包转审 |
| 1.4 | 连发不同史拆分 | `_maybe_split_burst`：`parts>1` 且纯图且 `body==""` 且非 fwd/非 flood/非 batch/非已拆 且 `len(images)>=2` 且 `local_model.enabled` 且 `len(img_segs)==len(images)` | 逐张联合复核 → 按 kind 拆组；**任一张判不出/非模型判定 → 不拆** |
| 1.5 | 表情包兜底 | `drop_meme` 且 `meme_check`（小方图+短正文） | 丢弃 |
| 1.6 | 嵌套 XML 聊天记录 | `_xml_forward_info`（`viewMultiMsg`/`serviceID=35`/`m_resid` 空） | `nested_xml_action=review`（默认）→ 转审；`preview` → 只发第一层+标题预览，内层不可取 |
| 1.7 | 纯文字闲聊 | 纯文字 < 门槛（默认 50 字）/ 口语短句 | 丢弃（0 token） |
| 1.8 | 视频内容 | 消息含视频文件/链接 | 不自动搬，转人工（通知 `[人工介入]`） |
| 1.9 | 单发表情/动图 | 协议标 `sub_type=1` 或单张动图无字 | 丢弃 |

> **拆分闸结果**：拆出 N 个子事件，每个 `sub["_agg"] = {parts:1, images:k, has_text:False, span, why:"纯图静默 20s", batch:{of,total}, split_from:{parts,images}}`，`_pre_images` 复用已下载图片，`_split_joint` 缓存逐张 `joint_review` 结果，7.5 直接复用不再调模型。每组独立 cid、独立路由、独立安全判定、独立审核/攒批。

### 2.3 阶段 2：0-token 侦察（7.x）分支表

| 步骤 | 输入 | 命中 → 处置 |
|---|---|---|
| 7.0 | 关键词 | 命中 → `route=local`（不调云端） |
| 7.1 | OCR 文字 | 广告词 → 丢弃 |
| 7.1b | OCR/正文 | 助力/砍价/邀请码 → 丢弃 |
| 7.15 | OCR 文字 + 硬规则码 | 硬规则：逐条开关的本地 VLM 复核 → 放行/拦截/隔离/转审；纯敏感词：本地 VLM 语境 → 放行/按档；涉幼单命中 → 不在此删图 |
| 7.16 | OCR 号码/资料卡 | 隔离（不自动发） |
| 7.2 | OCR 文字 hash | 与历史相同 → 丢弃 |
| 7.3 | 美图（无字无梗） | 丢弃（带剧情擦边放行） |
| 7.34 | 影视特征 | 打「影视截图」标记 |
| 7.34b | 电商商品页特征 | 丢弃 |
| 7.35 | 图片风格/分类/器官 CV | 提供 `vt`（分类/动作）+ 器官命中 |
| 7.36 | 单张语义 | 单张「不要」→ 该张不进后续；整张包按张分 |
| 7.37 | 真人成批/资源包（`review.real_batch` + `real_batch_min`） | 只转审 |
| 7.4 | OCR 空/薄/短配文 | 本地 VL 描述（`vision.use_local_vl`） |
| 7.4x | 二次元角色（`anime_role_enabled`） | 角色名进 ocr/标签 |
| 7.5 | 本地安全预筛（逐张） | `sf.hits/suspect_hits/force_review/details/layers` → 终审用 |
| 7.5x-pre | OCR 脱敏 | 送梗图搜索/外发用 |
| 7.5x | 梗图搜索（`meme_search`，免费） | 命中/未命中写入证据 |
| 7.5b | 美图多张 | 按张分：留过线张，不跟车 |

### 2.4 阶段 3：本地打分（8.x）

- 8.0 heuristic：本地 VLM 不在 → 只看文字给粗分（`score_kind` 标记 non-model）。
- 8.1 无图文成套加分（已取消）。
- 8.2 影视截图：压到死亡线（不送云）。
- 8.3 搞笑类 delight 门槛（`funny.min_delight`）。
- 8.4 低质（`worth=false` 且 `why_share` 无实质理由）：压 `min(score,4)`，标 `low_quality`。

### 2.5 阶段 4：峰谷路由（9.-x）

```
share = local.share（0–10）
prov  = sc_vlmapi.provider_key(cfg)
route = sc_pricing.decide(share, cfg, provider=prov)
        ├─ reject_dead   : share < 死亡线（REJECT_FLOOR）→ 不花算力，落库
        ├─ 峰谷关闭 / 接口不在 providers_text 清单（如智谱 bigmodel）：
        │      share ≥ api_floor → api；否则 reject_low
        ├─ 谷时（当前时间命中 windows 中某段）：
        │      share ≥ 谷时门槛（该段 min_share）→ api（打折精修）
        │      share ≥ api_floor                 → local（用本地结论，0 token）
        │      否则                               → reject_low
        └─ 峰时：
               share ≥ peak_api_min_share → api（值得花全额）
               else defer_to_offpeak 且 share ≥ max(谷时门槛, api_floor) → defer
               else share ≥ api_floor → local
               else reject_low
```
之后按 9.-1 ~ 9.-7 依次修正（表格见 1.阶段 4）。**关键点**：`_local_decide_route` 仅在 `local_model.decide == "local"` 时生效；`decide == "auto"` 时路由完全交给 `decide()` + 峰谷配置；`_only_offpeak_gate` 只在 `cloud_policy == "offpeak_only"` 且接口在峰谷清单里时把峰时 `api` 改成 `defer`。

### 2.6 阶段 5：定稿与后处理

| 分支 | 条件 | 处置 |
|---|---|---|
| 9.0 | 分/安全预筛判死、低分 | 落库（rejected_low / blocked），结束 |
| 9.1 | defer | 落库 deferred，等待谷时/定时重提 |
| 9.2 | route=api | 云端 `llm_score`（带图按 `vision.policy`/`max_images`/`force_vision`）；成功 → 云端分；失败 → 回退本地分 |
| 9.2 | route=local | 本地定稿（联合复核 full 口径） |
| 9.2b | worth=false | 低质压分（本地/云端都吃） |
| 9.24 | 清晰度低 | 记 `blur`，最终压分（`blur_cap`） |
| 9.25 | 影视截图 | 名义分类钉死，过场帧压分 |
| 9.3 | 主/副标签 | 主类达线用主类，否则副标签 |

### 2.7 阶段 6：终审、链接、查真假、落库、通知

1. `_verdict(category, judged, sf, text, ocr_text, ...)` → `vd`（含 `mode`、`minor`、`layer`、`rule`、`evidence`、`disp`）。
2. `sens_status`：从 `disposition_of` + 分数门槛得 `allow / review / blocked / quarantined / rejected_low`。
3. 链接审查 `_link_gate_apply`：仅 `sens_status ∉ {blocked, quarantined, rejected_low}` 且 `_content_passes_publish_floor` 时跑；`veto/block` → 落库拦截（不推审）；`review` → 隔离 + 推审；`ok` → 继续。
4. 外链资源包：过门槛 → 转审。
5. 查真假：见闻/知识类在发布时联网补证（6.4 与 P8 同一函数 `_fact_gate_run`，结果存候选，发时引用回复）。
6. `save_candidate` 落库（cid 自增），`extra` 存证据（local/route/ld/fact/link/agg）。
7. 通知：
   - `blocked/quarantined` → `notify_review`（连发整包 `_notify_agg_bundle`）；`minor` 性化拦截不存原图（`_purge_images`）。
   - `review` → 审。
   - `allow` → 候选进入待投队列。
   - `rejected_low`：仅 `review_under_threshold=true` 且是「连发里未达门槛的普通单条」→ 推审。
   - 低置信疑似（`safety_min_conf`）：记 `suspect`，进入转审/隔离（按配置）。

### 2.8 阶段 7：攒批与调度

- `scheduler_loop` 每次 tick（默认 3 s）：暂停检测 → 维护（索引/瘦身/去重清理/故事/日报/每日清理）→ 谷时到点批量重送 → `staged_tick`（中转群）→ 投放触发（`scheduled_tick` 或 `digest_tick`）→ 心跳。
- **攒批**：`batch_categories` 内的分类达线 → 待投；未达线 → `rejected_low`，`defer_reason="攒批：X 分低于门槛 Y"`。
- **`pick_candidate`**：优先级 = 分类轮转 → 每日上限（`max_publish`）→ 单源上限（`max_per_source`）→ 擦边邻域过滤（`border_band`）→ 同故事合并/去重。
- **`staging_recall`**：中转群消息超时未处理 → 提醒/回收（`staged_tick`）。

### 2.9 阶段 8：发布前闸门与发送（顺序即代码顺序）

```
publish_one(force, dry, quiet)
 ├─ P0 _disclaimer_ok()                     否 → 不发
 ├─ P1 可投时段（非 force）                不在窗内 → 暂停，留待投
 ├─ P2 stage_first / staging_only          先中转群 / 仅中转（无中转群 → 停）
 ├─ P3 ensure_target_index                 刷新目标已发索引
 ├─ P4 去重（逐目标）                      已有 → 跳过该目标；全已有 → 跳过整条
 ├─ P5 target_policy_eval（逐目标）        allow / skip / review（全 review → 隔离+送审）
 ├─ P6 _hot_gate（逐目标）                 热聊 → 压；到上限 → 屏幕占用 ≥ 阈值 → card/defer/review
 ├─ P7 卡片直发 / 合并记录直转或重建
 ├─ P8 文字+图/视频气泡序列装配
 ├─ P9 _fact_gate_run（见闻/知识）         联网旁证 → 发时引用回复
 ├─ P10 发送（中转群 or 目标群）
 └─ P11 记账 + purge_published_assets
```

### 2.10 阶段 9：发布后维护

`maintain_target_index`（索引健康检查/补刷）、`purge_published_batch`（已投放瘦身，保留 `published_light_days` 天轻量记录）、`dedupe_store_cleanup`、`_story_sweep`、`daily_report`、04:00 清理、`regate_pool`（改门槛后批量重评）、`resweep`（低分捞回）。

### 2.11 旁路

- **审核群指令**（`handle_review_cmd`）：`发 #cid [目标]` / `丢 #cid` / `看 #cid` / `查 #cid` / `撤 #cid` 等；权限校验 `_review_perm_ok`；`release_candidate` 走与自动投放相同的发布路径；`_review_recall` 撤回。
- **反馈**（`handle_feedback`）：记录误判/漏判线索。
- **中转群**：`staged` 状态等人工放行（`release_candidate`）。
- **面板**（8765）：配置热更新（config.yaml 监听）、候选/审核/隔离列表、统计（`/api/bootstrap`、`/api/stats`）、手动 resweep/补采、审核配置项汇总页。

---

## 3. 顺序合理性审查（现有链条，可调整点）

按重要性排序，均**只提方案未改代码**：

| # | 现状 | 问题 | 建议 |
|---|---|---|---|
| R1 | `_maybe_split_burst` 在 **1.4**，位于 7.1/7.1b/7.2/7.3/7.34b 这些 0-token 硬丢**之前** | 拆分时每张图都跑一次本地 VLM（虽有缓存），连「广告图/邀请码/重复图/表情包」这种整包必丢的也要先算 | 把「无需分类即可判死」的 0-token 闸（7.1/7.1b/7.2/7.3/7.34b/1.5 表情包）**前移到拆分闸之前**（按整包先判，命中直接丢，不拆）；拆分闸只对「还会往下走」的纯图连发触发 |
| R2 | 本地 `worth=false` 只在 **9.2 定稿后**压分 | `decide=auto` 时 `worth=false` 的 6 分仍会先花一次云端（正是用户问的「为什么还让云端判」） | 路由前增加「本地判低质拦截」：`local.score_kind=="model"` 且 `worth=false` 且 `why_share` 无实质项 → 直接 `route=local` 落 `rejected_low`（`low_quality`），不送云端；仅当 `llm.roast_enabled` 或云端可见性需要时保留 |
| R3 | 链接审查在 **10.x**（最终分类/门槛之后），云端链接复核可能产生第二次云端调用 | 一次内容可能付两次云端（打分 + 链接审查）；且链接里的高风险信息没进入 9.2 的打分上下文 | ① 9 路由前把正文/OCR 里的链接抽取出来，作为「带链接」hint 让云端打分时一并考虑（省一次复核，或让复核更准）；② `link_policy.cloud_review_enabled=false` 时完全本地（均衡档默认就是关） |
| R4 | 查真假在**发布时**（P9）才联网 | 判定结果不参与是否发布（设计如此：旁证、不拦发布），但用户可能希望「假」也降权/不投 | 方案 A（推荐）：保持不拦发布，仅引用回复附判定；方案 B：把 `fact_check` 的「假/存疑」作为减分输入（`fact_check.affect_score` 新开关）——需要你拍板，否则不动 |
| R5 | 目标群策略在 `publish_one` 里（每轮重算） | 改动目标策略立即生效（好事）；但每次 publish 都重新跑 `_policy_llm_hits` 会有 LLM 语义调用成本 | 保持现状；对 `_policy_llm_hits` 加结果缓存（同一 (label, rule, text) 哈希 TTL 缓存），避免同条内容反复判 |
| R6 | 安全预筛（7.5）用 `safety_vl_max_images` 截断逐张判定 | 超过上限的图不判安全，可能漏 | 方案：上限只影响「逐张 VLM」，但**基数（人形/器官 CV）不截断**——现有即如此；建议把 `safety_vl_max_images` 的超过部分标「未逐张判」并保守转审（可配） |
| R7 | 连发聚合 flood 闸在消息级（`_flush`），拆分闸在事件级 | flood 整包走 `_handle_flood_bundle` 不判分，与拆分互斥（先 flood 后拆），逻辑一致 | 保持 |
| R8 | `review_under_threshold` 仅对「连发里未达门槛单条」触发 | 单条普通低分永远不会推审（用户可能想审单条低分） | 保持；需要的话后续加 `review.low_score_also` 开关（暂不加） |
| R9 | 7.35/7.36/7.37 依赖图片分类与成批判断，必须在拆分之后 | 位置正确 | 保持 |
| R10 | `defer`（攒到谷时）只作用于「已过本地线但峰时」 | 若 `decide=local` 且 `defer_to_offpeak=True`，峰时达标内容也会 defer | 位置正确；三策略中明确各自开/关 |

---

## 4. 三策略执行顺序方案（主云端 / 主本地 / 均衡白嫖）

> 说明：三档都跑**同一套**阶段 0–9 的骨架；差异在于「哪些步骤启用、在哪一步退出、花不花云端钱」。下面是每档的**推荐执行顺序**与**改动点**（标 ★ 的为本方案建议新增/调整，未实施）。

### 4.1 主云端（云端享受者 · 云端模型全时待命）——`cloud_lover`

**原则**：本地只做 0-token 硬筛 + CV 安全（不烧 token），判定全交云端；实时、不攒谷时。

| 步骤 | 动作 | 配置要点 |
|---|---|---|
| 0 | 聚合 + flood | `aggregate.flood_enabled: true` |
| 1 | 硬丢所有 0-token 闸（黑名单/空/广告/邀请码/重复/表情包/纯文字闲聊/视频转人工） | 全部默认开 |
| ★1.4 | **拆分闸**：本地 VLM 关闭时，纯图拆分只按「OCR 有无字 + CV 分类」粗分（或直接不拆，交云端整包判） | 建议：`local_model.enabled: false` 时拆分闸跳过（省掉本地 VL），由云端对多图包「按最值得发的一张判」 |
| 2 | 侦察：本地 CV 风格/人形/器官；`vision.use_local_vl: false`（不做本地视觉兜底，交云端看图）；`meme_search: false`；二次元角色识别可保留（纯 CPU 0 token） | `vision.policy: "always"`、`vision.max_images: 2`、`llm_max_images: 3` |
| 3 | 本地不打分（无 VLM，heuristic 仅作兜底） | — |
| 4 | 路由：`offpeak.cloud_policy: "anytime"`、`api_floor: 2.0`、`peak/offpeak_api_min_share: 2.0`、`defer_to_offpeak: false` → 几乎全部 `api` | `local_model.decide` 无效（不启本地模型） |
| 5 | 云端定稿（带图、开 AI 吐槽 `llm.roast_enabled: true`） | `score_threshold: 5`、`funny.min_delight: 2.0` |
| 6 | 终审/链接（本地规则 + 可选云端复核）/落库/通知 | `link_policy` 按风险绝缘体默认 |
| 7 | 不攒批（`publish.scheduled.enabled: false`）→ `digest_tick` 即时投 | — |
| 8 | 发布全闸门（时段→中转→去重→策略→热聊→发送） | 热聊避让默认开（`flood_threshold_screens: 3.0`, `overflow_action: card`） |
| ★R3 | 链接：**建议**在 9.2 前抽链接做 hint，避免云端二次复核（Cloud 档开 `link_policy.cloud_review_enabled: true` 时最明显） | 待拍板 |

**顺序要点**：1.4 拆分在云档改为「不拆/粗拆」；2 之后直接跳到 4 路由，**没有本地定稿**；9.2 是唯一花钱处；P9 查真假在云档开（`fact_check.enabled: true`）多一次检索成本。

### 4.2 主本地（神威太湖之光 · 本地模型拉满）——`taihu`

**原则**：本地 VLM 全开、本地定稿优先；能本地判的一律不上云；峰时几乎不花钱、谷时才少量出血。

| 步骤 | 动作 | 配置要点 |
|---|---|---|
| 0 | 聚合 + flood | 默认 |
| 1 | 0-token 硬丢全开（顺序同现版） | — |
| 1.4 | 拆分闸 **启用**（本地 VLM 开着，逐张联合复核 + `_split_joint` 复用，一张图只算一次） | `local_model.enabled: true` |
| 2 | 侦察全开：本地视觉兜底、二次元角色、梗图搜索（本地描述 + 免费搜索，`vision.meme_search_use_api: false`）、安全预筛逐张（`safety_vl_max_images` 可按显存调 3–9） | `vision.use_local_vl: true`、`vision.policy: "auto"`、`vision.max_images: 1`、`llm_max_images: 1` |
| 3 | 本地打分（联合复核 judge，`prompt_mode=full`） | — |
| ★R2 | **本地低质拦截**：`worth=false` 且无实质理由 → 直接 `rejected_low`，不送云 | 建议新增（见 R2） |
| 4 | 路由：`decide: "local"` + `_local_decide_route`（拿不准 conf<unsure_conf 才上云）+ 峰谷：`peak_api_min_share: 9.0`、`offpeak_api_min_share: 7.5`、`api_floor: 7.0`、`defer_to_offpeak: true` | `offpeak.cloud_policy: "offpeak_only"` |
| 5 | 本地定稿为主；只有本地「拿不准」且谷时才 9.2 云端 | `link_policy.cloud_review_enabled: false`、`llm.roast_enabled: false`、`fact_check.enabled: false` |
| 6 | 终审/落库/通知 | 安全仍走全量（安全不省钱） |
| 7 | 休谷：`publish.scheduled.enabled` 可开定时攒批（夜间/午间窗），否则 digest 即时 | 建议开定时攒批，与峰谷对齐 |
| 8 | 发布全闸门 | 热聊默认；`vision_triage.fold_min/similar: 10`、`idle_release_s: 120`（懒加载卸模型） |
| 9 | 发布后维护 | — |

**顺序要点**：唯一与云档不同的是 **3→4 之间加了本地低质拦截**、路由在本地完结；2 的本地 VLM 调用量最大，1.4 必须在 2 之前（拆完才不会整包连坐）。

### 4.3 均衡白嫖（赛博端水大师 · 均衡白嫖）——`balanced`

**原则**：本地定稿 + 云端只在谷时出手；峰时门槛抬高省 token，谷时放宽。

| 步骤 | 动作 | 配置要点（`_BALANCED_BASE`） |
|---|---|---|
| 0 | 聚合 + flood | `aggregate.flood_enabled: true`、`max_parts: 0`（不限） |
| 1 | 硬丢全开 | 默认 |
| 1.4 | 拆分闸启用（本地 VLM 开） | `local_model.enabled: true`、`decide: "local"` |
| 2 | 侦察：本地视觉兜底（`vl_when_short_text: true`）、梗图搜索（免费）、`vision.policy: "auto"`、`max_images: 1`、`llm_max_images: 3` | `vision.use_local_vl: true` |
| ★R2 | 本地低质拦截（同 R2） | 建议新增 |
| 4 | 路由：`decide: "local"` + 拿不准才上云；峰时 `peak_api_min_share: 7.5` / 谷时 `5.0` / `api_floor: 4.5` / `defer_to_offpeak: true`（最长 `defer_max_hours: 12`）；**provider 不在 `providers_text` 峰谷清单时（如 bigmodel）不受峰谷门槛影响** | 想把 bigmodel 也卡谷时 → 把它加进 `providers_text`（★待拍板） |
| 5 | 本地定稿为主，云端定稿谷时；云端回退本地 | `llm.roast_enabled: true`、`fact_check.enabled: false`、`link_policy.cloud_review_enabled: false`、`local_review_enabled: true`、`expand_short_links: true`、`unknown_action/on_unreachable: "review"` |
| 6 | 终审/链接本地/落库/通知 | `review.default_mode: "full"`、`review_under_threshold: false` |
| 7 | 定时攒批/摘要（`digest_tick`）；美图类进 `batch_categories` 攒批 | `review.sensitive_kinds` 全 8 类 |
| 8 | 发布全闸门（时段/中转/去重/策略/热聊） | 热聊默认 `flood_threshold_screens: 3.0`、`overflow_action: "card"` |
| 9 | 维护 | `published_light_days: 60`、`published_audit_days: 365`、`target_index.max_rows: 30000` |

### 4.4 三档对照（同一节点上的差异）

| 阶段 | 主云端 | 主本地 | 均衡白嫖 |
|---|---|---|---|
| 1.4 拆分闸 | 跳过/粗拆（无本地 VLM） | 启用（VLM 逐张+缓存） | 启用 |
| 2 本地视觉兜底 | 关（云端看图） | 开（全量） | 开（短配文/OCR 空时） |
| 2 梗图搜索 | 关 | 开（免费搜索） | 开 |
| 3 本地打分 | heuristic 兜底 | VLM 联合复核 | VLM 联合复核 |
| R2 低质拦截 | 云端 worth 判 | ★本地 worth 直接拒 | ★本地 worth 直接拒 |
| 4 路由 | anytime，2.0 分起全送云端 | local 定稿，9.0/7.5 门槛，谷时才送 | local 定稿，7.5/5.0，谷时才送 |
| 5 云端带图 | `always`，2 张 / `llm_max_images:3` | `auto`，1 张 | `auto`，1 张 |
| 5 吐槽/查真假 | 吐槽开、查真假开 | 都关 | 吐槽开、查真假关 |
| 5 链接云端复核 | 可开 | 关 | 关 |
| 7 攒批 | 关（即时） | 建议开定时 | 摘要/攒批 |
| 花钱点 | 每条都花 | 仅拿不准的谷时 | 拿不准的谷时 + 吐槽 |

---

## 5. 结论与待拍板项

1. **流程位置总体合理**：早退（0-token 硬丢 → 7.x 侦察）→ 本地打分 → 路由 → 云端 → 终审 → 发布闸门的分层是对的；安全判定（7.5）放在打分前、终审合并，避免「先判分后拦」。
2. **建议调整（不改逻辑，只改顺序/省成本）**：
   - **R1**：0-token 硬丢闸（7.1/7.1b/7.2/7.3/7.34b/表情包）提到拆分闸之前；
   - **R2**：本地 `worth=false` 在路由前直接 `rejected_low`，不再上云（同时解决你问的「本地 6 分为什么还上云」）；
   - **R3**：把链接抽取做 hint 放进 9.2 云端上下文，避免二次云端复核；
   - **R5**：`_policy_llm_hits` 结果缓存；
   - **R6**：安全预筛超过 `safety_vl_max_images` 的图标「未逐张」保守转审（可配）。
3. **待你拍板**：
   - R2 是否现在就做（会影响 `decide=auto` 下"本地判低质但仍想云端复看"的场景）；
   - `balanced` 是否把 `bigmodel` 加进 `offpeak.providers_text`（让云端定稿也卡谷时）；
   - #2018（本地 8 分 → 云端 5 分）：选 a) `decide=local`、b) 改 `llm.system_prompt` 美图分数要求、c) 调二次元美图门槛；
   - R6 是否开启「未逐张判的图保守转审」。

> 以上 4 节的流程图与对照表可先作为「照单据」核对；待拍板后再动代码。
