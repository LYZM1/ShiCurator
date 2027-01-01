# 2027-01-01 晚间轮：查真假锚定闸 + 攒批刷屏修复 + 报错日志 + API 列表排序

## 1. 攒批中「不查」日志刷屏（#2799 一小时刷 692 条）

**现象**：17:17 起 `[fact] #2799 不查：分类/标签不具事实属性` 每 ~3 秒刷一条（#2799 692 次、#2800 150 次）。

**根因**：攒批发送循环每个 tick（~3s）对暂扣行重跑 `_fact_prepare_row(攒批发送前)`；「分类/标签不具事实属性」这个结论（verdict=disabled）从不落库，300s 缓存永远不命中 → 每个 tick 重新判 + 重新打日志。抽取没有重复（没烧 token）。

**修复**（`shicurator.py` `_fact_prepare_row`）：disabled/skip 结论也落库（`extra.fact = {verdict:"不适用", basis, silent:true, checked_at}`），走既有 300s 缓存短路；`fact_check` 总开关关闭时的 disabled **不**落库（避免每 3s 白写库）。顺带修：`_fact_entry_from_gate` 的 not_applicable 结论补上 `checked_at`（原来没有，缓存同样永不生效——这是「不适用」行反复重抽取的隐患）。

## 2. 查真假第四例：辅证「事件锚定」（判真必须有一条支持链接读到过正文）

**案例**：核心事件「家长用AI技术生成视频，让已去世的儿子在视频里为自己道歉」判「真」，3 条支持链接（新浪看点/凤凰/财富中文网）全是「AI 复活逝者」同类技术报道，锚不到这次具体事件；模型自填 `credibility=权威媒体首发/first_hand=true`，但 read_full 纠正后 `read_full=false`——**支持链接一条正文都没抓到，纯凭标题/摘要判的支持**。

**修复**（两层，按「通用不一刀切」原则只加了一条硬口径）：
- 提示词（`_FACT_JUDGE_SYS`）加「事件锚定」条：链接算「支持」的前提是报道了**这次**具体事件（同一当事人/同一情节）；只讲同类技术/现象/背景的 match=无关、scope=主题；part 写网页实际看到的细节，不许照抄核心事件原文。
- 代码硬闸（`_fact_judge_with`）：判「真」且所有支持链接都没读到正文（无 body）→ 降为存疑，成立部分转「未核验」，不抄模型原「支持」理由。与引语硬闸同构：宁可「未核验」不可「假真」。半真半假/半真半存疑的成立部分维持原「直接来源」要求，不再加严。

**实测数据佐证**：#2806（AI 儿子）与 #2812（票房盘点）两次判「真」的 `read_full` 纠正后都是 false——提示词口径模型理解得再好，没正文就是锚不住。

## 3. 云端报错日志带平台/模型

- `[llm] API 报错 (429): ...` → 现在带 `｜智谱/glm-4.6v-flash @ https://open.bigmodel.cn/api/paas/v4｜变体:关思考｜原文`（池子里谁挂的、哪个变体挂的一眼可见）。
- `_link_cloud_chat`（查真假云端链路）的 `云端全部不可用：HTTPError` → 现在带 `智谱/glm-4.6v-flash @ https://...: HTTPError`。

## 4. config.yaml 补 appeal 键（上轮遗漏）

上轮复核放行只改了 `sc_config.py`（靠默认值 true/6.0 在工作），`config.yaml` 漏了键，违反「配置键四处一致」。补上 `share.appeal_enabled: true`、`share.appeal_min_score: 6.0`。

## 5. API 列表行首排序按钮

面板「API 列表」每行最前加 ↑/↓ 窄列（~22px，两键叠放；首行 ↑ 置灰、末行 ↓ 置灰）。选点击按钮而不是拖拽：左栏水平空间有限、行数少、表单内拖拽易误触。改动：`web/app.js`（apiListEditor + 表头对齐空列）、`web/style.css`（网格加 22px 列 + `.api-mv` 样式 + 移动端横排）。

## 测试

- 新增 `tests/test_20270101_fact_anchor_gate.py`（4 项）：无正文判真降存疑、有正文判真保留、存疑不受影响、not_applicable 带 checked_at。
- `tests/test_20270101_fact_quote_gate.py` 两个「判真保留」用例按新口径补正文证据（判真需要读到正文）；`tests/test_20270101_share_appeal.py` 补 config.yaml 键后恢复通过。
- 全部查真假/复核/探活回归通过；`node new Function(app.js)` 语法通过。
