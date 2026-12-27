# -*- coding: utf-8 -*-
"""回归：关页面才停进程，切后台/长时间不动不许停。

用户原话：「我 45 秒没动页面，搬史会自己停止吗？？这不行哦」。

旧实现只按「45 秒没收到心跳」判死。浏览器会把后台标签页的 setInterval
节流到每分钟一次，所以人切去看个视频，回来发现引擎已经自己停了。

现在的口径（2026-12-23 掉线修复后）：
  · 心跳超时（前台 3 分钟 / 后台 6 小时）只清标签页记录，**永不据此停引擎**——
    浏览器的睡眠标签页/内存节省会把页面冻结卸载，心跳停了但人并没有关页面；
  · 只有前端在 beforeunload 里明确发 bye（真关标签页/关浏览器），
    且一个标签页都不剩、过了 BYE_GRACE 秒，才退出；
  · 刷新时新页面在 boot() 第一行就报到，3 秒宽限内取消退出。
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_panel


def run_case(name, tabs, wait, expect_shutdown, bye_grace=1):
    sc_panel.BYE_GRACE = bye_grace
    sc_panel.EXIT_GRACE_VISIBLE = 180
    sc_panel.EXIT_GRACE_HIDDEN = 6 * 3600
    fired = []

    def shutdown(reason):
        fired.append(reason)

    sc_panel.HOOKS["shutdown"] = shutdown
    sc_panel.HOOKS["get_cfg"] = lambda: {"panel": {"exit_on_close": True}}
    now = time.monotonic()
    sc_panel.HB.clear()
    sc_panel.HB.update({"seen": True, "tabs": {}, "empty_since": 0.0, "closed": set()})
    for tid, info in tabs.items():
        if tid == "__empty_since__":
            continue
        sc_panel.HB["tabs"][tid] = {"last": now - float(info.get("age", 0)),
                                    "hidden": bool(info.get("hidden"))}
    if tabs.get("__empty_since__"):
        sc_panel.HB["empty_since"] = now - float(tabs["__empty_since__"])

    t = threading.Thread(target=sc_panel._watch_close, daemon=True)
    t.start()
    time.sleep(wait)
    got = bool(fired)
    assert got == expect_shutdown, (
        f"{name}：期望 {'退出' if expect_shutdown else '不退出'}，实际 {'退出' if got else '没退出'}")
    print(f"    ✓ {name} → {'退出' if got else '继续跑'}")


def main():
    print("== 页面存活判定 ==")
    # ① 前台标签页刚报过到：绝不能退
    run_case("前台刚报到", {"a": {"age": 5}}, 2.0, False)
    # ② 后台标签页 10 分钟没心跳（浏览器节流）：仍然不能退
    run_case("后台标签页 10 分钟没心跳", {"a": {"age": 600, "hidden": True}}, 2.0, False)
    # ③ 后台标签页 2 分钟没心跳（旧实现 45 秒就杀了）：不能退
    run_case("后台标签页 2 分钟没心跳", {"a": {"age": 120, "hidden": True}}, 2.0, False)
    # ④ 前台标签页心跳超 3 分钟（睡眠标签页/页面冻结/崩溃）：只清记录，不停引擎
    run_case("前台标签页超 3 分钟没心跳", {"a": {"age": 400}}, 2.5, False)
    # ④b 后台标签页超 6 小时没心跳（浏览器冻结了一夜）：不停引擎
    run_case("后台标签页超 6 小时没心跳", {"a": {"age": 7 * 3600, "hidden": True}}, 2.5, False)
    # ⑤ 关了页面（bye）：tabs 已空，过了宽限就退
    run_case("页面关闭后 1 秒", {"__empty_since__": 2}, 2.5, True)
    # ⑥ 刷新中（刚空，还没过宽限）：不退
    run_case("刚空不到宽限", {"__empty_since__": 0.05}, 0.6, False)

    # ⑦ 刷新：bye 之后宽限内新页面报到 → 取消退出
    fired = []
    sc_panel.BYE_GRACE = 1
    sc_panel.HOOKS["shutdown"] = lambda reason: fired.append(reason)
    sc_panel.HOOKS["get_cfg"] = lambda: {"panel": {"exit_on_close": True}}
    now = time.monotonic()
    sc_panel.HB.clear()
    sc_panel.HB.update({"seen": True, "tabs": {}, "empty_since": now - 0.5, "closed": set()})
    threading.Thread(target=sc_panel._watch_close, daemon=True).start()
    time.sleep(0.3)
    sc_panel.HB["tabs"]["new"] = {"last": time.monotonic(), "hidden": False}
    sc_panel.HB["empty_since"] = 0.0
    time.sleep(1.5)
    assert not fired, f"刷新报到后不应退出，实际退出：{fired}"
    print("    ✓ 告别后宽限内新页面报到 → 继续跑")
    print("\n全部通过")


if __name__ == "__main__":
    main()
