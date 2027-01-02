# 2027-01-02 D-030e：页内右下角「▲ 顶部」不显示修复

## 问题

用户反馈：参数页 / 本机模型页右下角「▲ 顶部」没完成，界面上看不到按钮。

## 根因

用户要的两个位置是「本地模型」页的左右两栏（`@image#1` 右栏=本地模型参数、`@image#2` 左栏=本机模型/体检/判图漏斗），两栏各自独立滚动（`.lm-left` / `.lm-right`，CSS 注释写明「左右各自独立滚动」）。旧实现两处都错：

1. 把「参数页」误当成「定制化内容处理策略」页（`pane-cp`），滚动容器还写成 `.config-body`（那是左栏参数配置的滚动容器，不在 `pane-cp` 内）→ `pane._btSc` 退回到 pane 自身，`scrollTop` 恒 0，永不显示。
2. `pane-models` 只认 `#models` 当滚动容器；但宽屏下 `#models { overflow: hidden }`，真正滚的是 `.lm-left` / `.lm-right` → 也永不显示（且按钮只有一个，无法分别回两栏顶部）。

实测（headless Edge）：cp 页 `#cp-page` 的 scrollHeight 837 / clientHeight 413 却在滚 `#pane-cp`（scrollTop 0）；models 页 `#models` computed overflowY = hidden。

## 修复（`web/app.js` 重写该 IIFE）

- **本地模型页 `#pane-models`**：创建 3 个按钮——左栏（本机模型）一个、右栏（本地模型参数）一个、窄屏整页滚动的兜底一个：
  - 左/右栏按钮按 `getBoundingClientRect` 贴到**各自栏的右下角**（绝对定位在 pane 上，不随内容滚动），滚动超过 300px 才显示；
  - 点击只滚回各自栏顶部（左栏点击不影响右栏，反之亦然）；
  - 窄屏（≤1080px）媒体查询把 `.lm-left/.lm-right` 变 `overflow: visible`、`#models` 变 `overflow-y: auto` → 此时用兜底按钮放 pane 右下、滚 `#models`。
- **定制化内容处理策略页 `#pane-cp`**：滚动容器改用 `#cp-page`（顺手修好；如不需要可撤）。
- 滚动容器判定：`getComputedStyle(el).overflowY` 为 auto/scroll 且 `scrollHeight > clientHeight + 2`；`tick`（800ms）+ 捕获阶段 scroll + resize 刷新。

## 验证

- `node --check web/app.js` 过；`tests/test_20270102_pane_backtop.py`（新增）过；`tests/test_20270102_bench_search.py`、`tests/test_20261230_param_search.py` 过。
- headless Edge 实测（1600×1000）：cp 页滚 424 → 按钮显示在 pane 右下（边距 ~15px）；models 页左栏滚 600 → 左按钮显示在左栏右下（right 853 vs 栏右 865.7，bottom 912.6 vs 栏底 929.6）；右栏滚 600 → 右按钮显示在右栏右下（right 1562 vs 栏右 1575）；点右按钮后右栏 scrollTop=0、左栏保持 600。截图 `shots/pane_bt.png`。
