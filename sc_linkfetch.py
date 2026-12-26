# -*- coding: utf-8 -*-
"""sc_linkfetch.py — 链接执行器（2026-12-20）

链接审查漏斗和「查真假」共用的底层工具，只依赖 requests，抓取结果不落盘。

职责：
  1. 域名规范化（小写、去端口、去 www.、IDN 转 punycode）+ 后缀边界匹配，
     防止 evil-example.com 冒充 example.com；
  2. 短链展开（手动跟随 30x，最多 5 跳）；
  3. 网页抓取，带统一的网络状态语义：
         ok | unreachable | region_limited | captcha_page | timeout
     并做「假成功」检测（地区不可用页 / 验证页 / 极短正文），命中不送模型判断；
     不可达 ≠ 风险高、也 ≠ 可信，调用方按「不确定」处理；
  4. 免费搜索链（查真假用）：cn_bing → so360 → baidu 轮询，
     全部失败返回 []；可选填博查 API Key 换结构化返回。

抓取有硬超时，内容截断到 html_max_chars，任何异常都不抛出调用方，
统一折算成状态字典——上层漏斗拿到的永远是可判定的结果。
"""
import re
import idna  # requests 自带依赖
import requests
from urllib.parse import urlparse, urlunparse

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
MAX_BYTES = 256 * 1024          # 抓回来最多读 256KB，够模型看又不拖垮内存

# 「假成功」页面特征：命中就不把正文送模型判断（地区限制页/验证页经常返回 200）
_REGION_MARKS = (
    "无法访问", "访问受限", "该页面无法显示", "由于相关法律法规", "451 Unavailable",
    "服务在您所在地区暂不可用", "not available in your region",
    "此内容在您所在的地区不可用",
)
_CAPTCHA_MARKS = (
    "验证码", "安全验证", "滑动验证", "人机验证", "请完成验证",
    "captcha", "verify you are human", "are you a robot", "cf-challenge",
)


_PAGE_LIST_LEAVES = (
    "list", "lists", "channel", "nav", "sitemap", "program", "programs",
    "tv", "news", "video", "videos", "tag", "tags", "category", "categories",
    "directory", "guide", "board", "topic", "topics", "channel",
)
_PAGE_INDEX_LEAVES = ("index", "home", "default", "main")


def page_kind(url: str) -> str:
    """判断网页类型（2026-12-26 底层通用）：article=可作证据的正文页；
    index/live/search/list=不能当直接证据的页面（首页/直播页/搜索页/导航列表页）。

    与 shicurator._fact_page_kind 语义一致，但下沉到 sc_linkfetch 供查真假、
    梗图检索、链接审查等所有联网查询共用，避免各处重复实现。
    """
    u = str(url or "").strip()
    if not u:
        return "other"
    try:
        from urllib.parse import urlsplit
        sp = urlsplit(u if "://" in u else "http://" + u)
    except Exception:  # noqa: BLE001
        return "other"
    path = (sp.path or "/").strip().lower()
    q = (sp.query or "").lower()
    if re.search(r"(?:^|&)(?:q|wd|word|keyword|keywords|query|search|s|kw|qt|text)=", q) \
            or re.search(r"(?:^|/)(?:search|s|so)(?:/|\.(?:s?html?|php|aspx?)$|$)", path):
        return "search"
    stem = re.sub(r"\.(?:s?html?|php|aspx?)$", "", path).rstrip("/")
    leaf = stem.split("/")[-1] if stem else ""
    if leaf in ("live", "zhibo") or "/live/" in path or path.endswith("/live"):
        return "live"
    if not stem or leaf in _PAGE_INDEX_LEAVES:
        return "index"
    if leaf in _PAGE_LIST_LEAVES:
        return "list"
    if re.search(r"/(?:list|lists|channel|nav|sitemap|programs?|videos?|tags?|category|categories)(?:/|$)", path) \
            or re.search(r"/(?:tv|news)/$", path):
        return "list"
    # 百科词条首页/分类聚合页（baike 根、/item/ 之外的目录）也不能当正文证据
    if re.search(r"(?:baike|wiki|zhihu\.com/question|/tag/|/topic/)", u.lower()):
        return "list"
    return "article"


def norm_host(url: str) -> str:
    """规范化 host：小写、去端口、去 www.、IDN 转 punycode。失败返回空串。"""
    try:
        u = str(url or "").strip()
        if "://" not in u:
            u = "http://" + u
        host = (urlparse(u).hostname or "").lower().rstrip(".")
    except Exception:  # noqa: BLE001
        return ""
    if host.startswith("www."):
        host = host[4:]
    try:
        host = host.encode("utf-8").decode("ascii")
    except UnicodeDecodeError:
        # 非 ASCII（中文域名等）→ 逐段转 punycode
        parts = []
        for seg in host.split("."):
            try:
                parts.append(seg.encode("idna").decode("ascii"))
            except Exception:  # noqa: BLE001
                parts.append(seg)
        host = ".".join(parts)
    return host


def host_match(host: str, pool) -> bool:
    """后缀边界匹配：example.com 命中池子里的 example.com 和其子域，
    但 evil-example.com 不会命中 example.com。

    2026-12-20 性能：池子是 set/frozenset 时按标签逐段剥（a.b.example.com →
    b.example.com → example.com → com），O(标签数) 次集合查询，池子扩展到
    几百个域名也不影响速度；语义与逐个 endswith("." + x) 完全一致。
    """
    h = str(host or "").lower().strip(".")
    if not h:
        return False
    if isinstance(pool, (set, frozenset)):
        start = 0
        while True:
            if h[start:] in pool:
                return True
            j = h.find(".", start)
            if j < 0:
                return False
            start = j + 1
    for x in pool or ():
        x = str(x or "").lower().strip(".")
        if not x:
            continue
        if h == x or h.endswith("." + x):
            return True
    return False


def expand_short(url: str, timeout: float = 5.0) -> tuple:
    """展开短链：手动跟随 30x 重定向（最多 5 跳）。
    返回 (最终 url, 是否成功)；任何异常都算失败，返回原 url。"""
    u = str(url or "").strip()
    if "://" not in u:
        u = "http://" + u
    try:
        for _ in range(5):
            r = requests.get(u, timeout=timeout, headers={"User-Agent": UA},
                             allow_redirects=False, stream=True)
            try:
                if r.status_code in (301, 302, 303, 307, 308):
                    nxt = (r.headers.get("Location") or "").strip()
                    r.close()
                    if not nxt:
                        return u, True
                    if nxt.startswith("/"):
                        p = urlparse(u)
                        nxt = f"{p.scheme}://{p.netloc}{nxt}"
                    u = nxt
                    continue
                # 非重定向：这就是最终地址
                r.close()
                return u, True
            finally:
                try:
                    r.close()
                except Exception:  # noqa: BLE001
                    pass
        return u, True  # 5 跳还没到头，就当当前地址是终点
    except Exception:  # noqa: BLE001
        return url, False


def fetch(url: str, timeout: float = 8.0, html_max_chars: int = 4000,
          html_only: bool = True) -> dict:
    """抓一个网页回来给模型看。返回统一状态语义，永不抛异常：
        {"status": "ok|unreachable|region_limited|captcha_page|timeout",
         "reason": "简短原因", "content": "截断后的正文", "final_url": "最终地址"}
    content 只在 status == "ok" 且没被假成功检测拦下时才有正文。
    """
    u = str(url or "").strip()
    out = {"status": "unreachable", "reason": "", "content": "", "final_url": u}
    if "://" not in u:
        u = "http://" + u
    try:
        r = requests.get(u, timeout=timeout, headers={"User-Agent": UA},
                         allow_redirects=True, stream=True)
    except requests.exceptions.Timeout:
        return {**out, "status": "timeout", "reason": "抓取超时"}
    except Exception as exc:  # noqa: BLE001
        reason = str(exc)[:120] or type(exc).__name__
        low = reason.lower()
        if "ssl" in low or "certificate" in low:
            return {**out, "reason": f"TLS 异常：{reason}"}
        return {**out, "reason": f"连接失败：{reason}"}
    try:
        out["final_url"] = str(r.url or u)
        ctype = str(r.headers.get("Content-Type") or "").lower()
        if html_only and not any(x in ctype for x in ("html", "text/plain", "text/xml", "json")):
            return {**out, "status": "unreachable",
                    "reason": f"内容类型不支持（{ctype.split(';')[0] or '未知'}），只抓网页文本"}
        if r.status_code == 451:
            return {**out, "status": "region_limited", "reason": "HTTP 451（地区/法律限制）"}
        if r.status_code in (403, 412) and ("cdn-cgi" in str(r.url) or "challenge" in ctype):
            return {**out, "status": "captcha_page", "reason": f"HTTP {r.status_code}（人机验证页）"}
        if r.status_code in (401, 403):
            return {**out, "status": "unreachable", "reason": f"HTTP {r.status_code}（拒绝访问）"}
        if r.status_code >= 400:
            return {**out, "status": "unreachable", "reason": f"HTTP {r.status_code}"}
        raw = b""
        for chunk in r.iter_content(chunk_size=65536):
            raw += chunk
            if len(raw) >= MAX_BYTES:
                break
        try:
            text = raw.decode(r.encoding or "utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            text = raw.decode("utf-8", errors="replace")
        text = _strip_html(text)
        low = text.lower()
        if any(m.lower() in low for m in _CAPTCHA_MARKS) and len(text) < 1200:
            return {**out, "status": "captcha_page", "reason": "页面是人机验证/验证码"}
        if any(m in text for m in _REGION_MARKS) and len(text) < 1200:
            return {**out, "status": "region_limited", "reason": "页面提示地区受限"}
        if len(text.strip()) < 60:
            return {**out, "status": "captcha_page", "reason": "正文极短（疑似脚本页/验证页）"}
        return {**out, "status": "ok", "reason": "抓取成功",
                "content": text.strip()[:max(200, int(html_max_chars))]}
    except Exception as exc:  # noqa: BLE001
        return {**out, "reason": f"读取失败：{type(exc).__name__}"}
    finally:
        try:
            r.close()
        except Exception:  # noqa: BLE001
            pass


def _strip_html(html: str) -> str:
    """粗剥 HTML：去 script/style、去标签、压空白。够模型读就行，不求完美。"""
    s = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", str(html or ""))
    s = re.sub(r"(?s)<!--.*?-->", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"&nbsp;?", " ", s)
    s = re.sub(r"&amp;", "&", s)
    s = re.sub(r"&lt;", "<", s)
    s = re.sub(r"&gt;", ">", s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


# ---------------------------------------------------------------- 查真假·搜索
# 2026-12-20 第 1 条：不再只认博查一家。可配置「搜索 API 列表」，程序按地址
# 域名自动识别常见 web-search 服务（博查 / Tavily / Serper / Brave / Bing /
# 自建 SearXNG），统一成 [{"title","snippet","url"}]；全部失败或没配时退回
# 免费搜索链（cn_bing → so360 → baidu）。
# 搜索是**程序直接调用接口**，不是模型调工具（抓取/调用都在程序侧做），
# AI 提示词不需要任何改动——搜到的标题摘要只作为证据交给模型交叉比对。
_DEFAULT_WS = {
    "bocha": "https://api.bochaai.com/v1/web-search",
    "tavily": "https://api.tavily.com/search",
    "serper": "https://google.serper.dev/search",
    "brave": "https://api.search.brave.com/res/v1/web/search",
    "bing": "https://api.bing.microsoft.com/v7.0/search",
}
_WS_ALIASES = {
    "bocha": "bocha", "博查": "bocha",
    "tavily": "tavily",
    "serper": "serper", "serper.dev": "serper",
    "brave": "brave",
    "bing": "bing", "bingapi": "bing",
    "searx": "searxng", "searxng": "searxng",
}
_WS_NAMES = {"bocha": "博查", "tavily": "Tavily", "serper": "Serper",
             "brave": "Brave", "bing": "Bing", "searxng": "SearXNG"}


def _ws_kind(url: str, hint: str = "") -> str:
    """按主机名（或显式类型提示）认搜索服务；未知主机按 SearXNG 兼容接口试。"""
    h = norm_host(url)
    if "bochaai" in h:
        return "bocha"
    if "tavily" in h:
        return "tavily"
    if "serper" in h:
        return "serper"
    if "search.brave.com" in h or h == "brave.com" or h.endswith(".brave.com"):
        return "brave"
    if "bing.microsoft.com" in h or h.endswith("bing.com"):
        return "bing"
    if hint in _WS_ALIASES:
        return _WS_ALIASES[hint]
    return "searxng"


def _ws_url(kind: str, url: str) -> str:
    """把用户粘进来的地址补成完整端点：只填域名/前缀时补上各家默认路径，
    已经写全（带 /search、/web-search 等）就原样保留。"""
    u = str(url or "").strip().rstrip("/")
    try:
        path = urlparse(u).path.strip("/")
    except Exception:  # noqa: BLE001
        path = ""
    if kind == "bocha":
        if "web-search" not in path:
            if not path:
                u += "/v1/web-search"
            elif path.endswith("/v1") or path == "v1":
                u += "/web-search"
            else:
                u += "/web-search"
        return u
    if kind in _DEFAULT_WS and not path:
        return _DEFAULT_WS[kind]
    if kind == "searxng" and not path.endswith("search"):
        return u + "/search"
    if kind in ("tavily", "serper") and not path.endswith("search"):
        return u + "/search"
    return u


def parse_search_apis(items) -> list:
    """解析搜索 API 列表：一行一个，支持 `地址 | key`、`名称 | 地址 | key`
    （也认 `地址 key` 空格写法、`博查 | 地址 | key` 显式类型）。
    key 可留空（自建 SearXNG 不需要）；顺序就是尝试优先级。"""
    out = []
    for raw in (items or []):
        s = str(raw or "").strip()
        if not s or s.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[|｜]", s)]
        if len(parts) == 1:
            seg = [x for x in re.split(r"\s+", s) if x]
            if len(seg) >= 2 and re.match(r"^https?://", seg[0]):
                parts = seg
        url_i = next((i for i, p in enumerate(parts) if re.match(r"^https?://", p)), -1)
        if url_i < 0:
            continue
        first = parts[0] if url_i > 0 else ""
        hint = first.lower() if first.lower() in _WS_ALIASES else ""
        url = parts[url_i]
        rest = parts[url_i + 1:]
        key = rest[0] if rest else ""
        kind = _ws_kind(url, hint)
        name = "" if hint else first
        url = _ws_url(kind, url)
        if not name:
            name = _WS_NAMES.get(kind, kind)
        out.append({"name": name, "provider": kind, "url": url, "key": key})
    return out


def _ws_call(api: dict, q: str, timeout: float, n: int) -> list:
    """按服务类型发一次请求并归一化成 [{"title","snippet","url"}]。失败返回 []。"""
    kind, key, url = api.get("provider") or "", str(api.get("key") or ""), api.get("url") or ""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if kind == "bocha":
        if key:
            headers["Authorization"] = f"Bearer {key}"
        r = requests.post(url, json={"query": q, "summary": True, "count": max(1, min(50, n))},
                          headers=headers, timeout=timeout)
        if r.status_code != 200:
            return []
        rows = (((r.json() or {}).get("data") or {}).get("webPages") or {}).get("value") or []
        items = [{"title": w.get("name"), "snippet": w.get("summary") or w.get("snippet"),
                  "url": w.get("url")} for w in rows if isinstance(w, dict)]
    elif kind == "tavily":
        body = {"query": q, "max_results": max(1, min(20, n)), "search_depth": "basic"}
        if key:
            body["api_key"] = key          # 兼容旧版（body 里的 api_key）
            headers["Authorization"] = f"Bearer {key}"   # 新版 header
        r = requests.post(url, json=body, headers=headers, timeout=timeout)
        if r.status_code != 200:
            return []
        rows = (r.json() or {}).get("results") or []
        items = [{"title": w.get("title"), "snippet": w.get("content"),
                  "url": w.get("url")} for w in rows if isinstance(w, dict)]
    elif kind == "serper":
        headers["X-API-KEY"] = key
        r = requests.post(url, json={"q": q, "num": max(1, min(20, n))},
                          headers=headers, timeout=timeout)
        if r.status_code != 200:
            return []
        data = r.json() or {}
        rows = data.get("organic") or data.get("news") or []
        items = [{"title": w.get("title"), "snippet": w.get("snippet"),
                  "url": w.get("link") or w.get("url")} for w in rows if isinstance(w, dict)]
    elif kind == "brave":
        headers["X-Subscription-Token"] = key
        r = requests.get(url, params={"q": q, "count": max(1, min(20, n))},
                         headers=headers, timeout=timeout)
        if r.status_code != 200:
            return []
        rows = ((r.json() or {}).get("web") or {}).get("results") or []
        items = [{"title": w.get("title"), "snippet": w.get("description"),
                  "url": w.get("url")} for w in rows if isinstance(w, dict)]
    elif kind == "bing":
        headers["Ocp-Apim-Subscription-Key"] = key
        r = requests.get(url, params={"q": q, "count": max(1, min(50, n))},
                         headers=headers, timeout=timeout)
        if r.status_code != 200:
            return []
        rows = ((r.json() or {}).get("webPages") or {}).get("value") or []
        items = [{"title": w.get("name"), "snippet": w.get("snippet"),
                  "url": w.get("url")} for w in rows if isinstance(w, dict)]
    else:                                   # searxng / 其他兼容 JSON 搜索
        if key:
            headers["Authorization"] = f"Bearer {key}"
        r = requests.get(url, params={"q": q, "format": "json"}, headers=headers, timeout=timeout)
        if r.status_code != 200:
            return []
        rows = (r.json() or {}).get("results") or []
        items = [{"title": w.get("title"), "snippet": w.get("content") or w.get("snippet"),
                  "url": w.get("url")} for w in rows if isinstance(w, dict)]
    out = []
    for it in items:
        t = str(it.get("title") or "").strip()
        sn = str(it.get("snippet") or "").strip()
        u = str(it.get("url") or "").strip()
        if not t and not sn:
            continue
        out.append({"title": t[:120], "snippet": sn[:300], "url": u})
        if len(out) >= n:
            break
    return out


def _filter_garbage(res: list, max_results: int) -> list:
    """搜索结果预过滤（2026-12-26 底层通用）：丢弃首页/导航页/搜索页/列表页/百科聚合页，
    只留正文页（article）和无法判别的 other，避免把 gov.cn 首页、baike 词条首页、
    装修站百科这类「说明不了任何事实」的链接当证据，也不浪费下游抓取与判定。

    只过滤、不重排：保留搜索引擎原有的相关度顺序。
    """
    out = []
    for it in (res or []):
        u = str(it.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        if page_kind(u) in ("index", "search", "live", "list"):
            continue
        out.append(it)
        if len(out) >= max_results:
            break
    return out


def search_web(query: str, timeout: float = 5.0,
               chain=("cn_bing", "so360", "baidu"), max_results: int = 5,
               bocha_key: str = "", apis=None) -> list:
    """搜证据：先按顺序试配置的搜索 API（apis / bocha_key），全失败或没配时
    走免费搜索链（cn_bing → so360 → baidu，0 元），谁先出结果用谁；
    全部失败返回 []（调用方按「未完成」处理）。
    返回 [{"title","snippet","url","via","via_name","mode"}, ...] 最多 max_results 条。

    2026-12-23 第 5 条：每条结果自带来源类型——
      via="api"  mode="API 搜索"  via_name=博查/Tavily/...
      via="free" mode="免费搜索"  via_name=Bing/360搜索/百度
    审核群、面板、日志、候选队列、引用回复统一用这对字段说明「证据怎么来的」。"""
    q = str(query or "").strip()
    if not q:
        return []
    cand = []
    for a in (apis or []):
        if isinstance(a, dict):
            if a.get("url"):
                cand.append(a)
        else:
            cand.extend(parse_search_apis([a]))
    if bocha_key:
        cand.insert(0, {"name": "博查", "provider": "bocha",
                        "url": _DEFAULT_WS["bocha"], "key": str(bocha_key)})
    for api in cand:
        try:
            res = _ws_call(api, q, timeout, max_results)
            if res:
                _vname = str(api.get("name") or _WS_NAMES.get(api.get("provider"), "搜索 API"))
                for _it in res:
                    _it["via"] = "api"
                    _it["via_name"] = _vname
                    _it["mode"] = "API 搜索"
                return _filter_garbage(res, max_results)
        except Exception:  # noqa: BLE001
            continue
    _FREE_NAMES = {"cn_bing": "Bing 免费搜索", "so360": "360 搜索", "baidu": "百度搜索"}
    for name in chain or ():
        try:
            if name == "cn_bing":
                res = _search_bing(q, timeout, max_results)
            elif name == "so360":
                res = _search_360(q, timeout, max_results)
            elif name == "baidu":
                res = _search_baidu(q, timeout, max_results)
            else:
                res = []
            if res:
                for _it in res:
                    _it["via"] = "free"
                    _it["via_name"] = _FREE_NAMES.get(name, name)
                    _it["mode"] = "免费搜索"
                return _filter_garbage(res, max_results)
        except Exception:  # noqa: BLE001
            continue
    return []


def _get_html(url: str, timeout: float) -> str:
    r = requests.get(url, timeout=timeout, headers={"User-Agent": UA}, stream=True)
    try:
        raw = b""
        for chunk in r.iter_content(chunk_size=65536):
            raw += chunk
            if len(raw) >= MAX_BYTES:
                break
        try:
            return raw.decode(r.encoding or "utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return raw.decode("utf-8", errors="replace")
    finally:
        try:
            r.close()
        except Exception:  # noqa: BLE001
            pass


def _search_bing(q: str, timeout: float, n: int) -> list:
    html = _get_html(f"https://cn.bing.com/search?q={requests.utils.quote(q)}&setlang=zh-hans", timeout)
    out = []
    for m in re.finditer(r'<li class="b_algo[^"]*".*?<h2><a[^>]*href="([^"]+)"[^>]*>(.*?)</a></h2>(.*?)</li>',
                         html, re.S):
        url, title, rest = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)), m.group(3)
        snip = ""
        sm = re.search(r"<p[^>]*>(.*?)</p>", rest, re.S)
        if sm:
            snip = re.sub(r"<[^>]+>", "", sm.group(1))
        out.append({"title": title.strip()[:120], "snippet": snip.strip()[:300], "url": url})
        if len(out) >= n:
            break
    return out


def _search_360(q: str, timeout: float, n: int) -> list:
    html = _get_html(f"https://www.so.com/s?q={requests.utils.quote(q)}", timeout)
    out = []
    for m in re.finditer(r'<h3[^>]*class="res-title[^"]*"[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
                         html, re.S):
        url, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        out.append({"title": title[:120], "snippet": "", "url": url})
        if len(out) >= n:
            break
    # 补摘要（拿得到就填）
    for i, m in enumerate(re.finditer(r'<p class="res-desc[^"]*"[^>]*>(.*?)</p>', html, re.S)):
        if i < len(out):
            out[i]["snippet"] = re.sub(r"<[^>]+>", "", m.group(1)).strip()[:300]
    return out


def _search_baidu(q: str, timeout: float, n: int) -> list:
    html = _get_html(f"https://www.baidu.com/s?wd={requests.utils.quote(q)}&rn={max(n, 5)}", timeout)
    out = []
    for m in re.finditer(r'<h3[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
        url, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if not title:
            continue
        out.append({"title": title[:120], "snippet": "", "url": url})
        if len(out) >= n:
            break
    return out
