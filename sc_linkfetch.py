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
    但 evil-example.com 不会命中 example.com。"""
    h = str(host or "").lower().strip(".")
    if not h:
        return False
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
_BOCHA_API = "https://api.bochaai.com/v1/web-search"


def search_web(query: str, timeout: float = 5.0,
               chain=("cn_bing", "so360", "baidu"), max_results: int = 5,
               bocha_key: str = "") -> list:
    """免费搜索链：按顺序试，谁先出结果用谁；全部失败返回 []（调用方按「未完成」处理）。
    填了 bocha_key 优先走博查（结构化、更稳）；不填也能用（纯免费轮询）。
    返回 [{"title","snippet","url"}, ...]，最多 max_results 条。"""
    q = str(query or "").strip()
    if not q:
        return []
    if bocha_key:
        try:
            r = requests.post(_BOCHA_API, json={"query": q, "summary": True, "count": max_results},
                              headers={"Authorization": f"Bearer {bocha_key}",
                                       "User-Agent": UA}, timeout=timeout)
            if r.status_code == 200:
                out = []
                for w in ((r.json().get("data") or {}).get("webPages") or {}).get("value") or []:
                    out.append({"title": str(w.get("name") or "")[:120],
                                "snippet": str(w.get("summary") or w.get("snippet") or "")[:300],
                                "url": str(w.get("url") or "")})
                if out:
                    return out[:max_results]
        except Exception:  # noqa: BLE001
            pass  # 博查失败退回免费链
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
                return res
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
