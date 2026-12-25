# -*- coding: utf-8 -*-
"""回归：调度器守护 `_scheduler_guard`（2026-12-25「还是自动关闭了」排查）。

背景：日志里 12-22 08:26、12-24 00:31、12-24 19:44、12-25 10:09 四次出现
「没有 [stop] 停止指令、也没有 [sched] 调度器已停止，就直接 [exit] 开始收尾」的自动退出。
能走到收尾只有两条路：_STOP 被置位（必先打 [stop]），或 scheduler_loop 抛出
except Exception 兜不住的 BaseException（典型 SystemExit）→ finally 顺手把进程收尾。

覆盖：
  [1] 没有停止指令就抛 SystemExit → 自动续跑，不让进程退出
  [2] scheduler_loop 没异常但没 _STOP 就返回 → 同样自动续跑
  [3] 连续 5 次意外中断 → 不再硬撑，走正常停止（置位 _STOP）
  [4] KeyboardInterrupt（Ctrl+C）→ 照旧 _request_stop 收尾
  [5] 源码：main 改用 _scheduler_guard；_graceful_shutdown 无停止指令会留调用栈
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import shicurator as S

_fail = []


def chk(cond, msg):
    if cond:
        print("  ok " + msg)
    else:
        print("  FAIL " + msg)
        _fail.append(msg)


class _Weird(BaseException):
    """模拟非 Exception 的退出信号（和 SystemExit 一样 except Exception 兜不住）。"""


_orig_sleep = S.time.sleep
_orig_sched = S.scheduler_loop
_orig_log = S.log
_logs = []


def _fake_sleep(*_a, **_k):
    pass


def _reset():
    S._STOP.clear()
    S._STOP_REASON = ""
    _logs.clear()


try:
    S.time.sleep = _fake_sleep
    S.log = lambda msg: _logs.append(str(msg))

    print("[1] 无停止指令 + SystemExit → 自动续跑")
    st = {"n": 0}

    def _boom_once():
        st["n"] += 1
        if st["n"] == 1:
            raise SystemExit(0)
        S._request_stop("测试：收到停止")

    _reset()
    S.scheduler_loop = _boom_once
    S._scheduler_guard()
    chk(st["n"] == 2, "SystemExit 后被迫续跑了一次")
    chk(S._STOP.is_set() and S._STOP_REASON == "测试：收到停止", "续跑后收到停止指令才退出")
    chk(any("SystemExit" in x and "自动续跑" in x for x in _logs), "日志里写明 SystemExit 原因与续跑")

    print("[2] 空返回（无异常、无停止指令）→ 同样续跑")
    st2 = {"n": 0}

    def _return_empty():
        st2["n"] += 1
        if st2["n"] >= 2:
            S._request_stop("测试：第二次")

    _reset()
    S.scheduler_loop = _return_empty
    S._scheduler_guard()
    chk(st2["n"] == 2, "空返回一次后被迫续跑，第二次才停")
    chk(any("未收到停止指令的情况下返回" in x for x in _logs), "日志说明空返回原因")

    print("[3] 连续 5 次意外中断 → 放弃续跑、按停止收尾")
    st3 = {"n": 0}

    def _always_weird():
        st3["n"] += 1
        raise _Weird("坏掉了")

    _reset()
    S.scheduler_loop = _always_weird
    S._scheduler_guard()
    chk(st3["n"] == 5, "跑满 5 次才放弃")
    chk(S._STOP.is_set() and S._STOP_REASON == "调度器反复意外中断", "放弃时按停止收尾")
    chk(any("连续 5 次意外中断" in x for x in _logs), "日志写明放弃原因")

    print("[4] KeyboardInterrupt → 照旧走停止收尾")

    def _kb():
        raise KeyboardInterrupt

    _reset()
    S.scheduler_loop = _kb
    S._scheduler_guard()
    chk(S._STOP.is_set() and S._STOP_REASON == "Ctrl+C", "Ctrl+C 触发 _request_stop，不自动续跑")

    print("[5] 源码：main 用 _scheduler_guard；收尾无停止指令会留调用栈")
    src = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
    chk("_scheduler_guard()" in src.split("def main()")[1], "main 调 _scheduler_guard")
    chk("未收到停止指令就进入收尾" in src, "_graceful_shutdown 无停止指令留栈")
finally:
    S.time.sleep = _orig_sleep
    S.scheduler_loop = _orig_sched
    S.log = _orig_log
    S._STOP.clear()
    S._STOP_REASON = ""

if _fail:
    print("FAILED: %d" % len(_fail))
    sys.exit(1)
print("ALL OK")
