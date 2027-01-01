#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sc_vlmapi —— 视觉语言模型 API 池：多填几个，哪个通就用哪个。

为什么单独一层
--------------
本地 VLM（Ollama / LM Studio）没连上时，图片就只剩「器官检测 + 安全预筛」这一层，
文字初分也只能靠规则。智谱 GLM-4V-Flash、SiliconFlow、OpenRouter 等都有可用的视觉模型
（部分服务带免费额度，超出按量计费），但它们共同的特点是：
  · 额度与限流按服务/按模型给，单个经常 429，不一定是免费的；
  · 有的要实名、有的要海外网络，**通不通得现场试**，看文档看不出来。

所以这里不做「选一个主模型」，做的是一个池：一次探活全部并发打一遍，
谁通、谁不通、为什么不通，直接摊在面板上；调用时按顺序取第一个通的，失败自动换下一个。

3 秒探活
--------
先打 GET /models（零成本）。只有返回 404/405（厂商没实现这个端点）时，
才补一个 max_tokens=1 的最小对话请求——这一次会有几个 token 的费用，
但能区分「路径不对」和「真的能用」，比让用户自己猜强。

配置格式（一行一个，| 分隔）
   智谱GLM4V | https://open.bigmodel.cn/api/paas/v4 | glm-4v-flash | sk-xxx
   SiliconFlow | https://api.siliconflow.cn/v1 | Qwen/Qwen2-VL-7B-Instruct | sk-xxx
每行各带各的 key（推荐「地址 | key」或「地址 | 模型名 | key」写法，key 直接写在行内；
没用到的「通用 key / 默认模型名」两个旧配置项已删——API 列表本身就能干这两件事）。
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

_LOCK = threading.Lock()
_CACHE: dict = {"at": 0.0, "rows": [], "why": ""}
_CACHE_TTL = 60.0
# 自动挑模型的结果缓存：{ (base, key尾6位): (模型名, 时间) }。
# 解一行「地址 | key」的写法时要问服务要列表，缓存一小时，别每次看图都问一遍。
_MODEL_CACHE: dict = {}
_MODEL_TTL = 3600.0
# 2026-12-19 第 6 条：没填模型名时问服务商要整张模型列表，挑不出来要按候选依次试
# （某家可能有三四个模型有额度，一个 429/没额度就换下一个，而不是把整家冷却）。
# { (base, key尾6): ([模型名按推荐顺序], 时间) }
_MODELS_CACHE: dict = {}
# 真的调通过的模型：{ (base, key尾6): (模型名, 时间) }。面板显示的名字用这个，
# 以后同一家优先用它，直到它真的失败。
_PICKED: dict = {}
# 运行期「这一家刚才失败了」的冷却表：{base: until_epoch}。
# 2026-12-15：探活不再定时打 API（费额度、也被当成服务下线）；
# 只有真调用失败（401/429/5xx/400 内容过滤/超时）才把这家标冷却、换下一家重试；
# 冷却到期后下一次调用会先试回原来的主 API，成功就恢复正常顺序。
_DOWN: dict = {}
_DOWN_SEC = 120.0
# 能看图的模型名里通常带这些字样。按顺序找，找到第一个就用。
# deepseek-flash（V4.1-Flash）2026-09 起原生支持看图；v4-flash 旧名已路由到它。
# 注意不能写宽成 "deepseek"：deepseek-v4-pro 是纯文本，混进来会挑错。
_MM_HINTS = ("-vl", "vl-", "vision", "4o", "omni", "gemini", "claude", "glm-4v",
             "4.5v", "internvl", "llava", "pixtral", "qwen2.5-v", "step-1v", "yi-vision",
             "minicpm-v", "molmo", "phi-4-multimodal",
             "deepseek-flash", "deepseek-v4-flash")


def opts(cfg: dict | None = None) -> dict:
    v = ((cfg or {}).get("vlm_api") or {})
    return {
        "enabled": bool(v.get("enabled", False)),
        "items": list(v.get("items") or []),
        "timeout_s": max(1.0, float(v.get("timeout_s", 3) or 3)),
        # 下面三项 2026-12-20 起从面板/配置里删除，写死为最优值（旧 config 里残留的键一律忽略）：
        #   auto_fallback=True：池子开着 + 本地 VLM 不可用就去调用，没有「只探活不调用」模式；
        #   max_tokens=220：只要两三句画面描述，够说清主体 / 有没有文字 / 是不是截图；
        #   detail="low"：按 512px 一档切图、每张约 85 token；high 会按 512px 切块翻好几倍；
        #   读图里的小字是本地 OCR 的活，不靠把云端看图档位开高。
        "auto_fallback": True,
        "max_tokens": 220,
        "detail": "low",
    }


# 「这一段像不像 key」——用户最省事的写法是「地址 | sk-xxx」，
# 这时候第二段是 key 不是模型名。key 的特征是短前缀 + 一长串无空格字符。
_KEY_RX = re.compile(r"^(?:sk|sk-or|sk-proj|gsk|xai|api|ak)[-_]", re.I)
# 长串纯字母数字也算 key（很多厂商不发 sk- 前缀）。
# 这里故意不允许 - 和 . ：模型名几乎都带短横（gpt-4o-mini、llama-3.2-90b-vision），
# 放进来就会把「地址 | 模型名」误判成「地址 | key」。
_TOKEN_RX = re.compile(r"^[A-Za-z0-9]{24,}$")
# 智谱的 key 长这样：32位hex.后缀（API ID.secret），带一个点。
# 模型名几乎不带点，带点的（glm-4.5v）点两边也凑不够 16 位，不会误伤。
_DOTKEY_RX = re.compile(r"^[A-Za-z0-9]{16,}\.[A-Za-z0-9]{6,}$")


def _looks_key(v: str) -> bool:
    v = (v or "").strip()
    if not v or " " in v or v.startswith("http"):
        return False
    return bool(_KEY_RX.match(v) or _TOKEN_RX.match(v) or _DOTKEY_RX.match(v))


def parse(cfg: dict | None = None) -> list:
    """把一行一条解析成 [{name, base, model, key}]。坏行直接跳过。

    能吃四种写法（越短越省事）：
        https://.../v1 | sk-xxx                 ← 只粘地址和 key（模型名自动问服务要列表挑）
        https://.../v1 | 模型名 | sk-xxx
        名称 | https://.../v1 | 模型名 | sk-xxx
        https://.../v1 sk-xxx                   ← 空格当分隔符（复制粘贴最常见）
    model 允许为空：真要用的时候由 _eff_model() 补（问服务要模型列表自动挑）。
    """
    o = opts(cfg)
    out = []
    for i, raw in enumerate(o["items"], 1):
        s = str(raw or "").strip()
        if not s or s.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[|｜]", s)]
        if len(parts) == 1:
            # 没有竖线：按空白再切（「地址 sk-xxx」这种粘法）
            seg = [x for x in re.split(r"\s+", s) if x]
            if len(seg) >= 2 and re.match(r"^https?://", seg[0]):
                parts = seg
        # 首段就是地址时，说明这行没写名字，自动补一个（省得每行都得想个称呼）
        if parts and re.match(r"^https?://", parts[0]):
            parts = [""] + parts
        parts = [p for p in parts]
        if len(parts) < 2:
            continue
        if len(parts) == 2:
            # 只剩「名字/地址 | 地址」：模型名和 key 都留空（模型名问服务列表挑；key 空会在探活里提示）
            name, base, model, key = parts[0], parts[1], "", ""
        elif len(parts) == 3:
            # 「地址 | X」：X 是 key 还是模型名？看长相决定，别让用户背格式。
            if _looks_key(parts[2]):
                name, base, model, key = parts[0], parts[1], "", parts[2]
            else:
                name, base, model, key = parts[0], parts[1], parts[2], ""
        else:
            name, base, model, key = parts[0], parts[1], parts[2], parts[3]
        base = (base or "").strip()
        if not re.match(r"^https?://", base):
            continue
        model = (model or "").strip()
        key = (key or "").strip()
        if not name:
            name = re.sub(r"^https?://", "", base).split("/")[0] or f"api{i}"
        # 可选「谷时可用窗」段：扫描第 2 段往后，长得像时间段的就是它（key 不会长这样）。
        # 若它占了 key 的位置（名称|地址|模型|22:00-08:00），把 key 槽还回去。
        hours = ""
        for _seg in parts[1:]:
            if _HOURS_RX.match(_seg.strip()):
                hours = _seg.strip()
                break
        if hours and key == hours:
            key = ""
        out.append({"name": name, "base": base.rstrip("/"), "model": model,
                    "key": key, "hours": hours})
    return out


# 峰谷调度：可选的「谷时可用窗」段，如 22:00-08:00 / 22-08 / 9:00-18:00（2027-01-01）
_HOURS_RX = re.compile(r"^(\d{1,2})(?::(\d{2}))?-(\d{1,2})(?::(\d{2}))?$")


def in_hours(api: dict, now: float | None = None) -> bool:
    """峰谷调度：这一家现在能不能调？api 行第 5 段填「谷时可用窗」才生效。

    没填 = 全天可用；填错格式也当全天可用（绝不静默把人家 API 禁用）。
    填了就严格按窗：峰段一律不调用——哪怕池子只剩它一家（峰段硬调只会烧一轮报错，
    已抓好的本地数据保留，等谷时或原优先 API 恢复再说，见调用方的日志）。
    """
    h = str((api or {}).get("hours") or "").strip()
    if not h:
        return True
    m = _HOURS_RX.match(h)
    if not m:
        return True
    lt = time.localtime(time.time() if now is None else now)
    cur = lt.tm_hour * 60 + lt.tm_min
    a = int(m.group(1)) * 60 + int(m.group(2) or 0)
    b = int(m.group(3)) * 60 + int(m.group(4) or 0)
    if a == b:
        return True  # 0 长度窗当全天，别把 API 变相禁用
    if a < b:
        return a <= cur < b
    return cur >= a or cur < b  # 跨午夜（22:00-08:00）


def note_failure(base: str, sec: float | None = None) -> None:
    """真调用失败：把这家标成冷却中（后续调用先绕开），默认 120 秒。"""
    if base:
        _DOWN[str(base)] = time.time() + float(sec if sec is not None else _DOWN_SEC)


def note_success(base: str) -> None:
    """真调用成功：清掉冷却标记（换回原 API / 恢复池子原顺序）。"""
    if base:
        _DOWN.pop(str(base), None)


def call_order(cfg: dict | None = None) -> list:
    """真调用时的候选顺序（不发网络请求、不探活）。

    顺序：池子原顺序（第一个通的优先）；刚失败还在冷却里的排到最后兜底。
    探活缓存只用来把已知不通的往后放，不会主动发任何请求。
    """
    items = parse(cfg)
    if not items:
        return []
    # 2027-01-01：给每家打上峰谷标记 _in_window（峰段的由调用方跳过，不发请求）
    items = [dict(it, _in_window=in_hours(it)) for it in items]
    snap = {str(r.get("base") or ""): r for r in probe_snapshot(cfg)}
    now = time.time()
    def key(it):
        b = str(it.get("base") or "")
        down = _DOWN.get(b, 0) and now < _DOWN.get(b, 0)
        r = snap.get(b) or {}
        unknown = 1 if (snap and not r) else 0
        bad = 1 if (r and not r.get("ok")) else 0
        return (1 if down else 0, bad, unknown)
    # sorted 是稳定排序：同组内保持池子原顺序（primary 永远排第一个）
    return sorted(items, key=key)


def _classify(exc) -> str:
    """把异常翻成人话。面板上写「URLError」等于没说。"""
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 404:
            # 2027-01-01：中转站/未开通分组的 key 常见「/models 通、一对话就 404 model_not_found」，
            # 不能再笼统报「路径不对（base 写到 /v1）」把用户带偏。
            try:
                _b404 = (exc.read() or b"").decode("utf-8", "ignore")[:300].lower()
            except Exception:  # noqa: BLE001
                _b404 = ""
            if "model" in _b404 and any(k in _b404 for k in ("not_found", "not available",
                                                             "not_found_error", "does not exist",
                                                             "no available", "无可用")):
                return "模型不可用（404）：这个 key 用不了该模型（分组没开通 / 模型名不对）"
        if exc.code in (401, 403):
            return f"鉴权失败（{exc.code}）：key 不对、没开通、或额度用完"
        if exc.code == 404:
            return "路径不对（404）：base 应该到 /v1 或 /v4，末尾不要再拼 /chat/completions"
        if exc.code == 429:
            return "限流（429）：额度用完或触发限速，等一会儿或换下一个"
        if exc.code >= 500:
            return f"服务端错误（{exc.code}）：过一会儿再试"
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        r = str(reason or "")
        # 拒连和超时是两件事：一个地址写错、一个网络不通，修法完全不同。
        # Windows 的拒连是 OSError 10061，字符串里不带 refused，要单独认。
        if isinstance(reason, ConnectionRefusedError) or "10061" in r or "refused" in r.lower():
            return "连不上：端口没开（地址写错，或那个服务没起）"
        if isinstance(reason, TimeoutError) or "timed out" in r.lower() or "timeout" in r.lower():
            return "超时：3 秒内没回应（网络慢或被墙）"
        return f"连不上：{r[:60]}"
    if isinstance(exc, TimeoutError):
        return "超时：3 秒内没回应"
    return f"{type(exc).__name__}: {str(exc)[:60]}"


def _get(url: str, key: str, timeout: float):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}",
                                              "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(8192).decode("utf-8", "ignore")


def _rank_models(names: list) -> list:
    """把服务商返回的模型名排个序（去重）：
    能看图的在前（按 _MM_HINTS 顺序），其次名字带 flash/free/lite/mini/turbo/air 的
    （通常更便宜、可能带免费额度），再按名字长短。只是排序，不会过滤掉任何模型——
    排后面的也会被逐个尝试。"""
    names = [str(n).strip() for n in (names or []) if str(n).strip()]
    if not names:
        return []

    def key(n):
        low = n.lower()
        mm = 0
        for i, hint in enumerate(_MM_HINTS):
            if hint in low:
                mm = 100 - i
                break
        cheap = 1 if any(k in low for k in ("flash", "free", "lite", "mini", "turbo", "air")) else 0
        return (-mm, -cheap, len(n), low)

    return sorted(dict.fromkeys(names), key=key)


def _pick_mm(names: list) -> str:
    """从模型列表里挑一个首选的；挑不出来就退回第一个（至少能跑通）。"""
    ranked = _rank_models(names)
    return ranked[0] if ranked else ""


def _model_key(base: str, key: str) -> tuple:
    return (str(base or ""), (key or "")[-6:])


def _remember_models(base: str, key: str, names: list) -> None:
    if base and names:
        _MODELS_CACHE[_model_key(base, key)] = (list(names), time.time())


def _auto_models(base: str, key: str, timeout: float = 3.0) -> list:
    """行里没写模型名时，问服务要模型列表，返回按推荐顺序排的候选（缓存 1 小时）。
    服务没实现 /models 或没拿到列表时返回 []，调用方照旧报错。"""
    ck = _model_key(base, key)
    hit = _MODELS_CACHE.get(ck)
    if hit:
        # 拿到了列表缓存 1 小时；失败（空）只缓存 5 分钟，别每 5 秒刷新状态就打一次接口
        ttl = _MODEL_TTL if hit[0] else 300.0
        if time.time() - hit[1] < ttl:
            return list(hit[0])
    names: list = []
    try:
        _, txt = _get(str(base) + "/models", key, min(float(timeout or 3), 5.0))
        data = json.loads(txt)
        names = [str(m.get("id") or "") for m in (data.get("data") or []) if isinstance(m, dict)]
    except Exception:  # noqa: BLE001
        names = []
    ranked = _rank_models(names)
    _MODELS_CACHE[ck] = (ranked, time.time())
    return ranked


def _auto_model(base: str, key: str, timeout: float = 3.0) -> str:
    """兼容老接口：只取自动挑出来的首选模型名。"""
    ranked = _auto_models(base, key, timeout)
    return ranked[0] if ranked else ""


def resolve_models(it: dict, o: dict | None = None, vision: bool = False) -> list:
    """这一行真正要试的模型名候选：行内写了就用行内的；没写就问服务自动挑（可能多个）。
    调用方拿到列表后逐个试，遇到 429/没额度/模型不存在就换下一个。"""
    o = o or {}
    model = str(it.get("model") or "").strip()
    if model:
        return [model]
    ranked = _auto_models(it.get("base") or "", it.get("key") or "",
                          float(o.get("timeout_s") or 3))
    # 上次真调通的模型排最前：服务商模型列表按字母/类型排，不代表「有额度」；
    # 不记这个的话每次都要从第一个失败的候选重新撞一遍（白花请求和延迟）。
    picked = _picked_model(it.get("base") or "", it.get("key") or "")
    if picked and picked in ranked:
        ranked = [picked] + [x for x in ranked if x != picked]
    elif picked:
        ranked = [picked] + ranked
    if vision:
        return ranked[:8]
    return ranked[:8]


def _picked_model(base: str, key: str) -> str:
    hit = _PICKED.get(_model_key(base, key))
    if hit and time.time() - hit[1] < _MODEL_TTL:
        return hit[0]
    return ""


def note_model_ok(base: str, key: str = "", model: str = "") -> None:
    """真调通了：记住这个模型名（面板显示 + 下次优先用它）。"""
    if base and model:
        _PICKED[_model_key(base, key)] = (str(model), time.time())


def _eff_model(it: dict, o: dict | None = None) -> str:
    """这一行真正要用的模型名：行内写了就用；没写就问服务自动挑。"""
    o = o or {}
    cands = resolve_models(it, o)
    return cands[0] if cands else ""


def _mini_chat(item: dict, timeout: float) -> tuple:
    """最小对话探活：max_tokens=1，约消耗几个 token。只在 /models 404 时用。"""
    body = json.dumps({"model": item["model"], "max_tokens": 1,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()
    req = urllib.request.Request(item["base"] + "/chat/completions", data=body,
                                 headers={"Authorization": f"Bearer {item['key']}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(2048).decode("utf-8", "ignore")


def probe_one(item: dict, cfg: dict | None = None) -> dict:
    o = opts(cfg)
    t0 = time.time()
    item = dict(item)
    # 行里只写了「地址 | key」时，模型名先看上次调通的，还是空就等下面拿到列表再挑。
    item["model"] = str(item.get("model")
                        or _picked_model(item["base"], item.get("key") or "") or "")
    row = {"name": item["name"], "base": item["base"], "model": item["model"],
           "ok": False, "ms": 0, "how": "", "error": "", "models": 0}
    if not item.get("key"):
        row["error"] = "没填 key"
        row["ms"] = int((time.time() - t0) * 1000)
        return row
    try:
        try:
            status, txt = _get(item["base"] + "/models", item["key"], o["timeout_s"])
            row["how"] = "models"
            try:
                data = json.loads(txt)
                names = [str(m.get("id") or "") for m in (data.get("data") or [])
                         if isinstance(m, dict)]
                row["models"] = len(names)
                # 列表记下来（1 小时）：没写模型名时本地挑首选、调用失败时按候选换
                _remember_models(item["base"], item.get("key") or "", _rank_models(names))
                # 没写模型名：直接从列表里挑一个，探活顺便把模型名补上
                if names and not item["model"]:
                    item["model"] = _pick_mm(names)
                    row["model"] = item["model"]
                    row["auto_model"] = True
                # 列表里没有目标模型不代表不能用（有的厂商列表不全），只做提示。
                if names and item["model"] and item["model"] not in names:
                    row["hint"] = f"列表里没看到 {item['model']}，名字可能写错"
            except Exception:  # noqa: BLE001
                pass
            row["ok"] = 200 <= status < 300
            if row["ok"] and not names:
                # 2027-01-01：/models 200 但 data 为空 ≠ 能用——中转站/未开通分组的 key 就是这样
                # （能连上、列表空、chat 全报 model_not_found）。只认 HTTP 200 会把这种误报成
                # 「连通正常（自动）」，用户以为可用。行里写了模型名就发一次最小对话实测。
                row["how"] = "models-empty"
                row["ok"] = False
                row["error"] = ("模型列表为空：这个 key 的分组里没有可用模型（多半没开通/分组选错），"
                                "对话接口也会报 model_not_found")
                if item.get("model"):
                    try:
                        st2, _ = _mini_chat(item, o["timeout_s"])
                        row["how"] = "chat"
                        row["ok"] = 200 <= st2 < 300
                        if not row["ok"]:
                            row["error"] = f"HTTP {st2}"
                        else:
                            row["error"] = ""
                    except urllib.error.HTTPError as e2:
                        row["ok"] = False
                        row["error"] = _classify(e2)
                    except Exception as exc2:  # noqa: BLE001
                        row["ok"] = False
                        row["error"] = _classify(exc2)
                if row["ok"]:
                    row["error"] = ""
            elif not row["ok"]:
                row["error"] = f"HTTP {status}"
        except urllib.error.HTTPError as e:
            if e.code in (404, 405):
                # 厂商没实现 /models，补一个最小对话请求
                status, _ = _mini_chat(item, o["timeout_s"])
                row["how"] = "chat"
                row["ok"] = 200 <= status < 300
                if not row["ok"]:
                    row["error"] = f"HTTP {status}"
            else:
                raise
    except Exception as exc:  # noqa: BLE001
        row["error"] = _classify(exc)
        row["ok"] = False
    row["ms"] = int((time.time() - t0) * 1000)
    if row["ok"]:
        row["error"] = ""
    return row


def probe_all(cfg: dict | None = None, force: bool = False) -> dict:
    """并发探活全部。结果缓存 60 秒，面板反复刷新不会把额度打成筛子。"""
    o = opts(cfg)
    items = parse(cfg)
    now = time.time()
    with _LOCK:
        if (not force and _CACHE["rows"] and now - _CACHE["at"] < _CACHE_TTL
                and len(_CACHE["rows"]) == len(items)):
            return {"ok": True, "cached": True, "at": _CACHE["at"],
                    "rows": _CACHE["rows"], "alive": sum(1 for r in _CACHE["rows"] if r["ok"])}
    if not o["enabled"]:
        return {"ok": True, "disabled": True, "rows": [], "alive": 0,
                "why": "开关没开"}
    if not items:
        return {"ok": True, "rows": [], "alive": 0, "why": "一行都没填"}
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=min(6, len(items))) as ex:
        rows = list(ex.map(lambda it: probe_one(it, cfg), items))
    # 能用的排前面，同组按延迟排；面板直接照这个顺序显示
    rows.sort(key=lambda r: (not r["ok"], r["ms"]))
    with _LOCK:
        _CACHE.update({"at": time.time(), "rows": rows, "why": ""})
    return {"ok": True, "cached": False, "at": time.time(), "elapsed_ms":
            int((time.time() - t0) * 1000), "rows": rows,
            "alive": sum(1 for r in rows if r["ok"])}


def probe_snapshot(cfg: dict | None = None) -> list:
    """只回最近一次探活的缓存结果，不发网络请求；没探过就返回 []。

    面板 _status_payload 每 5 秒调一次：真探活会打 API（把额度打穿），
    这里只读缓存。通/不通跟着「探活按钮」和启动自动探活更新，缓存 60 秒。
    """
    with _LOCK:
        return [dict(r) for r in (_CACHE.get("rows") or [])]


def primary(cfg: dict | None = None) -> dict | None:
    """池里当前该用的第一家：**按池子里的先后顺序**取第一个通的；全挂就取第一行。

    文本终审（llm_score）和看图兜底（describe_image）共用这条选家规则——
    用户的口径：「文本和视觉都用池中第一个 API」。

    这里必须按 items 的顺序走，不能按探活缓存的顺序走：缓存的顺序是上一轮
    探活的先后，池子第一行和第二行会各显示各的（面板上「云端文本」是 A、
    「看图兜底」是 B，用户当场就发现不一致了）。顺序只有一个来源，就是池子。
    不发网络请求，探活状态只读 probe_snapshot 的缓存。
    """
    o = opts(cfg)
    if not o["enabled"]:
        return None
    items = parse(cfg)
    if not items:
        return None
    rows = {str(r.get("base") or ""): r for r in probe_snapshot(cfg)
            if r.get("ok") and str(r.get("base") or "")}
    pick = items[0]
    if rows:                                  # 探过活：取顺序里第一个通的
        for it in items:
            if str(it.get("base") or "") in rows:
                pick = it
                break
    hit = rows.get(str(pick.get("base") or "")) or {}
    model = str(pick.get("model") or hit.get("model") or "")
    if not model:
        # 行里没写模型名、也还没探活过：用上次真调通的，或列表缓存里的首选。
        # 这里绝不发网络请求（每 5 秒刷新一次状态，不能在状态接口里探活）。
        model = _picked_model(pick.get("base") or "", pick.get("key") or "")
    if not model:
        mc = _MODELS_CACHE.get(_model_key(pick.get("base") or "", pick.get("key") or ""))
        if mc and mc[0]:
            model = str(mc[0][0])
    return {"name": pick.get("name") or hit.get("name") or "",
            "base": pick.get("base") or "",
            "model": model,
            "key": pick.get("key") or ""}


def display_model(cfg: dict | None = None) -> str:
    """面板「云端文本」那一行显示的模型名。primary() 里没有时（行内没写模型、
    还没探过活），问一次服务商模型列表（缓存 1 小时，不会每次刷新都发请求）。"""
    api = primary(cfg) or {}
    model = str(api.get("model") or "")
    if model:
        return model
    base, key = str(api.get("base") or ""), str(api.get("key") or "")
    if not base:
        return ""
    ranked = _auto_models(base, key, float(opts(cfg).get("timeout_s") or 3))
    return ranked[0] if ranked else ""


def provider_key(cfg: dict | None = None) -> str:
    """当前这家云端接口的「厂商关键字」，给峰谷白名单比对用。

    地址里的域名足够区分：api.deepseek.com → deepseek；
    open.bigmodel.cn → bigmodel（智谱）；api.siliconflow.cn → siliconflow。
    认不出来就退回整个 host，让用户在清单里照着抄。
    不发网络请求，不碰探活缓存之外的东西。
    """
    api = primary(cfg)
    base = str((api or {}).get("base") or "")
    if not base:
        return ""
    try:
        host = urllib.parse.urlparse(base).hostname or base
    except Exception:  # noqa: BLE001
        host = base
    low = host.lower()
    for key in ("deepseek", "bigmodel", "zhipu", "siliconflow", "moonshot",
                "dashscope", "aliyun", "openai", "anthropic", "volces", "ark"):
        if key in low:
            return "bigmodel" if key == "zhipu" else key
    return low


def alive(cfg: dict | None = None) -> list:
    """最近一次探活里通的那些（只读缓存，不发网络请求）。没探过就返回 []。"""
    return [dict(r) for r in probe_snapshot(cfg) if r.get("ok")]


def _pick_item(cfg: dict | None = None):
    for r in alive(cfg):
        for it in parse(cfg):
            if it["name"] == r["name"] and it["base"] == r["base"]:
                return it
    return None


def _b64(path: str, max_side: int = 1024) -> tuple:
    from PIL import Image
    import io
    with Image.open(path) as im:
        im = im.convert("RGB")
        if max(im.size) > max_side:
            r = max_side / float(max(im.size))
            im = im.resize((max(1, int(im.width * r)), max(1, int(im.height * r))))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82)
    return "image/jpeg", base64.b64encode(buf.getvalue()).decode()


def describe_image(path: str, cfg: dict | None = None, prompt: str = "") -> dict:
    """用池里第一个能用的 API 看图。失败自动换下一个，全失败才返回 ok=False。

    返回 {ok, text, model, api, ms, error}。调用方**不能**把 ok=False 当成「图里没东西」。
    """
    o = opts(cfg)
    if not o["enabled"]:
        return {"ok": False, "error": "VLM API 池没开"}
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在"}
    try:
        mime, b64 = _b64(path)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读图失败：{type(exc).__name__}"}
    ask = prompt or ("用一句话说清这张图的主体、画面里有没有文字、是不是截图。"
                     "只描述看到的东西，不评价。")
    errs = []
    t0 = time.time()
    # 顺序用 call_order：按池子顺序、跳过冷却中的失败家，不主动探活发请求
    items = parse(cfg)
    order = call_order(cfg) or items
    tried = []
    for it in order:
        r = next((x for x in probe_snapshot(cfg)
                  if x.get("base") == it["base"]), {})
        tried.append(it["name"])
        # 模型候选：行内写死的 > 探活时自动挑的 + 同家其它候选（按推荐顺序）。
        # 2026-12-19 第 6 条：一家可能有好几个有额度的模型，第一个 429/没额度不能
        # 直接把整家冷却，换下一个候选模型再试。
        if it.get("model"):
            models = [it["model"]]
        else:
            auto = _auto_models(it["base"], it.get("key") or "", float(o.get("timeout_s") or 3))
            models = ([r.get("model")] if r.get("model") else []) + \
                     [m for m in auto if m != r.get("model")]
        if not models:
            errs.append(f"{it['name']}：列表里挑不出模型名，请在行里写上模型名")
            continue
        for model in models[:8]:
            try:
                body = json.dumps({
                    "model": model, "max_tokens": o["max_tokens"], "temperature": 0.2,
                    "messages": [{"role": "user", "content": [
                        {"type": "text", "text": ask},
                        {"type": "image_url",
                         "image_url": {"url": f"data:{mime};base64,{b64}", "detail": o["detail"]}},
                    ]}],
                }).encode()
                req = urllib.request.Request(it["base"] + "/chat/completions", data=body,
                                             headers={"Authorization": f"Bearer {it['key']}",
                                                      "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=o["timeout_s"] * 4) as resp:
                    data = json.loads(resp.read(65536).decode("utf-8", "ignore"))
                msg = ((data.get("choices") or [{}])[0].get("message") or {})
                txt = str(msg.get("content") or "").strip()
                if txt:
                    note_success(it["base"])
                    note_model_ok(it["base"], it.get("key") or "", model)
                    return {"ok": True, "text": txt[:600], "model": model,
                            "api": it["name"], "ms": int((time.time() - t0) * 1000), "error": ""}
                errs.append(f"{it['name']}·{model}：返回空内容")
            except urllib.error.HTTPError as exc:
                errs.append(f"{it['name']}·{model}：{_classify(exc)}")
                if getattr(exc, "code", 0) in (401, 403):
                    break         # 鉴权失败：同一家换模型也没用
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{it['name']}·{model}：{_classify(exc)}")
        note_failure(it["base"])
    return {"ok": False, "error": "；".join(errs)[:240] or "没有可用的 API",
            "tried": tried, "ms": int((time.time() - t0) * 1000)}


def text_chat(prompt: str, cfg: dict | None = None, system: str = "",
              max_tokens: int = 220) -> dict:
    """2026-12-26：纯文本云端复核（词库规则命中后的语境复核 / 本地 VLM 被看门狗卸载后的转交）。

    和 describe_image 共用同一个 API 池、同一条选家顺序；不传图，只花文本 token。
    返回 {ok, text, model, api, ms, error}。
    """
    o = opts(cfg)
    if not o["enabled"]:
        return {"ok": False, "error": "VLM API 池没开"}
    if not str(prompt or "").strip():
        return {"ok": False, "error": "空提示词"}
    errs = []
    t0 = time.time()
    items = parse(cfg)
    order = call_order(cfg) or items
    tried = []
    msgs = []
    if str(system or "").strip():
        msgs.append({"role": "system", "content": str(system)})
    msgs.append({"role": "user", "content": str(prompt)})
    for it in order:
        r = next((x for x in probe_snapshot(cfg) if x.get("base") == it["base"]), {})
        tried.append(it["name"])
        if it.get("model"):
            models = [it["model"]]
        else:
            auto = _auto_models(it["base"], it.get("key") or "", float(o.get("timeout_s") or 3))
            models = ([r.get("model")] if r.get("model") else []) + \
                     [m for m in auto if m != r.get("model")]
        if not models:
            errs.append(f"{it['name']}：列表里挑不出模型名，请在行里写上模型名")
            continue
        for model in models[:8]:
            try:
                body = json.dumps({
                    "model": model, "max_tokens": max_tokens, "temperature": 0.1,
                    "messages": msgs,
                }).encode()
                req = urllib.request.Request(it["base"] + "/chat/completions", data=body,
                                             headers={"Authorization": f"Bearer {it['key']}",
                                                      "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=o["timeout_s"] * 4) as resp:
                    data = json.loads(resp.read(262144).decode("utf-8", "ignore"))
                msg = ((data.get("choices") or [{}])[0].get("message") or {})
                txt = str(msg.get("content") or "").strip()
                if txt:
                    note_success(it["base"])
                    note_model_ok(it["base"], it.get("key") or "", model)
                    return {"ok": True, "text": txt[:600], "model": model,
                            "api": it["name"], "ms": int((time.time() - t0) * 1000), "error": ""}
                errs.append(f"{it['name']}·{model}：返回空内容")
            except urllib.error.HTTPError as exc:
                errs.append(f"{it['name']}·{model}：{_classify(exc)}")
                if getattr(exc, "code", 0) in (401, 403):
                    break
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{it['name']}·{model}：{_classify(exc)}")
        note_failure(it["base"])
    return {"ok": False, "error": "；".join(errs)[:240] or "没有可用的 API",
            "tried": tried, "ms": int((time.time() - t0) * 1000)}


def status(cfg: dict | None = None, force: bool = False) -> dict:
    """面板状态。force=True 才真发请求探活；否则只读最近一次缓存（不耗额度）。"""
    o = opts(cfg)
    if force:
        p = probe_all(cfg, force=True)
    else:
        rows = probe_snapshot(cfg)
        p = {"ok": True, "rows": rows, "cached": True, "at": _CACHE.get("at", 0),
             "alive": sum(1 for r in rows if r.get("ok")), "why": ""}
    return {"enabled": o["enabled"], "configured": len(parse(cfg)),
            "alive": p.get("alive", 0), "rows": p.get("rows", []),
            "cached": p.get("cached", False), "at": p.get("at", 0),
            "why": p.get("why", ""), "auto_fallback": o["auto_fallback"],
            "timeout_s": o["timeout_s"]}


def warm(cfg: dict | None = None) -> None:
    """启动时后台探一次。放线程里，别让「3 秒 × N 个」拖慢启动。"""
    def _run():
        try:
            probe_all(cfg, force=True)
        except Exception:  # noqa: BLE001
            pass
    t = threading.Thread(target=_run, name="vlmapi-warm", daemon=True)
    t.start()
