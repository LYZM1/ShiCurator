#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sc_hardstop —— 血腥内容的代码级硬控制（第 11 条，2026-12-19）

用户口径（原话）：
  血腥只认「真实或逼真、主体即卖点」的伤口 / 尸体 / 内脏 / 重度创伤；
  虚构血浆、轻微伤、红色食物、正常医疗与科普等一律不归血腥，而且只针对画面意义。
  血腥内容极易引发风控以及网警注意，要从底层代码直接做硬控制，只有用户修改代码才能改动。

实现约定：
  · 这条规则写死在代码里，不读 config.yaml 的任何开关——
    categories.血腥.enabled（关=一刀切拦截 / 开=allow 档打分）、
    sensitive.enforcement（quarantine/staging/allow/review/off）、
    never_release_kinds、白名单放行记录，全都不影响它。
  · 触发条件（全部满足）：
      1) 判定类别为「血腥」（或命中 gore 行为规则）；
      2) 不是「虚构」（fictional=False；虚构血浆/动漫/游戏画面不归血腥）；
      3) 是主体（role 不是 side / mention；主体即卖点）。
  · 触发结果：一律 quarantined（进隔离区，保留原图），不自动发任何群；
    只有人工在审核群 / 隔离区点「直发 / 放行」才能出去。
  · 想让某个虚构血浆画面通过，正确做法是让模型把 fictional 标为 true（或归到别的分类），
    不是关掉这里。要改血腥的定义/处理方式，只能改本文件源码。
"""
from __future__ import annotations

HARD_GORE_KINDS = frozenset({"血腥"})
HARD_GORE_CODES = frozenset({"gore"})

GORE_DEFINITION = (
    "血腥只认「真实或逼真、主体即卖点」的伤口 / 尸体 / 内脏 / 重度创伤；"
    "虚构血浆、轻微伤、红色食物、正常医疗与科普等一律不归血腥，只针对画面意义。"
)

HARD_GORE_WHY = (
    "血腥硬规则（代码写死）：真实/逼真的伤口·尸体·内脏·重度创伤且主体即卖点 → "
    "强制进隔离区，不自动发任何群，仅人工可放行"
)


def gore_hard_reason(kind: str = "", role: str = "unknown",
                     fictional: bool = False, codes=None) -> str:
    """命中毒品式硬控制返回理由字符串；不命中返回空串。

    纯函数、不依赖配置，方便单测与在 sc_safety.decide 出口最先调用。
    """
    k = str(kind or "").strip()
    r = str(role or "unknown").strip().lower()
    cs = [str(c) for c in (codes or []) if str(c)]
    if bool(fictional):
        # 虚构血浆 / 动画打斗 / 游戏特效：按口径根本不算血腥
        return ""
    hit_kind = k in HARD_GORE_KINDS
    hit_code = any(c in HARD_GORE_CODES for c in cs)
    if not (hit_kind or hit_code):
        return ""
    if r in ("side", "mention"):
        # 不是「主体即卖点」：只是顺带出现/提一嘴，不算血腥硬控对象
        return ""
    return HARD_GORE_WHY


def is_hard_gore(kind: str = "", role: str = "unknown", fictional: bool = False,
                 codes=None) -> bool:
    return bool(gore_hard_reason(kind, role, fictional, codes))
