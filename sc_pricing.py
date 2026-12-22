#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_pricing —— 峰谷调度

一句话：贵的时候用本地脑子顶住，便宜的时候再请云端干活。

  · 谷时（DeepSeek 每日 00:30–08:30 北京时间，官方 5 折；可配多段）
      门槛放低，但仍要过门槛——4 分的闲聊不该因为"半价"就花 token。
  · 峰时（全额）
      只有分享值很高（默认 ≥7.5）的才配花全额 token；
      其余交给本地模型出分，照样能进投放队列，只是没有 AI 吐槽文案。
      介于两者之间的「值得但不够贵」的，挂起等谷时，避免浪费也避免漏掉。

四段式（v9.8 起），任何时段都按这个顺序判，先命中先返回：

    share >= 段门槛          → api         花云端
    share >= api_floor       → local       本地定稿（峰时若 ≥ 谷时门槛则 defer）
    share >= reject_floor    → reject_low  判低分，落库可复活
    share <  reject_floor    → reject_dead 判死，仍落库

旧版的问题：谷时直接 return api，完全没看分数，于是 4.6 分的闲聊也进云端。

这个模块只做判断，不碰网络、不碰数据库，方便单测和面板展示。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta

DEFAULT_WINDOWS = [{"start": "00:30", "end": "08:30", "discount": 0.5, "min_share": 5.0}]

# 「花不花算力」的两条固定分档（和投放门槛 score_threshold 是两回事）：
#   · API_FLOOR     低于它连本地精算都省了，直接判低分落库（可复活）
#   · REJECT_FLOOR  低于它直接判死，一个 token 都不花
# 以前从 cfg["share"] 读这两个键，但 share 段从来没有它们，等于永远读默认——
# 面板上找不到、改了也不生效。写死成常量，免得再有人以为能配。
API_FLOOR = 4.5
REJECT_FLOOR = 3.0


def _parse_hm(s: str, fallback: tuple) -> time:
    try:
        h, m = str(s).split(":")
        return time(int(h) % 24, int(m) % 60)
    except Exception:  # noqa: BLE001
        return time(*fallback)


def _zhe(discount: float) -> str:
    """0.45 → '4.5'，0.5 → '5'。

    以前写 int(round(d * 10))，0.45 会被银行家舍入成 4，面板上写「谷时·4折」，
    跟实际 4.5 折差一档钱。折扣保留一位小数，看着才对得上。
    """
    v = round(float(discount or 1) * 10, 1)
    return f"{v:g}"


def _day_ok(d, days: str) -> bool:
    """这一天是否落在「工作日 / 周末」限定里。d 是 date。

    days 只有三种取值：weekday / weekend / all（不写前缀就是 all）。
    """
    wd = d.weekday()  # 周一=0 … 周日=6
    if days == "weekday":
        return wd <= 4
    if days == "weekend":
        return wd >= 5
    return True


def in_window(now: datetime, start: str, end: str, days: str = "all") -> bool:
    """支持跨午夜窗口（例如 23:30–08:30），且能限定只在工作日或周末生效。

    跨午夜时那一段归到「开始的那一天」算：`工作日 23:00-02:00` 里，周六凌晨 1 点
    属于周五晚上开的窗口，仍按工作日处理。否则「周末才便宜的时段」会把周五夜里
    算成周末，用户看到的现象就成了「明明写了工作日，周五晚上却按周末走」。
    """
    t = now.time()
    a = _parse_hm(start, (0, 30))
    b = _parse_hm(end, (8, 30))
    if a == b:  # 起止相同 = 整天
        return _day_ok(now.date(), days)
    if a < b:
        return _day_ok(now.date(), days) and a <= t < b
    # 跨午夜：t >= a 是「今天开的这一段」，t < b 是「昨天开的那一段」
    if t >= a:
        return _day_ok(now.date(), days)
    if t < b:
        return _day_ok(now.date() - timedelta(days=1), days)
    return False


def _next_boundary(now: datetime, start: str, end: str, days: str = "all") -> datetime:
    a = _parse_hm(start, (0, 30))
    b = _parse_hm(end, (8, 30))
    today = now.date()
    cands = []
    # 往后看一周：只写「周末」的段，最近一次切换可能在五六天后，
    # 只看 48 小时会算不出边界，面板就会一直显示「1 小时后」。
    for d in range(0, 8):
        day = today + timedelta(days=d)
        if not _day_ok(day, days):
            continue
        # 跨午夜的段，结束点在次日；但归属仍按开始那天判，所以只在 day 满足条件时才收
        end_day = day + timedelta(days=1) if a > b else day
        for c in (datetime.combine(day, a), datetime.combine(end_day, b)):
            if c > now:
                cands.append(c)
    return min(cands) if cands else now + timedelta(hours=1)


def windows(cfg: dict | None = None) -> list[dict]:
    """取谷时段列表。优先 offpeak.windows，其次兼容旧的 start/end 单段。"""
    ov = (cfg or {}).get("offpeak") or {}
    raw = ov.get("windows")
    out: list[dict] = []
    if isinstance(raw, list) and raw:
        for w in raw:
            if not isinstance(w, dict):
                continue
            out.append({
                # 适用日：weekday / weekend / all。老的 windows 结构里没有这个键，
                # 补成 all，等价于以前「每天都算」的行为。
                "days": str(w.get("days", "all") or "all"),
                "start": str(w.get("start", "00:30")),
                "end": str(w.get("end", "08:30")),
                "discount": float(w.get("discount", 0.5) or 0.5),
                "min_share": float(w.get("min_share", ov.get("offpeak_api_min_share", 5.0)) or 5.0),
            })
    if not out:
        out = [{
            "days": "all",
            "start": str(ov.get("start", "00:30")),
            "end": str(ov.get("end", "08:30")),
            "discount": float(ov.get("discount", 0.5) or 0.5),
            "min_share": float(ov.get("offpeak_api_min_share", 5.0) or 5.0),
        }]
    return out


def info(cfg: dict | None = None, now: datetime | None = None) -> dict:
    cfg = cfg or {}
    ov = cfg.get("offpeak") or {}
    now = now or datetime.now()
    enabled = bool(ov.get("enabled", True))
    ws = windows(cfg)

    active = None
    if enabled:
        hit = [w for w in ws if in_window(now, w["start"], w["end"], w.get("days", "all"))]
        # 写了「工作日 / 周末」的段优先于不带前缀的通用段，跟书写顺序无关。
        # 否则用户先写一行 `00:30-08:30 0.5 5.0` 兜底、再写 `周末 00:30-10:00 0.45 4.5`，
        # 周末会先命中上面那行，放宽的折扣和门槛永远用不上——改了半天没反应。
        hit.sort(key=lambda w: 0 if w.get("days", "all") != "all" else 1)
        active = hit[0] if hit else None

    off = active is not None
    discount = float(active["discount"]) if off else 1.0
    seg_min = float(active["min_share"]) if off else float(ov.get("peak_api_min_share", 7.5) or 0)

    # 所有段边界里最近的未来点
    cands = [_next_boundary(now, w["start"], w["end"], w.get("days", "all")) for w in ws]
    nxt = min(cands) if cands else now + timedelta(hours=1)

    # 面板兼容：start/end 取当前命中的段，否则取第一段
    head = active or ws[0]
    return {
        "enabled": enabled,
        "phase": "offpeak" if off else "peak",
        "label": (f"谷时·{_zhe(discount)}折" if off else "峰时·全价") if enabled else "峰谷已关闭",
        "start": head["start"],
        "end": head["end"],
        "discount": discount,
        "price_factor": discount if enabled else 1.0,
        "next_change": nxt.strftime("%H:%M"),
        "next_change_in": int((nxt - now).total_seconds()),
        "peak_min_share": float(ov.get("peak_api_min_share", 7.5) or 0),
        "offpeak_min_share": float(active["min_share"]) if off else float(
            ws[0]["min_share"] if ws else ov.get("offpeak_api_min_share", 5.0) or 0),
        "segment_min_share": seg_min,
        "windows": ws,
        "active_window": active,
    }


def cloud_policy(cfg: dict | None = None) -> str:
    """什么时候允许花云端：offpeak_only（出厂）/ anytime（老行为）。"""
    return str(((cfg or {}).get("offpeak") or {}).get("cloud_policy") or "offpeak_only")


def providers(cfg: dict | None = None) -> list:
    """哪些云端接口才配「峰谷调度」。空列表 = 全部接口都按峰谷走（老行为）。

    为什么要分接口：DeepSeek 峰时全价、谷时半价，等一等是真省钱；
    智谱那边是白嫖额度，峰谷跟它没关系，让它也陪着等到夜里等于白等。
    值按接口地址里的关键字匹配（deepseek / bigmodel / siliconflow …），
    也接受直接写域名，大小写不敏感。
    """
    raw = ((cfg or {}).get("offpeak") or {}).get("providers_text") or []
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for x in raw:
        s = str(x or "").strip().lower()
        if s:
            out.append(s)
    return out


def offpeak_applies(cfg: dict | None = None, provider: str = "") -> bool:
    """当前这个接口要不要按峰谷调度。没写清单 = 要；写了清单但没给接口名 = 要。"""
    lst = providers(cfg)
    if not lst:
        return True
    p = str(provider or "").strip().lower()
    if not p:
        return True
    return any(k in p or p in k for k in lst)


def cloud_timing(cfg: dict | None = None, now: datetime | None = None,
                 provider: str = "") -> str:
    """这条内容要花云端的话，现在该送还是先等：now / defer。

    只有 offpeak_only 才可能返回 defer。峰谷关掉时不等待——否则内容会永远
    停在「等谷时」，而根本没有谷时。provider 不在峰谷清单里时同样不等待。
    """
    cfg = cfg or {}
    if cloud_policy(cfg) != "offpeak_only":
        return "now"
    if not offpeak_applies(cfg, provider):
        return "now"
    p = info(cfg, now)
    if not p["enabled"]:
        return "now"
    return "now" if p["phase"] == "offpeak" else "defer"


def decide(share: float, cfg: dict, needs_vision: bool = False, now: datetime | None = None,
           provider: str = "") -> dict:
    """
    决定这条内容怎么处理（四段式，先命中先返回）：
      api          花云端 token（最终分类 + 吐槽）
      local        只信本地模型，0 token
      defer        先挂起，等谷时再精修
      reject_low   低于 api_floor，落库为低分（可复活）
      reject_dead  低于 reject_floor，判死（仍落库）
    """
    cfg = cfg or {}
    p = info(cfg, now)
    ov = cfg.get("offpeak") or {}
    share = float(share or 0)
    # 这两条线是「花不花算力」的分档，不是投放门槛，所以不进面板、也不该从
    # cfg["share"] 里读——那个段里从来没有 api_floor / reject_floor 这两个键，
    # 以前的写法等于永远读默认值，看着像可配、其实改不动。写死在这里，一目了然。
    # 2026-12-23 第 17 条：最低送云端分做成可配置（offpeak.api_floor）。
    # 没写/写坏就退回出厂 4.5；下限钳到死亡线之上，避免「比死亡线还低」的无效配置。
    reject_floor = REJECT_FLOOR
    try:
        api_floor = float(ov.get("api_floor", API_FLOOR))
    except Exception:  # noqa: BLE001
        api_floor = API_FLOOR
    if api_floor <= 0:
        api_floor = API_FLOOR
    api_floor = max(reject_floor, api_floor)

    def _r(route: str, reason: str, **kw) -> dict:
        d = {"route": route, "phase": p["phase"], "min_share": p.get("segment_min_share", 0.0),
             "reason": reason, "phase_info": p}
        d.update(kw)
        return d

    # ---- 死亡线：与峰谷无关，先判
    if share < reject_floor:
        return _r("reject_dead",
                  f"{share:.1f} 分低于死亡线 {reject_floor:.1f}，不花任何算力",
                  floor="reject_floor")

    if not p["enabled"]:
        if share >= api_floor:
            return _r("api", f"峰谷关闭，{share:.1f} 分 ≥ api_floor {api_floor:.1f}，交云端", floor="api_floor")
        return _r("reject_low",
                  f"峰谷关闭，{share:.1f} 分低于 api_floor {api_floor:.1f}，不花云端",
                  floor="api_floor")

    # ---- 接口不在峰谷清单里（比如白嫖额度的智谱）：不排队、不攒批，当成 anytime
    if not offpeak_applies(cfg, provider):
        if share >= api_floor:
            return _r("api",
                      f"当前接口（{provider or '未知'}）不在峰谷清单里，{share:.1f} 分 ≥ "
                      f"api_floor {api_floor:.1f}，直接交云端",
                      floor="api_floor")
        return _r("reject_low",
                  f"当前接口不排队花钱，{share:.1f} 分低于 api_floor {api_floor:.1f}，不花云端",
                  floor="api_floor")

    seg = p["segment_min_share"]

    # ---- 谷时：门槛也照判，只是门槛更低
    if p["phase"] == "offpeak":
        disc = p["discount"]
        if share >= seg:
            return _r("api",
                      f"谷时{_zhe(disc)}折，{share:.1f} 分达到 {seg:.1f} 门槛，顺手精修",
                      floor="segment")
        if share >= api_floor:
            return _r("local",
                      f"谷时但 {share:.1f} 分不到 {seg:.1f} 门槛，用本地结论，0 token",
                      floor="segment")
        return _r("reject_low",
                  f"谷时 {share:.1f} 分低于 api_floor {api_floor:.1f}，不值得花 token",
                  floor="api_floor")

    # ---- 峰时
    if share >= p["peak_min_share"]:
        return _r("api",
                  f"峰时但 {share:.1f} 分 ≥ {p['peak_min_share']:.1f}，值得花全额",
                  floor="segment")
    # 峰时的中间段：够得上谷时门槛，但现在太贵 → 存着等谷时
    valley_gate = max(float(p.get("offpeak_min_share") or 0), api_floor)
    if ov.get("defer_to_offpeak", True) and share >= valley_gate:
        return _r("defer",
                  f"峰时太贵，{share:.1f} 分够谷时 {valley_gate:.1f} 门槛，先存着等精修",
                  floor="valley_gate")
    if share >= api_floor:
        return _r("local",
                  f"峰时且 {share:.1f} 分不够贵，用本地结论，0 token",
                  floor="api_floor")
    return _r("reject_low",
              f"峰时 {share:.1f} 分低于 api_floor {api_floor:.1f}，不花云端",
              floor="api_floor")


def defer_expired(deferred_at: str, cfg: dict, now: datetime | None = None) -> bool:
    """挂太久了就别等了，峰时也处理，避免隔夜冷饭。"""
    if not deferred_at:
        return True
    now = now or datetime.now()
    hours = float((cfg.get("offpeak") or {}).get("defer_max_hours", 12) or 12)
    try:
        t = datetime.strptime(deferred_at, "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return True
    return (now - t).total_seconds() > hours * 3600


def badge_text(cfg: dict) -> str:
    p = info(cfg)
    if not p["enabled"]:
        return "峰谷关闭"
    return f"{p['label']} · {p['next_change']} 切换"
