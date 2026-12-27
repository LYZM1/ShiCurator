# -*- coding: utf-8 -*-
"""sc_meme —— 梗图识别旁路：本地视觉描述 → 免费网页搜索 → 喂回裁判再判。

为什么单独一层：本地 3B–9B VLM 只看得懂「画面里有什么」，认不全人物/作品/圈内梗；
云端大模型认得出但按图计费。这里花 0 元：
  1) 拿本地视觉模型对画面的描述（sc_local.describe_image 的 text）+ 短配文/短 OCR，
     用 jieba 抽 2–4 个实词当搜索词（不整句丢给搜索引擎）；
  2) 走 sc_linkfetch 的免费搜索链（360 → cn.bing → 百度，不需要 API Key、不花 Token）。
     2026-12-27：统一跟随配置 search.mode（free=只免费 / api=只 API / hybrid=免费→API /
     cloud=不本地搜）；不再有单独的 meme_search_use_api 开关。
  3) 过滤掉汉语字典类噪声和不含任何搜索词的无关结果，把前几条标题/摘要压成
     「梗图检索参考」，交给本地裁判（sc_local.judge 的 meme_ref 参数）一起判。

边界：
  · 只把「搜索词文字」拿去搜索，不传图片本身；
  · 搜索失败 / 超时 / 没结果 / 全是噪声 → ok=False，调用方当没发生，不影响搬运；
  · 免费链是爬公开网页，偶发抽风/无结果属正常，结果也只当参考（提示词里写明别当事实证据）。
"""
from __future__ import annotations

import re

_MAX_QUERY_CHARS = 34
_NOISE_RE = re.compile(
    r"^(这张图|图片|画面|图中|图上|该图|本图|这幅图|这是|这是一个|这是一张|看起来|似乎|可能)"
    r"[，,：:、\s]*")
_STOP_RE = re.compile(r"[，。；;、！？!?\n\r（）()【】\[\]\"“”'‘’…—\-]+")
_EMPTY_WORDS = {"图", "图片", "画面", "无", "没有", "没有文字", "无明显文字", "未知", "不详", "不清楚"}
# 描述里的高频壳词：搜它们只会把查询稀释成「人物 特写 图片」这种没用的词
_GENERIC = set("""
画面 主体 图片 图中 图上 背景 一个 一只 一位 一名 一张 一幅 一组 一个 穿着 坐在 显示 展示 正在 可以
看到 部分 区域 整体 属于 类别 其他 没有 明显 文字 内容 描述 以下 客观 非常 比较 左右 旁边 前方 上方
下方 里面 上面 下面 中间 位置 颜色 蓝色 红色 粉色 黄色 绿色 白色 黑色 紫色 灰色 不同 多种 几个 一些
人物 特写 图像 像素 照片 模型 设备 东西 玩意 物体 场景 情况 样子 感觉 样式 风格 版本 系列 动作
""".split())
_JUNK_TITLE_RE = re.compile(
    r"(汉语文字|汉语汉字|汉典|维基词典|新华字典|说文解字|拼音|部首|笔画|"
    r"^[^（(]{1,2}[（(][^）)]*(化学元素|汉字|汉语|姓氏|朝代|地名|古代)|"
    r"_[^_]*百科$|^[^ ]{1,2}\s*的?(意思|读音|解释))")


def _clean(s: str, limit: int = 999) -> str:
    s = str(s or "").strip()
    s = re.sub(r"@\S+\s*", "", s)
    s = _NOISE_RE.sub("", s)
    s = _STOP_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit].strip()


def _main_clause(desc: str) -> str:
    """从模型描述里取「画面主体」那一句（去编号/markdown），拿不到就取第一句。"""
    d = str(desc or "")
    d = re.sub(r"\*\*|__", "", d)
    d = re.sub(r"(?m)^\s*\d+\s*[\.、\)）]\s*", "", d)
    m = re.search(r"(?:画面主体|图片主体|主体)(?:是什么|为|是|：|:)*\s*([^\n。；;]{3,90})", d)
    if not m:
        m = re.search(r"([^\n。；;]{3,90})", d)
    return (m.group(1) if m else d).strip()


def _role_terms(role_text: str = "") -> list:
    """从 `[二次元角色] 五条悟（Gojo Satoru）、两面宿傩（…）｜作品：咒术回战` 提取搜索词。
    角色中文名/英文名优先，其次作品名——认错角色时搜出来的全是无关结果，认对了才搜得到梗。
    """
    s = str(role_text or "").strip()
    if not s:
        return []
    s = re.sub(r"^\[二次元角色\]\s*", "", s).strip()
    body, _, series_part = s.partition("｜作品：")
    out = []

    def add(w: str):
        w = re.sub(r"\s+", " ", str(w or "")).strip("，。！？、,.!?~～…·:：;；\"'“”‘’()（）[]【】｜")
        if len(w) >= 2 and w not in out:
            out.append(w)

    for piece in re.split(r"[、;；/]", body):
        piece = piece.strip()
        if not piece:
            continue
        m = re.match(r"^([^（(]+)[（(]([^）)]+)[）)]", piece)
        if m:
            add(m.group(1))
            add(m.group(2))
        else:
            add(piece)
    for piece in re.split(r"[、;；/]", series_part):
        add(piece)
    return out


def _terms(desc: str, caption: str = "", ocr_text: str = "",
           role_text: str = "") -> list:
    """抽搜索词：角色识别结果 > 短的原始配文/图内文字 > 描述里的实词。"""
    out = []

    def add(w: str):
        w = re.sub(r"\s+", "", str(w or "")).strip("，。！？、,.!?~～…·:：;；\"'“”‘’()（）[]【】")
        if len(w) >= 2 and w not in _GENERIC and w not in _EMPTY_WORDS and w not in out:
            out.append(w)

    role_raw = _role_terms(role_text)
    if role_raw:
        # 最多两个角色名 + 一个作品名，别把搜索词冲淡
        for w in role_raw[:3]:
            add(w)
        if len(out) >= 3:
            return out[:4]

    cap = _clean(caption, 20)
    ocr = _clean(ocr_text, 24)
    quote = ""
    if 2 <= len(cap) <= 20 and not cap.isdigit():
        quote = cap
    elif ocr:
        # 图内文字常常是好几行（OCR 词表），只取 1–2 个短词当引语，别把整串堆进搜索词
        toks = [t for t in re.split(r"\s+", ocr) if 2 <= len(t) <= 12 and not t.isdigit()]
        if 1 <= len(toks) <= 2:
            quote = " ".join(toks)
    desc = _clean(desc)
    main = _clean(_main_clause(desc), 80)
    # ① 引号里的专名最值钱（「迪迦」「伏见司」这类模型认出来的名字）
    quoted = re.findall(r"[“\"『「]([^”\"』」]{2,10})[”\"』」]", desc)
    if quote:
        add(quote)
        # 配文是梗原句时，只补一个描述里的专名，别把整句冲淡
        for qw in quoted[:1]:
            add(qw)
    # ② jieba 词性：先专名（人名/其它专名/英文/引号词），再普通名词
    src = " ".join([main] + quoted).strip() or main or desc
    proper, nouns = [], []
    try:
        import jieba.posseg as pseg
        for pair in pseg.cut(src):
            w, flag = pair.word.strip(), (pair.flag or "")
            w = re.sub(r"^[^\w\u4e00-\u9fff]+|[^\w\u4e00-\u9fff]+$", "", w)
            if len(w) < 2 or w in _GENERIC or w in _EMPTY_WORDS:
                continue
            if flag in ("nr", "nrfg", "nrt", "nz", "nt", "eng") or re.match(r"^[A-Za-z][A-Za-z0-9]{1,}$", w):
                if w not in proper:
                    proper.append(w)
            elif flag in ("n", "vn", "l"):
                if w not in nouns:
                    nouns.append(w)
    except Exception:  # noqa: BLE001
        for w in re.split(r"\s+", main):
            add(w)
    # 引号专名 > 其他专名 > 普通名词
    for w in quoted:
        add(w)
    if not quote:
        for w in proper[:2]:
            add(w)
    for w in proper[2:] + nouns:
        add(w)
        if len(out) >= 4:
            break
    return out[:4]


def build_query(desc: str = "", caption: str = "", ocr_text: str = "",
                max_chars: int = _MAX_QUERY_CHARS, role_text: str = "") -> str:
    """把角色识别 + 画面描述（+短配文/短 OCR）压成 2–4 个实词组成的搜索词。空串 = 没东西可搜。"""
    terms = _terms(desc, caption, ocr_text, role_text)
    if not terms:
        return ""
    q = " ".join(terms)
    return q[:max_chars].strip()


def _is_junk(h: dict) -> bool:
    t = str(h.get("title") or "")
    return bool(_JUNK_TITLE_RE.search(t))


def filter_hits(query: str, hits) -> list:
    """丢掉字典类噪声 + 标题/摘要里连一个搜索词都不沾的无关结果。"""
    terms = [t for t in re.split(r"\s+", str(query or "")) if len(t) >= 2]
    out = []
    for h in hits or []:
        if not isinstance(h, dict) or _is_junk(h):
            continue
        blob = str(h.get("title") or "") + " " + str(h.get("snippet") or "")
        if terms and not any(t.lower() in blob.lower() for t in terms):
            continue
        if not (str(h.get("title") or "").strip() or str(h.get("snippet") or "").strip()):
            continue
        out.append(h)
    return out


def format_ref(query: str, hits, limit: int = 480) -> str:
    """把搜索结果拼成给裁判看的参考段落；没内容返回空串。"""
    rows = []
    for h in hits or []:
        if not isinstance(h, dict):
            continue
        t = re.sub(r"\s+", " ", str(h.get("title") or "")).strip()
        sn = re.sub(r"\s+", " ", str(h.get("snippet") or "")).strip()
        if not t and not sn:
            continue
        if len(sn) > 80:
            sn = sn[:80].rstrip() + "…"
        piece = (t[:60] + ("：" + sn if sn else "")) if t else sn
        rows.append(f"{len(rows) + 1}. {piece}")
        if len(rows) >= 5:
            break
    if not rows:
        return ""
    head = (f"[梗图检索] 用「{query}」联网搜到的参考（公开网页片段，可能不准或答非所问；"
            f"只用来辅助认人物/作品/梗/出处，别当事实证据）：")
    return (head + "；".join(rows))[:limit]


def _search_free(q: str, timeout: float, n: int) -> list:
    """免费搜索链逐引擎试，谁先出「过滤后仍有效」的结果就用谁。"""
    import time

    import sc_linkfetch as lf
    t0 = time.time()
    out = []
    for eng in ("so360", "cn_bing", "baidu"):
        left = timeout - (time.time() - t0)
        if left <= 0.8:
            break
        try:
            raw = lf.search_web(q, timeout=min(4.0, left), max_results=max(n * 2, 6),
                                chain=(eng,), mode="free")
        except Exception:  # noqa: BLE001
            continue
        good = filter_hits(q, raw)
        if good:
            out.extend(good)
            if len(out) >= n:
                break
    return out[:n]


def _search_paid(q: str, timeout: float, n: int, apis) -> list:
    """只走配置的付费搜索 API（mode=api；没配就没有结果，不再偷偷回免费链）。"""
    import sc_linkfetch as lf
    if not apis:
        return []
    try:
        raw = lf.search_web(q, timeout=timeout, max_results=n, apis=apis, mode="api")
    except Exception:  # noqa: BLE001
        raw = []
    return filter_hits(q, raw)[:n]


def lookup(desc: str = "", caption: str = "", ocr_text: str = "",
           max_results: int = 3, timeout: float = 4.0, search_fn=None,
           use_api: bool = False, apis=None, role_text: str = "",
           mode: str = "hybrid") -> dict:
    """本地描述 → 搜索 → 返回 {"ok","query","hits","text","why"}。

    search_fn 可注入（测试用）；默认 0 元免费链（不需要任何 API Key）。
    use_api=True 且给了 apis 时先用付费搜索 API，再退回免费链。
    role_text 是 sc_anime 识别出的角色/作品（如 `[二次元角色] 五条悟（Gojo Satoru）｜作品：咒术回战`），
    有它时优先拿角色名+作品名去搜。
    """
    out = {"ok": False, "query": "", "hits": [], "text": "", "why": ""}
    q = build_query(desc, caption, ocr_text, role_text=role_text)
    if not q:
        out["why"] = "没有可用的画面描述或图内文字"
        return out
    out["query"] = q
    try:
        n = max(1, min(6, int(max_results or 3)))
    except (TypeError, ValueError):
        n = 3
    _m = str(mode or "hybrid").strip().lower()
    if _m not in ("free", "api", "hybrid"):
        _m = "hybrid"
    try:
        if search_fn is not None:
            hits = filter_hits(q, list(search_fn(q) or []))[:n]
        elif _m == "api":
            hits = _search_paid(q, timeout, n, apis)
        elif _m == "free":
            hits = _search_free(q, timeout, n)
        else:
            hits = _search_free(q, timeout, n)
            if not hits and apis:
                hits = _search_paid(q, timeout, n, apis)
    except Exception as exc:  # noqa: BLE001
        out["why"] = f"搜索失败：{type(exc).__name__}"
        return out
    out["hits"] = hits
    if not hits:
        out["why"] = ("搜索无有效结果（API 未配置）" if _m == "api" and not apis
                      else "搜索无有效结果")
        return out
    text = format_ref(q, hits)
    if not text:
        out["why"] = "搜索结果无有效摘要"
        return out
    out.update({"ok": True, "text": text})
    return out
