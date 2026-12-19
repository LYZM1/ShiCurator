# -*- coding: utf-8 -*-
"""SnowLuma ↔ 搬屎 参数自动同步（启动搬屎.bat 每次启动时自动跑）

以 SnowLuma 的 onebot_*.json 为准（端口 + 令牌），把搬屎 config.yaml 里的
snowluma_ws / snowluma_token 改成和它一致——用户从此不用手动同步两边。

只做三件事：
1. 找 SnowLuma 的安装目录（环境变量 SNOWLUMA_DIR > 本目录 snowluma_dir.txt >
   常见位置自动探测：%LOCALAPPDATA%\\SnowLuma、各盘根目录及一级目录下的 SnowLuma）
2. 读 onebot_*.json 里 wsServers[0] 的 port / accessToken
3. 把 config.yaml 的 snowluma_ws 改成 ws://<host>:<port>、snowluma_token 改成那个令牌
   （config.yaml 用正则只改值那一行，注释原样保留——yaml.safe_dump 会把全部注释冲掉）

--find-dir：只打印找到的 SnowLuma 安装目录（给 启动搬屎.bat 用），找不到返回 1。
--wait 参数：顺便等 SnowLuma 的网页控制台端口就绪（QQ 登录在那里），
超时返回 1 但不阻塞启动——搬屎的 OneBot 客户端自己每 3 秒重连。
"""
import json
import os
import re
import socket
import string
import sys
import time
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
CFG = HOME / "config.yaml"
# SnowLuma 网页控制台端口（runtime.json 的 webuiPort；改了那边要同步改这里）
WEBUI_PORT = 5099
# OneBot 正向 WS 端口：这才是搬屎真正要连的。注意它要等 QQ 客户端上线才监听，
# QQ 没开就一直拒连——所以这里只能「等一等」，等不到不阻塞启动。
ONEBOT_PORT_FALLBACK = 3001


def find_snowluma_dir():
    """找一个真实存在且带 index.mjs 的 SnowLuma 安装目录；找不到返回 None。"""
    cands = []
    env = os.environ.get("SNOWLUMA_DIR")
    if env:
        cands.append(Path(env))
    note = HOME / "snowluma_dir.txt"
    if note.is_file():
        try:
            line = note.read_text(encoding="utf-8-sig").splitlines()[0].strip()
            if line:
                cands.append(Path(line))
        except Exception:  # noqa: BLE001
            pass
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands += [Path(la) / "SnowLuma", Path(la) / "Programs" / "SnowLuma"]
    cands.append(Path.home() / "SnowLuma")
    if os.name == "nt":
        for letter in string.ascii_uppercase:
            root = Path(f"{letter}:\\")
            try:
                if not root.exists():
                    continue
            except OSError:
                continue
            cands.append(root / "SnowLuma")
            try:
                for sub in root.iterdir():
                    if sub.is_dir():
                        cands.append(sub / "SnowLuma")
            except OSError:
                pass
    for p in cands:
        try:
            if (p / "index.mjs").is_file():
                return p
        except OSError:
            pass
    return None


def _load_onebot():
    """返回 (wsServers[0], 来源文件路径)；找不到返回 (None, 原因)。"""
    sdir = find_snowluma_dir()
    if not sdir:
        return None, "没有找到 SnowLuma 安装目录（可在本目录 snowluma_dir.txt 写一行路径，或设环境变量 SNOWLUMA_DIR）"
    cdir = sdir / "config"
    if not cdir.is_dir():
        return None, f"目录不存在: {cdir}"
    files = sorted(cdir.glob("onebot_*.json"))
    if not files:
        return None, f"{cdir} 下没有 onebot_*.json（先在 SnowLuma 里配好 QQ）"
    f = files[0]
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return None, f"{f.name} 解析失败: {e}"
    servers = ((data.get("networks") or {}).get("wsServers") or [])
    s = servers[0] if servers and isinstance(servers[0], dict) else None
    if not s:
        return None, f"{f.name} 里没有 wsServers[0]"
    return s, str(f)


def _patch_yaml(repls):
    """只改键的值那一行，注释、缩进、其他键一律不动。"""
    s = CFG.read_text(encoding="utf-8")
    orig = s
    for key, val in repls:
        pat = re.compile(rf"(?m)^(\s*{re.escape(key)}:\s*)[^\r\n]*")
        s = pat.sub(lambda m: m.group(1) + val, s, count=1)
    if s != orig:
        CFG.write_text(s, encoding="utf-8")
        return True
    return False


def _port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def main():
    if "--find-dir" in sys.argv:
        d = find_snowluma_dir()
        if d:
            print(d)
            return 0
        return 1
    wait = "--wait" in sys.argv
    s, src = _load_onebot()
    if s is None:
        print(f"[sync] 跳过（{src}）")
        rc = 1
    else:
        port = int(s.get("port") or 0)
        host = str(s.get("host") or "127.0.0.1")
        token = str(s.get("accessToken") or "").strip()
        if not port:
            print("[sync] 跳过（wsServers[0].port 是 0）")
            rc = 1
        else:
            ws = f"ws://{host}:{port}"
            repls = [("snowluma_ws", ws)]
            if token:
                # onebot 那边没设令牌就不动搬屎的：它留空会走自动发现，也填不出错
                repls.append(("snowluma_token", token))
            changed = _patch_yaml(repls)
            tag = "已更新" if changed else "已一致"
            print(f"[sync] {tag}: snowluma_ws={ws}"
                  f" token={'<来自 ' + Path(src).name + '>' if token else '(onebot 未设令牌，保持不动)'}")
            rc = 0
    if wait:
        # 搬屎要连的 onebot 端口：优先用刚同步到的，拿不到就用兜底 3001
        ob_port = int(s.get("port")) if isinstance(s, dict) and s.get("port") else ONEBOT_PORT_FALLBACK
        deadline = time.time() + 90
        up_ui = up_ob = False
        while time.time() < deadline and not (up_ui and up_ob):
            up_ui = up_ui or _port_open("127.0.0.1", WEBUI_PORT)
            up_ob = up_ob or _port_open("127.0.0.1", ob_port)
            time.sleep(1)
        if up_ui:
            print(f"[sync] SnowLuma 已就绪（网页控制台 http://127.0.0.1:{WEBUI_PORT}，QQ 在那里登录）")
        else:
            print(f"[sync] SnowLuma 的网页控制台 :{WEBUI_PORT} 没起来")
        if up_ob:
            print(f"[sync] OneBot WS :{ob_port} 已监听（QQ 客户端在线）")
        elif up_ui:
            print(f"[sync] OneBot WS :{ob_port} 还没监听——QQ 客户端没开的话开一下；搬屎会自己重连，先照常启动")
            rc = rc or 1
        else:
            print("[sync] 搬屎自己会重连，先照常启动")
            rc = rc or 1
        return rc
    return rc


if __name__ == "__main__":
    sys.exit(main())
