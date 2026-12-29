"""纯文字消息的「文本段子 vs 闲聊」判定（第 2 条）。

以前这里只有一句 `len(body) < 20 → return`，结果是两头都错：
  · 群里发一句「今天好热啊」凑够 20 字就进流程，白烧一次本地裁判；
  · 有人转一整段冷知识/热梗文案，长度够了但没图，被判成「日常」沉底。

问题在于「有没有图」不是判据，「这段文字是一整段还是一句闲聊」才是。
冷知识、热梗文案、段子原文、科普长文——这些东西的共同点是**它自己就是完整一段**，
不需要上下文就能独立成立；而闲聊永远是半句、碎片、一来一回。

判定只用本地特征，0 token：
  长度 / 标点密度 / 结构（编号·引号·分段） / 人称口语 / 书面词 / 形态

三档而不是两档：
  chat       命中闲聊特征 → 直接丢（chat_block 开时）
  copypasta  像文本段子 → 进正常判定，够门槛可送云端
  uncertain  判不准 → 只走本地裁判，不送云端（保守，不为模糊内容付钱）
"""
from __future__ import annotations

import re

# --------------------------------------------------------------------------
# 词表：只放「明显指向某一侧」的词，避免两头都命中导致判不准
# --------------------------------------------------------------------------
# 书面词：这类词几乎不会出现在即时闲聊里，出现即说明是在「讲一段东西」
COPY_SIGNALS = (
    "据说", "原来", "其实", "实际上", "事实上", "原理", "科普", "冷知识", "小知识",
    "转自", "转载", "摘自", "出处", "来源", "作者", "以下", "如下", "首先", "其次",
    "最后", "总结", "结论", "注意", "重点", "建议", "研究表明", "数据显示",
    "你知道吗", "你可能不知道", "科普一下", "顺便科普", "冷知识分享",
    "第一步", "第二步", "第三种", "原因有", "分为", "指的是", "也就是说",
    # 时事资讯 / 新闻体（2026-12-16 第 5 条）：超过字数的长文本不一定是段子，
    # 也可能是新闻资讯或小短文——它们同样是一段完整内容，不该被当闲聊丢掉。
    "据报道", "记者从", "据悉", "消息称", "通报", "公告", "警方", "官方回应",
    "声明", "发布会", "截至", "日前", "近日", "记者", "新闻", "网友热议",
)

# 闲聊高频词：口语、应答、情绪碎片
CHAT_SIGNALS = (
    "哈哈", "哈哈哈", "hhh", "笑死", "草", "卧槽", "牛逼", "在吗", "在不在",
    "收到", "好的", "好滴", "行吧", "可以", "谢谢", "多谢", "晚点", "马上",
    "吃了吗", "睡了", "早安", "晚安", "来了", "走了", "??", "？", "。。。",
    "啊啊", "呜呜", "嗯嗯", "哦哦", "对呀", "是啊", "确实",
)

# 口语人称：文本段子里出现「我/你」的频率远低于聊天
CHAT_PRONOUNS = ("我觉得", "我感觉", "我要", "我在", "我在想", "你在", "你要", "你们")

# 短文本（不到 min_chars）想靠「书面词」破格入选时，只认这些本身就代表「在讲一段」的词。
# 2026-12-22 实测：群友一句 29 字的日常吐槽「……下次注意标明出处」只因为命中「出处」
# 就被当成 copypasta 送进本地裁判，白花 3 秒本地推理还落了一条 5 分候选。
# 出处/来源/注意/建议这种在聊天里也天天见，单独一个不算数；两个以上才放行。
SHORT_STRONG_SIGNALS = (
    "据说", "事实上", "科普", "冷知识", "小知识", "转自", "转载",
    "摘自", "研究表明", "数据显示", "你知道吗", "你可能不知道", "科普一下",
    "顺便科普", "据报道", "记者从", "据悉", "消息称", "通报", "公告", "官方回应", "发布会",
)

# 结构标记：编号、书名号、引号、有序列表
RE_NUMBERED = re.compile(r"(^|\n)\s*(?:\d{1,2}[.、)]|[①②③④⑤⑥⑦⑧⑨⑩]|第[一二三四五六七八九十]+[条点步])")
RE_QUOTE_BOOK = re.compile(r"《[^》]{2,30}》")
RE_QUOTE_MARK = re.compile(r"[“”\"][^“”\"]{4,}[“”\"]")
RE_PUNCT = re.compile(r"[，。；：、,.;:]")
RE_SENT_END = re.compile(r"[。！？!?]")
RE_CJK = re.compile(r"[\u4e00-\u9fff]")

# 「有人在讲一件事」：人物词 + 事件连接词同时出现，才算叙事。
#
# 为什么单独给它一条：门槛提到 50 字以后，一段 40 来字的真·段子
#（「我同学他们学校神人，拉屎拉睡着了，被室友拍下来发群里，醒来第一句是别发别发」）
# 会因为「不够长、没编号、没书面词」被当成闲聊丢掉——那正是要搬的东西。
# 注意必须两个都命中：光有「我同学」是打招呼，光有「然后」是流水账。
NARRATIVE_WHO = ("我同学", "我朋友", "我同事", "我室友", "我舍友", "我妈", "我爸",
                 "室友", "舍友", "同事", "老板", "老师", "群友", "神人", "网友")
NARRATIVE_EVENT = ("然后", "结果", "后来", "突然", "当场", "最后", "一句话", "直接",
                   "居然", "竟然", "没想到", "转头", "下一秒")


def _narrative(text: str) -> str:
    who = next((w for w in NARRATIVE_WHO if w in text), "")
    ev = next((w for w in NARRATIVE_EVENT if w in text), "")
    return f"{who}+{ev}" if who and ev else ""

NOISE_ONLY = re.compile(r"^[\s\W_]+$")


def _opts(cfg: dict | None) -> dict:
    """唯一读取点。别在别处再读一遍 text_only.*，否则面板改了不生效。"""
    t = ((cfg or {}).get("text_only") or {})
    return {
        "enabled": bool(t.get("enabled", True)),
        "mode": str(t.get("mode", "copypasta_only") or "copypasta_only"),
        "min_chars": max(4, int(t.get("min_chars", 50) or 50)),
        "cloud_min_share": float(t.get("cloud_min_share", 5.0) or 5.0),
        "chat_block": bool(t.get("chat_block", True)),
    }


def opts(cfg: dict | None = None) -> dict:
    """对外暴露的读取点（面板/自检/流水线都走这里）。"""
    return _opts(cfg)


def _count_hits(text: str, words) -> tuple:
    hits, n = [], 0
    low = text.lower()
    for w in words:
        if w in low or w in text:
            hits.append(w)
            n += text.count(w)
    return hits, n


def classify(text: str, cfg: dict | None = None) -> dict:
    """判这段纯文字是 chat / copypasta / uncertain。

    返回：
      kind    chat | copypasta | uncertain
      score   原始打分（整数，阈值见下）
      chars   有效字符数（汉字+字母+数字）
      why     命中的特征，直接能写进日志
      pts     每一项加减分的明细，面板/自检能看见「为什么这么判」
    """
    o = _opts(cfg)
    text = (text or "").strip()
    chars = len(RE_CJK.findall(text)) + len(re.findall(r"[A-Za-z0-9]", text))
    out = {"kind": "uncertain", "score": 0, "chars": chars, "why": [], "pts": {},
           "mode": o["mode"], "ok": True}

    if not text or NOISE_ONLY.match(text):
        out.update({"kind": "chat", "why": ["空或纯符号"]})
        return out

    # 短消息：先按门槛。但门槛不能一刀切——「1. 先烧水 2. 下面 3. 捞出来」
    # 只有 24 字，却是一整段完整内容；结构信号比字数更能说明问题。
    if chars < o["min_chars"]:
        strong = []
        if chars >= 12:
            if RE_NUMBERED.search(text):
                strong.append("有编号")
            if RE_QUOTE_BOOK.search(text):
                strong.append("有书名号")
            sig_hits, _ = _count_hits(text, COPY_SIGNALS)
            # 短文本：只有「强信号」才算破格理由。出处/注意/来源/建议这类词聊天里也天天见，
            # 哪怕同时出现两个（「下次注意标明出处」）也不代表是一段完整内容。
            strong_sig = [w for w in sig_hits if w in SHORT_STRONG_SIGNALS]
            if strong_sig:
                strong.append("书面词：" + "、".join(strong_sig[:2]))
            narr = _narrative(text)
            if narr:
                strong.append("在讲一件事（" + narr + "）")
        if strong:
            out.update({"kind": "copypasta",
                        "why": [f"只有 {chars} 字，但{'、'.join(strong)}"]})
            out["pts"] = {"short_but_structured": 3}
            return out
        out.update({"kind": "chat", "why": [f"只有 {chars} 字（门槛 {o['min_chars']}）"]})
        out["pts"]["too_short"] = -3
        # any_text 模式放宽：短但有句号/分号的也放进来判
        if o["mode"] == "any_text" and chars >= 8 and RE_PUNCT.search(text):
            out.update({"kind": "uncertain", "why": [f"短但带标点（any_text 放行），{chars} 字"]})
            out["pts"] = {"short_but_punct": 0}
        return out

    pts = {}
    why = []

    # ① 长度只是入场券，不再是加分主力。
    # 光「够长」就能当一整段的话，一段 40 字的口水叙事也会被送云端；真正的判据是下面的书面词与结构。
    base = 1
    if chars >= o["min_chars"] * 2:
        base += 1
        why.append(f"成段（{chars} 字）")
    pts["len"] = base

    # ② 标点：文本段子标点齐全；聊天多是碎片
    punct = len(RE_PUNCT.findall(text))
    ends = len(RE_SENT_END.findall(text))
    if punct >= 3:
        pts["punct"] = 1
        why.append(f"标点 {punct} 个")
    else:
        pts["punct"] = -1
    if ends >= 1:
        pts["sent_end"] = 1
    else:
        pts["sent_end"] = -1

    # ③ 结构：编号 / 书名号 / 引号 / 多行
    struct = 0
    if RE_NUMBERED.search(text):
        struct += 1
        why.append("有编号或序号")
    if RE_QUOTE_BOOK.search(text):
        struct += 1
        why.append("有书名号")
    if RE_QUOTE_MARK.search(text):
        struct += 1
        why.append("有整句引用")
    if text.count("\n") >= 1:
        struct += 1
        why.append(f"{text.count(chr(10)) + 1} 行")
    pts["struct"] = min(struct, 2)

    # ④ 信号词
    sig_hits, sig_n = _count_hits(text, COPY_SIGNALS)
    if sig_hits:
        pts["signal"] = min(1 + len(sig_hits), 3)
        why.append("书面词：" + "、".join(sig_hits[:3]))
    else:
        pts["signal"] = 0

    # ⑤ 闲聊特征（负面）
    chat_hits, chat_n = _count_hits(text, CHAT_SIGNALS)
    chat_pron = [w for w in CHAT_PRONOUNS if w in text]
    neg = 0
    if chat_hits:
        neg -= min(2, len(chat_hits))
        why.append("口语：" + "、".join(chat_hits[:3]))
    if chat_pron:
        neg -= 1
        why.append("人称：" + "、".join(chat_pron[:2]))
    # 口语密度：一句里全是「哈」「啊」这种，直接压死
    if chars and (sum(text.count(c) for c in "哈啊哦嗯呀吧呢") / chars) > 0.3:
        neg -= 2
        why.append("全是语气词")
    pts["chat"] = neg

    score = sum(pts.values())
    out["pts"] = pts
    out["score"] = score
    out["why"] = why

    if score >= 4:
        out["kind"] = "copypasta"
    elif score <= 0:
        out["kind"] = "chat"
    else:
        out["kind"] = "uncertain"
    return out


def should_drop(res: dict, cfg: dict | None = None) -> tuple:
    """要不要在 0 token 阶段直接丢。返回 (丢不丢, 理由)。"""
    o = _opts(cfg)
    if not o["enabled"]:
        return False, ""
    kind = res.get("kind")
    if kind == "chat" and o["chat_block"]:
        return True, "、".join(res.get("why") or []) or "命中闲聊特征"
    return False, ""


def route_hint(res: dict, cfg: dict | None = None) -> str:
    """给路由层的建议：uncertain 不许走云端。

    `local_only` = 只有本地裁判说了算，云端门槛设成不可能达到。
    """
    o = _opts(cfg)
    if not o["enabled"]:
        return ""
    if res.get("kind") == "uncertain":
        return "local_only"
    if res.get("kind") == "copypasta":
        return "cloud_ok"
    return ""


def status(cfg: dict | None = None) -> dict:
    """给面板看的当前口径。"""
    o = _opts(cfg)
    return {"opts": o,
            "copy_signals": len(COPY_SIGNALS),
            "chat_signals": len(CHAT_SIGNALS),
            "sample_good": "据说人的头发一天最多掉 100 根，超过这个数才算脱发。原理是毛囊有自己的生长周期，"
                           "脱落期持续 2–3 个月，所以换季时掉得多一点是正常的，不用一掉就慌。",
            "sample_chat": "哈哈哈笑死 我也在 等我一下"}


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------
if __name__ == "__main__":
    cfg = {"text_only": {"enabled": True, "mode": "copypasta_only", "min_chars": 30,
                         "cloud_min_share": 5.0, "chat_block": True}}
    cases = [
        ("据说人的头发一天最多掉100根，超过这个数才算脱发。原理是毛囊有生长周期，脱落期持续两三个月。", "copypasta"),
        ("冷知识：章鱼有三个心脏，血液是蓝色的，因为用的是含铜的血蓝蛋白而不是铁。", "copypasta"),
        ("哈哈哈笑死 我也在 等我一下", "chat"),
        ("在吗", "chat"),
        ("收到，晚点说", "chat"),
        ("今天好热啊", "chat"),
        ("1. 先把水烧开 2. 下面条 3. 三分钟后捞出来过凉水 4. 拌酱", "copypasta"),
        ("我妈今天又买了三斤排骨，说给我补补，结果全让她自己吃了，还说我最近胖。", "uncertain"),
    ]
    ok = 0
    for text, want in cases:
        r = classify(text, cfg)
        mark = "OK " if r["kind"] == want else "!! "
        ok += r["kind"] == want
        print(f"[{mark}] {r['kind']:10s} (期望 {want:10s}) score={r['score']:2d} "
              f"chars={r['chars']:3d} {text[:26]}")
        print(f"        {r['pts']} {' '.join(r['why'])[:70]}")
    print(f"\n{ok}/{len(cases)} 符合预期")


# ---------------------------------------------------------------- 长文清洗（2026-12-30）
# 用户口径：防长文噪音要做的是「清洗无用内容和模板文字」，不是一刀切砍长度。
# 长截图/长贴里常夹着界面按钮、时间戳、设备尾巴、刷屏重复；这些不改语义，
# 只会把模型注意力带偏、白占 prompt 预算。这里按行清掉：
#   · 纯界面按钮/状态/计数行、时间戳行、设备尾巴、「展开/收起/复制」等模板行；
#   · 同一行反复刷屏（归一后相同，≥3 次只留一次；连续重复一律只留一次）；
#   · 超长重复字符（哈哈哈哈…、………… 等压到 6 个）。
# 清完不足原文 45%（或剩余不足 20 字）时回退原文，宁可不清也不误删。
_NOISE_LINE = re.compile(
    r"^(?:"
    r"展开(?:全文|剩余[^，。]{0,6})?|收起(?:全文)?|查看(?:全部|更多|大图|原图|图片|详情|全文|评论|回复|楼主)?|"
    r"翻译|复制(?:链接|文本|内容)?|分享(?:到|至)?|打开(?:APP|App|客户端|应用)|"
    r"点击(?:查看|展开|进入|加载)(?:更多|大图|全文|详情)?|长按(?:识别)?|识别二维码|扫码|"
    r"广告|赞助|推广|相关推荐|猜你喜欢|热门(?:推荐|评论)?|全部评论|暂无评论|发表评论|写评论|"
    r"回复\s*@?\S{0,24}[:：]?|转发(?:微博)?|举报|收藏|点赞|在看|留言|进入专题|"
    r"阅读原文|查看原文|来源[:：].{0,20}|原标题[:：].{0,30}|"
    r"(?:赞|关注|粉丝|评论|浏览|阅读|转发|收藏)\s*\d+(?:\.\d+)?[万wWkK]?|"
    r"\d+(?:\.\d+)?[万wWkK]?(?:人)?(?:赞|关注|粉丝|评论|浏览|阅读|次播放|播放|看过|收藏)|"
    r"编辑于.{0,24}|发布于.{0,24}|IP\s*属地[:：]?.*|"
    r"来自\s*(?:iPhone|iPad|Android|鸿蒙|HarmonyOS|Harmony|网页版|客户端|小米|华为|三星|OPPO|vivo|荣耀).{0,20}|"
    r"第\s*\d+\s*页|\d+\s*/\s*\d+\s*页?|"
    r"(?:打开|下载|前往)[^，。]{0,8}(?:APP|App|客户端|应用)[^，。]{0,6}|"
    r"[-=_*~—·•.|/\\\s]{3,}"
    r")$", re.I)
_NOISE_TIME = re.compile(
    r"^(?:\d{1,2}:\d{2}(?::\d{2})?|"
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?|"
    r"(?:今天|昨天|前天)?\s*\d{1,2}:\d{2})$")
_NOISE_SYM = re.compile(r"^[×Xx✕✖▌▍▎●•·—\-_=+❤♥☆★♡…\.。，,、!！?？:：;；'\"“”‘’（）()\[\]【】<>《》\s]+$")
_REPEAT_CHAR = re.compile(r"([哈啊嘿呵呜嗯草6？?！!。.…~～])\1{9,}")
_ZW = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")


def clean_noise(text: str) -> tuple:
    """清洗长文模板/刷屏噪音。返回 (cleaned, dropped_samples)。

    dropped_samples 最多 6 条（给日志/面板看丢了什么）。不改原意、不砍长度；
    清洗后太短（< 原文 45% 或 < 20 字）且原文不短时回退原文。
    """
    raw = str(text or "")
    if not raw.strip():
        return raw, []
    s = _ZW.sub("", raw).replace("\r\n", "\n").replace("\r", "\n")
    quick = (len(s) > 260) or (s.count("\n") >= 6)
    if not quick:
        # 短文也可能是一整行「展开全文」之类，但风险小：只在超过 8 字时处理行级模板
        if len(s.strip()) < 8:
            return raw, []
    lines = s.split("\n")
    seen: dict = {}
    out: list = []
    dropped: list = []
    prev_norm = None
    prev_rep = 0
    for ln in lines:
        t = ln.strip()
        if not t:
            if out and out[-1] != "":
                out.append("")
            continue
        if _NOISE_LINE.match(t) or _NOISE_TIME.match(t) or _NOISE_SYM.match(t):
            if t:
                dropped.append(t[:24])
            continue
        _cl = _REPEAT_CHAR.sub(lambda m: m.group(1) * 6, t)
        if _cl != t:
            t = _cl
        norm = re.sub(r"[\s\W_]+", "", t).lower()
        if not norm:
            continue
        if norm == prev_norm:
            prev_rep += 1
            if prev_rep >= 1:
                continue
        else:
            prev_norm, prev_rep = norm, 0
        if len(t) <= 30:
            n = seen.get(norm, 0) + 1
            seen[norm] = n
            if n >= 3:
                dropped.append(t[:24])
                continue
        out.append(t)
    cleaned = "\n".join(out).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if len(cleaned) < max(20, int(len(raw.strip()) * 0.45)):
        return raw, []
    dropped = list(dict.fromkeys(dropped))[:6]
    return cleaned, dropped


def clip_text(text: str, limit: int) -> str:
    """按句子边界收尾的保守截断（先清洗，仍超预算才截）。"""
    t = str(text or "")
    n = int(limit or 0)
    if n <= 0 or len(t) <= n:
        return t
    cut = t[:n]
    pos = max(cut.rfind(x) for x in ("\n", "。", "！", "？", "；", ".", "!", "?"))
    if pos >= int(n * 0.55):
        return cut[:pos + 1].rstrip()
    return cut.rstrip()
