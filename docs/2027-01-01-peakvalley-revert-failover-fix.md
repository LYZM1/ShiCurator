# 2027-01-01：峰谷调度回退重做（接入既有 offpeak 配置）+ 换家日志修复 + 双实例防误杀

## 背景

用户指出（D-023 的方向错了）：

1. **峰谷调度是重复建设**——项目本来就有完整的峰谷调度配置（面板「峰谷调度」段：
   `offpeak.enabled` 总开关 / `offpeak.providers_text` 只在这些云端接口上启用峰谷 /
   `offpeak.cloud_policy` 什么时候送云端 / `offpeak.windows_text` 谷时段列表）。
   D-023 在 API 行上又造了一套第 5 段「谷时可用窗」，纯重复。**回退**。
2. 用户的本意只是：**兜底 API 恰好是有峰谷调度的 API 时，也要遵循峰谷调度的安排**
   （峰段不调、已抓好的本地数据保留，等谷时或原优先 API 恢复）。

顺带查清并修复了两个线上问题：

3. **换家日志一次都没打过**（19:56 #2820 / 20:00 补番群：glm-4.6v-flash 429 后换家成功，
   日志里却既没有「→ 换下一家」也没有「改用 X 响应成功」）——D-021 把记账块
   （note_failure / _fail_n / 换下一家日志）缩进在**变体循环里**，429 的 `break` 直接
   跳过了它；只有「JSON 解析失败」这条异常路径会走到。挪到变体循环之外（候选循环内），
   break 和变体耗尽两条路都如实记账。
4. **20:00–20:25 本地 VLM 全断**：20:00:27 第二个搬屎实例（--panel-only，面板 8798）启动，
   它的「启动清理」把正在服役的 llama-server #52780 当「遗留」杀了 → 主实例那几分钟
   全走「规则初筛 + 云端定稿」。现在启动清理前先探面板：--panel-only 模式、或主实例
   还在线（面板端口 /api/health 通）→ 跳过清理，不动正在服役的 llama-server。

## 现在的峰谷兜底口径（D-024）

- `llm_score` / `_link_cloud_chat` 换家循环里，每个候选先问 `sc_pricing.cloud_timing`：
  峰谷总开关开着 + `cloud_policy=offpeak_only` + 这家接口在 `providers_text` 清单
  （空=全部）+ 当前是峰段 → 本轮不调用，日志 `[llm]/[fact] 峰谷调度：X 当前为峰段 → 本轮不调用`。
- 峰谷关着 / anytime / 接口不在清单 → `cloud_timing` 恒为 now，行为与以前完全一致
  （当前生产配置 offpeak.enabled=false + providers_text=deepseek，智谱这类不受影响）。
- 已抓好的查真假检索证据本地保留 30 分钟（D-022 的 `_FACT_RESEARCH_CACHE`，不变）。

## 回退清单（D-023 第 5 段方案全部撤除）

- `sc_vlmapi.py`：parse 的 hours 段解析、`_HOURS_RX`、`in_hours()`、call_order 的
  `_in_window` 打标——全部删除。
- `shicurator.py`：llm_score / _link_cloud_chat 的 `_in_window` 跳过——改为问 sc_pricing。
- `web/app.js` / `web/style.css`：谷时段输入列、表头、序列化、网格列宽——恢复。
- `sc_config.py`：API 池 hint 里的第 5 段说明——删除。

## 测试

- `tests/test_20270101_peak_hours.py` 重写（5 项）：峰段跳过 / 峰谷关不误伤 /
  查真假兜底跳过 / 全峰段按云端全挂报错 / 检索缓存 30 分钟。
- `tests/test_20270101_failover_log.py` 新增（3 项）：429→换家成功两条日志都在 /
  全部失败打候选数+兜底 / 变体耗尽路径不提前记账。
- `test_link_cloud_chat` / `test_prompt_and_usage` / `test_screenshot_label` 的 mock cfg
  补 `offpeak.enabled=False`（峰谷关着，与生产 config.yaml 一致；否则 cloud_timing
  默认按 offpeak_only+当前峰段把候选全跳了）。
- 全家族回归：除 `test_e2_flow.py`（既有失败 I-014，已验证与本轮无关）外全过。

## 遗留观察

- #2817（抖音评论区 galgame 梗判 4 分低质）：本地 4B（4.0 分「纯吐槽段子」worth=false）
  与云端 glm-4.6v-flash（5 分 worth=false）双双没 get「按暂停自己念台词」的笑点；
  punch 轨反而抓对了（群体梗 ok=true）但 punch 只落库不投票。复核放行（D-019）又只覆盖
  ≥6 分被压的件，5 分够不着。待拍板：punch.ok 且笑点类时也走一次复核放行（不限 6 分线）。
- 谷时到了主动定时重判+补发结论的队列仍未做（重触发靠重新触发+缓存接住）。
