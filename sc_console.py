# -*- coding: utf-8 -*-
"""sc_console —— 搬屎脚本自己的 QQ 控制台（/help 分级目录 + 模糊查找 + 直接改）。

入口只有两个：管理员私聊、以及中转群（staging_group）。其他发送者一律静默忽略，
免得群里闲人发个 /help 就把参数面板抖出来。

交互完全用中文、纯序号：
    /常用            → 最常改的参数一张表，回序号直接改
    /help            → 列出参数大类（1..N，带每类参数数量）
    回大类序号        → 列出该类参数（大类号.序号 中文名：当前值；超过一页自动分页，回 下页/上页）
    回子项序号        → 显示说明、范围、等新值
    回新值            → 校验并保存（热更新）
    /看 参数名        → 只看当前值与说明（不进入修改态）
    /开 参数名 /关 参数名 → 布尔开关一键改
    /改 参数名 新值    → 跳过目录直接改（参数名不唯一会列出候选；也支持 参数名=新值）
    /找 关键字        → 在中文名、路径、说明、当前值里模糊匹配（/查找 同义）
    /撤销            → 撤回上一次控制台改的参数；/历史 看最近改动
    /取消 /返回       → 退出当前交互 / 回上一层
    /状态             → 今天的投放概况
    /急停             → 暂停搬屎（不采集/不判分/不投放），并立即释放本地 VLM/鉴图/OCR 内存；QQ 协议保持在线

状态存在内存里，按 (QQ, 会话) 隔离；10 分钟无操作自动失效。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime

import sc_config

TTL = 600.0
_STATE: dict = {}
_HISTORY: dict = {}          # 每个用户最近的控制台修改，供 /撤销、/历史
_HISTORY_MAX = 20
_PAGE_SIZE = 12              # 大类参数列表每页条数（QQ 单条消息有限长，分页避免被截断）
_HOT_PATHS = (               # /常用 展示的高频参数（按展示顺序；配置里没有的自动跳过）
    "sensitive.enforcement", "review.default_mode", "mode.engine",
    "score_threshold", "dry_run", "max_publish_per_day",
    "min_interval_minutes", "targets", "source_groups",
    "mode.keywords", "images.drop_meme", "offpeak.enabled",
)

# 不进控制台的段：纯界面/内部迁移项，改了也没意义
_SKIP_SECS = {"keywords"}  # 关键词抽取在「OCR 侦察兵」里已有明确项，避免重复
_SECRET_AUTO = ("password",)
_MASK_PATHS = {"snowluma_token", "search.apis"}
_VALUE_TRUE = {"开", "开启", "打开", "启用", "true", "1", "yes", "on", "是", "对"}
_VALUE_FALSE = {"关", "关闭", "关掉", "禁用", "停用", "false", "0", "no", "off", "否", "不"}
_MIN_MAX = ("min", "max")


# 真实引擎模块句柄。引擎直接用 `python shicurator.py` 跑时模块名是 `__main__`，
# 这里再 `import shicurator` 会拿到一份**新的模块副本**——它的 `_PAUSED` / `_STOP`
# 和真正在跑的不是同一个 Event：/急停 回话发了、标志却设在副本上，主进程完全没停
# （2026-12-16 22:10 用户实测 /急停 未生效的根因）。
_ENGINE = None


def bind_engine(mod) -> None:
    """由引擎启动时调用，把真正的模块句柄交给控制台。"""
    global _ENGINE
    _ENGINE = mod


def _engine():
    """拿真正的引擎模块：优先 bind 进来的，否则退回普通 import（测试/面板模式）。"""
    if _ENGINE is not None:
        return _ENGINE
    try:
        import shicurator as S
        return S
    except Exception:  # noqa: BLE001
        return None


def _cfg() -> dict:
    S = _engine()
    if S is not None:
        try:
            return S._cfg
        except Exception:  # noqa: BLE001
            pass
    try:
        return sc_config.normalize(sc_config.load())
    except Exception:  # noqa: BLE001
        return {}


def _visible_fields(sec: dict) -> list:
    return [f for f in (sec.get("fields") or []) if not f.get("hidden")]


def _sections() -> list:
    return [s for s in sc_config.SECTIONS if s.get("id") not in _SKIP_SECS]


def _mask_secret(s) -> str:
    s = str(s or "").strip()
    if not s:
        return "（空）"
    if len(s) <= 8:
        return "****"
    return s[:4] + "****" + s[-4:]


def _mask_items(val) -> str:
    """API 列表打码：每行最后一段是 key（地址 | key / 地址 | 模型 | key /
    名称 | 地址 | 模型 | key），只显示前 4 后 4，中间打码。"""
    rows = val if isinstance(val, list) else str(val or "").splitlines()
    out = []
    for line in rows:
        s = str(line or "").strip()
        if not s:
            continue
        segs = [x.strip() for x in s.split("|")]
        if len(segs) >= 2:
            segs[-1] = _mask_secret(segs[-1])
        out.append(" | ".join(segs))
    return "；".join(out) if out else "（空）"


def _mask(val, field: dict) -> str:
    # vlm_api.items 是 strlist，但每行末尾可能带 key（sk-xxx）——这种必须打码
    if field.get("path") in ("vlm_api.items", "search.apis"):
        return _mask_items(val)
    if field.get("type") in _SECRET_AUTO or field.get("path") in _MASK_PATHS:
        return _mask_secret(val)
    return _show(val, field)


def _show(val, field: dict) -> str:
    t = field.get("type")
    if t == "bool":
        return "开" if val else "关"
    if t == "select":
        lab = (field.get("labels") or {}).get(str(val))
        return f"{lab}（{val}）" if lab else str(val)
    if isinstance(val, list):
        return "、".join(str(x) for x in val) if val else "（空）"
    if val is None or val == "":
        return "（空）"
    if t in ("float",):
        try:
            return f"{float(val):g}"
        except Exception:  # noqa: BLE001
            return str(val)
    return str(val)


def _clip(text: str, n: int = 80) -> str:
    s = str(text or "")
    return s if len(s) <= n else s[: n - 1] + "…"


def _field_line(num: str, f: dict, cfg: dict) -> str:
    val = sc_config.get_path(cfg, f["path"], f.get("default"))
    return f"{num} {f['label']}：{_clip(_mask(val, f))}"


def _norm_tok(s) -> str:
    """比较用归一化：去大小写、空格与常见标点符号。"""
    return re.sub(r"[\s_\-./\\·:：（）()【】\[\]、，,]+", "", str(s or "").strip().lower())


def _all_fields() -> list:
    """[(所在大类标题, 字段), ...]，按 schema 顺序。"""
    out = []
    for sec in _sections():
        for f in _visible_fields(sec):
            out.append((str(sec.get("title") or ""), f))
    return out


def _find_field(token: str, fields: list | None = None):
    """按路径 / 精确中文名 / 归一化名 / 唯一包含匹配找字段。返回 (field, matches)。"""
    tok = str(token or "").strip()
    if not tok:
        return None, []
    m_ref = re.fullmatch(r"(\d+)\.(\d+)", tok)
    if m_ref:
        # 支持列表里的「大类.序号」直接当参数名用（/看 6.9、/改 6.9 新值）
        _secs = _sections()
        _si, _j = int(m_ref.group(1)), int(m_ref.group(2))
        if 1 <= _si <= len(_secs):
            _fs = _visible_fields(_secs[_si - 1])
            if 1 <= _j <= len(_fs):
                return _fs[_j - 1], [_fs[_j - 1]]
    if fields is not None:
        pool = [x[2] if isinstance(x, tuple) else x for x in fields]
        titled = [("", f) for f in pool]
    else:
        titled = _all_fields()
        pool = [f for _t, f in titled]
    # 路径精确
    for f in pool:
        if f["path"] == tok:
            return f, [f]
    # 中文名精确
    for f in pool:
        if str(f["label"]) == tok:
            return f, [f]
    # 归一化后精确（忽略空格/下划线/大小写/标点），再试路径末段（share.min_score 的 min_score）
    nt = _norm_tok(tok)
    if nt:
        exact = [f for f in pool
                 if _norm_tok(f.get("label")) == nt or _norm_tok(f.get("path")) == nt
                 or _norm_tok(str(f.get("path") or "").split(".")[-1]) == nt]
        if len(exact) == 1:
            return exact[0], exact
        if exact:
            exact.sort(key=lambda f: len(str(f.get("label") or "")))
            return None, exact
    # 包含匹配：中文名 / 路径 / 大类标题 / 说明 / 建议 / 当前值
    cfg = _cfg()
    low = tok.lower()
    nlow = nt
    hits = []
    rank = {}
    for title, f in titled:
        hay = " ".join([str(f.get("label") or ""), str(f.get("path") or ""),
                        str(f.get("hint") or ""), str(f.get("advice") or ""),
                        _show(sc_config.get_path(cfg, f["path"], f.get("default")), f), title]).lower()
        if low in hay or (nlow and nlow in _norm_tok(hay)):
            hits.append(f)
            nm = _norm_tok(f.get("label")) + _norm_tok(f.get("path"))
            if nlow and nlow in nm:
                rank[f["path"]] = 0
            elif title and low in title.lower():
                rank[f["path"]] = 1
            else:
                rank[f["path"]] = 2
    hits.sort(key=lambda f: (rank.get(f["path"], 2), len(str(f.get("label") or ""))))
    if len(hits) == 1:
        return hits[0], hits
    return None, hits


def _coerce_value(f: dict, raw: str):
    """把用户发来的新值转成字段类型；不合法抛 ValueError（中文原因）。"""
    t = f.get("type")
    s = str(raw or "").strip()
    if t == "bool":
        low = s.lower()
        if low in _VALUE_TRUE or s in _VALUE_TRUE:
            return True
        if low in _VALUE_FALSE or s in _VALUE_FALSE:
            return False
        raise ValueError("无法识别，请输入 开 / 关")
    if t == "int":
        try:
            v = int(float(s))
        except Exception:  # noqa: BLE001
            raise ValueError("需要一个整数")
        if "min" in f and v < f["min"]:
            raise ValueError(f"不能小于 {f['min']}")
        if "max" in f and v > f["max"]:
            raise ValueError(f"不能大于 {f['max']}")
        return v
    if t == "float":
        try:
            v = float(s)
        except Exception:  # noqa: BLE001
            raise ValueError("需要一个数字")
        if "min" in f and v < f["min"]:
            raise ValueError(f"不能小于 {f['min']}")
        if "max" in f and v > f["max"]:
            raise ValueError(f"不能大于 {f['max']}")
        return v
    if t == "select":
        opts = [str(x) for x in (f.get("options") or [])]
        labels = f.get("labels") or {}
        if s in opts:
            return s
        # 标签名精确
        for k, v in labels.items():
            if s == str(v) or s == str(k):
                return str(k)
        # 唯一前缀/包含
        cand = [o for o in opts if s and (o.lower().startswith(s.lower()) or s.lower() in o.lower())]
        if len(cand) == 1:
            return cand[0]
        if len(cand) > 1:
            raise ValueError("匹配到多个选项，请回复完整选项名：" + " / ".join(cand[:8]))
        raise ValueError("不在可选列表里。可选：" + " / ".join(opts))
    if t in ("strlist", "intlist", "multiselect", "targetlist"):
        parts = [x.strip() for x in re.split(r"[\n,，、]+", s) if x.strip()]
        if t == "intlist":
            try:
                return [int(x) for x in parts]
            except Exception:  # noqa: BLE001
                raise ValueError("需要一串数字，用逗号或顿号分隔")
        if t == "multiselect":
            opts = [str(x) for x in (f.get("options") or [])]
            if not opts:
                try:
                    opts = list((_cfg().get("categories") or {}).keys())
                    opts = [x for x in opts if not x.startswith("_")]
                except Exception:  # noqa: BLE001
                    opts = []
            bad = [p for p in parts if opts and p not in opts]
            if bad:
                raise ValueError("不在可选类别里：" + "、".join(bad) + "。可选：" + " / ".join(opts[:12]))
            return parts
        if t == "targetlist":
            return sc_config.parse_targets(parts) if hasattr(sc_config, "parse_targets") else parts
        return parts
    return s


def _fmt_detail(f: dict) -> str:
    t = f.get("type")
    bits = []
    if t == "bool":
        bits.append("可填：开 / 关")
    elif t == "select":
        opts = [str(x) for x in (f.get("options") or [])]
        bits.append("可选：" + " / ".join(opts))
    if "min" in f or "max" in f:
        bits.append(f"范围：{f.get('min', '…')} ~ {f.get('max', '…')}")
    if f.get("restart"):
        bits.append("改完需要重启搬屎")
    if t == "multiselect":
        opts = [str(x) for x in (f.get("options") or [])]
        if opts:
            bits.append("可选：" + " / ".join(opts))
    if t in ("strlist", "intlist", "multiselect", "targetlist"):
        bits.append("多个值用逗号/顿号分隔（或用换行）")
    return "；".join(bits)


def _reply(ob, evt: dict, text: str) -> None:
    if ob is None:
        return
    mtype = evt.get("message_type")
    if mtype == "group":
        ob.call("send_group_msg", {"group_id": int(evt.get("group_id") or 0),
                                   "message": [{"type": "text", "data": {"text": str(text)[:3000]}}]},
                timeout=20)
    else:
        ob.call("send_private_msg", {"user_id": int(evt.get("user_id") or 0),
                                     "message": [{"type": "text", "data": {"text": str(text)[:3000]}}]},
                timeout=20)


def _reply_card(ob, evt: dict, text: str, name: str = "状态") -> None:
    """2026-12-31 第 8 条：状态指令的回复也用合并卡片包起来，避免刷屏。失败退回纯文字。"""
    if ob is None:
        return
    _t = str(text or "")[:3000]
    if evt.get("message_type") == "group":
        try:
            node = {"type": "node", "data": {
                "name": name, "uin": "0",
                "content": [{"type": "text", "data": {"text": _t}}]}}
            ob.call("send_forward_msg", {"group_id": int(evt.get("group_id") or 0),
                                         "messages": [node]}, timeout=60)
            return
        except Exception:  # noqa: BLE001
            pass
    _reply(ob, evt, _t)


def _key(evt: dict) -> tuple:
    return (int(evt.get("user_id") or 0),
            int(evt.get("group_id") or 0) if evt.get("message_type") == "group" else 0)


def _get_state(evt: dict) -> dict | None:
    st = _STATE.get(_key(evt))
    if not st:
        return None
    if time.time() - float(st.get("at") or 0) > TTL:
        _STATE.pop(_key(evt), None)
        return None
    return st


def _set_state(evt: dict, **kw) -> None:
    kw["at"] = time.time()
    _STATE[_key(evt)] = kw


def _back_text(evt: dict, cfg: dict) -> str:
    """QQ 控制台 /返回：回到上一层菜单（2026-12-24 第 7 条）。

    各层级的上一层：
      value（等新值）→ 来时的 params / matches（记在 state["back"] 里）
      params（某大类参数列表）→ 大类列表（顶层）
      matches（/查找 结果）→ 大类列表（顶层）
      tp_value → tp_fields；tp_fields → tp_list；raw_tp → 来时的 tp_fields / tp_list
      tp_list / cats（顶层）→ 已在顶层，提示 /help 重看 / /取消 退出
    """
    cfg = cfg or _cfg()
    st = _get_state(evt)
    if not st:
        _STATE.pop(_key(evt), None)
        return "当前没有进行中的菜单；发 /help 打开参数大类。"
    stage = str(st.get("stage") or "")
    if stage == "tp_value":
        doc = dict(st.get("tp_doc") or {})
        key = str(st.get("tp_key") or "")
        return _tp_fields_text(evt, cfg, doc, key)
    if stage == "tp_fields":
        doc = dict(st.get("tp_doc") or {})
        return _tp_menu_text(evt, cfg, doc)
    if stage == "raw_tp":
        doc = dict(st.get("tp_doc") or {})
        key = str(st.get("tp_key") or "")
        if key:
            return _tp_fields_text(evt, cfg, doc, key)
        return _tp_menu_text(evt, cfg, doc)
    if stage in ("tp_list", "cats"):
        if stage == "cats":
            return "已经在顶层「参数大类」了；发 /help 重看菜单，/取消 退出。"
        return _help_text(evt, cfg)
    if stage == "value":
        b = st.get("back") if isinstance(st.get("back"), dict) else {}
        bstage = str(b.get("stage") or "")
        if bstage == "params":
            try:
                sec = int(b.get("sec") or 0)
            except (TypeError, ValueError):
                sec = 0
            if 1 <= sec <= len(_sections()):
                return _list_section(evt, cfg, sec, page=int(b.get("page") or 0))
        if bstage == "matches" and b.get("fields"):
            return _list_matches(evt, b.get("fields") or [], cfg, str(b.get("title") or ""))
        if bstage == "hot":
            return _hot_text(evt, cfg)
        return _help_text(evt, cfg)
    if stage == "hot":
        return _help_text(evt, cfg)
    if stage in ("params", "matches"):
        return _help_text(evt, cfg)
    return _help_text(evt, cfg)


def _apply(field: dict, value, apply_cb) -> dict:
    cfg = sc_config.load()
    sc_config.set_path(cfg, field["path"], value)
    new = sc_config.normalize(cfg)
    # 关键词清单：拒绝违法/敏感词
    if field["path"] == "mode.keywords":
        bad = sc_config.validate_keywords(value)
        if bad:
            raise ValueError("关键词含违法/敏感词，已拒绝：" + "、".join(bad[:8]))
    if field["path"] == "target_policy":
        # 2026-12-22 需求 8：控制台改目标群策略时先校验结构，错在哪一行/字段直接回给用户
        _tpd, _tpe = sc_config.parse_target_policy(value)
        if _tpe:
            raise ValueError("目标群投放策略校验失败：" + "；".join(_tpe[:3]))
    sc_config.save(new)
    res = {}
    if apply_cb is not None:
        res = apply_cb(new) or {}
    saved = res.get("applied", True)
    restart = field.get("restart") or field["path"] in (res.get("restart") or [])
    if field["path"] == "target_policy":
        _tpd2, _ = sc_config.parse_target_policy(value)
        msg = f"✅ 已保存：{field['label']}（已配 {len(_tpd2)} 个目标）"
    else:
        msg = f"✅ 已保存：{field['label']} = {_show(value, field)}"
    if restart:
        msg += "\n（这个参数需要重启搬屎才生效）"
    if res.get("error"):
        msg += f"\n⚠ 热更新返回：{res['error']}"
    return {"message": msg, "applied": saved, "restart": bool(restart)}


def _help_text(evt: dict, cfg: dict) -> str:
    secs = _sections()
    total = sum(len(_visible_fields(s)) for s in secs)
    lines = ["📋 搬屎控制台 · 参数大类"]
    lines.append("⚡ 快捷：/常用 常改参数 · /看 名称 看值 · /开 名称 / /关 名称 一键开关 · "
                 "/改 名称 新值 · /找 关键字 · /撤销 撤回上次修改")
    lines.append(f"── 全部 {len(secs)} 类 / {total} 项 ──")
    for i, sec in enumerate(secs, 1):
        lines.append(f"{i}. {sec.get('title')}（{len(_visible_fields(sec))} 项）")
    lines.append("回复序号进入（长列表自动分页，回「下页」/「上页」翻页），/返回 上一层，/取消 退出；"
                 "也可 /查找 关键字 或 /改 参数名 新值。")
    lines.append("🛑 急停：/急停（暂停采集/判分/投放，QQ 协议保持在线）")
    lines.append("📊 状态：/状态（看投放概况）")
    lines.append("▶ 恢复：/恢复（继续搬屎）")
    lines.append("🔄 重启：/重启（重启搬屎）")
    lines.append("🔎 查真假：引用一条消息发「/查真假」（必须带斜杠；同义词句 /查 /核验 等亦可，仅搬史管理员可用）"
                 "——检索证据核查真伪（请谨慎核查合并聊天记录卡片：此为硬核查，"
                 "不会做「是否适用查真假」的判定，多图时会消耗较多资源）")
    lines.append("🔁 源群同步：引用搬史 bot 的查真假消息发 /源群同步——把判定同步回来源群")
    _set_state(evt, stage="cats", secs=secs)
    return "\n".join(lines)


def _list_section(evt: dict, cfg: dict, sec_idx: int, page: int = 0) -> str:
    secs = _sections()
    if sec_idx < 1 or sec_idx > len(secs):
        return f"⚠ 序号超出范围（1–{len(secs)}）"
    sec = secs[sec_idx - 1]
    fields = _visible_fields(sec)
    pages = max(1, (len(fields) + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(0, min(int(page or 0), pages - 1))
    start = page * _PAGE_SIZE
    lines = [f"📂 {sec.get('title')}" + (f"（第 {page + 1}/{pages} 页）" if pages > 1 else "")]
    for j, f in enumerate(fields[start:start + _PAGE_SIZE], start + 1):
        lines.append(_field_line(f"{sec_idx}.{j}", f, cfg))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append("上页")
        if page < pages - 1:
            nav.append("下页")
        lines.append(f"共 {len(fields)} 项 · 回「{'」/「'.join(nav)}」翻页")
    lines.append("回复「大类.序号」继续，/返回 大类，/取消 退出。")
    _set_state(evt, stage="params", sec=sec_idx, fields=fields, secs=secs,
               page=page, pages=pages)
    return "\n".join(lines)


def _show_field(evt: dict, f: dict) -> str:
    cfg = _cfg()
    if f.get("path") == "target_policy":
        # 需求 8：目标群策略是结构化 YAML，不让用户在 QQ 里手敲缩进；进分步菜单
        return _tp_menu_text(evt, cfg, _tp_doc_now(cfg))
    val = sc_config.get_path(cfg, f["path"], f.get("default"))
    lines = [f"🔧 {f['label']}",
             f"当前值：{_mask(val, f)}",
             f"说明：{f.get('hint') or '（无）'}"]
    if f.get("advice"):
        lines.append(f"建议：{f.get('advice')}")
    extra = _fmt_detail(f)
    if extra:
        lines.append(extra)
    lines.append(f"参数名：{f['path']}")
    if f.get("type") == "bool":
        lines.append("👉 直接回复 开 / 关，或直接发 /开 参数名、/关 参数名")
    lines.append("请输入新值，/取消 放弃：")
    return "\n".join(lines)


def _hot_fields() -> list:
    """常用参数对象列表（按 _HOT_PATHS 顺序；schema 里找不到的跳过）。"""
    by_path = {f["path"]: f for _t, f in _all_fields()}
    return [by_path[p] for p in _HOT_PATHS if p in by_path]


def _hot_text(evt: dict, cfg: dict, note: str = "") -> str:
    fields = _hot_fields()
    lines = ["⭐ 常用参数（回复序号直接改）"]
    if note:
        lines.append(note)
    for i, f in enumerate(fields, 1):
        lines.append(_field_line(str(i), f, cfg))
    lines.append("也可以直接 /看 名称、/开 名称、/关 名称、/改 名称 新值；"
                 "没在这里的用 /查找 关键字 或 /help 看全部大类。")
    _set_state(evt, stage="hot", fields=fields, secs=_sections())
    return "\n".join(lines)


def _view_text(f: dict, cfg: dict) -> str:
    """/看：只看值 + 说明，不改状态（不会误把下一句话当新值）。"""
    val = sc_config.get_path(cfg, f["path"], f.get("default"))
    lines = [f"🔍 {f['label']}",
             f"当前值：{_mask(val, f)}",
             f"说明：{f.get('hint') or '（无）'}"]
    if f.get("advice"):
        lines.append(f"建议：{f.get('advice')}")
    extra = _fmt_detail(f)
    if extra:
        lines.append(extra)
    lines.append(f"参数名：{f['path']}")
    lines.append(("要改请发 /改 参数名 新值，或直接回 /开 /关"
                  if f.get("type") == "bool" else "要改请发 /改 参数名 新值"))
    return "\n".join(lines)


def _hist_key(evt: dict) -> tuple:
    return _key(evt)


def _record_change(evt: dict, f: dict, old, new) -> None:
    k = _hist_key(evt)
    lst = _HISTORY.setdefault(k, [])
    lst.append({"path": f["path"], "label": f.get("label") or f["path"],
                "old": old, "new": new, "at": time.time()})
    del lst[:-_HISTORY_MAX]


def _do_apply(evt: dict, f: dict, value, apply_cb) -> dict:
    """走 _apply 保存，成功后在用户历史里记一笔（供 /撤销、/历史）。"""
    old = sc_config.get_path(_cfg(), f["path"], f.get("default"))
    r = _apply(f, value, apply_cb)
    try:
        _record_change(evt, f, old, value)
    except Exception:  # noqa: BLE001
        pass
    return r


def _undo_text(evt: dict, apply_cb) -> str:
    k = _hist_key(evt)
    lst = _HISTORY.get(k) or []
    if not lst:
        return "没有可撤销的修改（只记控制台里改过的参数）。"
    last = lst[-1]
    f, _hits = _find_field(last.get("path") or "")
    if not f:
        return f"⚠ 撤销失败：字段 {last.get('path')} 已不存在。"
    try:
        r = _apply(f, last.get("old"), apply_cb)
    except Exception as exc:  # noqa: BLE001
        return f"⚠ 撤销失败：{exc}"
    lst.pop()
    return (f"↩ 已撤销上一处修改：{last.get('label')} 恢复为 "
            f"{_show(last.get('old'), f)}\n{r.get('message') or ''}").strip()


def _history_text(evt: dict) -> str:
    lst = _HISTORY.get(_hist_key(evt)) or []
    if not lst:
        return "还没有控制台修改记录。"
    lines = ["🕘 最近的控制台修改（/撤销 撤回最后一条）"]
    for it in reversed(lst[-5:]):
        ts = time.strftime("%m-%d %H:%M", time.localtime(float(it.get("at") or 0)))
        lines.append(f"· {ts} {it.get('label')} → {it.get('new')}")
    return "\n".join(lines)


def _list_matches(evt: dict, hits: list, cfg: dict, title: str) -> str:
    lines = [f"匹配「{title}」："]
    for i, f in enumerate(hits[:20], 1):
        lines.append(_field_line(str(i), f, cfg))
    lines.append("回复序号修改，/返回 大类，/取消 退出。")
    _set_state(evt, stage="matches", fields=hits[:20], secs=_sections(), title=str(title or ""))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2026-12-22 需求 8：目标群投放策略（target_policy）的分步编辑
# QQ 里让用户手敲多行 YAML 缩进不现实（截图里用户看到当前值就只好 /取消）。
# 这里给一套「目标 → 字段 → 新值」的中文菜单；高级用户仍可 /源码 直接贴 YAML/JSON。
# ---------------------------------------------------------------------------
_TP_EDIT_FIELDS = [
    ("min_score", "最低分门槛（0–10；填「清空」= 用全局门槛）"),
    ("categories", "只收这些分类（逗号分隔；填「清空」= 不限）"),
    ("deny_categories", "排除这些分类（逗号分隔；填「清空」= 不排除）"),
    ("block_words", "屏蔽词（命中直接不投）"),
    ("avoid_strict_words", "硬避开词（命中不投）"),
    ("prefer_words", "偏好词（命中加权）"),
    ("soft_allow_words", "软放行词（命中软放行）"),
    ("allow_words", "放行词"),
    ("avoid_words", "避开词（命中降权）"),
]


def _tp_field_obj() -> dict:
    for sec in _sections():
        for f in _visible_fields(sec):
            if f.get("path") == "target_policy":
                return f
    return {"path": "target_policy", "label": "按目标群定制投放策略", "type": "text"}


def _tp_doc_now(cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else _cfg()
    doc, _errs = sc_config.parse_target_policy((cfg or {}).get("target_policy") or "")
    return dict(doc or {})


def _tp_target_keys(cfg: dict, doc: dict) -> list:
    keys = []
    for t in (cfg or {}).get("targets") or []:
        if isinstance(t, dict):
            k = f"private:{t.get('id')}" if str(t.get("kind") or "group") == "private" else str(t.get("id") or "")
        else:
            k = str(t or "").strip()
        if k and k not in keys:
            keys.append(k)
    for k in (doc or {}).keys():
        if k not in keys:
            keys.append(str(k))
    return keys


def _tp_target_label(key: str, cfg: dict) -> str:
    key = str(key)
    if key.startswith("private:"):
        return f"私聊 {key}"
    nm = ""
    try:
        S = _engine()
        ob = getattr(S, "OB", None) if S is not None else None
        if ob is not None:
            nm = str(ob.get_group_name(int(key)) or "")
    except Exception:  # noqa: BLE001
        nm = ""
    if nm and nm != key:
        return f"目标群 {key}（{nm}）"
    return f"目标群 {key}"


def _tp_summary(rule: dict) -> str:
    parts = []
    if (rule or {}).get("min_score") not in (None, ""):
        parts.append(f"最低分 {rule.get('min_score')}")
    for f, lab in (("categories", "只收"), ("deny_categories", "排除"),
                   ("block_words", "屏蔽词"), ("avoid_strict_words", "硬避开词"),
                   ("prefer_words", "偏好词"), ("soft_allow_words", "软放行词"),
                   ("allow_words", "放行词"), ("avoid_words", "避开词")):
        v = (rule or {}).get(f) or []
        if v:
            shown = "/".join(str(x) for x in v[:3]) + ("…" if len(v) > 3 else "")
            parts.append(f"{lab} {shown}")
    if (rule or {}).get("semantic_rules"):
        parts.append(f"语义规则 {len(rule['semantic_rules'])} 条")
    return " · ".join(parts) or "已配置（空）"


def _tp_save(doc: dict, apply_cb) -> dict:
    raw = json.dumps(doc, ensure_ascii=False, indent=2) if doc else ""
    return _apply(_tp_field_obj(), raw, apply_cb)


def _tp_menu_text(evt: dict, cfg: dict, doc: dict, note: str = "") -> str:
    keys = _tp_target_keys(cfg, doc)
    lines = ["🔧 按目标群定制投放策略"]
    if note:
        lines.append(note)
    if not keys:
        lines.append("还没有投放目标（先用 /改 targets 填投放目标群）。")
    for i, k in enumerate(keys, 1):
        rule = (doc or {}).get(k)
        lines.append(f"{i}. {_tp_target_label(k, cfg)}：" +
                     (_tp_summary(rule) if rule is not None else "未配置（用全局策略）"))
    lines.append("回复序号编辑该目标；/新增 群号 新建；/源码 原文 YAML；/清空 清空全部；/取消 退出。")
    _set_state(evt, stage="tp_list", tp_doc=dict(doc or {}), tp_keys=keys)
    return "\n".join(lines)


def _tp_fields_text(evt: dict, cfg: dict, doc: dict, key: str, note: str = "") -> str:
    rule = (doc or {}).get(key) or {}
    lines = [f"📂 {_tp_target_label(key, cfg)} 的投放策略"]
    if note:
        lines.append(note)
    for i, (f, lab) in enumerate(_TP_EDIT_FIELDS, 1):
        v = rule.get(f)
        if f == "min_score":
            cur = "未设（用全局）" if v in (None, "") else str(v)
        else:
            cur = "、".join(str(x) for x in v) if v else "未设"
        lines.append(f"{i}. {lab}：{cur}")
    if rule.get("semantic_rules"):
        lines.append(f"（另配了语义规则 {len(rule['semantic_rules'])} 条：请在面板编辑或 /源码）")
    lines.append("回复序号修改；/清空 清空此目标；/返回 目标列表；/取消 退出。")
    _set_state(evt, stage="tp_fields", tp_doc=dict(doc or {}), tp_key=str(key))
    return "\n".join(lines)


def _tp_norm_key(raw: str) -> str:
    s = str(raw or "").strip().strip('"\'')
    if s.startswith("private:"):
        s = "private:" + s[8:].strip()
    return s


def _tp_split_words(raw: str) -> list:
    return [x.strip() for x in re.split(r"[,，、;；\n]+", str(raw or "")) if x.strip()]


def _enforcement_desc(val: str) -> str:
    """执法档位的短说明（/状态 用，手机上也读得完）。"""
    v = str(val or "").strip().lower()
    table = {
        "quarantine": "quarantine（敏感内容只留本机，一个群都不发）",
        "staging": "staging（敏感内容发中转群，不进目标群）",
        "allow": "allow（擦边项可直投目标群 ⚠️风险档，建议保持 quarantine）",
        "review": "review（未判内容推审核群，不直投目标群）",
    }
    return table.get(v, v or "（未设置）")


def _pending_breakdown(conn) -> tuple:
    """把 candidate_pool 里 pending/deferred 拆成 (合计, 达标排队待投, 差门槛)。

    光数 status='pending' 会把「差门槛 / 分类关了」永远投不出去的条目也报成待处理，
    用户看到「待处理 53 条」会以为马上要发。口径与面板 disposition_of 保持一致。
    """
    _prows = conn.execute(
        "SELECT status, category, score, route, defer_reason, engine, extra, policy_delta "
        "FROM candidate_pool WHERE status IN ('pending','deferred')").fetchall()
    pending = len(_prows)
    pending_ready = 0
    pending_wait = 0
    try:
        _engm = _engine()
        _cfgm = _cfg()
        for _r in _prows:
            if _r["status"] == "deferred":
                pending_wait += 1
                continue
            try:
                _ex = json.loads(_r["extra"] or "{}")
            except Exception:  # noqa: BLE001
                _ex = {}
            _sc = float(_r["score"] or 0)
            try:
                _sc += float(_r["policy_delta"] or 0)
            except Exception:  # noqa: BLE001
                pass
            _disp = _engm.disposition_of(
                _r["status"], _sc, _r["category"] or "", _r["route"] or "",
                _cfgm, _r["defer_reason"] or "", str(_r["engine"] or ""), _ex)
            if str(_disp).startswith("达标待投"):
                pending_ready += 1
            else:
                pending_wait += 1
    except Exception:  # noqa: BLE001
        pending_ready, pending_wait = 0, pending
    return pending, pending_ready, pending_wait


def _status_text() -> str:
    """QQ 控制台 /状态 的整段文案（2026-12-23 第 11 条：按用户给的模板重排）。

    手机和电脑都看：每条信息单独一行，链路项「标题：状态」+ 下一行副信息，
    不再把五六段信息挤在一行里。云端文本 + 云端视觉合并成「云端模型」一行。
    """
    try:
        with _engine().db() as conn:
            pending, pending_ready, pending_wait = _pending_breakdown(conn)
            today = conn.execute(
                "SELECT COUNT(*) c FROM candidate_pool WHERE status='published' "
                "AND date(published_at)=date('now','localtime')").fetchone()["c"]
            quar = conn.execute(
                "SELECT COUNT(*) c FROM candidate_pool WHERE status='quarantined'").fetchone()["c"]
            try:
                _tk = conn.execute(
                    "SELECT COALESCE(SUM(COALESCE(prompt_tokens,0)+COALESCE(completion_tokens,0)),0) t, "
                    "COUNT(*) n FROM api_logs WHERE date(created_at)=date('now','localtime')"
                ).fetchone()
                tok_txt = str(int(_tk["t"] or 0))
                tok_n = int(_tk["n"] or 0)
            except Exception:  # noqa: BLE001
                tok_txt, tok_n = "0", 0
    except Exception as exc:  # noqa: BLE001
        return f"状态读取失败：{exc}"
    cfg = _cfg()
    eng = str((cfg.get("mode") or {}).get("engine") or "搬史模式")
    enf = str((cfg.get("sensitive") or {}).get("enforcement") or "")

    # 2026-12-29：攒批进度（和面板同口径，直接读后端 batch_progress）
    batch_line = "攒批：未开启"
    try:
        _bp = _engine().batch_progress() or {}
        if _bp.get("enabled"):
            if _bp.get("items"):
                batch_line = (f"攒批中：{int(_bp.get('images') or 0)} 张图（{int(_bp.get('items') or 0)} 条）"
                              f"｜距触发还差 {int(_bp.get('need') or 0)} 张"
                              f"｜剩余等待时长：{float(_bp.get('remain_min') or 0):g} 分")
                if _bp.get("gate_ok") is False:
                    batch_line += f"｜已暂停：{_bp.get('why') or '不在可投时段'}"
                elif _bp.get("ready"):
                    batch_line += "｜已到点，下一轮触发"
            else:
                batch_line = (f"攒批：暂无待攒（阈值 {int(_bp.get('threshold') or 0)} 张 / "
                              f"最长 {int(_bp.get('flush_min') or 0)} 分钟）")
    except Exception:  # noqa: BLE001
        pass

    # 链路状态：每项 = (标题行, [副行...])
    link = []
    q_txt = "—"
    try:
        import sc_panel
        st = sc_panel._status_payload()
        hb = st.get("engine") or {}
        q = int(hb.get("queue") or 0)
        q_txt = f"{'积压' if q > 30 else '通畅'}（待打分 {q} · 挂起 {int(hb.get('deferred') or 0)}）"

        # ---- 协议端
        if hb.get("mode") == "panel-only":
            link.append(("协议端：仅面板模式", ["未连接协议端（只开面板改配置）"]))
        elif hb.get("ws"):
            link.append(("协议端：在线", [f"{hb.get('ws_name') or '协议端'} · {int(hb.get('groups') or 0)} 个源群"]))
        else:
            link.append(("协议端：未连接", ["后台重连中"]))

        # ---- 本地 VLM：单模型兼任裁判/安全预筛/图文兜底
        lm = st.get("local_model") or {}
        _lm_raw = str(lm.get("text_model") or lm.get("model") or "").strip()
        # 只显示模型文件名，不显示目录（路径太长会把状态卡撑爆）
        _lm_name = _lm_raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        rtag = "主模型兼任" if _lm_name else "未载入模型"
        if lm.get("ok"):
            link.append((f"本地 VLM（{rtag}）：可用",
                         [f"{_lm_name or '本地 VLM'} · "
                          f"{int(lm.get('latency_ms') or 0)}ms"]))
        else:
            link.append((f"本地 VLM（{rtag}）：降级",
                         [str(lm.get("error") or "未连上")]))

        # ---- 本地鉴图官：待命 / 在跑 / 已关闭
        vt = st.get("vision") or {}
        vparts = []
        if vt.get("style"):
            vparts.append("风格")
        if (vt.get("person") or {}).get("enabled", True) and (vt.get("person") or {}).get("exists"):
            vparts.append("人形检测")
        if (vt.get("organ") or {}).get("enabled"):
            vparts.append("器官检测")
        if not vt.get("enabled"):
            link.append(("本地鉴图官：已关闭", []))
        elif not vparts:
            link.append(("本地鉴图官：模型没配全", ["风格 / 人形检测 / 器官检测都没就绪"]))
        else:
            _w = vt.get("worker") or {}
            _state = "在跑" if _w.get("pid") else "待命"
            _sub = " + ".join(vparts)
            if _w.get("rss_mb"):
                _sub += f" · {int(_w.get('rss_mb'))}MB"
            link.append((f"本地鉴图官：{_state}", [_sub]))

        # ---- 云端模型（文本终审 + 看图兜底合并成一项）
        cl = st.get("cloud") or {}
        if cl.get("text_key"):
            _m = cl.get("text_model") or (cl.get("primary") or {}).get("model") or "已配置"
            item = f"云端模型：已配置 · {_m}"
        else:
            item = "云端模型：未配 key（纯本地）"
        items = cl.get("items") or []
        alive = [it for it in items if it.get("ok") is True]
        dead = [it for it in items if it.get("ok") is False]
        if items:
            if alive:
                psub = f"API 池 {len(items)} 条备用（可用）"
            elif len(dead) == len(items):
                psub = f"API 池 {len(items)} 条备用（全部不可用）"
            else:
                psub = f"API 池 {len(items)} 条备用（未探活）"
        else:
            psub = "未配置 API 池"
        if cl.get("local_ok"):
            psub = "看图优先本地 VLM；" + psub
        link.append((item, [psub]))

        # ---- OCR
        ocr = st.get("ocr") or {}
        ocr_ok = bool((ocr.get("usable") or []) or ocr.get("loaded"))
        ocr_txt = (ocr.get("loaded") or (ocr.get("usable") or ["可用"])[0]) if ocr_ok else (ocr.get("error") or "未安装")
        link.append((f"OCR：{'可用 · ' if ocr_ok else '不可用 · '}{ocr_txt}", []))

        link_lines = []
        for head, subs in link:
            link_lines.append(head)
            link_lines.extend(subs)
    except Exception as exc:  # noqa: BLE001
        link_lines = [f"链路状态读取失败：{exc}"]

    return (f"📊 搬屎状态\n"
            f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"今日已发：{today} 条 ｜ 待投（达标排队）：{pending_ready} 条\n"
            f"差门槛：{pending_wait} 条（待处理合计 {pending}）｜ 隔离区：{quar} 条\n"
            f"队列：{q_txt}\n"
            f"{batch_line}\n"
            f"Token 估算：今日云端约 {tok_txt}（{tok_n} 次调用，按官方用量累计；本地 VLM 0 Token）\n"
            f"搬运模式：{eng}\n"
            f"执法档位：{_enforcement_desc(enf)}\n"
            f"🔗 链路状态\n" + "\n".join(link_lines))


def handle(evt: dict, cfg: dict | None = None, ob=None, apply_cb=None, scope: str = "full") -> bool:
    """处理一条私聊/中转群消息。返回 True = 已被控制台消费（调用方应停止后续处理）。
    scope="lite"：源群/目标群场景（仅管理员）只认不暴露/不改配置的指令：/状态、/急停、/恢复、/重启。"""
    if evt.get("post_type") != "message":
        return False
    cfg = cfg or _cfg()
    uid = int(evt.get("user_id") or 0)
    # 「管理员QQ」可以是 admin_qq（日报/告警/控制台），或连接页里那个 review_admin
    # （审核指令/控制台）。以前只认 admin_qq：只填了 review_admin 时 /help /状态 全都没反应。
    admin = int(cfg.get("admin_qq") or 0) or int(cfg.get("review_admin") or 0)
    if not admin or uid != admin:
        # 非管理员在中转群/私聊里发的东西：不当作指令（也不回，免得暴露控制台）
        return False
    msg = evt.get("message") or []
    if isinstance(msg, str):
        text = msg
    else:
        text = "".join(str((s.get("data") or {}).get("text") or "") for s in msg
                       if isinstance(s, dict) and s.get("type") == "text")
    text = (text or "").strip()
    if not text:
        return False
    # 全角斜杠/无斜杠也认 —— 但「无斜杠的普通聊天」只有在存在交互状态时才当输入，
    # 而且绝不能当指令解析（2026-12-21 第 1 条：普通聊天里发「停止/恢复/重启」，
    # 因为之前 /改 留下了 5 分钟交互状态，被自动补成 /停止 → 触发急停；这里彻底堵死）。
    auto_input = False
    slashed = text.startswith("/") or text.startswith("／")
    if not slashed:
        if scope == "lite":
            return False          # 源群/目标群：普通聊天一律不是指令（只认显式 /状态 /help）
        st0 = _get_state(evt)
        if not st0:
            return False
        text = "/" + text
        auto_input = True
    text = text.replace("／", "/").strip()
    low_cmd = text.lower()
    _CMD_WORDS = ("/help", "/帮助", "/取消", "/cancel", "/查找", "/改", "/状态", "/返回", "/back",
                  "/急停", "/紧急停止", "/停止", "/stop", "/emergency",
                  "/恢复", "/继续", "/resume", "/重启", "/restart")
    if auto_input and (low_cmd in _CMD_WORDS or low_cmd.startswith("/help")
                       or low_cmd.startswith("/查找") or low_cmd.startswith("/改")
                       or low_cmd.startswith("/状态")):
        # 有交互状态时发来的普通文字恰好像指令：不执行指令，只当普通输入交给状态机处理；
        # 急停/恢复/重启这类全局动作必须显式带 / 才会生效。
        return False
    if scope == "lite":
        low = text.lower()
        if text.startswith("/help") or text == "/帮助":
            # 2027-01-02：群内 /help 回复合并卡片包起来防刷屏（失败退回纯文字）。
            _reply_card(ob, evt,
                        "📋 群里可用的指令（管理员QQ）\n"
                        "· /状态 — 看投放概况 + 链路状态\n"
                        "· /查真假 — 引用一条消息发「/查真假」（必须带斜杠，防误触发；"
                        "同义词句 /查 /核验 等亦可，仅搬史管理员可用）检索证据核查真伪；"
                        "合并聊天记录卡片是硬核查（多图耗资源），请谨慎使用\n"
                        "· /源群同步 — 引用搬史 bot 的查真假消息，把判定同步回来源群\n"
                        "· /加样本 — 引用一条消息发「/加 选项」（0.应当转 1.不应转 "
                        "2.不应隔离 3.应当隔离 4.相关 5.混入，仅搬史管理员可用）"
                        "把这条消息存进模型准确性测试样本库；文件/视频不能加，"
                        "链接分享卡片可以；本地 VLM 在线会自动初判，不在线用云端代劳\n"
                        "· /help — 看这份清单\n"
                        "（/急停 /恢复 /重启 为避免误触，请到管理员私聊或中转群发送；源群/目标群不执行）",
                        name="搬屎指令")
            return True
        if text.startswith("/状态"):
            _reply_card(ob, evt, _status_text())
            return True
        if low.startswith(("/急停", "/紧急停止", "/停止", "/stop", "/emergency",
                           "/恢复", "/继续", "/resume", "/重启", "/restart")):
            _reply(ob, evt, "⚠ 为避免群里误触，源群/目标群不执行急停/恢复/重启。"
                            "请到管理员私聊或中转群发送。")
            return True
        return False
    if text.startswith("/help") or text == "/帮助":
        _reply(ob, evt, _help_text(evt, cfg))
        return True
    if text.startswith("/取消") or text == "/cancel":
        _STATE.pop(_key(evt), None)
        _reply(ob, evt, "已退出参数交互。")
        return True
    # 2026-12-24：/返回 回到上一层菜单（不再只能 /取消 从头来）
    if text.lower() in ("/返回", "/back", "/上一级"):
        _reply(ob, evt, _back_text(evt, cfg))
        return True
    # ---- 2026-12-28 控制台易用性：/常用 /看 /开 /关 /撤销 /历史 ----
    if text == "/常用" or text.startswith("/常用 "):
        _reply(ob, evt, _hot_text(evt, cfg))
        return True
    if text in ("/撤销", "/撤回", "/回滚"):
        _reply(ob, evt, _undo_text(evt, apply_cb))
        return True
    if text in ("/历史", "/记录", "/修改记录"):
        _reply(ob, evt, _history_text(evt))
        return True
    m_view = re.match(r"^/(?:查看|看)\s*(.*)$", text, re.S)
    if m_view:
        kw = m_view.group(1).strip()
        if not kw:
            _reply(ob, evt, "用法：/看 参数名（只看当前值与说明，不改）")
            return True
        f, hits = _find_field(kw)
        if f:
            _reply(ob, evt, _view_text(f, cfg))
        elif hits:
            _reply(ob, evt, _list_matches(evt, hits, cfg, kw))
        else:
            _reply(ob, evt, f"没找到参数「{kw}」，可用 /查找 关键字。")
        return True
    m_sw = re.match(r"^/(开启|关闭|开|关)\s*(.+)$", text, re.S)
    if m_sw:
        want = m_sw.group(1) in ("开", "开启")
        name = m_sw.group(2).strip()
        f, hits = _find_field(name)
        if not f:
            if hits:
                _reply(ob, evt, _list_matches(evt, hits, cfg, name))
            else:
                _reply(ob, evt, f"没找到参数「{name}」，可用 /查找 关键字。")
            return True
        if f.get("type") != "bool":
            _reply(ob, evt, f"⚠「{f['label']}」不是开关参数（类型 {f.get('type')}），"
                            f"请用 /改 {f['label']} 新值")
            return True
        try:
            r = _do_apply(evt, f, want, apply_cb)
            _reply(ob, evt, r["message"])
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ {exc}")
        return True
    # 急停：只暂停业务，不断 QQ 协议（断了重启就补采不了）。
    # 回复先发（发不出去也照样停），再置暂停位；进程留着，/恢复 或 /重启 都行。
    if text.lower() in ("/急停", "/紧急停止", "/停止", "/stop", "/emergency"):
        try:
            _reply(ob, evt, "🛑 已急停：停止采集、判分、聚合和投放；QQ 协议连接保持在线。\n"
                            "· 本地鉴图进程 / OCR 引擎 / 本地 VLM 服务立即释放，释放后仍可 /恢复 或 /重启\n"
                            "· 已发出的那一下不追回；没发完的下次 /恢复 接着发\n"
                            "· 源群这期间的消息不采集，/恢复 或 /重启 会自动补采回来\n"
                            "· /恢复 继续搬屎，/重启 重启搬屎（面板关掉再开）")
        except Exception:  # noqa: BLE001
            pass
        try:
            _eng = _engine()
            if _eng is None:
                raise RuntimeError("找不到引擎模块")
            _origin = ("私聊" if evt.get("message_type") == "private"
                       else f"群 {evt.get('group_id')}")
            _eng._emergency_stop(f"控制台急停指令（{_origin}，原文「{text[:20]}」）")
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ 急停执行失败：{exc}")
            return True
        return True
    if text.lower() in ("/恢复", "/继续", "/resume"):
        try:
            _eng = _engine()
            if _eng is None:
                raise RuntimeError("找不到引擎模块")
            _eng._resume_business()
            _reply(ob, evt, "▶ 已恢复：采集/判分/投放继续，暂停期间的源群消息会由启动补采追回"
                            "（若刚急停，聚合缓冲按原时间接着算）。")
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ 恢复失败：{exc}")
        return True
    if text.lower() in ("/重启", "/restart"):
        try:
            _reply(ob, evt, "🔄 收到重启指令：落库、关面板后自动拉起新进程；QQ 协议端不动，"
                            "新进程会自动重连并补采。几秒后重新打开面板地址即可。")
        except Exception:  # noqa: BLE001
            pass
        try:
            _eng = _engine()
            if _eng is None:
                raise RuntimeError("找不到引擎模块")
            _eng._restart_engine("控制台重启指令")
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ 重启执行失败：{exc}")
        return True
    if text.startswith("/状态"):
        _reply_card(ob, evt, _status_text())
        return True
    m_find = re.match(r"^/(?:查找|找)\s*(.*)$", text, re.S)
    if m_find:
        kw = m_find.group(1).strip()
        if not kw:
            _reply(ob, evt, "用法：/查找 关键字（或简写 /找 关键字）")
            return True
        f, hits = _find_field(kw)
        if f:
            # 先把状态切到「等新值」再回话：回复万一失败/超时，也不至于卡在旧阶段
            # （2026-12-15 超时事故里就是回话阻塞抛错，状态没切过去 → 新值被当成候选序号）。
            _set_state(evt, stage="value", field=f, secs=_sections(), back={"stage": "cats"})
            _reply(ob, evt, _show_field(evt, f))
            return True
        if not hits:
            _reply(ob, evt, f"没找到包含「{kw}」的参数。")
            return True
        _reply(ob, evt, _list_matches(evt, hits, cfg, kw))
        return True
    if text.startswith("/改"):
        rest = text[len("/改"):].strip()
        if not rest:
            _reply(ob, evt, "用法：/改 参数名 新值")
            return True
        m = re.match(r"^(\S+)\s+(.+)$", rest, re.S)
        if not m and re.search(r"[=＝]", rest):
            # 支持 /改 参数名=新值（免去长中文名里的空格问题）
            _n, _v = re.split(r"[=＝]", rest, maxsplit=1)
            if _n.strip() and _v.strip():
                name, val = _n.strip(), _v.strip()
                f, hits = _find_field(name)
                if not f:
                    if hits:
                        _reply(ob, evt, _list_matches(evt, hits, cfg, name))
                    else:
                        _reply(ob, evt, f"没找到参数「{name}」，可用 /查找 关键字。")
                    return True
                try:
                    v = _coerce_value(f, val)
                    r = _do_apply(evt, f, v, apply_cb)
                    _reply(ob, evt, r["message"])
                except Exception as exc:  # noqa: BLE001
                    _reply(ob, evt, f"⚠ {exc}")
                return True
        if not m:
            # 需求 8：/改 target_policy（不带值）直接进分步菜单，而不是回一句「用法」
            _tpf, _tph = _find_field(rest)
            if _tpf and _tpf.get("path") == "target_policy":
                _reply(ob, evt, _tp_menu_text(evt, cfg, _tp_doc_now(cfg)))
            elif rest == "target_policy":
                _reply(ob, evt, _tp_menu_text(evt, cfg, _tp_doc_now(cfg)))
            else:
                _reply(ob, evt, "用法：/改 参数名 新值（参数名含空格请用 /查找 选中后再改）")
            return True
        name, val = m.group(1), m.group(2).strip()
        f, hits = _find_field(name)
        if not f:
            if hits:
                _reply(ob, evt, _list_matches(evt, hits, cfg, name))
            else:
                _reply(ob, evt, f"没找到参数「{name}」，可用 /查找 关键字。")
            return True
        try:
            v = _coerce_value(f, val)
            r = _do_apply(evt, f, v, apply_cb)
            _reply(ob, evt, r["message"])
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ {exc}")
        return True

    st = _get_state(evt)
    if not st:
        return False
    plain = text.lstrip("/").strip()
    stage = st.get("stage")
    if stage == "cats":
        if re.fullmatch(r"\d+", plain):
            _reply(ob, evt, _list_section(evt, cfg, int(plain)))
            return True
        # 也允许直接回大类名里的关键字（唯一命中时直接进入）
        secs = _sections()
        kw = _norm_tok(plain)
        hits_s = [i for i, sc_ in enumerate(secs, 1)
                  if kw and kw in _norm_tok(sc_.get("title"))]
        if len(hits_s) == 1:
            _reply(ob, evt, _list_section(evt, cfg, hits_s[0]))
        elif len(hits_s) > 1:
            _reply(ob, evt, "匹配到多个大类：" + "；".join(
                f"{i}. {secs[i - 1].get('title')}" for i in hits_s) + "\n请回复序号。")
        else:
            _reply(ob, evt, "请回复大类序号（例如 6），或 /取消。")
        return True
    if stage == "params":
        fields = st.get("fields") or []
        if plain in ("下页", "下一页", "下", "n", "next", "p", "上页", "上一页", "上一页", "prev"):
            sec_i = int(st.get("sec") or 1)
            page = int(st.get("page") or 0) + (1 if plain in ("下页", "下一页", "下", "n", "next") else -1)
            pages = int(st.get("pages") or 1)
            if page < 0 or page >= pages:
                _reply(ob, evt, "已经是" + ("第一页" if page < 0 else "最后一页") + "了。")
                return True
            _reply(ob, evt, _list_section(evt, cfg, sec_i, page=page))
            return True
        m = re.fullmatch(r"(\d+)\.(\d+)", plain)
        idx = None
        if m:
            sec_i, j = int(m.group(1)), int(m.group(2))
            secs = st.get("secs") or _sections()
            if 1 <= sec_i <= len(secs):
                flds = _visible_fields(secs[sec_i - 1])
                if 1 <= j <= len(flds):
                    idx = (j, flds[j - 1])
        elif re.fullmatch(r"\d+", plain):
            j = int(plain)
            if 1 <= j <= len(fields):
                idx = (j, fields[j - 1])
        if not idx:
            _reply(ob, evt, "请回复「大类.序号」（例如 6.9），或 /取消。")
            return True
        f = idx[1]
        _set_state(evt, stage="value", field=f, secs=st.get("secs") or _sections(),
                   back={"stage": "params", "sec": st.get("sec"), "fields": fields,
                         "secs": st.get("secs") or _sections(),
                         "page": int(st.get("page") or 0)})
        _reply(ob, evt, _show_field(evt, f))
        return True
    if stage == "hot":
        fields = st.get("fields") or _hot_fields()
        if re.fullmatch(r"\d+", plain):
            j = int(plain)
            if 1 <= j <= len(fields):
                f = fields[j - 1]
                _set_state(evt, stage="value", field=f, secs=_sections(),
                           back={"stage": "hot"})
                _reply(ob, evt, _show_field(evt, f))
                return True
        _reply(ob, evt, "请回复常用参数序号（例如 1），或 /常用 重看，/取消 退出。")
        return True
    if stage == "matches":
        fields = st.get("fields") or []
        if re.fullmatch(r"\d+", plain):
            j = int(plain)
            if 1 <= j <= len(fields):
                f = fields[j - 1]
                _set_state(evt, stage="value", field=f, secs=_sections(),
                           back={"stage": "matches", "fields": fields,
                                 "title": st.get("title") or ""})
                _reply(ob, evt, _show_field(evt, f))
                return True
        _reply(ob, evt, "请回复候选序号，或 /取消。")
        return True
    # ---- 需求 8：目标群投放策略分步编辑（目标 → 字段 → 新值）----
    if stage == "tp_list":
        doc = dict(st.get("tp_doc") or {})
        keys = list(st.get("tp_keys") or [])
        if plain.startswith("新增"):
            k = _tp_norm_key(plain[2:].strip())
            if not re.match(r"^(private:)?\d+$", k):
                _reply(ob, evt, "用法：/新增 群号（或 private:QQ号）")
                return True
            doc.setdefault(k, {})
            _reply(ob, evt, _tp_fields_text(evt, _cfg(), doc, k))
            return True
        if plain.startswith("源码"):
            f = _tp_field_obj()
            _set_state(evt, stage="raw_tp", field=f, tp_doc=doc)
            _reply(ob, evt, "请发送完整的目标群策略（YAML 或 JSON，顶层是「目标号 → 策略」）；/取消 放弃。")
            return True
        if plain in ("清空", "清空全部"):
            if not doc:
                _reply(ob, evt, "当前本来就没有目标群策略。")
                _STATE.pop(_key(evt), None)
                return True
            try:
                r = _tp_save({}, apply_cb)
            except Exception as exc:  # noqa: BLE001
                _reply(ob, evt, f"⚠ {exc}")
                return True
            _STATE.pop(_key(evt), None)
            _reply(ob, evt, r["message"] + "\n已清空全部目标群策略（回到全局统一策略）。")
            return True
        if re.fullmatch(r"\d+", plain):
            j = int(plain)
            if 1 <= j <= len(keys):
                _reply(ob, evt, _tp_fields_text(evt, _cfg(), doc, keys[j - 1]))
                return True
        _reply(ob, evt, "请回复目标序号（例如 1），或 /新增 群号、/源码、/清空、/取消。")
        return True
    if stage == "tp_fields":
        doc = dict(st.get("tp_doc") or {})
        key = str(st.get("tp_key") or "")
        if plain in ("返回", "上一步"):
            _reply(ob, evt, _tp_menu_text(evt, _cfg(), doc))
            return True
        if plain in ("清空", "清除"):
            doc.pop(key, None)
            try:
                r = _tp_save(doc, apply_cb)
            except Exception as exc:  # noqa: BLE001
                _reply(ob, evt, f"⚠ {exc}")
                return True
            _reply(ob, evt, r["message"] + "\n" + _tp_menu_text(evt, _cfg(), doc))
            return True
        if re.fullmatch(r"\d+", plain):
            j = int(plain)
            if 1 <= j <= len(_TP_EDIT_FIELDS):
                fld, lab = _TP_EDIT_FIELDS[j - 1]
                _set_state(evt, stage="tp_value", tp_doc=doc, tp_key=key, tp_field=fld)
                cur = (doc.get(key) or {}).get(fld)
                cur_txt = "未设"
                if cur not in (None, "", []):
                    cur_txt = str(cur) if fld == "min_score" else "、".join(str(x) for x in cur)
                extra = ""
                if fld in ("categories", "deny_categories"):
                    opts = [str(x) for x in (_cfg().get("categories") or {}).keys()
                            if not str(x).startswith("_")]
                    extra = "\n可选分类：" + " / ".join(opts[:14])
                _reply(ob, evt, f"🔧 {_tp_target_label(key, _cfg())} · {lab}\n当前值：{cur_txt}{extra}\n"
                                "请输入新值（多个用逗号分隔；填「清空」= 删除这项）；/取消 放弃。")
                return True
        _reply(ob, evt, "请回复序号（1–9）修改，或 /清空、/返回、/取消。")
        return True
    if stage == "tp_value":
        doc = dict(st.get("tp_doc") or {})
        key = str(st.get("tp_key") or "")
        fld = str(st.get("tp_field") or "")
        try:
            if fld not in dict(_TP_EDIT_FIELDS):
                raise ValueError("未知字段")
            rule = dict(doc.get(key) or {})
            if plain in ("清空", "清除", "删除", "无", "-"):
                rule.pop(fld, None)
            elif fld == "min_score":
                try:
                    num = float(plain)
                except Exception:
                    raise ValueError("最低分需要一个数字（0–10）")
                if not (0 <= num <= 10):
                    raise ValueError("最低分范围 0–10")
                rule[fld] = num
            else:
                parts = _tp_split_words(plain)
                if not parts:
                    raise ValueError("请至少填一个值")
                if fld in ("categories", "deny_categories"):
                    opts = [str(x) for x in (_cfg().get("categories") or {}).keys()
                            if not str(x).startswith("_")]
                    bad = [p for p in parts if p not in opts]
                    if bad:
                        raise ValueError("不在可选分类里：" + "、".join(bad)
                                         + "。可选：" + " / ".join(opts[:12]))
                rule[fld] = parts
            if rule:
                doc[key] = rule
            else:
                doc.pop(key, None)
            r = _tp_save(doc, apply_cb)
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ {exc}\n请重新输入，/取消 放弃。")
            return True
        _reply(ob, evt, r["message"] + "\n" + _tp_fields_text(evt, _cfg(), doc, key))
        return True
    if stage == "raw_tp":
        try:
            _doc, _errs = sc_config.parse_target_policy(plain)
            if _errs:
                raise ValueError("；".join(_errs[:3]))
            r = _apply(st.get("field") or _tp_field_obj(), plain, apply_cb)
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ {exc}\n请重新发送完整 YAML/JSON，/取消 放弃。")
            return True
        _STATE.pop(_key(evt), None)
        _reply(ob, evt, r["message"])
        return True
    if stage == "value":
        f = st.get("field")
        if not f:
            _STATE.pop(_key(evt), None)
            return True
        try:
            v = _coerce_value(f, plain)
            r = _do_apply(evt, f, v, apply_cb)
            _reply(ob, evt, r["message"])
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ {exc}\n请重新输入新值，/取消 放弃。")
            return True
        _STATE.pop(_key(evt), None)
        return True
    return False
