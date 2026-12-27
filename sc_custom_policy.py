# -*- coding: utf-8 -*-
"""定制化内容处理策略（按内容语义定义某类内容怎么处理）。

只做「数据存取 + 校验 + 裁决（谁优先、对哪些目标群生效）」，不碰网络、不碰数据库。
判定（调本地/云端模型）在 shicurator 里做，结果交回这里的纯函数裁决，方便单测。

数据独立存 data/custom_policies.json：
  - 不进 config.yaml / sc_config 分段（可增删改的嵌套列表塞不进 362 字段自检）；
  - 原子写（先写临时文件再 os.replace）；
  - 按文件修改时间自动重载，面板保存后下一轮即生效，只影响之后的新内容。
"""
import json
import os
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))

ACTIONS = ("block", "review", "log_only", "weight_down", "weight_up")
ACTION_LABELS = {
    "block": "不转",
    "review": "送审",
    "log_only": "只记录",
    "weight_down": "降权",
    "weight_up": "加权",
}
# 多条策略同时命中时的优先级：不转 > 送审 > 只记录 > 降权 > 加权
ACTION_ORDER = {"block": 5, "review": 4, "log_only": 3, "weight_down": 2, "weight_up": 1}

GRANULARITY = ("text", "image", "both")
GRANULARITY_LABELS = {"text": "只看文字", "image": "只看画面", "both": "文字和画面都看"}

FALLBACK = ("cloud", "review", "weight_down", "block")
FALLBACK_LABELS = {
    "cloud": "改调云端模型（计费）",
    "review": "按本策略送审",
    "weight_down": "按本策略降权",
    "block": "按本策略不转",
}

# 与现有「审核通知模式」完全一致的五种（reviewNotifyMode = null 表示跟随全局默认）
MODES = ("direct", "card", "content", "ping", "silent")
MODE_LABELS = {
    "direct": "审核消息 + 原消息逐条直发",
    "card": "审核消息 + 原消息合并成一张卡片",
    "content": "只发原内容（原消息逐条直发）",
    "ping": "只发一条消息提醒",
    "silent": "静默拦截",
}

_LOCK = threading.RLock()
_CACHE = {"path": "", "mtime": None, "data": []}

MAX_POLICIES = 200
MAX_CRITERIA = 12


def store_path() -> str:
    p = os.environ.get("SHICURATOR_CP_FILE") or ""
    return p or os.path.join(ROOT, "data", "custom_policies.json")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _as_int_list(v):
    out = []
    if isinstance(v, (list, tuple, set)):
        for x in v:
            try:
                out.append(int(str(x).strip()))
            except (TypeError, ValueError):
                continue
    elif isinstance(v, str):
        for x in re_split(v):
            try:
                out.append(int(x))
            except (TypeError, ValueError):
                continue
    return sorted(set(out))


def re_split(s: str):
    import re
    return [x for x in re.split(r"[,，、\s;；]+", str(s or "")) if x.strip()]


def _as_bool(v, default=True) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "是")
    if v is None:
        return default
    return bool(v)


def default_policy() -> dict:
    return {
        "id": "",
        "name": "",
        "enabled": True,
        "order": 100,
        "match": {"description": "", "criteria": [], "granularity": "both"},
        "action": "review",
        "reviewNotifyMode": None,
        "cutAll": True,
        "localFirst": {"enabled": False, "fallback": "review"},
        "scope": {"groupMode": "all", "groupIds": [], "sourceGroupIds": []},
        "weight": None,
        "createdAt": "",
        "updatedAt": "",
    }


_ID_SEQ = [0]


def new_id() -> str:
    _ID_SEQ[0] = (_ID_SEQ[0] + 1) % 10000
    return "cp_%d_%04d" % (int(time.time() * 1000), _ID_SEQ[0])


def validate(policy: dict, *, existing_ids=None) -> tuple:
    """校验并归一化一条策略。返回 (clean, errors)。errors 非空表示不能保存。"""
    p = default_policy()
    raw = policy if isinstance(policy, dict) else {}
    errs = []

    name = str(raw.get("name") or "").strip()
    if not name:
        errs.append("策略名称不能为空")
    elif len(name) > 40:
        errs.append("策略名称不能超过 40 个字")
    p["name"] = name[:40]

    p["enabled"] = _as_bool(raw.get("enabled"), True)
    try:
        p["order"] = max(0, min(9999, int(raw.get("order", 100))))
    except (TypeError, ValueError):
        p["order"] = 100

    m = raw.get("match") if isinstance(raw.get("match"), dict) else {}
    desc = str(m.get("description") or "").strip()
    if len(desc) > 300:
        desc = desc[:300]
    crit = m.get("criteria") if isinstance(m.get("criteria"), (list, tuple)) else []
    crit = [str(x).strip()[:120] for x in crit if str(x or "").strip()][:MAX_CRITERIA]
    gran = str(m.get("granularity") or "both").strip().lower()
    if gran not in GRANULARITY:
        gran = "both"
    if not desc and not crit:
        errs.append("内容描述和判定要点至少填一样")
    p["match"] = {"description": desc, "criteria": crit, "granularity": gran}

    act = str(raw.get("action") or "review").strip().lower()
    if act not in ACTIONS:
        errs.append("命中后的动作不合法（只能是：" + "、".join(ACTION_LABELS.values()) + "）")
        act = "review"
    p["action"] = act

    rnm = raw.get("reviewNotifyMode")
    if rnm is None or str(rnm).strip() in ("", "default", "null", "None"):
        p["reviewNotifyMode"] = None
    else:
        rnm = str(rnm).strip().lower()
        if rnm not in MODES:
            errs.append("审核通知模式不合法")
            rnm = None
        p["reviewNotifyMode"] = rnm

    p["cutAll"] = _as_bool(raw.get("cutAll"), True)

    lf = raw.get("localFirst") if isinstance(raw.get("localFirst"), dict) else {}
    fb = str(lf.get("fallback") or "review").strip().lower()
    if fb not in FALLBACK:
        fb = "review"
    p["localFirst"] = {"enabled": _as_bool(lf.get("enabled"), False), "fallback": fb}

    sc = raw.get("scope") if isinstance(raw.get("scope"), dict) else {}
    gm = str(sc.get("groupMode") or "all").strip().lower()
    if gm not in ("all", "include"):
        gm = "all"
    gids = _as_int_list(sc.get("groupIds"))
    if gm == "include" and not gids:
        errs.append("「仅指定目标群生效」必须至少填一个目标群号")
    sgids = _as_int_list(sc.get("sourceGroupIds"))
    p["scope"] = {"groupMode": gm, "groupIds": gids, "sourceGroupIds": sgids}

    w = raw.get("weight")
    if w is None or str(w).strip() == "":
        p["weight"] = None
    else:
        try:
            wf = float(w)
        except (TypeError, ValueError):
            wf = 0.0
        if act == "weight_down":
            wf = -abs(wf) if wf else 0.0
        elif act == "weight_up":
            wf = abs(wf)
        else:
            wf = 0.0
        p["weight"] = round(wf, 2) if wf else None

    # 加减分是整条候选一个分，没法对不同目标群给不同分 → 只允许「全部目标群」
    if act in ("weight_down", "weight_up") and gm != "all":
        errs.append("降权/加权只能作用于全部目标群（要做成只对某些群生效，请改用「不转」或「送审」）")

    pid = str(raw.get("id") or "").strip()
    if not pid:
        pid = new_id()
        while existing_ids and pid in existing_ids:
            pid = new_id()[:-1] + str(int(time.time() * 1000) % 10)
            time.sleep(0.002)
    p["id"] = pid
    p["createdAt"] = str(raw.get("createdAt") or "").strip() or _now()
    p["updatedAt"] = str(raw.get("updatedAt") or "").strip() or p["createdAt"]
    return p, errs


def load() -> list:
    """读全部策略（按 order、id 排序）；文件改动后自动重载。"""
    path = store_path()
    with _LOCK:
        try:
            mt = os.path.getmtime(path)
        except OSError:
            _CACHE.update({"path": path, "mtime": None, "data": []})
            return []
        if _CACHE["path"] == path and _CACHE["mtime"] == mt:
            return [dict(x) for x in _CACHE["data"]]
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            items = raw.get("policies") if isinstance(raw, dict) else raw
            items = items if isinstance(items, list) else []
            data = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                p, errs = validate(it)
                if not errs:
                    data.append(p)
            data.sort(key=lambda x: (int(x.get("order") or 100), str(x.get("id") or "")))
            _CACHE.update({"path": path, "mtime": mt, "data": data})
            return [dict(x) for x in data]
        except Exception:  # noqa: BLE001
            # 文件坏了不能把整台程序拖垮：当没有策略（并保留旧缓存）
            return [dict(x) for x in _CACHE["data"]] if _CACHE["path"] == path else []


def save_raw(policies: list) -> None:
    """原子写：临时文件 + os.replace。"""
    path = store_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    doc = {"version": 1, "policies": policies}
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    with _LOCK:
        _CACHE["mtime"] = None


def save_all(policies: list) -> list:
    """整表保存（面板增删改后调用）：逐条校验，返回归一化后的列表。"""
    clean, seen = [], set()
    for i, it in enumerate(policies or []):
        if not isinstance(it, dict):
            continue
        p, errs = validate(it, existing_ids=seen)
        if errs:
            continue
        if p["id"] in seen:
            continue
        seen.add(p["id"])
        clean.append(p)
    clean = clean[:MAX_POLICIES]
    clean.sort(key=lambda x: (int(x.get("order") or 100), str(x.get("id") or "")))
    save_raw(clean)
    with _LOCK:
        _CACHE.update({"path": store_path(), "mtime": None, "data": clean})
    return clean


def source_group_ok(policy: dict, source_group: int) -> bool:
    sg = ((policy or {}).get("scope") or {}).get("sourceGroupIds") or []
    if not sg:
        return True
    try:
        return int(source_group or 0) in set(int(x) for x in sg)
    except Exception:  # noqa: BLE001
        return True


def confidence_min(policy: dict, default: float = 0.6) -> float:
    _ = policy
    return float(default)


def pick_final(hits: list) -> dict | None:
    """多条命中里按优先级取最终结论。

    hits: [{"id","name","action","confidence","reason","units","groupMode","groupIds"}...]
    顺序：不转 > 送审 > 只记录 > 降权 > 加权；同级「排序号」小的胜；排序号相同后建的（id 大）覆盖。
    这里 hits 里带 "order" 与 "id"，按 (ACTION_ORDER desc, order asc, id desc) 排。
    """
    if not hits:
        return None
    # 稳定排序分三步：先 id 降序（后建在前）→ 再 order 升序 → 最后动作优先级降序
    rows = sorted(hits, key=lambda h: str(h.get("id") or ""), reverse=True)
    rows = sorted(rows, key=lambda h: int(h.get("order") or 100))
    rows = sorted(rows, key=lambda h: -int(ACTION_ORDER.get(str(h.get("action") or ""), 0)))
    return rows[0]


def applicable(policy_or_hit: dict, label: str) -> bool:
    """该策略/命中是否作用于某个目标群（label 形如 group:123 / private:456）。"""
    gm = str((policy_or_hit.get("groupMode")
              if "groupMode" in policy_or_hit
              else ((policy_or_hit.get("scope") or {}).get("groupMode") or "all"))).lower()
    if gm != "include":
        return True
    gids = policy_or_hit.get("groupIds")
    if gids is None:
        gids = (policy_or_hit.get("scope") or {}).get("groupIds") or []
    try:
        tid = int(str(label).split(":", 1)[1])
    except Exception:  # noqa: BLE001
        return False
    return tid in set(int(x) for x in gids)


def target_decisions(cp_extra: dict, labels: list) -> dict:
    """发布时逐目标群判：label → {"action": block|review|allow, "hits": [..]}。

    只处理「仅指定目标群生效」（groupMode=include）的命中；全量命中在落库时就已经生效了。
    """
    hits = [h for h in ((cp_extra or {}).get("hits") or [])
            if str(h.get("groupMode") or "all").lower() == "include"]
    out = {}
    for lb in labels or []:
        mine = [h for h in hits if applicable(h, lb)]
        fin = pick_final(mine)
        act = str((fin or {}).get("action") or "allow")
        if act in ("block", "review", "log_only"):
            out[lb] = {"action": "block" if act != "review" else "review", "why": fin}
        else:
            out[lb] = {"action": "allow", "why": None}
    return out


def describe_hit(h: dict) -> str:
    """命中原因的一行人话（日志 / 审核文案 / 面板共用）。"""
    nm = h.get("name") or h.get("id") or "未命名策略"
    act = ACTION_LABELS.get(str(h.get("action") or ""), str(h.get("action") or ""))
    why = str(h.get("reason") or "").strip()
    units = [str(u) for u in (h.get("units") or []) if str(u).strip()]
    out = f"命中定制策略：{nm}（处理：{act}）"
    if why:
        out += f"｜{why[:120]}"
    if units:
        out += f"｜涉及：{'、'.join(units[:4])}"
    return out
