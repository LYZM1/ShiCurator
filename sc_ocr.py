#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_ocr —— 本地 OCR 侦察兵

思路：先用本机的识别引擎把图片里的字读出来（0 token、约 1.5 秒/张），
     能读明白的，就再也不把原图传给云端视觉模型了。
     真读不出来（无字、乱码、全是界面文字）才标记 need_vision，走视觉兜底。

顺带产出「关键词」，它有四种用法：
  1. 日志标签：把「coser颜值高，配文小故事有趣」这类云端理由，换成本地抽出的词
  2. 0 token 拦广告：图里写着「加微信」的，直接丢，不送云端
  3. 图内文字去重：同一张梗图被压缩重发，文字 hash 一样 → 判定重复
  4. 分类提示与检索：关键词进库，面板可搜、可做标签云
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import threading
import time
from collections import Counter

import sc_lex

_LOCK = threading.Lock()
_ENGINE = None
_ENGINE_NAME = ""
_ENGINE_ERROR = ""
_CACHE: dict = {}
_CACHE_MAX = 400

# 聊天截图里的固定界面文字，不该被当成内容
CHROME_PATTERNS = [
    r"群聊的聊天记录", r"聊天记录", r"以上是打招呼的内容", r"查看原图", r"点击查看",
    r"^\d{1,2}:\d{2}$", r"^(凌晨|早上|上午|中午|下午|晚上|半夜)?\s*\d{1,2}[:：]\d{2}$",
    r"^\d{1,2}月\d{1,2}日", r"^(昨天|今天|前天|星期[一二三四五六日天])",
    r"^[上下]午\s*\d", r"^\d+\s*[Gg][Bb]?", r"^第\s*\d+\s*[张页]", r"^共\s*\d+\s*[张页]",
    r"^(微信|QQ|群聊|消息|语音|视频|图片|表情|文件|红包|转账)$",
    r"^\d+$", r"^[A-Za-z]$", r"^[^\w\u4e00-\u9fff]+$",
    r"该内容已被", r"消息已发出", r"对方正在输入", r"撤回了一条消息", r"\[图片\]", r"\[表情\]",
]

STOPWORDS = set("""
的 了 是 我 你 他 她 它 我们 你们 他们 这 那 这个 那个 就 都 也 还 在 有 没 不 和 与 跟
一个 什么 怎么 为什么 可以 自己 现在 时候 已经 因为 所以 但是 如果 就是 感觉 真的 有点
哈哈哈哈 哈哈 呵呵 emmm 啊啊啊 卧槽 我操 牛 好家伙 太 很 最 更 又 再 才 只 被 把 给 让
图片 视频 聊天 群 消息 截图 转发 分享 链接 内容 网友 评论 回复 楼主 网友投稿
""".split())

# 关键词 → 分类提示（本地没有大模型时用来猜分类）
CATEGORY_HINTS = {
    "三次元图": ["coser", "cosplay", "自拍", "日常", "梗图", "截图", "整活"],
    "三次元美图": ["coser", "cosplay", "写真", "自拍", "颜值", "小姐姐", "美女", "网红", "jk", "私影", "套图"],
    "二次元图": ["二次元", "插画", "漫画", "梗图", "手书", "表情包", "同人"],
    "二次元美图": ["插画", "原画", "立绘", "壁纸", "画师", "CG", "二次元", "美图"],
    "知识": ["原理", "教程", "科普", "步骤", "方法", "区别", "为什么", "数据", "研究", "公式", "参数", "配置"],
    "搞笑": ["笑死", "哈哈", "绷不住", "神评", "整活", "段子", "笑不活了", "喜剧"],
    "离谱": ["离谱", "抽象", "社死", "逆天", "炸裂", "绷", "草", "牛马", "逆天"],
    "见闻": ["刚刚", "突发", "现场", "新闻", "听说", "据说", "今天", "遇到"],
    "广告": ["加微信", "扫码", "进群", "优惠", "代购", "兼职", "返利", "引流", "私聊", "下单", "包邮"],
    "表情包": ["表情包", "梗图", "包浆"],
}

# 广告词表统一由 sc_lex 提供（面板里可加词、加正则），这里不再留第二份


_JIEBA = None

KW_DEFAULTS = {"enabled": True, "to_judge": True, "to_cloud": True,
               "in_log": True, "in_panel": True, "top": 6}


def kw_opts(cfg: dict | None = None) -> dict:
    """
    关键词五开关的唯一读取点。别处一律走这里，省得像 vision.defer_to_offpeak
    那样出现「面板上两个一样的开关、代码只读其中一个」。
    老配置把 top/in_log 放在 ocr 段，这里做一次兜底兼容（normalize 已经搬过，双保险）。
    """
    k = (cfg or {}).get("keywords") or {}
    ocr_cfg = (cfg or {}).get("ocr") or {}
    out = {}
    for key, default in KW_DEFAULTS.items():
        if key == "top":
            val = k.get("top")
            if val is None:
                val = ocr_cfg.get("keyword_top")
            try:
                out["top"] = max(1, int(val if val is not None else default))
            except (TypeError, ValueError):
                out["top"] = int(default)
            continue
        val = k.get(key)
        if val is None and key == "in_log":
            val = ocr_cfg.get("keywords_in_log")
        out[key] = bool(default if val is None else val)
    return out


def _jieba_analyse():
    """有 jieba 就用它分词，没有就退回 n-gram。装与不装都能跑。"""
    global _JIEBA
    if _JIEBA is None:
        try:
            import warnings
            warnings.filterwarnings("ignore")
            import jieba.analyse as _ja  # type: ignore
            _ja.extract_tags("预热", topK=1)
            _JIEBA = _ja
        except Exception:  # noqa: BLE001
            _JIEBA = False
    return _JIEBA


def available_engines() -> dict:
    """快速探测（只看模块在不在，不加载模型）。"""
    out = {}
    for mod, label in (("rapidocr_onnxruntime", "rapidocr"), ("rapidocr", "rapidocr"),
                       ("easyocr", "easyocr"), ("pytesseract", "pytesseract")):
        if out.get(label):
            continue
        try:
            out[label] = importlib.util.find_spec(mod) is not None
        except Exception:  # noqa: BLE001
            out[label] = False
    return out


def engine_status() -> dict:
    got = available_engines()
    usable = [k for k, v in got.items() if v]
    return {
        "installed": got,
        "usable": usable,
        "loaded": _ENGINE_NAME,
        "error": _ENGINE_ERROR,
        "hint": "" if usable else "未检测到本地 OCR。运行「安装OCR组件.bat」，或 pip install rapidocr-onnxruntime",
    }


def _pick(preferred: str) -> str:
    got = available_engines()
    if preferred and preferred != "auto" and got.get(preferred):
        return preferred
    for name in ("rapidocr", "easyocr", "pytesseract"):
        if got.get(name):
            return name
    return ""


def _load(preferred: str = "auto"):
    """懒加载，只加载一次。返回 (engine, name) 或 (None, "")。"""
    global _ENGINE, _ENGINE_NAME, _ENGINE_ERROR
    with _LOCK:
        if _ENGINE is not None and (not preferred or preferred == "auto" or preferred == _ENGINE_NAME):
            return _ENGINE, _ENGINE_NAME
        name = _pick(preferred)
        if not name:
            _ENGINE_ERROR = "没有可用的本地 OCR 引擎"
            return None, ""
        try:
            t0 = time.time()
            if name == "rapidocr":
                try:
                    from rapidocr_onnxruntime import RapidOCR  # type: ignore
                except Exception:  # noqa: BLE001
                    from rapidocr import RapidOCR  # type: ignore
                _ENGINE = ("rapidocr", RapidOCR())
            elif name == "easyocr":
                import easyocr  # type: ignore
                _ENGINE = ("easyocr", easyocr.Reader(["ch_sim", "en"], gpu=False, verbose=False))
            else:
                import pytesseract  # type: ignore
                pytesseract.get_tesseract_version()
                _ENGINE = ("pytesseract", pytesseract)
            _ENGINE_NAME = name
            _ENGINE_ERROR = ""
            _LOG(f"[ocr] 引擎已加载：{name}（{time.time() - t0:.1f}s）")
        except Exception as exc:  # noqa: BLE001
            _ENGINE, _ENGINE_NAME = None, ""
            _ENGINE_ERROR = f"{name} 加载失败：{exc}"
            _LOG(f"[ocr] {_ENGINE_ERROR}")
            return None, ""
        return _ENGINE, _ENGINE_NAME


def release() -> None:
    """卸载 OCR 引擎并清缓存（控制台 /急停 时释放内存；下次调用会重新懒加载）。"""
    global _ENGINE, _ENGINE_NAME, _ENGINE_ERROR
    with _LOCK:
        _ENGINE = None
        _ENGINE_NAME = ""
        _ENGINE_ERROR = ""
        _CACHE.clear()
    try:
        import gc
        gc.collect()
    except Exception:  # noqa: BLE001
        pass


def _LOG(msg: str) -> None:
    try:
        from sc_bus import emit_log
        emit_log(msg)
    except Exception:  # noqa: BLE001
        pass


def _prep_image(path: str, max_side: int):
    """缩小再识别：速度快很多，代价是很小的字可能丢。"""
    try:
        from PIL import Image
        import numpy as np
        # 2026-12-17 第 10 条：GIF 动图多帧取样竖排，字幕/文字在后几帧也能 OCR 到
        try:
            import sc_gif
            if sc_gif.is_animated(path):
                _pics, _an = sc_gif.frames(path, max_frames=4)
                if len(_pics) > 1:
                    arrs = []
                    for _im in _pics:
                        _im = _im.convert("RGB")
                        if max(_im.size) > max_side:
                            _im.thumbnail((max_side, max_side), Image.LANCZOS)
                        arrs.append(np.array(_im))
                    if arrs:
                        h = max(a.shape[0] for a in arrs)
                        w = max(a.shape[1] for a in arrs)
                        canv = np.full((h * len(arrs) + 8 * (len(arrs) - 1), w, 3), 255, dtype=np.uint8)
                        y = 0
                        for a in arrs:
                            canv[y:y + a.shape[0], :a.shape[1]] = a
                            y += a.shape[0] + 8
                        return canv
        except Exception:  # noqa: BLE001
            pass
        with Image.open(path) as im:
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            if max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.LANCZOS)
            return np.array(im)
    except Exception:  # noqa: BLE001
        return path


def _raw_ocr(engine, name: str, img, min_conf: float) -> list:
    """统一各家输出成 [(text, conf, box), ...]。

    box 是归一化的 [x0, y0, x1, y1]（0–1），拿不到就 None。
    影视截图判定（第 4 条）靠它看「文字是不是挤在底部那一带」，
    别的地方不关心 box，所以解包一律用 `t, c, *_` 这种写法，少一列也不炸。
    """
    out = []
    try:
        h = w = 0
        try:
            h, w = img.shape[:2]
        except Exception:  # noqa: BLE001
            pass

        def norm(pts):
            if not pts or not h or not w:
                return None
            try:
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                return [round(min(xs) / w, 3), round(min(ys) / h, 3),
                        round(max(xs) / w, 3), round(max(ys) / h, 3)]
            except Exception:  # noqa: BLE001
                return None

        if name == "rapidocr":
            model = engine[1]
            res = model(img)
            items = res[0] if isinstance(res, tuple) else res
            if items is None:
                return []
            for it in items:
                try:
                    text, conf = it[1], float(it[2])
                except Exception:  # noqa: BLE001
                    continue
                if text and conf >= min_conf:
                    out.append((str(text), conf, norm(it[0])))
        elif name == "easyocr":
            reader = engine[1]
            for box, text, conf in reader.readtext(img):
                if text and float(conf) >= min_conf:
                    out.append((str(text), float(conf), norm(box)))
        else:
            import pytesseract  # type: ignore
            data = pytesseract.image_to_data(img, lang="chi_sim+eng", output_type=pytesseract.Output.DICT)
            for i, text in enumerate(data.get("text", [])):
                text = (text or "").strip()
                try:
                    c = float(data["conf"][i]) / 100.0
                except Exception:  # noqa: BLE001
                    c = 0.0
                if not text or c < min_conf:
                    continue
                bx = None
                if h and w:
                    try:
                        x, y = data["left"][i], data["top"][i]
                        bw, bh = data["width"][i], data["height"][i]
                        bx = [round(x / w, 3), round(y / h, 3),
                              round((x + bw) / w, 3), round((y + bh) / h, 3)]
                    except Exception:  # noqa: BLE001
                        bx = None
                out.append((text, c, bx))
    except Exception as exc:  # noqa: BLE001
        _LOG(f"[ocr] 识别异常：{exc}")
    return out


def _clean_lines(lines: list) -> list:
    kept = []
    for text, conf, *rest in lines:
        t = text.strip()
        if not t:
            continue
        if any(re.search(p, t) for p in CHROME_PATTERNS):
            continue
        if len(t) <= 1 and not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", t):
            continue
        kept.append((t, conf, rest[0] if rest else None))
    return kept


def _quality(pairs: list, min_chars: int) -> dict:
    text = " ".join(t for t, *_ in pairs)
    chars = len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text))
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    confs = [c for _, c, *_ in pairs] or [0.0]
    avg_conf = sum(confs) / len(confs)
    total = max(1, len(text))
    garbage = 1.0 - (chars / total)
    distinct_ratio = (len(set(text)) / max(1, len(text)))
    score = 100.0 * (0.55 * avg_conf + 0.30 * min(1.0, chars / max(1, min_chars * 4)) + 0.15 * (1 - garbage))
    if distinct_ratio < 0.18 and chars > 12:      # 「啊啊啊啊」「。。。。」这类
        score *= 0.6
    return {
        "text": text.strip(),
        "chars": chars,
        "cjk": cjk,
        "avg_conf": round(avg_conf, 3),
        "garbage": round(garbage, 3),
        "distinct": round(distinct_ratio, 3),
        "quality": round(max(0.0, min(100.0, score)), 1),
        "ok": chars >= min_chars and avg_conf >= 0.45 and score >= 42,
    }


def extract_keywords(text: str, top: int = 6, lines=None, cfg: dict | None = None) -> list:
    """
    关键词抽取：先信「整行」，再用 n-gram 补。
    聊天截图里每一个 OCR 文本框天然就是一个短语（「拉屎拉睡着了」），
    比机械切 2-4 字要干净得多；只有长段落才退回 n-gram。

    cfg 给了就尊重 keywords.enabled 总闸 —— 关掉直接返回空，连 jieba 都不 import。
    """
    if cfg is not None:
        opts = kw_opts(cfg)
        if not opts["enabled"]:
            return []
        top = opts["top"] or top
    if not text and not lines:
        return []
    text = re.sub(r"http\S+", " ", text or "")
    counter: Counter = Counter()
    weight: dict = {}
    first_pos: dict = {}

    # ① 整行短语（OCR 的天然分段）
    for ln in (lines or []):
        if any(re.search(p, str(ln)) for p in CHROME_PATTERNS):
            continue
        w = re.sub(r"\s+", "", str(ln)).strip("，。！？、,.!?~～…·:：;；\"'“”‘’()（）[]【】")
        if not (2 <= len(w) <= 12):
            continue
        if not re.search(r"[\u4e00-\u9fffA-Za-z]", w):
            continue
        if w in STOPWORDS:
            continue
        counter[w] += 2
        weight[w] = 3.0                       # 整行命中，权重最高
        first_pos.setdefault(w, text.find(w) if w in text else 50)

    # ② 拉丁词
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_\-]{1,20}", text):
        if w.lower() in STOPWORDS:
            continue
        counter[w] += 1
        weight.setdefault(w, 2.6)
        first_pos.setdefault(w, text.lower().find(w.lower()))

    # ③ 分词：jieba 优先，没有才退回 n-gram
    ja = _jieba_analyse()
    if ja:
        try:
            for w in ja.extract_tags(text, topK=max(top * 3, 12)):
                w = str(w).strip()
                if len(w) < 2 or w in STOPWORDS:
                    continue
                counter[w] += 1
                weight.setdefault(w, 2.2)
                first_pos.setdefault(w, text.find(w))
        except Exception:  # noqa: BLE001
            ja = None
    if ja:
        pass
    else:
      for run in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        if run in STOPWORDS:
            continue
        if len(run) <= 8:
            cands = [run]
        else:
            cands = []
            for n in (4, 3):
                for i in range(0, len(run) - n + 1):
                    g = run[i:i + n]
                    if g not in STOPWORDS:
                        cands.append(g)
        for g in cands:
            counter[g] += 1
            weight.setdefault(g, 1.0 + 0.1 * min(4, len(g)))
            first_pos.setdefault(g, text.find(g))

    scored = []
    for w, c in counter.items():
        if len(w) < 2 or w in STOPWORDS:
            continue
        pos_bonus = 1.0 + max(0.0, 1.0 - first_pos.get(w, 999) / max(1, len(text)))
        scored.append((w, c * weight.get(w, 1.0) * pos_bonus))
    scored.sort(key=lambda x: (-x[1], -len(x[0])))

    picked: list = []
    for w, _ in scored:
        sw = set(w)
        if any(w in p or p in w for p in picked):
            continue
        # n-gram 会切出大量「我同学他 / 同学他们」这种重叠碎片，用字符重合率挡掉
        if any(len(sw & set(p)) / max(1, len(sw)) >= 0.6 or len(set(p) & sw) / max(1, len(set(p))) >= 0.6
               for p in picked):
            continue
        picked.append(w)
        if len(picked) >= top:
            break
    return picked


def infer_categories(keywords: list, text: str = "") -> list:
    blob = " ".join(keywords) + " " + (text or "")
    hits = []
    for cat, words in CATEGORY_HINTS.items():
        if any(w.lower() in blob.lower() for w in words):
            hits.append(cat)
    return hits


def looks_like_ad(text: str, cfg: dict | None = None) -> bool:
    # 组合判定：拉人动作 + 利益承诺才算广告（见 sc_lex.ad_hit）。
    # 以前是「命中任一词就丢」，「优惠券」「下单」这类日常词会误杀。
    return sc_lex.ad_hit(text or "", cfg)["hit"]


def text_hash(text: str) -> str:
    t = re.sub(r"[\s\u3000]+", "", (text or "").lower())
    t = re.sub(r"[，。！？、,.!?~～\-—_…·:：;；\"'“”‘’()（）\[\]【】|/\\]", "", t)
    return hashlib.sha1(t.encode("utf-8")).hexdigest() if len(t) >= 6 else ""


def recon(path: str, cfg: dict | None = None) -> dict:
    """
    单图侦察。返回：
      ok / need_vision / text / keywords / quality / engine / ms / error
    失败不抛异常，只标记 ok=False —— 搬运流程不能因为 OCR 挂掉。
    """
    cfg = cfg or {}
    ocr_cfg = cfg.get("ocr") or {}
    t0 = time.time()
    base = {"ok": False, "need_vision": True, "text": "", "keywords": [], "quality": 0.0,
            "engine": "", "ms": 0, "error": "", "hash": "", "chars": 0}
    if not ocr_cfg.get("enabled", True):
        base["error"] = "OCR 已关闭"
        return base
    if not path or not os.path.exists(path):
        base["error"] = "图片不存在"
        return base
    try:
        max_side = int(ocr_cfg.get("max_side", 1280))
        min_conf = float(ocr_cfg.get("min_conf", 0.55))
        min_chars = int(ocr_cfg.get("min_chars", 8))
        key = (path, os.path.getmtime(path), os.path.getsize(path), max_side, min_conf)
        if not kw_opts(cfg)["enabled"]:
            key += ("nokw",)              # 总闸变了要重新识别，否则读到的是旧的标签
        with _LOCK:
            if key in _CACHE:
                cached = dict(_CACHE[key])
                cached["ms"] = int((time.time() - t0) * 1000)
                return cached
        engine, name = _load(str(ocr_cfg.get("engine", "auto")))
        if engine is None:
            base["error"] = _ENGINE_ERROR or "无可用引擎"
            return base
        img = _prep_image(path, max_side)
        pairs = _clean_lines(_raw_ocr(engine, name, img, min_conf))
        q = _quality(pairs, min_chars)
        kws = extract_keywords(q["text"], kw_opts(cfg)["top"],
                               [t for t, *_ in pairs], cfg)
        out = {
            "ok": q["ok"],
            "need_vision": not q["ok"],
            "text": q["text"],
            "keywords": kws,
            "quality": q["quality"],
            "engine": name,
            "ms": int((time.time() - t0) * 1000),
            "error": "" if q["ok"] else ("无文字" if q["chars"] < min_chars else "识别质量不足"),
            "hash": text_hash(q["text"]),
            "chars": q["chars"],
            "avg_conf": q["avg_conf"],
            "lines": [t for t, *_ in pairs][:12],
            # 影视截图判定要用坐标：字幕一定在底部、居中对齐、行宽占画面一部分。
            # 拿不到 box（引擎不支持）就退化成空列表，判定降级为「只看文字量」。
            # 上限从 20 提到 60：一屏弹幕就二三十个框，卡在 20 会把最底部那行字幕丢掉，
            # 于是「有没有值得转述的台词」永远读到空字符串。
            "boxes": [{"text": t, "box": b} for t, _, b in pairs if b][:60],
            "size": [int(img.shape[1]), int(img.shape[0])] if hasattr(img, "shape") else [0, 0],
        }
        with _LOCK:
            if len(_CACHE) > _CACHE_MAX:
                _CACHE.clear()
            _CACHE[key] = out
        return out
    except Exception as exc:  # noqa: BLE001
        base["error"] = f"{type(exc).__name__}: {exc}"
        base["ms"] = int((time.time() - t0) * 1000)
        return base


def recon_many(paths: list, cfg: dict | None = None, safety_all: bool = False) -> dict:
    """多图合并成一份侦察报告：文字拼接，关键词合并去重。

    safety_all=True 时，**所有**图都跑一遍 OCR，结果放进 text_all；
    text / keywords 仍然只吃前 max_images 张。
    为什么分开：安全扫描必须看全（第 8 张图上写着「加微信」「博彩代理」，
    前 3 张干净也不能放行），但分类关键词看全会把多图噪声混进来，
    把「一张图讲一件事」判成「什么都有」。
    """
    cfg = cfg or {}
    limit = max(1, int((cfg.get("ocr") or {}).get("max_images", 3)))
    ps = [p for p in (paths or []) if p]
    ocr_list = ps if (safety_all and len(ps) > limit) else ps[:limit]
    reports = [recon(p, cfg) for p in ocr_list]
    head = reports[:limit]
    ok_all = [r for r in reports if r["ok"]]
    ok = [r for r in head if r["ok"]]
    text = "\n".join(r["text"] for r in ok if r["text"]).strip()
    text_all = "\n".join(r["text"] for r in ok_all if r["text"]).strip()
    kws: list = []
    for r in ok:
        for k in r["keywords"]:
            if k not in kws:
                kws.append(k)
    top = kw_opts(cfg)["top"]
    engines = sorted({r["engine"] for r in ok if r["engine"]})
    # boxes 只取第一张「有坐标」的图：影视截图判定看的是单帧构图，
    # 把多图的框混在一起会让「字幕是不是在底部」这个判断彻底失效。
    first_boxes = next((r.get("boxes") for r in head if r.get("boxes")), []) or []
    first_size = next((r.get("size") for r in head if (r.get("size") or [0, 0])[0]), [0, 0])
    return {
        "ok": bool(ok),
        "text": text,
        # 安全专用：全部图的字。别拿它做分类，会串味。
        "text_all": text_all,
        "keywords": kws[:top],
        "quality": round(max([r["quality"] for r in head] or [0]), 1),
        # chars 统计「前 limit 张的所有图」，不只是「识别质量合格」的：
        # 影视截图天生字少，会被 min_chars 判成 ok=False，按 ok 统计就会变成「整张无字」，
        # 于是「字少」这条判据永远命中不了。
        "chars": sum(r.get("chars", 0) for r in head),
        "engine": ",".join(engines),
        "ms": sum(r.get("ms", 0) for r in reports),
        "images": len(reports),
        "ok_images": len(ok_all),
        "hash": text_hash(text),
        "boxes": first_boxes,
        "size": first_size,
        "need_vision": not ok,
        "details": reports,
    }


def self_test(path: str | None = None) -> dict:
    """面板上的「试一下」按钮用。"""
    import glob
    if not path:
        for pattern in (os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "images", "*.jpg"),
                        os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "images", "*.png")):
            got = sorted(glob.glob(pattern))
            if got:
                path = got[-1]
                break
    if not path:
        return {"ok": False, "error": "data/images 里还没有图片，先跑一会儿再说"}
    r = recon(path, {"ocr": {"enabled": True, "engine": "auto", "max_side": 1280,
                             "min_conf": 0.55, "min_chars": 8},
                     "keywords": {"enabled": True, "top": 6}})
    r["path"] = path
    return r
