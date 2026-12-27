# -*- coding: utf-8 -*-
"""回归：「个性化配置策略」（主策略单选 + 副策略多选 + 冲突拦截 + 沙盘）。

覆盖：
  [1] 策略定义全量校验通过（参数存在/类型范围/不碰连接密钥路径/冲突对称/默认可解析）
  [2] 目录形状：主 3 个、副 17 个、冲突 14 对；每个都有 slogan/detail/suits（适用文案）；新增策略(梗图考据/链接洁癖/存疑不搬)齐全
  [3] 命名：均衡白嫖叫「赛博端水大师 · 均衡白嫖」，旧名「阳痿」已清零
  [4] 出厂默认 = 均衡派「均衡派 · 端水大师」+「严格审核 · 赛博锦衣卫」
  [5] resolve：默认组合带隔离档/白名单空/必拦规则全开；冲突组合抛 StrategyError 且文案具体
  [6] 未知/重复策略 id 抛错；互不冲突的副策略可叠加
  [7] 前端挂载点齐全（页签、渲染函数、样式、bootstrap 下发）
"""
import copy
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import sc_panel
import sc_strategy as ST

OK = 0


def ok(msg):
    global OK
    OK += 1
    print(f"  ok  {msg}")


# ---------------------------------------------------------------- [1]
def case_validate():
    print("\n[1] 策略定义全量校验")
    probs = ST.validate()
    if probs:
        for p in probs[:20]:
            print("    ✗", p)
    assert probs == [], f"策略校验未通过：{probs[:8]}"
    # 每个策略绝不能出现禁止字段（双重保险：validate 之外再扫一遍）
    for s in ST.strategy_list():
        for path in (s.get("values") or {}):
            assert path not in ST._FORBIDDEN_EXACT, (s["id"], path)
            assert not path.startswith(ST._FORBIDDEN_PREFIXES), (s["id"], path)
    ok(f"validate() 通过（主 {len(ST.MAIN)} / 副 {len(ST.SUBS)} / 冲突 {len(ST._CONFLICTS)} 对）")


# ---------------------------------------------------------------- [2]
def case_catalog_shape():
    print("\n[2] 目录形状与文案完整性")
    cat = ST.catalog()
    assert len(cat["main"]) == 3 and len(cat["subs"]) == 17, (len(cat["main"]), len(cat["subs"]))
    assert len(cat["conflict_pairs"]) == 14, len(cat["conflict_pairs"])
    for nid in ("meme_scholar", "link_paranoid", "fact_gate", "review_quiet", "hot_chat_guard", "storage_slim"):
        assert nid in ST.ALL_BY_ID, nid
    assert ST.get("meme_scholar")["values"]["vision.meme_search"] is True
    assert ST.get("link_paranoid")["values"]["link_policy.cloud_review_enabled"] is True
    assert ST.get("fact_gate")["values"]["fact_check.enabled"] is True
    assert ST.get("fact_gate")["values"]["search.mode"] == "hybrid"
    assert [s["id"] for s in cat["main"]] == [s["id"] for s in ST.MAIN]
    for s in cat["main"] + cat["subs"]:
        for k in ("id", "kind", "name", "slogan", "detail", "suits"):
            assert str(s.get(k) or "").strip(), (s.get("id"), k)
        assert isinstance(s.get("badge", ""), str)
        assert isinstance(s["values"], dict) and s["values"], s["id"]
        assert isinstance(s["conflicts"], dict)
    # 2026-12-27：默认角标改由前端按 catalog.default 渲染（不再写死在单个策略 badge 上）
    assert ST.DEFAULT_MAIN in [x["id"] for x in cat["main"]], "DEFAULT_MAIN 必须是某个主策略"
    assert all(x in [y["id"] for y in cat["subs"]] for x in ST.DEFAULT_SUBS), "DEFAULT_SUBS 必须是副策略"
    assert "出厂默认推荐" in open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read(), \
        "前端要按 catalog.default 标出「出厂默认推荐」"
    # 冲突对双向对称且文案非空
    for p in cat["conflict_pairs"]:
        a, b = p["a"], p["b"]
        assert p["why"].strip()
        assert ST.conflict_text(a, b) == p["why"] and ST.conflict_text(b, a) == p["why"]
        assert b in ST.conflicts_of(a) and a in ST.conflicts_of(b)
    ok("主 3 / 副 17 / 冲突 14 对；每张卡都有 适用(suits) 文案，冲突矩阵对称")


# ---------------------------------------------------------------- [3]
def case_rename():
    print("\n[3] 命名：「均衡派 · 端水大师」，旧名清零")
    bal = ST.get("balanced")
    assert bal["name"] == "均衡派 · 端水大师", bal["name"]
    blob = "\n".join(str(s.get(k) or "") for s in ST.strategy_list()
                     for k in ("name", "slogan", "detail", "suits"))
    assert "阳痿" not in blob, "旧命名「阳痿」还残留在文案里"
    assert "赛博端水大师" not in blob and "均衡白嫖" not in blob, "旧命名残留"
    assert "端水" in blob
    ok("均衡派 · 端水大师 命名到位（·两侧带空格），文案不再出现旧词")


# ---------------------------------------------------------------- [4]
def case_default():
    print("\n[4] 出厂默认推荐")
    cat = ST.catalog()
    assert cat["default"] == {"main": "balanced", "subs": ["strict_review"]}, cat["default"]
    m = ST.get(ST.DEFAULT_MAIN)
    assert m["name"] == "均衡派 · 端水大师", m["name"]
    s = ST.get(ST.DEFAULT_SUBS[0])
    assert s["name"] == "严格审核 · 赛博锦衣卫", s["name"]
    r = ST.resolve(ST.DEFAULT_MAIN, ST.DEFAULT_SUBS)
    v = r["values"]
    assert v["sensitive.enforcement"] == "quarantine", v.get("sensitive.enforcement")
    assert "sensitive.side_allow_kinds" not in v, v.get("sensitive.side_allow_kinds")
    assert "sensitive.never_release_kinds" not in v, v.get("sensitive.never_release_kinds")
    assert v["sensitive.hard_rule_off"] == [], v.get("sensitive.hard_rule_off")
    assert v["share.border_band"] == 1.0
    assert v["review.real_batch"] is True and v["review.real_batch_min"] == 2
    ok("默认 = 均衡派 + 严格审核（隔离档 / 白名单空 / 必拦全开 / 擦线复核 1 分）")


# ---------------------------------------------------------------- [5]
def case_resolve_and_conflicts():
    print("\n[5] resolve 合并与冲突拦截")
    # 每个单独主策略都能解析
    for m in ST.MAIN:
        r = ST.resolve(m["id"])
        assert isinstance(r["values"], dict) and r["values"], m["id"]
    # 非冲突副策略叠加：均衡 + 严格审核 → 严格项覆盖均衡（隔离档）
    r = ST.resolve("balanced", ["strict_review"])
    assert r["values"]["sensitive.enforcement"] == "quarantine"
    # 冲突组合必须抛错，且错误文案点出双方名字 + 具体原因
    for a, b, why in ST._CONFLICTS:
        sa, sb = ST.get(a), ST.get(b)
        if sa["kind"] == "main":
            main_id, subs = a, [b]
        elif sb["kind"] == "main":
            main_id, subs = b, [a]
        else:
            # 两个副策略：不能同选，放进任意主策略下应抛错
            main_id, subs = "balanced", [a, b]
        try:
            ST.resolve(main_id, subs)
            raise AssertionError(f"冲突对 ({a},{b}) 居然没被拦截")
        except ST.StrategyError as exc:
            msg = str(exc)
            assert sa["name"] in msg and sb["name"] in msg, msg
            assert why[:12] in msg, msg
    # 未知 / 重复 id
    for bad in (("nope", []), ("balanced", ["nope"]), ("balanced", ["strict_review", "strict_review"]),
                ("strict_review", [])):
        try:
            ST.resolve(*bad)
            raise AssertionError(f"非法组合 {bad} 应抛 StrategyError")
        except ST.StrategyError:
            pass
    print(f"    冲突文案示例：{ST.conflict_text('loose_pass', 'strict_review')[:60]}…")
    ok("14 对冲突全部拦截且文案点名字；未知/重复/主副混选都拒绝")


# ---------------------------------------------------------------- [6]
def case_sandbox_and_guards_fields():
    print("\n[6] 沙盘字段与守卫路径都存在")
    fields = {f["path"] for _, f in __import__("sc_config").all_fields()}
    for s in ST.strategy_list():
        for g in s.get("guards") or []:
            assert g["path"] in fields, (s["id"], g["path"])
            assert str(g.get("why") or "").strip(), (s["id"], g["path"])
            # 守卫字段本身必须是策略可以改的字段
            assert g["path"] not in ST._FORBIDDEN_EXACT and not g["path"].startswith(ST._FORBIDDEN_PREFIXES)
    # 风控字段名
    assert "sensitive.enforcement" in fields and "sensitive.side_allow_kinds" not in fields
    assert "sensitive.never_release_kinds" not in fields and "panel.hide_categories" not in fields
    ok("所有 guards 路径真实存在且可被策略改；维护端改坏会立刻报错")


# ---------------------------------------------------------------- [7]
def case_frontend_hooks():
    print("\n[7] 前端挂载点")
    html = open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
    js = open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read()
    css = open(os.path.join(ROOT, "web", "style.css"), encoding="utf-8").read()
    panel = open(os.path.join(ROOT, "sc_panel.py"), encoding="utf-8").read()
    assert 'data-tab="strategy"' in html and "个性化配置策略" in html and 'id="strategy-page"' in html
    for fn in ("renderStrategyPage", "openStrategySandbox", "stratResolve",
               "refreshStrategyConflicts", "stratApplyResolved", "renderStratStatusPanel"):
        assert f"function {fn}" in js or f"{fn}(" in js, f"app.js 缺 {fn}"
    assert "赛博端水大师" not in js, "改名走 sc_strategy 下发，前端不该硬编码旧/新名字"
    assert ".strat-card" in css and ".strat-sb-grid" in css and ".field.strat-conflict" in css
    assert '"strategies": sc_strategy.catalog()' in panel
    ok("页签 / 渲染 / 沙盘 / 冲突角标 / bootstrap 下发 都在")


def main():
    case_validate()
    case_catalog_shape()
    case_rename()
    case_default()
    case_resolve_and_conflicts()
    case_sandbox_and_guards_fields()
    case_frontend_hooks()
    print(f"\n全部通过（{OK} 项）")


if __name__ == "__main__":
    main()
