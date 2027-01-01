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
import time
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


_META_CHARSET_RX = re.compile(
    r"""charset\s*=\s*["']?\s*([a-zA-Z0-9_\-]+)""", re.I)
_ENC_ALIAS = {
    "gb2312": "gbk", "gbk": "gbk", "gb18030": "gb18030",
    "big5": "big5", "big5-hkscs": "big5", "utf-8": "utf-8", "utf8": "utf-8",
}
# requests 没在 HTTP 头里看到 charset 时会自作主张填 latin-1/iso-8859-1，
# 用它解码中文页面必乱码——这些「伪声明」不作为候选。
_ENC_FAKE_HEADERS = {"latin-1", "iso-8859-1", "ascii", "windows-1252"}


def _norm_encoding(cs: str) -> str:
    cs = str(cs or "").strip().strip("\"'").lower()
    return _ENC_ALIAS.get(cs, cs)


def _decode_html_bytes(raw: bytes, header_charset: str = "") -> tuple:
    """网页字节流 → (文本, 实际用的编码)。

    2027-01-01：requests 的 r.encoding 只看 HTTP Content-Type 头，头里没写
    charset 时默认 latin-1，GBK/GB2312 页面（财富中文网等）整篇变乱码
    （read_full=true 但内容全是 � 的旧案）。这里按
    「HTTP 头 charset → HTML meta charset → utf-8/gbk/gb18030/big5 逐个
    严格解码」择优；全失败再按 U+FFFD 替换字符最少的那档宽松解码。
    """
    cands = []
    hc = _norm_encoding(header_charset)
    if hc and hc not in _ENC_FAKE_HEADERS and hc not in cands:
        cands.append(hc)
    try:
        head = raw[:4096].decode("ascii", errors="ignore")
    except Exception:
        head = ""
    m = _META_CHARSET_RX.search(head)
    if m:
        mc = _norm_encoding(m.group(1))
        if mc and mc not in _ENC_FAKE_HEADERS and mc not in cands:
            cands.append(mc)
    for c in ("utf-8", "gbk", "gb18030", "big5"):
        if c not in cands:
            cands.append(c)
    for c in cands:
        try:
            return raw.decode(c), c
        except (UnicodeDecodeError, LookupError):
            continue
    best, best_bad, best_name = "", None, ""
    for c in cands:
        try:
            t = raw.decode(c, errors="replace")
        except Exception:
            continue
        bad = t.count("\ufffd")
        if best_bad is None or bad < best_bad:
            best, best_bad, best_name = t, bad, c
    if best:
        return best, f"{best_name}（宽松）"
    return raw.decode("utf-8", errors="replace"), "utf-8（宽松）"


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
            # 2027-01-01：不再直接信 r.encoding（HTTP 头没写 charset 时 requests 默认
            # latin-1，GBK 页面整篇乱码）。按头 → meta → 常见编码逐个严格解码择优。
            _hc = ""
            try:
                _hm0 = re.search(r"charset\s*=\s*([\w\-]+)", ctype, re.I)
                _hc = _hm0.group(1) if _hm0 else ""
            except Exception:
                _hc = ""
            text, _used_cs = _decode_html_bytes(raw, _hc)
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

# 2026-12-27：内置搜索服务列表（16 家，按优先级），与前端配置页下拉共用同一份元数据。
# authType：bearer / x-api-key / x-subscription-token / zhihu / none / auto
SEARCH_SERVICES = [
    {"id": "keenable", "name": "Keenable", "defaultUrl": "https://api.keenable.ai/v1/search",
     "authType": "x-api-key", "requireKey": False,
     "desc": "免费主力，10 万次/月/号；支持 X-API-Key 或 Bearer，无 Key 可切换 /v1/search/public + X-Keenable-Title，IP 限流。"},
    {"id": "tavily", "name": "Tavily", "defaultUrl": "https://api.tavily.com/search",
     "authType": "bearer", "requireKey": True,
     "desc": "AI 友好搜索后端，1000 次/月免费；国内直连较稳，Authorization: Bearer tvly-xxx。"},
    {"id": "zhihu_open", "name": "知乎开放平台", "defaultUrl": "https://developer.zhihu.com/api/v1/content/zhihu_search",
     "authType": "zhihu", "requireKey": True,
     "desc": "全网/知乎搜索各 5000 次/天；适合经验讨论内容，额外需要 X-Request-Timestamp 时间戳头。"},
    {"id": "qianfan_ai_search", "name": "百度千帆 AI 搜索", "defaultUrl": "https://qianfan.baidubce.com/v2/ai_search/chat/completions",
     "authType": "bearer", "requireKey": True,
     "desc": "智能搜索生成每日 100 次免费；官方稳定，中文补源。"},
    {"id": "exa", "name": "Exa", "defaultUrl": "https://api.exa.ai/search",
     "authType": "bearer", "requireKey": True,
     "desc": "每月 $10 额度，偏抓取精检、读全文，适合核验细节；同时支持 x-api-key。"},
    {"id": "linkup", "name": "Linkup", "defaultUrl": "https://api.linkup.so/v1/search",
     "authType": "bearer", "requireKey": True,
     "desc": "每月自动补满 $20≈4000 次，续杯型免费层，Bearer 鉴权。"},
    {"id": "anysearch", "name": "AnySearch", "defaultUrl": "https://api.anysearch.com/v1/search",
     "authType": "bearer", "requireKey": False,
     "desc": "1000 次/天/号，英文强；支持 Bearer Key，也支持匿名无 Key 调用。"},
    {"id": "brave", "name": "Brave Search API", "defaultUrl": "https://api.search.brave.com/res/v1/web/search",
     "authType": "x-subscription-token", "requireKey": True,
     "desc": "每月 $5≈1000 次，独立索引，英文补充；X-Subscription-Token 鉴权，需绑卡。"},
    {"id": "you", "name": "You.com", "defaultUrl": "https://ydc-index.io/v1/search",
     "authType": "x-api-key", "requireKey": True,
     "desc": "无 Key MCP 免费档 100 次/天；X-API-Key 鉴权。"},
    {"id": "volc_doubao_search", "name": "火山豆包搜索", "defaultUrl": "https://open.feedcoopapi.com/search_api/web_search",
     "authType": "bearer", "requireKey": True,
     "desc": "500 次/月，适合图搜/网页检索；Bearer 鉴权。"},
    {"id": "open_websearch", "name": "open-websearch", "defaultUrl": "",
     "authType": "none", "requireKey": False,
     "desc": "自建本地搜索服务，示例参考 http://localhost:3000，地址由用户自行填写，无内置鉴权。"},
    {"id": "serper", "name": "Serper", "defaultUrl": "https://google.serper.dev/search",
     "authType": "x-api-key", "requireKey": True,
     "desc": "注册送 2500 次一次性额度，应急备选；X-API-Key。"},
    {"id": "serpex", "name": "Serpex", "defaultUrl": "https://api.serpex.dev/api/search",
     "authType": "bearer", "requireKey": True,
     "desc": "200 credits 一次性额度，小量备用；Bearer 鉴权。"},
    {"id": "parallel", "name": "Parallel", "defaultUrl": "",
     "authType": "auto", "requireKey": True,
     "desc": "无公开固定搜索端点，地址与鉴权方式以 Parallel 控制台开通信息为准，用户自行填写。"},
    {"id": "tencent_wsa", "name": "元宝搜索（腾讯云 WSA）", "defaultUrl": "",
     "authType": "auto", "requireKey": True,
     "desc": "无公开独立搜索端点，以腾讯云控制台给到的接口与鉴权规则为准，用户自行填写。"},
    {"id": "deepseek", "name": "DeepSeek", "defaultUrl": "",
     "authType": "none", "requireKey": False,
     "desc": "无独立公开 Search/Fetch API；联网为模型内置工具，走模型调用计费，不需要单独填搜索地址。"},
]

_SEARCH_BY_ID = {x["id"]: x for x in SEARCH_SERVICES}
_HOST_AUTH = [
    ("api.keenable.ai", "keenable", "x-api-key"),
    ("api.tavily.com", "tavily", "bearer"),
    ("developer.zhihu.com", "zhihu_open", "zhihu"),
    ("qianfan.baidubce.com", "qianfan_ai_search", "bearer"),
    ("api.exa.ai", "exa", "bearer"),
    ("api.linkup.so", "linkup", "bearer"),
    ("api.anysearch.com", "anysearch", "bearer"),
    ("api.search.brave.com", "brave", "x-subscription-token"),
    ("ydc-index.io", "you", "x-api-key"),
    ("open.feedcoopapi.com", "volc_doubao_search", "bearer"),
    ("google.serper.dev", "serper", "x-api-key"),
    ("api.serpex.dev", "serpex", "bearer"),
    ("api.bochaai.com", "bocha", "bearer"),
    ("api.bing.microsoft.com", "bing", "bearer"),
]


def detect_search_service(url: str, name: str = "", hint: str = "") -> tuple:
    """按域名识别搜索服务（返回 (provider, authType)）；识别不到 → 自定义/auto。"""
    h = norm_host(url)
    for host, pid, auth in _HOST_AUTH:
        if h == host or h.endswith("." + host) or host in h:
            return pid, auth
    low = str(hint or name or "").strip().lower()
    if low:
        for svc in SEARCH_SERVICES:
            if low == svc["id"] or low == svc["name"].lower():
                return svc["id"], svc["authType"]
    if "bocha" in h or "博查" in str(name or ""):
        return "bocha", "bearer"
    if "searxng" in low or "searx" in low:
        return "searxng", "none"
    return "generic", "auto"


def _ws_kind(url: str, hint: str = "") -> str:
    return detect_search_service(url, hint=hint)[0]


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
            u += "/v1/web-search" if not path else ("/web-search" if path.endswith("/v1") or path == "v1" else "/web-search")
        return u
    if kind in _DEFAULT_WS and not path:
        return _DEFAULT_WS[kind]
    if kind == "searxng" and not path.endswith("search"):
        return u + "/search"
    if kind in ("tavily", "serper") and not path.endswith("search"):
        return u + "/search"
    return u


def parse_search_apis(items) -> list:
    """解析搜索 API 列表：一行一个，支持：
      `名称 | 地址 | Key`、`地址 | Key`、`地址`、`名称 | 地址 | Key | 鉴权方式`
    也认 `地址 key` 空格写法、`名称 | 地址 | Key` 里的名称是内置 id/显示名。
    key 可留空（Keenable/AnySearch 匿名、自建等）；顺序就是尝试优先级。"""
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
        url = parts[url_i]
        rest = parts[url_i + 1:]
        key = rest[0] if rest else ""
        auth = rest[1] if len(rest) > 1 and rest[1].strip().lower() in (
            "bearer", "x-api-key", "x-subscription-token", "zhihu", "none", "auto") else ""
        hint = first.lower() if first.lower() in _WS_ALIASES else ""
        kind, det_auth = detect_search_service(url, name=first, hint=first)
        url = _ws_url(kind, url)
        name = first if (first and not hint) else _WS_NAMES.get(kind, kind)
        out.append({"name": name or kind, "provider": kind,
                    "auth": auth or det_auth or "auto", "url": url, "key": key})
    return out


def _auth_headers(auth: str, key: str) -> dict:
    if not key:
        return {}
    auth = str(auth or "auto").lower()
    if auth == "x-api-key":
        return {"X-API-Key": key}
    if auth == "x-subscription-token":
        return {"X-Subscription-Token": key}
    if auth == "zhihu":
        return {"Authorization": f"Bearer {key}", "X-Request-Timestamp": str(int(time.time()))}
    if auth == "none":
        return {}
    return {"Authorization": f"Bearer {key}"}


def _extract_results(data, n: int) -> list:
    """从各家五花八门的 JSON 里尽力抽出 {title,url,snippet}。"""
    out: list = []
    seen: set = set()

    def add(title, url, snippet):
        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")) or u in seen:
            return
        t = str(title or "").strip()
        sn = str(snippet or "").strip()
        if not t and not sn:
            return
        seen.add(u)
        out.append({"title": t[:120], "snippet": sn[:300], "url": u})

    def walk(x, depth=0):
        if len(out) >= n or depth > 7:
            return
        if isinstance(x, list):
            for it in x:
                walk(it, depth + 1)
            return
        if not isinstance(x, dict):
            return
        # 单条结果对象
        u = x.get("url") or x.get("link") or x.get("href") or x.get("source_url") or x.get("web_url")
        if isinstance(u, str) and u.startswith(("http://", "https://")):
            t = x.get("title") or x.get("name") or x.get("site_name") or ""
            sn = x.get("snippet") or x.get("content") or x.get("summary") or x.get("description") or x.get("text") or ""
            if isinstance(sn, list):
                sn = " ".join(str(v) for v in sn if isinstance(v, (str, int, float)))
            if isinstance(sn, dict):
                sn = sn.get("text") or sn.get("snippet") or ""
            # 嵌套的高亮/全文
            if not sn and isinstance(x.get("highlights"), list):
                sn = " ".join(str(v) for v in x["highlights"])
            add(t, u, sn)
            # 同对象里仍可能有子结果
        for k, v in x.items():
            if isinstance(v, (dict, list)) and k not in ("usage", "meta"):
                walk(v, depth + 1)

    walk(data)
    return out[:n]


def _err_text(data, text: str = "") -> str:
    """把各家错误响应里可读的说明抠出来（error + message 都带上，方便用户看懂、也方便自动纠错）。"""
    parts: list = []
    if isinstance(data, dict):
        for k in ("error", "message", "msg", "detail", "error_msg", "error_description"):
            v = data.get(k)
            if isinstance(v, dict):
                v = v.get("message") or v.get("msg") or v.get("code") or ""
            s = str(v or "").strip()
            if s and s not in parts:
                parts.append(s)
    if parts:
        return "；".join(parts)[:240]
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t[:200] if t and not t.lstrip().startswith("<") else ""


def _adapt_body(body, err_text: str):
    """400 报「不认识某个参数」时，按报错原文自动改名/删字段后重试（通用兜底）。

    例：Keenable 返回 `Unknown parameter(s): limit. Did you mean max_results?`，
    就把请求体里的 limit 改名成 max_results 再发一次——以后任何一家 API 改了字段名/换了参数名，
    不用改代码也不会直接废掉。
    """
    if not isinstance(body, dict) or not err_text:
        return None
    m = re.search(r"(?:unknown|unsupported|unexpected|unrecognized)\s+"
                  r"(?:parameter|param|field|key)(?:\(s\)|s)?\s*[:：]?\s*([A-Za-z0-9_,\s]+)",
                  err_text, re.I)
    if not m:
        return None
    chunk = re.split(r"\.|。|;|；|\n|did you mean|supported", m.group(1), flags=re.I)[0]
    bad = []
    for w in chunk.split(","):
        w = w.strip().strip("'\"").split()
        if w and w[0] in body and w[0] not in bad:
            bad.append(w[0])
    if not bad:
        return None
    sm = re.search(r"did you mean\s+['\"]?([A-Za-z0-9_]+)", err_text, re.I)
    new = dict(body)
    if len(bad) == 1 and sm and sm.group(1) not in new:
        new[sm.group(1)] = new.pop(bad[0])
    else:
        for b in bad:
            new.pop(b, None)
    return new if new != body else None


def _ws_plan(api: dict, q: str, n: int) -> list:
    """构造搜索请求的候选计划：[(方法, 地址, 请求头, 请求参数, 解析函数)]。

    **正式搜索（_ws_call）和面板「测试」按钮（probe_search_api）共用这一份计划**，
    不再各写一套分支（2026-12-27：之前两边各写各的，Keenable 改了一处漏一处）。
    第一个候选是最贴合该服务的规范请求；对未知/自定义服务再追加几种通用形状兜底。
    """
    kind = str(api.get("provider") or "").lower()
    key = str(api.get("key") or "")
    url = _ws_url(kind, str(api.get("url") or ""))
    if not url:
        return []
    auth = str(api.get("auth") or "auto")
    headers = {"User-Agent": UA, "Accept": "application/json"}
    headers.update(_auth_headers(auth, key))

    def g(data, nn):
        return _extract_results(data, nn)

    if kind == "deepseek":
        return []          # 模型内置联网，不是独立搜索 API
    if kind == "brave":
        headers.setdefault("X-Subscription-Token", key)
        return [("GET", url, headers, {"params": {"q": q, "count": n}},
                 lambda d, nn: [{"title": str(w.get("title") or "")[:120],
                                 "snippet": str(w.get("description") or "")[:300],
                                 "url": str(w.get("url") or "")}
                                for w in ((d.get("web") or {}).get("results") or [])
                                if isinstance(w, dict)][:nn])]
    if kind == "bing":
        headers.setdefault("Ocp-Apim-Subscription-Key", key)
        return [("GET", url, headers, {"params": {"q": q, "count": n}},
                 lambda d, nn: [{"title": str(w.get("name") or "")[:120],
                                 "snippet": str(w.get("snippet") or "")[:300],
                                 "url": str(w.get("url") or "")}
                                for w in ((d.get("webPages") or {}).get("value") or [])
                                if isinstance(w, dict)][:nn])]
    if kind == "you":
        return [("GET", url, headers, {"params": {"query": q, "count": n}},
                 lambda d, nn: _extract_results((d.get("results") or {}).get("web")
                                                or d.get("results") or [], nn))]
    if kind == "keenable":
        if not key:
            # 无 Key 走公共端点（必须带 X-Keenable-Title），注意别把已经带 /public 的地址再拼一次
            if "/search/public" not in url:
                url = url.replace("/v1/search", "/v1/search/public")
            headers["X-Keenable-Title"] = "ShiCurator"
        # Keenable 只认 max_results（传 limit 会 400 Unknown parameter(s)）
        return [("POST", url, headers, {"json": {"query": q, "max_results": n}}, g)]
    if kind == "zhihu_open":
        headers.setdefault("X-Request-Timestamp", str(int(time.time())))
        return [("POST", url, headers, {"json": {"query": q, "count": n}}, g)]
    if kind == "qianfan_ai_search":
        body = {"model": "ernie-4.0-turbo-8k",
                "messages": [{"role": "user", "content": q}], "stream": False}

        def _ext_qf(d, nn):
            out = _extract_results(d, nn)
            if out:
                return out
            try:
                txt = str((((d.get("choices") or [{}])[0].get("message") or {}).get("content")) or "")
            except Exception:  # noqa: BLE001
                txt = ""
            return [{"title": "百度千帆 AI 搜索", "snippet": txt[:300], "url": ""}] if txt else []

        return [("POST", url, headers, {"json": body}, _ext_qf)]
    if kind == "tavily":
        body = {"query": q, "max_results": n, "search_depth": "basic"}
        if key:
            body["api_key"] = key
        return [("POST", url, headers, {"json": body},
                 lambda d, nn: [{"title": str(w.get("title") or "")[:120],
                                 "snippet": str(w.get("content") or "")[:300],
                                 "url": str(w.get("url") or "")}
                                for w in (d.get("results") or []) if isinstance(w, dict)][:nn])]
    if kind == "serper":
        headers.setdefault("X-API-KEY", key)
        return [("POST", url, headers, {"json": {"q": q, "num": n}},
                 lambda d, nn: [{"title": str(w.get("title") or "")[:120],
                                 "snippet": str(w.get("snippet") or "")[:300],
                                 "url": str(w.get("link") or w.get("url") or "")}
                                for w in ((d.get("organic") or d.get("news") or []))
                                if isinstance(w, dict)][:nn])]
    # ---- 未知/自定义服务：按常见字段形状逐个试（遇到 400 参数错误先按报错纠正，再换下一种形状） ----
    plan = [("POST", url, headers, {"json": body}, g) for body in (
        {"query": q, "max_results": n},
        {"query": q, "limit": n},
        {"query": q, "count": n},
        {"q": q, "num": n},
        {"query": q},
    )]
    plan.append(("GET", url, headers,
                 {"params": {"q": q, "query": q, "format": "json", "limit": n}}, g))
    return plan


def _ws_run(api: dict, q: str, n: int, timeout: float) -> dict:
    """统一执行搜索请求（正式搜索与连通性测试同一条路径）。

    返回 {ok, status, ms, rows, error, url, tries}。规则：
      - 2xx：解析结果返回（哪怕 0 条，连通性测试也算通，方便用户分「接口通但搜不到」和「接口不通」）；
      - 400/405/415/422 且请求体被报「不认识某参数」：先自动改名/删字段重试一次，再换下一候选；
      - 401/403/429：鉴权/限流问题，换请求形状也没用，直接停下；
      - 超时/连不上：直接停下并带回原因。
    """
    out = {"ok": False, "status": 0, "ms": 0, "rows": [], "error": "", "url": "", "tries": 0}
    t0 = time.time()
    kind = str(api.get("provider") or "").lower()
    url = _ws_url(kind, str(api.get("url") or ""))
    if not url:
        out["error"] = "接口地址为空"
        return out
    if kind == "deepseek":
        out["error"] = "DeepSeek 走模型内置联网，没有独立搜索 API 可调"
        return out
    n = max(1, min(50, int(n or 5)))
    q = str(q or "").strip()
    out["url"] = url
    last_status, last_err, last_url = 0, "", url

    def _j(r):
        try:
            return r.json() or {}
        except Exception:  # noqa: BLE001
            return {}

    try:
        for method, u, headers, kw, extract in _ws_plan(api, q, n):
            kw = dict(kw)
            body = kw.get("json")
            for adapt in range(2):
                out["tries"] += 1
                try:
                    r = requests.request(method, u, headers=headers, timeout=timeout, **kw)
                except requests.Timeout:
                    raise
                except requests.ConnectionError:
                    raise
                status = int(getattr(r, "status_code", 0) or 0)
                data = _j(r)
                last_status, last_url = status, u
                if 200 <= status < 300:
                    try:
                        rows = extract(data, n) or []
                    except Exception:  # noqa: BLE001
                        rows = []
                    if not rows:
                        try:
                            rows = _extract_results(data, n) or []
                        except Exception:  # noqa: BLE001
                            rows = []
                    out.update(ok=True, status=status, rows=rows[:n], error="")
                    out["url"] = u
                    return out
                last_err = _err_text(data, str(getattr(r, "text", "") or "")) or f"HTTP {status}"
                if status in (400, 405, 415, 422) and isinstance(body, dict) and adapt == 0:
                    fixed = _adapt_body(body, last_err)
                    if fixed is not None and fixed != body:
                        kw = dict(kw)
                        kw["json"] = fixed
                        body = fixed
                        continue
                break
            if status in (401, 403, 429):
                break
        # 全部候选都没有成功
        if last_status and 200 <= last_status < 300:
            out.update(ok=True, status=last_status, url=last_url, error="")
        else:
            out["status"] = last_status
            out["error"] = last_err or ("接口没有返回可解析的结果" if last_status else "请求失败")
            out["url"] = last_url
        return out
    except requests.Timeout:
        out["ok"] = False
        out["error"] = f"请求超时（{timeout:g}s 内没响应）"
        return out
    except requests.ConnectionError as exc:
        out["ok"] = False
        out["error"] = "连接失败：" + str(exc)[:120]
        return out
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
        return out
    finally:
        out["ms"] = int((time.time() - t0) * 1000)


def _ws_call(api: dict, q: str, timeout: float, n: int) -> list:
    """按服务类型/authType 发一次请求并归一化成 [{"title","snippet","url"}]。失败返回 []。"""
    return _ws_run(api, q, n, timeout).get("rows") or []


def probe_search_api(api: dict, query: str = "人工智能", timeout: float = 12.0) -> dict:
    """单条搜索 API 的连通性测试（面板每行的「测试」按钮用；只测这一条，不影响其他行）。

    直接复用 _ws_run（与正式搜索同一条请求计划与纠错逻辑），把 HTTP 状态、耗时、错误原文带回来。
    返回：{ok, name, provider, url, status, ms, count, error, sample: [{title,url}], tries}
    """
    api = dict(api or {})
    kind = str(api.get("provider") or "").lower()
    url = str(api.get("url") or "")
    name = str(api.get("name") or _WS_NAMES.get(kind, "搜索 API"))
    q = str(query or "人工智能").strip()
    out = {"ok": False, "name": name, "provider": kind, "url": url, "status": 0,
           "ms": 0, "count": 0, "error": "", "sample": [], "tries": 0}
    if not url or not re.match(r"^https?://", url):
        out["error"] = "接口地址为空或不是 http(s) 开头"
        return out
    if kind == "deepseek":
        out["error"] = "DeepSeek 走模型内置联网，没有独立搜索 API 可测"
        return out
    r = _ws_run(api, q, 3, timeout)
    out["url"] = r.get("url") or url
    out["status"] = int(r.get("status") or 0)
    out["ms"] = int(r.get("ms") or 0)
    out["tries"] = int(r.get("tries") or 0)
    rows = r.get("rows") or []
    if r.get("ok"):
        out["ok"] = True
        out["count"] = len(rows)
        out["sample"] = [{"title": str(x.get("title") or "")[:40],
                          "url": str(x.get("url") or "")[:120]}
                         for x in rows[:2] if isinstance(x, dict)]
        return out
    # 把底层英文/HTTP 错误翻译成用户能看懂的说明（保留接口原文，方便定位是哪家 API 的问题）
    st = out["status"]
    raw = str(r.get("error") or "").strip()
    if not st:
        out["error"] = raw or "请求失败"
        return out
    if st in (401, 403):
        hint = "鉴权失败（Key 无效、没权限，或鉴权方式选错了）"
    elif st == 429:
        hint = "限流或额度用完了"
    elif st in (400, 405, 415, 422):
        hint = "接口不认请求参数（已自动尝试纠正字段名和常见参数写法）"
    elif st == 404:
        hint = "接口地址不对（404，检查地址路径是否写全）"
    elif st >= 500:
        hint = "对方服务端出错"
    else:
        hint = "接口返回错误"
    out["error"] = f"HTTP {st} {hint}" + (f"：{raw}" if raw else "")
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


SEARCH_MODES = ("free", "api", "hybrid")


def search_web(query: str, timeout: float = 5.0,
               chain=("cn_bing", "so360", "baidu"), max_results: int = 5,
               bocha_key: str = "", apis=None, mode: str = "hybrid") -> list:
    """搜证据。2026-12-27 统一按「联网搜索方式」search.mode 走：

      free   = 只走免费搜索链（chain；0 元）
      api    = 只走配置的搜索 API（apis / bocha_key；没配就是没结果）
      hybrid = 先免费（chain）→ 没结果/失败 → 再走 API（配了才走）→ 都没有返回 []
               （2027-01-01：调用方不再走云端知识兜底，只回「未核验」+ 简短原因）

    注：旧的 cloud（仅云端/不搜）已删除——云端普通对话接口不能联网，它不是搜索方式；
    「谁去判定」改由 search.caller（本地 VLM/云端）单独配。

    返回 [{"title","snippet","url","via","via_name","mode"}, ...] 最多 max_results 条。
    每条结果自带来源类型：
      via="api"  mode="API 搜索"  via_name=博查/Tavily/...
      via="free" mode="免费搜索"  via_name=Bing/360搜索/百度
    """
    q = str(query or "").strip()
    if not q:
        return []
    m = str(mode or "hybrid").strip().lower()
    if m not in SEARCH_MODES:
        m = "hybrid"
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

    def _try_api() -> list:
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
        return []

    _FREE_NAMES = {"cn_bing": "Bing 免费搜索", "so360": "360 搜索", "baidu": "百度搜索"}

    def _try_free() -> list:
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

    if m == "api":
        return _try_api()
    if m == "free":
        return _try_free()
    # hybrid：免费优先，失败/无结果再走 API
    res = _try_free()
    if res:
        return res
    return _try_api()


def _get_html(url: str, timeout: float) -> str:
    r = requests.get(url, timeout=timeout, headers={"User-Agent": UA}, stream=True)
    try:
        raw = b""
        for chunk in r.iter_content(chunk_size=65536):
            raw += chunk
            if len(raw) >= MAX_BYTES:
                break
        try:
            _hm = re.search(r"charset\s*=\s*([\w\-]+)",
                            str(r.headers.get("Content-Type") or ""), re.I)
            text, _used_cs = _decode_html_bytes(raw, _hm.group(1) if _hm else "")
        except Exception:  # noqa: BLE001
            text = raw.decode("utf-8", errors="replace")
        return text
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
