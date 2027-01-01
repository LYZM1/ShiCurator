# 2027-01-01：查真假取消云端知识兜底 / 模型上限 chip 溢出 / 原子内容子图隔离

## 一、云端知识不再做兜底

**用户要求**：「云端知识不再做兜底，免费和 API 都无结果时，只给按查真假的回复格式回复『未核验』+简短原因（卡片也不用了）即可，文案和底层代码逻辑改一下」。

### 根因
- `_fact_gate_run` 有三处 `_fact_cloud_fallback(claim)` 回退（有检索结果但判不出 / 判定模型不可用 / 搜索全挂），该函数调 `_fact_cloud_judge` 让云端模型**无联网、无外部证据**凭已有知识给 真/半真半存疑 等结论；返回 0 条链接、不经引语硬闸和事件锚定硬闸。典型事故：#2860 锦旗搞笑图被判「⚠️半真半存疑」。
- 另有一条遗留路径：`_prompt_ctx` 在 `fact_check.enabled + search.caller=cloud` 时向云端打分 JSON 契约注入 `DEFAULT_FACT_BLOCK` + `fact` 字段，`_fact_of` 会把云端顺手写的 `fact` 落库（同样没有检索证据）。
- 文案层：`sc_config.py` 的「联网搜索方式」「联网查询由谁调用」「查真假」三处 hint 仍写「按复核执行方决定是否用云端知识兜底」「云端知识复核（未联网）」；`sc_linkfetch.search_web` 注释同样过时。

### 改动
| 文件 | 改动 |
|---|---|
| `shicurator.py` | 删除 `_FACT_CLOUD_SYS`、`_fact_cloud_judge`、`_fact_cloud_fallback`；`_fact_gate_run` 三处回退全部改为返回 `unavailable` + 分档原因（`免费搜索与搜索 API 均未找到结果` / `搜索 API 未找到结果` / `免费搜索链未找到结果`）；`_fact_mode_label` 不再输出「云端知识复核（未联网）」、`_FACT_MODE_LABELS` 去掉该标签；`_prompt_ctx` 不再注入 `fact_block/fact_fmt`（`DEFAULT_FACT_BLOCK` 常量保留兼容）；`_fact_of` 固定返回 `{}` |
| `shicurator.py`（回复层） | 新增 `_fact_is_unverified` / `_fact_unverified_text`，`_fact_short_verdict` 对「未核验」改为 `【查真假未完成】未核验：<简短原因>`（basis 剥「未核验原因：」前缀、≤80 字）；`_quote_fact_to_target`、`_fact_cmd_worker`、`_fact_sync_to_source` 三条群内回复路径在「未核验」时**只发一条引用短文本，不发详情合并卡**；`_fact_quote_text` 保持不变（面板/历史详情仍可看完整原因） |
| `sc_config.py` / `sc_linkfetch.py` | 同步三处 hint 与注释：免费与 API 都没结果 → 只回「未核验」+ 简短原因、不发详情卡，不再用云端知识兜底 |
| `tests/test_20261225_fixes.py` | 按新口径更新 `_fact_of` 断言（不再采纳云端无检索 fact） |
| `tests/test_20270101_no_cloud_knowledge_atomic_iso.py` | 新增回归：兜底函数已删、无结果不出云端调用、三档原因文案、三条回复路径零卡片 |

### 口径
- 有检索证据、但判定模型给不出可靠结论或不可用 → 同样落 `unavailable`（未核验 + 简短原因、无卡片、无笼统链接）。
- 「未核验」不拦发布、不扣分，只是查真假旁证插件的诚实降级。

## 二、模型上限 ctx 后面的数字掉出显示框

**现象**：本地模型页「模型上限 ctx 256k」中「256k」掉到 chip 外、压在下一枚「33 层」上。

**根因**：`web/style.css` 有两处 `.chip` 规则——全局 `.chip` 在第 184 行带 `height: 22px`，模型页第 681 行的 `.chip` 只覆盖了字号/内边距/行高，**没有取消固定高、也没禁换行**。`.model-row .mn` 在窄栏里被压窄后，flex 子项 chip 的文字折成两行，第二行「256k」从固定 22px 的框里溢出来。

**修法**：模型页 `.chip` 加 `height: auto; min-height: 22px; white-space: nowrap;`，并给 `.model-row .mq .chip` 加 `flex: 0 0 auto;`——chip 按内容宽度自适应、不折行，栏宽不够就整枚折到下一行。全局 `.chip` 按钮因 `min-height: 22px` 高度不变。

## 三、原子内容「任一子内容被本地判隔离 → 整条隔离」

**用户要求**：「对于有相关性的内容（尤其是原本从发送格式来说就本身具有原子性的内容）来说，只要内容内部的子内容有任意一个被本地流程判隔离了，那后面的子内容就不让云端判了（VLM 判定能过上云门槛的、VLM 未载入等情况），直接该内容整体送去隔离；相关性之外的其他内容照常按流程走」。

**案例**：#2864 一条两图消息，第 1 张本地 VLM 四项「疑似存疑（性暗示）→ 隔离待人工」，第 2 张「误判可能 → 转正常打分/门槛/目标群策略流程」。旧逻辑 `_pre_verdict` 在 `suspect_only` 且非 `confirmed_suspect` 时返回 None，本地分过了 `api_floor` 仍把整条送云端精修，云端又给了 3 分并输出「云端定稿」，既白花 token 又让第 2 张子内容被云端判了一遍。

### 改动（`shicurator.py`）
1. 7.5 本地安全预筛逐图循环：每枚 `layers` 记录 `"hits"` / `"suspect_hits"` / `"isolated"`；新增 `_layer_isolated(ly)` 与 `_sf_isolated_images(sf)`（兼容无 `isolated` 字段的旧数据，按决策文本里的 隔离/拦截/送审/审核群/待人工 兜底）；`sf["isolated_images"]` 落库。
2. 新增路由步骤 **9.-2d**（在 9.-2c 之后、9.-3 之前）：`_atomic_iso_route(route, sf)` 发现任一子图被本地判隔离 → 无论原本是 `api`（本地 VLM 分过上云门槛 / VLM 未载入的启发式升级）、`defer` 还是 `local`，一律压成 `route="local"`、清零 `force_vision`、写明「同一内容第 N 张被本地判隔离 → 整条隔离，其余子内容不送云端」。
3. 9.-3b（低置信疑似交云端复核）与 9.-7（合并记录拆组峰时整组等谷时）加 `and not _iso_imgs`，防止把已隔离内容再翻回云端队列。
4. 9.2 收口兜底：若 `_iso_imgs` 且 `_verdict` 仍没给出 `blocked/quarantined`，强制把 `vd` 改成 `quarantined` 隔离待人工，保证结局不漏。

### 作用域
- 只作用于当前 `process_source_event` 处理的一条原子内容（同一条消息多图 / 图文混排 / 合并转发卡 / 同窗聚合）。
- 其它无关消息、另外的史是各自独立的 `process_source_event`，`sf` 互不影响，照常按原流程走。
