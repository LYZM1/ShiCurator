# D-029 · 集中搬运整包转审后成员不再被补采重判（2027-01-02）

## 现象（用户实测）

`00:19` 旺仔码头 PHOEBE_SAMA 连发 13 条 → 命中集中搬运闸 → **#2874 整包转审核群**（不调云端，0 token，符合设计）。
`00:22` 补采触发：`翻回 200 条，时间窗内 16 条，补进流程 9 条（01-01 23:37 之后）` → 同一批成员被**重新喂进判定流程**：
逐条跑本地 VLM 联合复核 + 云端定稿（#2875 二次元图 2 分、#2876 见闻 6 分、#2877 成套 8 分、#2878/#2879 低质 4 分…），整包转人工白转了。

## 根因

`sc_aggregate._flush` 闸 A 返回的整包事件 `base = evts[0]`（只取第 1 条做外壳）；
`_handle_flood_bundle` 留痕也只落**一条** raw_messages（source_msg_id = 第 1 条的协议端 id）。
其余 12 条成员既不在 `raw_messages`、也不在 `seen_messages`：
补采判断「这条处理过没有」靠 `_source_ids(group)`（`SELECT source_msg_id FROM raw_messages WHERE source_group=?`）→
成员全部判成「没处理过」→ 按漏采重新进流程。

## 修复（最小改动，两处）

1. `sc_aggregate.py` 闸 A 触发时把成员协议端消息 id 带进 `flood.member_ids`（纯内存，不碰 DB）。
2. `shicurator._handle_flood_bundle` 留痕时逐条落 **flood_member 墓碑行**：
   - 只有 source_msg_id / source_group / sender / status，**没有候选**（内容已在整包合并卡里）；
   - `msg_hash = "flood_member:<id>"`（raw_messages.msg_hash 有 UNIQUE 约束，全填 "" 会撞）；
   - INSERT 前先 SELECT 查重，重复处理不翻倍；
   - 第 1 条成员不用落墓碑——整包本体行（flood_review）的 source_msg_id 就是它。

## 验证

- 新增 `tests/test_20270102_flood_tombstone.py`（6 项）：member_ids 覆盖整包全部成员 / 墓碑落库且
  `_source_ids` 全覆盖（补采口径）/ 候选池仍只有整包 1 条 / 重复留痕不翻倍。
- 测试坑：纯文字不聚合开窗（feed 只对带图消息开窗），flood 场景测试消息必须带图。
- 全量 `tests/test_*.py` 除既有 I-014 外全过（152 个）；py_compile 过。

## 明确不做

- 已重判的 #2875~#2879 不回收（已是既成事实，人工可在隔离区处理）。
- 墓碑行不清理：量级极小（每次 flood ≤ 十几行），补采水位线扫过就再也不看这个区间。
