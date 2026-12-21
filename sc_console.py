# -*- coding: utf-8 -*-
"""sc_console —— 搬屎脚本自己的 QQ 控制台（/help 分级目录 + 模糊查找 + 直接改）。

入口只有两个：管理员私聊、以及中转群（staging_group）。其他发送者一律静默忽略，
免得群里闲人发个 /help 就把参数面板抖出来。

交互完全用中文、纯序号：
    /help            → 列出参数大类（1..N）
    回大类序号        → 列出该类参数（大类号.序号 中文名：当前值）
    回子项序号        → 显示说明、范围、等新值
    回新值            → 校验并保存（热更新）
    /取消            → 退出当前交互
    /查找 关键字      → 在中文名、路径、说明、当前值里模糊匹配
    /改 参数名 新值    → 跳过目录直接改（参数名不唯一会列出候选）
    /状态             → 今天的投放概况
    /急停             → 暂停搬屎（不采集/不判分/不投放），并立即释放本地 VLM/鉴图/OCR 内存；QQ 协议保持在线

状态存在内存里，按 (QQ, 会话) 隔离；5 分钟无操作自动失效。
"""
from __future__ import annotations

import re
import time
from datetime import datetime

import sc_config

TTL = 300.0
_STATE: dict = {}

# 不进控制台的段：纯界面/内部迁移项，改了也没意义
_SKIP_SECS = {"keywords"}  # 关键词抽取在「OCR 侦察兵」里已有明确项，避免重复
_SECRET_AUTO = ("password",)
_MASK_PATHS = {"snowluma_token", "fact_check.search_apis"}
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
    if field.get("path") == "vlm_api.items":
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


def _field_line(num: str, f: dict, cfg: dict) -> str:
    val = sc_config.get_path(cfg, f["path"], f.get("default"))
    return f"{num} {f['label']}：{_mask(val, f)}"


def _find_field(token: str, fields: list | None = None):
    """按路径 / 精确中文名 / 唯一包含匹配找字段。返回 (field, matches)。"""
    tok = str(token or "").strip()
    if not tok:
        return None, []
    pool = []
    if fields is not None:
        pool = fields
    else:
        for sec in _sections():
            for i, f in enumerate(_visible_fields(sec), 1):
                pool.append((sec, i, f))
    fields_only = [x[2] if isinstance(x, tuple) else x for x in pool]
    # 路径精确
    for f in fields_only:
        if f["path"] == tok:
            return f, [f]
    # 中文名精确
    for f in fields_only:
        if str(f["label"]) == tok:
            return f, [f]
    # 中文名/路径/说明/当前值包含
    cfg = _cfg()
    hits = []
    low = tok.lower()
    for f in fields_only:
        hay = " ".join([str(f.get("label") or ""), str(f.get("path") or ""),
                        str(f.get("hint") or ""), str(f.get("advice") or ""),
                        _show(sc_config.get_path(cfg, f["path"], f.get("default")), f)]).lower()
        if low in hay:
            hits.append(f)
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


def _apply(field: dict, value, apply_cb) -> dict:
    cfg = sc_config.load()
    sc_config.set_path(cfg, field["path"], value)
    new = sc_config.normalize(cfg)
    # 关键词清单：拒绝违法/敏感词
    if field["path"] == "mode.keywords":
        bad = sc_config.validate_keywords(value)
        if bad:
            raise ValueError("关键词含违法/敏感词，已拒绝：" + "、".join(bad[:8]))
    sc_config.save(new)
    res = {}
    if apply_cb is not None:
        res = apply_cb(new) or {}
    saved = res.get("applied", True)
    restart = field.get("restart") or field["path"] in (res.get("restart") or [])
    msg = f"✅ 已保存：{field['label']} = {_show(value, field)}"
    if restart:
        msg += "\n（这个参数需要重启搬屎才生效）"
    if res.get("error"):
        msg += f"\n⚠ 热更新返回：{res['error']}"
    return {"message": msg, "applied": saved, "restart": bool(restart)}


def _help_text(evt: dict, cfg: dict) -> str:
    secs = _sections()
    lines = ["📋 搬屎控制台 · 参数大类"]
    for i, sec in enumerate(secs, 1):
        lines.append(f"{i}. {sec.get('title')}")
    lines.append("回复序号继续，/取消 退出；也可 /查找 关键字 或 /改 参数名 新值。")
    lines.append("🛑 急停：/急停（暂停采集/判分/投放，QQ 协议保持在线）")
    lines.append("📊 状态：/状态（看投放概况）")
    lines.append("▶ 恢复：/恢复（继续搬屎）")
    lines.append("🔄 重启：/重启（重启搬屎）")
    _set_state(evt, stage="cats", secs=secs)
    return "\n".join(lines)


def _list_section(evt: dict, cfg: dict, sec_idx: int) -> str:
    secs = _sections()
    if sec_idx < 1 or sec_idx > len(secs):
        return f"⚠ 序号超出范围（1–{len(secs)}）"
    sec = secs[sec_idx - 1]
    fields = _visible_fields(sec)
    lines = [f"📂 {sec.get('title')}"]
    for j, f in enumerate(fields, 1):
        lines.append(_field_line(f"{sec_idx}.{j}", f, cfg))
    lines.append("回复「大类.序号」继续，/取消 退出。")
    _set_state(evt, stage="params", sec=sec_idx, fields=fields, secs=secs)
    return "\n".join(lines)


def _show_field(evt: dict, f: dict) -> str:
    cfg = _cfg()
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
    lines.append("请输入新值，/取消 放弃：")
    return "\n".join(lines)


def _list_matches(evt: dict, hits: list, cfg: dict, title: str) -> str:
    lines = [f"匹配「{title}」："]
    for i, f in enumerate(hits[:20], 1):
        lines.append(_field_line(str(i), f, cfg))
    lines.append("回复序号修改，/取消 退出。")
    _set_state(evt, stage="matches", fields=hits[:20], secs=_sections())
    return "\n".join(lines)


def _status_text() -> str:
    try:
        with _engine().db() as conn:
            pending = conn.execute(
                "SELECT COUNT(*) c FROM candidate_pool WHERE status IN ('pending','deferred')"
            ).fetchone()["c"]
            today = conn.execute(
                "SELECT COUNT(*) c FROM candidate_pool WHERE status='published' "
                "AND date(published_at)=date('now','localtime')").fetchone()["c"]
            quar = conn.execute(
                "SELECT COUNT(*) c FROM candidate_pool WHERE status='quarantined'").fetchone()["c"]
    except Exception as exc:  # noqa: BLE001
        return f"状态读取失败：{exc}"
    cfg = _cfg()
    link_lines = []
    try:
        import sc_panel
        st = sc_panel._status_payload()
        hb = st.get("engine") or {}
        if hb.get("mode") == "panel-only":
            ws_txt = "仅面板模式（未连协议端）"
        elif hb.get("ws"):
            ws_txt = f"在线 · {hb.get('ws_name') or '协议端'} · {hb.get('groups', 0)} 个源群"
        else:
            ws_txt = "未连接（后台重连中）"
        lm = st.get("local_model") or {}
        lm_txt = (f"可用 · {lm.get('text_model') or lm.get('model') or '本地 VLM'}"
                  f" · {lm.get('latency_ms') or 0}ms") if lm.get("ok") else (lm.get("error") or "未连上")
        vt = st.get("vision") or {}
        if vt.get("enabled"):
            parts = []
            if vt.get("style"):
                parts.append("风格")
            try:
                import sc_person
                pe = sc_person.available(cfg)
                if pe.get("exists") and (cfg.get("vision_triage") or {}).get("person_enabled", True):
                    parts.append("人形检测")
            except Exception:  # noqa: BLE001
                pass
            if (vt.get("organ") or {}).get("enabled"):
                parts.append("器官检测")
            vt_txt = ("+".join(parts) or "待命") + (f" · {int(vt.get('worker', {}).get('rss_mb') or 0)}MB"
                                                   if (vt.get("worker") or {}).get("rss_mb") else "")
        else:
            vt_txt = "已关闭"
        cl = st.get("cloud") or {}
        cl_txt = (f"{cl.get('text_model') or '已配置'}" if cl.get("text_key") else "未配 key")
        ocr = st.get("ocr") or {}
        ocr_txt = ((ocr.get("loaded") or (ocr.get("usable") or ["可用"])[0])
                   if (ocr.get("usable") or ocr.get("loaded")) else (ocr.get("error") or "未安装"))
        link_lines = [
            f"协议端：{ws_txt}",
            f"本地 VLM：{lm_txt}",
            f"本地鉴图官：{vt_txt}",
            f"云端文本：{cl_txt}",
            f"OCR：{ocr_txt}",
            f"队列：待打分 {int(hb.get('queue') or 0)} · 挂起 {int(hb.get('deferred') or 0)}",
        ]
    except Exception as exc:  # noqa: BLE001
        link_lines = [f"链路状态读取失败：{exc}"]
    return (f"📊 搬屎状态\n"
            f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"今日已发：{today} 条\n"
            f"待处理：{pending} 条\n"
            f"隔离区：{quar} 条\n"
            f"搬运模式：{(cfg.get('mode') or {}).get('engine')}\n"
            f"执法档位：{(cfg.get('sensitive') or {}).get('enforcement')}\n"
            + "\n🔗 链路状态\n" + "\n".join("· " + x for x in link_lines))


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
    _CMD_WORDS = ("/help", "/帮助", "/取消", "/cancel", "/查找", "/改", "/状态",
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
            _reply(ob, evt,
                   "📋 群里可用的指令（管理员QQ）\n"
                   "· /状态 — 看投放概况 + 链路状态\n"
                   "· /help — 看这份清单\n"
                   "（/急停 /恢复 /重启 为避免误触，请到管理员私聊或中转群发送；源群/目标群不执行）")
            return True
        if text.startswith("/状态"):
            _reply(ob, evt, _status_text())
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
        _reply(ob, evt, _status_text())
        return True
    if text.startswith("/查找"):
        kw = text[len("/查找"):].strip()
        if not kw:
            _reply(ob, evt, "用法：/查找 关键字")
            return True
        f, hits = _find_field(kw)
        if f:
            # 先把状态切到「等新值」再回话：回复万一失败/超时，也不至于卡在旧阶段
            # （2026-12-15 超时事故里就是回话阻塞抛错，状态没切过去 → 新值被当成候选序号）。
            _set_state(evt, stage="value", field=f, secs=_sections())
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
        if not m:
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
            r = _apply(f, v, apply_cb)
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
        if not re.fullmatch(r"\d+", plain):
            _reply(ob, evt, "请回复大类序号（例如 6），或 /取消。")
            return True
        _reply(ob, evt, _list_section(evt, cfg, int(plain)))
        return True
    if stage == "params":
        fields = st.get("fields") or []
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
        _set_state(evt, stage="value", field=f, secs=st.get("secs") or _sections())
        _reply(ob, evt, _show_field(evt, f))
        return True
    if stage == "matches":
        fields = st.get("fields") or []
        if re.fullmatch(r"\d+", plain):
            j = int(plain)
            if 1 <= j <= len(fields):
                f = fields[j - 1]
                _set_state(evt, stage="value", field=f, secs=_sections())
                _reply(ob, evt, _show_field(evt, f))
                return True
        _reply(ob, evt, "请回复候选序号，或 /取消。")
        return True
    if stage == "value":
        f = st.get("field")
        if not f:
            _STATE.pop(_key(evt), None)
            return True
        try:
            v = _coerce_value(f, plain)
            r = _apply(f, v, apply_cb)
            _reply(ob, evt, r["message"])
        except Exception as exc:  # noqa: BLE001
            _reply(ob, evt, f"⚠ {exc}\n请重新输入新值，/取消 放弃。")
            return True
        _STATE.pop(_key(evt), None)
        return True
    return False
