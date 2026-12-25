# -*- coding: utf-8 -*-
"""嵌套聊天记录（XML 预览卡）协议端能力探测 + 失败自动降级（实验性，2026-12-26）。

背景：QQ NT 把「合并记录里再套的聊天记录」塞成 type=xml、serviceID=35、action=viewMultiMsg 的
预览卡——m_resid 为空、m_fileName 是 UUID，OneBot v11 标准 get_forward_msg 取不回内层内容。
不过各家协议端会额外暴露非标准 action，且有的端在客户端手动点开一次后资源就绪也能取回：
  · NapCat / LLOneBot：getMultiMsg(peer, rootMsgId, parentMsgId, forwardId, resId)
  · 部分端支持 get_forward_msg 直接吃 m_fileName / m_resid
  · get_msg(父消息) 若回包里带 forward 段和 id，可再取一次

本模块做「探测 + 依次尝试 + 失败自动降级」：
  1. 能力表（进程内）：某 action 被判「协议端不支持」后，TTL（默认 30 分钟）内不再试它；
     成功过的 action 记下来，下次优先试。
  2. 对每张预览卡按顺序试：getMultiMsg 的几种参数组合 → get_forward_msg(m_fileName / m_resid)
     → get_msg(父消息) 里找到 forward 段 id 再取。
  3. 任意一步拿到 messages 节点列表 → 返回节点；调用方当普通合并记录继续展开，不再按「取不回」转审。
  4. 全失败 / 超时 / 协议端不支持 → 返回 None；调用方原样走旧的「XML 预览 + incomplete」降级路径。
所有尝试带短超时（默认 4 秒），单张卡最多试 max_tries 次，不会拖住消息处理。
"""
from __future__ import annotations

import re
import time

# 进程内的探测能力表：{"dead": {action: expire_ts}, "ok": set(action)}
_STATE: dict = {"dead": {}, "ok": set()}

_DEFAULT_TIMEOUT = 4.0
_DEFAULT_MAX_TRIES = 6
_DEFAULT_DEAD_TTL = 1800.0

# 协议端明确「不认识这个 action」的说法（命中就当不支持，TTL 内不再试）
_UNSUPPORTED_PAT = re.compile(
    r"(未知|不支持|未实现|无此|不存在|无效|unknown|unsupported|not\s*support|not\s*implement|"
    r"invalid\s*action|no\s*such|未找到)", re.I)


def reset_state() -> None:
    """清空能力表（测试 / 协议端重连后可调）。"""
    _STATE["dead"].clear()
    _STATE["ok"].clear()


def probe_state() -> dict:
    return {"dead": dict(_STATE["dead"]), "ok": set(_STATE["ok"])}


def _mark_dead(action: str, now: float, ttl: float) -> None:
    _STATE["dead"][action] = now + float(ttl)
    _STATE["ok"].discard(action)


def _mark_ok(action: str) -> None:
    _STATE["ok"].add(action)
    _STATE["dead"].pop(action, None)


def _is_dead(action: str, now: float) -> bool:
    exp = _STATE["dead"].get(action)
    if exp is None:
        return False
    if now >= float(exp):
        _STATE["dead"].pop(action, None)
        return False
    return True


def _is_unsupported(exc: Exception) -> bool:
    """异常文案像「协议端不认识这个 action」→ 记为不支持；超时不算。"""
    if isinstance(exc, TimeoutError):
        return False
    msg = str(exc or "")
    if "超时" in msg and "timeout" not in msg.lower():
        return False
    return bool(_UNSUPPORTED_PAT.search(msg))


def _looks_like_node(x) -> bool:
    """合并记录节点 vs 普通消息段：节点带 message / sender / user_id（或 node 包装）。"""
    if not isinstance(x, dict):
        return False
    return ("message" in x or "sender" in x or "user_id" in x
            or x.get("type") == "node")


def _nodes_of(data) -> list:
    """从协议端返回里找 messages 节点列表；找不到回 []。"""
    if data is None:
        return []
    if isinstance(data, list):
        got = [x for x in data if _looks_like_node(x)]
        return got
    if not isinstance(data, dict):
        return []
    # get_msg 的回包是一条消息对象（带 message_id / message_type / sender），
    # 里面的 message 是「消息段列表」不是合并记录节点列表——2026-12-26 实测：
    # 把它当节点喂给 compress_forward 会把消息段当节点，'NoneType' object is not iterable。
    # 这种回包交给调用方走 _forward_ids_in 找 forward 段 id，不能当节点返回。
    if ("message_id" in data and ("message_type" in data or "post_type" in data or "sender" in data)):
        return []
    for k in ("messages", "message", "nodes", "msgs"):
        v = data.get(k)
        if not isinstance(v, list) or not v:
            continue
        got = [x for x in v if _looks_like_node(x)]
        # 全是消息段（type/data 结构、无 sender/message）→ 不是节点列表，跳过
        if not got:
            continue
        # get_msg 的 message 是「段列表」里的 forward 引用（带 type=forward/node/xml 无 sender）
        if (any(isinstance(x, dict) and x.get("type") in ("forward", "node", "xml") for x in v)
                and not any(isinstance(x, dict) and x.get("sender") is not None for x in v)):
            continue
        return got
    inner = data.get("data")
    if isinstance(inner, (dict, list)):
        return _nodes_of(inner)
    return []


def _forward_ids_in(data) -> list:
    """get_msg 回包里若带 forward 段（data.id / forward_id）→ 返回这些 id。"""
    out: list = []
    if not isinstance(data, dict):
        return out
    # 兼容 {"data": {...}} 包装
    if not isinstance(data.get("message"), list) and isinstance(data.get("data"), dict):
        data = data["data"]
    msg = data.get("message")
    if isinstance(msg, list):
        for s in msg:
            if not isinstance(s, dict):
                continue
            if s.get("type") in ("forward", "node"):
                d = s.get("data") or {}
                fid = d.get("id") or d.get("forward_id")
                if fid:
                    out.append(str(fid))
            elif s.get("type") == "xml":
                # 嵌套 XML 预览卡也带 m_resid/m_fileName，尝试用它们再取一次
                d = s.get("data") or {}
                raw = str(d.get("data") or d.get("xml") or "")
                for pat in (r'm_resid="([^"]+)"', r'm_fileName="([^"]+)"'):
                    m = re.search(pat, raw)
                    if m and m.group(1):
                        out.append(m.group(1))
    return out


def _build_attempts(info: dict, ctx: dict) -> list:
    """按「最可能成功」的顺序列出要试的 (action, params)。"""
    fn = str((info or {}).get("m_fileName") or "")
    resid = str((info or {}).get("m_resid") or "")
    peer = ctx.get("group") or ctx.get("user_id") or ctx.get("peer")
    mid = ctx.get("message_id") or ctx.get("msg_id")
    attempts: list = []
    if peer is not None and mid:
        base = {"peer": peer, "rootMsgId": mid, "parentMsgId": mid}
        if fn:
            attempts.append(("getMultiMsg", {**base, "forwardId": fn, "resId": resid}))
        if resid:
            attempts.append(("getMultiMsg", {**base, "forwardId": resid, "resId": resid}))
        if fn:
            attempts.append(("getMultiMsg", {**base, "forwardId": fn, "resId": fn}))
    if fn:
        attempts.append(("get_forward_msg", {"id": fn}))
    if resid:
        attempts.append(("get_forward_msg", {"id": resid}))
    if mid:
        attempts.append(("get_msg", {"message_id": mid}))
    return attempts


def expand_xml_forward(seg: dict, info: dict | None = None, ctx: dict | None = None,
                       ob=None, cfg: dict | None = None, log_fn=None) -> list | None:
    """尝试从协议端取回 XML 预览卡里的内层节点。成功返回节点列表，失败返回 None（调用方降级）。"""
    cfg = cfg or {}
    ctx = ctx or {}
    info = info or {}
    timeout = float(cfg.get("timeout", _DEFAULT_TIMEOUT) or _DEFAULT_TIMEOUT)
    timeout = max(0.5, min(15.0, timeout))
    max_tries = int(cfg.get("max_tries", _DEFAULT_MAX_TRIES) or _DEFAULT_MAX_TRIES)
    dead_ttl = float(cfg.get("dead_ttl", _DEFAULT_DEAD_TTL) or _DEFAULT_DEAD_TTL)

    def _log(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
            except Exception:  # noqa: BLE001
                pass

    if ob is None:
        _log("[fwd-probe] 协议端对象不可用 → 跳过探测（降级为 XML 预览）")
        return None
    now = time.time()
    attempts = _build_attempts(info, ctx)
    if not attempts:
        _log("[fwd-probe] 没有可用的探测参数（缺消息号/资源名）→ 降级为 XML 预览")
        return None
    # 成功过的 action 排前面
    attempts.sort(key=lambda a: 0 if a[0] in _STATE["ok"] else 1)

    tried = 0
    for action, params in attempts:
        if tried >= max_tries:
            break
        now = time.time()
        if _is_dead(action, now):
            continue
        tried += 1
        try:
            data = ob.call(action, params, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            if _is_unsupported(exc):
                _mark_dead(action, time.time(), dead_ttl)
                _log(f"[fwd-probe] {action} 协议端不支持（{str(exc)[:60]}）→ {int(dead_ttl // 60)} 分钟内不再试")
            else:
                _log(f"[fwd-probe] {action} 失败：{type(exc).__name__}: {str(exc)[:60]}")
            continue
        nodes = _nodes_of(data)
        if nodes:
            _mark_ok(action)
            _log(f"[fwd-probe] {action} 成功取回内层 {len(nodes)} 个节点")
            return nodes
        # get_msg 回包里带 forward 段 → 顺着它的 id 再取一次
        for fid in _forward_ids_in(data)[:1]:
            if action == "get_msg" and tried < max_tries and not _is_dead("get_forward_msg", time.time()):
                tried += 1
                try:
                    data2 = ob.call("get_forward_msg", {"id": fid}, timeout=timeout)
                    nodes2 = _nodes_of(data2)
                    if nodes2:
                        _mark_ok("get_forward_msg")
                        _log(f"[fwd-probe] get_msg→get_forward_msg({fid[:16]}…) 成功取回 {len(nodes2)} 个节点")
                        return nodes2
                except Exception as exc:  # noqa: BLE001
                    if _is_unsupported(exc):
                        _mark_dead("get_forward_msg", time.time(), dead_ttl)
                    _log(f"[fwd-probe] get_msg→get_forward_msg 失败：{str(exc)[:60]}")
        # 没节点但也没报错：记一笔，继续下一个尝试
        _log(f"[fwd-probe] {action} 有响应但没取到 messages 节点 → 试下一个")
    _log("[fwd-probe] 全部尝试均失败 → 自动降级为 XML 预览（原逻辑）")
    return None
