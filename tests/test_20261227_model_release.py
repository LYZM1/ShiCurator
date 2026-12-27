# -*- coding: utf-8 -*-
"""2026-12-27 第 2 轮（用户 20:29/20:30 反馈）回归测试：

1. sc_models 的 pid 文件/llama 日志路径在项目根内（原来多退了一层 → 写到项目父目录，
   pid 文件根本不在项目 data/ 里，认领/清理逻辑形同虚设）。
2. pid 文件丢了也能按「端口日志 + build_cmd 命令行」认领搬屎自己拉起的 llama-server。
3. Server.stop() 不会在没握住进程时把仍存活的 pid 文件删掉。
4. 面板本地模型页：删掉两块提示块；任何状态都有「释放模型」按钮。
5. 「达标待投」显示待投原因（_disp_with_hold / _pending_hold_why）。
6. model_unadopt/model_release：自家进程停掉（含遗留兜底）、外部服务只断开。
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import sc_models  # noqa: E402

n_ok = n_fail = 0


def chk(cond, msg):
    global n_ok, n_fail
    if cond:
        n_ok += 1
        print(f"  [ OK ] {msg}")
    else:
        n_fail += 1
        print(f"  [FAIL] {msg}")


def read(p):
    with open(os.path.join(ROOT, p), "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


print("[1] pid/日志路径在项目根内")
chk(sc_models._ROOT == ROOT, f"_ROOT 是项目根（实际 {sc_models._ROOT}）")
chk(sc_models._PIDFILE == os.path.join(ROOT, "data", "local_server.pid"),
    f"_PIDFILE 在项目 data/ 下（实际 {sc_models._PIDFILE}）")
chk(os.path.join(ROOT, "logs", "llama-server-1234.log") in sc_models._llama_log_paths(1234),
    "_llama_log_paths 优先查项目 logs/")
chk(os.path.join(os.path.dirname(ROOT), "logs", "llama-server-1234.log") in sc_models._llama_log_paths(1234),
    "_llama_log_paths 兼容旧版父目录 logs/")
sm_src = read("sc_models.py")
chk("_ROOT = os.path.dirname(os.path.abspath(__file__))" in sm_src, "sc_models 用 _ROOT（不再 dirname 两层）")

print("[2] pid 文件丢失时按日志+命令行认领")
_old = (sc_models._llama_log_paths, sc_models._llama_pid_on_port, sc_models._pid_alive,
        sc_models._write_pid, sc_models._read_pid)
_td2 = tempfile.mkdtemp(prefix="sc_log_")
_logf = os.path.join(_td2, "llama-server-1234.log")
with open(_logf, "w", encoding="utf-8") as f:
    f.write("fake")
try:
    sc_models._llama_log_paths = lambda port: [_logf]
    sc_models._llama_pid_on_port = lambda port: 42424
    sc_models._pid_alive = lambda pid: pid == 42424
    sc_models._write_pid = lambda pid, port, host="127.0.0.1": None
    sc_models._read_pid = lambda: {}
    pid = sc_models._owned_pid_for_port(1234)
    chk(pid == 42424, f"日志存在 + 命令行匹配 → 认领为自家进程（返回 {pid}）")
    # 没有日志文件 → 不认领（避免误杀 LM Studio 同名进程）
    sc_models._llama_log_paths = lambda port: [os.path.join(ROOT, "logs", f"no-such-{port}.log")]
    chk(sc_models._owned_pid_for_port(1234) == 0, "没有对应端口日志 → 不认领")
finally:
    (sc_models._llama_log_paths, sc_models._llama_pid_on_port, sc_models._pid_alive,
     sc_models._write_pid, sc_models._read_pid) = _old

print("[3] Server.stop 不误删仍存活的 pid 文件")
_old_pid, _old_alive = sc_models._PIDFILE, sc_models._pid_alive
_td = tempfile.mkdtemp(prefix="sc_pid_")
try:
    sc_models._PIDFILE = os.path.join(_td, "local_server.pid")
    with open(sc_models._PIDFILE, "w", encoding="utf-8") as f:
        f.write('{"pid": 55555, "port": 1234}')
    sc_models._pid_alive = lambda pid: True
    srv = sc_models.Server()
    srv.proc = None
    srv.owned_pid = 0
    srv.external = False
    srv.stop()
    chk(os.path.exists(sc_models._PIDFILE), "stop() 没握住进程且 pid 仍存活 → 保留 pid 文件")
    sc_models._pid_alive = lambda pid: False
    srv.stop()
    chk(not os.path.exists(sc_models._PIDFILE), "pid 对应进程已死 → 清掉 pid 文件")
finally:
    sc_models._PIDFILE, sc_models._pid_alive = _old_pid, _old_alive
    try:
        os.remove(os.path.join(_td, "local_server.pid"))
    except OSError:
        pass

print("[4] 本地模型页：删提示块 + 释放模型按钮")
appjs = read("web/app.js")
chk("一个本地模型兼任全部角色" not in appjs, "「一个本地模型兼任全部角色」说明块已删")
chk('if (!_mergeLive) host.appendChild(live)' not in appjs,
    "未接管时的「检测到本地服务，但尚未接管」块不再单独显示")
chk('mkBtn("释放模型"' in appjs and 'doModel("model_unadopt"' in appjs,
    "工具条有「释放模型」按钮（调 model_unadopt）")
chk("const _localUp = !!(srv.running || st.ok || st.online || st.base || _run.base);" in appjs,
    "「释放模型」不再只在已接管时出现（未接管/遗留服务也能点）")
chk("正在释放模型…" in appjs, "toast 文案改为「正在释放模型…」")

print("[5] 达标待投 · 待投原因")
import shicurator as S  # noqa: E402

S._cfg = {"max_publish_per_day": 8, "max_per_source_per_day": 2}


class _Row(dict):
    pass


_row = _Row(defer_reason="", category="搞笑", source_group=123, status="pending")
chk(S._disp_with_hold("达标待投", _row).startswith("达标待投 · "),
    f"待投原因拼在「达标待投」后面（{S._disp_with_hold('达标待投', _row)}）")
chk(S._disp_with_hold("已投", _row) == "已投", "其它状态原样返回")
_row2 = _Row(defer_reason="等谷时", category="搞笑", source_group=123, status="pending")
chk(S._pending_hold_why(_row2) == "等谷时", "条目自己的 defer_reason 优先")
sc_src = read("shicurator.py")
chk("_disp_with_hold(disposition_of(" in sc_src, "candidates_page/quarantine_page 使用了 _disp_with_hold")
chk("急停中（发 /恢复 继续）" in sc_src and "不在可投时段" in sc_src,
    "待投原因涵盖急停/演练/时段")

print("[6] 释放模型动作：停自家/兜底/不杀外部")
un_idx = sc_src.find('if name in ("model_unload", "model_unadopt", "model_release"):')
un_blk = sc_src[un_idx:un_idx + 2600]
chk("sc_models.cleanup_stale()" in un_blk, "未接管时也兜底清理搬屎遗留 llama-server")
chk("_was_external and not _stale" in un_blk, "真正的外部服务只断开不杀")
chk('"已释放模型"' in un_blk and '"已取消接管"' in un_blk, "分别返回「已释放模型」/「已取消接管」")

print()
print(f"全部通过（{n_ok} 项）" if not n_fail else f"失败 {n_fail} / 共 {n_ok + n_fail} 项")
sys.exit(1 if n_fail else 0)
