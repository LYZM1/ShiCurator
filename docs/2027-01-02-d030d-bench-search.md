# 2027-01-02 D-030d：左侧配置栏搜索纳入「模型准确性测试」页按钮

## 背景

用户要求：模型准确性测试的相关按钮也加入左侧配置栏搜索的范畴（直接改）。

## 改动

- `web/app.js`
  - 新增 `_BENCH_ENTRIES`（30 条）：跑测页按钮 / 入口（说明折叠、天梯榜、刷新、四个引擎切换、只重跑没达标的、开始/停止跑测、导入样本、导入所选图片、按消息号导入原始消息、多图拆分开关、相关性组、样本搜索、五个来源筛选 chip、批量操作条全部按钮）。
  - `_paramIndex()` 把按钮条目并入索引（`kind: "button"`，`page: "bench"`，`secTitle: "模型准确性测试 · 按钮与入口"`）；`_paramMatch` 搜索 haystack 增加同义词 `kw`。
  - 新增 `locateBenchEntry()`：切到跑测页（已在跑测页时不整页重渲染）→ 等渲染 → 弹窗内按钮先点对应入口打开弹窗（`-open` ↔ `-pop` 映射）→ 滚动到按钮 + `.bench-locate` 高亮 + toast「已定位到按钮」；批量条等需勾选才出现的按钮若当前隐藏，toast 说明「先在样本表勾选样本」。
  - 搜索结果渲染：按钮条目标「模型准确性测试 · 按钮」；head 文案「共 N 个匹配项」；tip 说明参数 / 按钮两种定位；空态提示「没有匹配的参数或按钮」。清空搜索时一并移除 `.bench-locate`。
  - 不点击「开始跑测」等有副作用的按钮，只定位 + 高亮（弹窗入口除外——打开弹窗无副作用）。
- `web/style.css`：`.bench-locate`（复用 `param-locate-pulse` 闪烁 + outline 高亮）、`.pr-pg-btn`（按钮标签配色）。
- `tests/test_20270102_bench_search.py`（新增）：条目数量、定位分支、文案、CSS、所有条目的 id / data 属性选择器在页面模板中真实存在的校验。

## 验证

- `node --check web/app.js` 过；`tests/test_20270102_bench_search.py`（30 个按钮条目选择器校验）过；`tests/test_20261230_param_search.py` 回归过。
- headless Edge 实测：搜「开始跑测」→ 1 个匹配项 → 点击跳转 bench 页、`#bench-start` 高亮、toast 正常；搜「导入所选图片」→ 自动打开导入弹窗并高亮按钮；搜「建新组」→ 批量条隐藏时 toast 提示先勾选样本。
