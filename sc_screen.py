"""影视截图判定（第 4 条）：这张图是不是「剧照 + 字幕」，以及这一帧值不值得搬。

两件事分开判，因为它们的成本差三个数量级：

  ① **像不像影视截图** —— 本地四判据（黑边 / 字幕带 / 字少 / 画幅），0 token。
     画面只用在这一步，只回答「这是不是剧照」，**从不回答「好不好看」**。
  ② **值不值得搬** —— **只看台词**，不看画面。
     「值不值得」是内容问题；让视觉模型去品一张剧照的构图和氛围，既贵又极不稳定，
     而剧照的全部信息几乎都在那一两句字幕里。

口径是**分享性（shareability）**，不是「爆点」。
「爆点」只覆盖「好笑 / 够劲」这一种，但一张剧照能被转出去的理由至少有五种：

  观点金句 · 涨知识 · 前因后果的故事性 · 被玩成梗的台词 · 足够强的情绪

反过来说，「你再说一遍？」这种剧情推进用的过场对白，五个维度一个都不占：
看着像台词，其实和「然后呢」是同一类东西——**它没有分享性**。
以前把它当成「爆点」放行，是把「有情绪标点」误当成了「有内容」。

三档去向：

  pass   信号足够（≥2 个可测点）→ 不压分，正常打分
  ask    判不准（有 1 个点，或完全没有可测点但不是过场句）→ **不压分**，
         给模型追加一句判据，让它按分享性判；宁可放过，不硬压错杀
  low    明显是过场句 → 压到 low_cap，不走云端（这一类最高频，拦住最省钱）
"""
from __future__ import annotations

import re

# --------------------------------------------------------------------------
# 过场句：影视里最高频、信息量最低的台词。它们是剧情推进的填充物。
# 命中且整句很短 → 直接 low，不进信号判断。
# 「短」这个前提不是随手加的：长句里出现「你再说一遍」后面往往跟一句狠话，
# 那是内容，按过场砍掉就误杀了。
# --------------------------------------------------------------------------
FLAT_LINES = (
    "你再说一遍", "你说什么", "什么意思", "你说呢", "真的吗", "是吗", "是么",
    "我们走", "走吧", "我走了", "我到了", "你们先走", "快走", "跟我来",
    "然后呢", "后来呢", "怎么回事", "怎么了", "为什么", "不知道", "我也不知",
    "好的", "知道了", "我明白", "我懂了", "对不起", "抱歉", "谢谢", "不客气",
    "快点", "小心", "别动", "站住", "住手", "放开", "放手", "等一下", "等等我",
    "我没事", "你没事吧", "我很好", "我饿了", "我累了", "我睡了", "我出去一下",
    "你先回去", "回去吧", "再见", "保重", "我马上到", "在路上",
)
FLAT_MAX = 10          # 去标点后不超过这个字数，才按「短过场句」处理

# --------------------------------------------------------------------------
# 五类信号。每一类命中按**词数**计分（同类最多算 2 分，防止一句话堆同义词刷分）。
# 词表刻意选「具体的」，不选「越 / 自己 / 世界」这种哪句话都有的泛词——
# 泛词的后果是所有台词都能过，等于没判。
# --------------------------------------------------------------------------
SIGNALS = (
    ("观点", "观点金句", (
        "其实", "根本", "从来不", "永远", "真正", "才是", "而不是", "不是因为",
        "人生", "活着", "道理", "代价", "自由", "孤独", "尊严", "体面",
        "底线", "原则", "成年人", "成熟", "公平", "输赢", "值不值", "配不配",
    )),
    ("知识", "涨知识", (
        "原理", "因为", "所以", "导致", "指的是", "叫做", "本质", "规律",
        "研究", "数据", "实验", "理论", "定律", "效应", "百分之",
    )),
    ("转折", "前因后果", (
        "后来", "结果", "原来", "直到", "没想到", "居然", "竟然",
        "下一秒", "突然", "但是", "可是", "然而", "反而", "偏偏",
    )),
    ("梗", "玩成梗", (
        "卧槽", "我靠", "牛逼", "离谱", "绝了", "绷不住", "笑死", "哈哈哈",
        "万万没想到", "什么鬼", "我裂开", "破防", "整不会了", "麻了",
        "社死", "离谱他妈", "不讲武德", "耗子尾汁",
    )),
    ("情绪", "强情绪", (
        "滚蛋", "滚出去", "滚开", "给我滚", "闭嘴", "疯子", "混蛋", "畜生",
        "凭什么", "去死", "我杀了你", "我恨你", "恶心", "疯了吧", "受够了",
    )),
)

# 剥掉「张三：」这类说话人前缀再判——纯对白本身不是缺点，
# 一句「其实人活着就是争口气」加了说话人前缀仍然是金句。
RE_SPEAKER = re.compile(r"^\s*(?:[-—·]\s*)?[\u4e00-\u9fffA-Za-z0-9]{2,8}\s*[:：]\s*")
RE_PUNCT = re.compile(r"[\s，。、！？!?…．.,~～·\-—\"'“”‘’（）()【】\[\]]+")
# 播放器界面字：这些不是台词，不能拿去判「有没有分享性」。
# 右下角的人数、左下角的弹幕开关、右上角的画质标签都贴在最底部，
# 不剔掉就会被当成「一行字幕」。
RE_UI = re.compile(
    r"(人正在看|人看过|正在看|弹幕|全屏|倍速|画质|超清|蓝光|1080|720|4K|已开启|"
    r"选集|自动连播|投屏|播放|暂停|发送|关注|点赞|分享|收藏|投币)", re.I)


def _opts(cfg: dict | None) -> dict:
    s = ((cfg or {}).get("screenshot") or {})
    return {
        "mode": str(s.get("mode", "needs_punchline") or "needs_punchline"),
        "subtitle_band": float(s.get("subtitle_band", 0.2) or 0.2),
        "black_bar": float(s.get("black_bar", 0.06) or 0.06),
        "chars_below": int(s.get("ocr_chars_below", 40) or 40),
        "boxes_max": int(s.get("ocr_boxes_max", 3) or 3),
        "ratio_tol": float(s.get("ratio_tolerance", 0.15) or 0.15),
        "min_hits": int(s.get("min_hits", 3) or 3),
        "dark": int(s.get("dark_level", 24) or 24),
        "low_cap": float(s.get("low_cap", 2.5) or 2.5),
        "no_cloud": bool(s.get("no_cloud", True)),
        "no_cloud_min_hits": int(s.get("no_cloud_min_hits", 3) or 3),
    }


def no_cloud(ss: dict | None, cfg: dict | None = None) -> bool:
    """本地已经认定是影视截图时，这次还要不要送云端。

    判据是「强证据够数」，不是「有点像」：横图凑巧带一点黑边不算。
    抽成纯函数是为了回归测试能直接断言，不用把整条流水线跑起来。
    """
    o = _opts(cfg)
    if not o["no_cloud"] or not (ss or {}).get("hit"):
        return False
    if int((ss or {}).get("score") or 0) >= o["no_cloud_min_hits"]:
        return True
    # 差一条不够数时，看有没有「实锤类」证据：播放器水印 / 满屏弹幕 / 左右黑边。
    # 这三类不会出现在一张横着的普通照片上，比凑三条弱证据（黑边+字少+画幅）可靠。
    # 加这一条是为了让「同一部动画，弹幕多就本地定稿、弹幕少就送云端」不再发生。
    hits = " ".join(str(h) for h in ((ss or {}).get("hits") or []))
    return any(k in hits for k in ("播放器", "弹幕", "左右黑边"))


# --------------------------------------------------------------------------
# 画面判据（只用来判「像不像剧照」）
# --------------------------------------------------------------------------
def _bar_ratio(path: str, dark: int = 28) -> tuple:
    """上下黑边各占多少。返回 (顶部比例, 底部比例)。

    只统计**连续**的近黑行：从最外往里数，遇到第一行不够黑就停。
    不这么做的话，一张夜景图会被整张判成黑边。
    """
    try:
        from PIL import Image
        import numpy as np
        with Image.open(path) as im:
            g = im.convert("L")
            if max(g.size) > 480:                 # 判定不需要原分辨率，缩一下快 10 倍
                g.thumbnail((480, 480), Image.BILINEAR)
            a = np.asarray(g, dtype=np.float32)
        if a.ndim != 2 or a.size == 0:
            return 0.0, 0.0
        h = a.shape[0]
        rows = a.mean(axis=1)
        top = 0
        for v in rows:
            if v <= dark:
                top += 1
            else:
                break
        bot = 0
        for v in rows[::-1]:
            if v <= dark:
                bot += 1
            else:
                break
        return top / h, bot / h
    except Exception:  # noqa: BLE001
        return 0.0, 0.0


def _side_bars(path: str, dark: int = 28) -> tuple:
    """左右黑边各占多少。返回 (左, 右)。

    为什么需要它：2.35:1 / 2.20:1 的片源在 16:9 容器里是**左右**加黑边，
    上下一条黑边都没有。只量上下的话，这类截图只剩「底部字幕」一条证据，
    min_hits 永远凑不够——同一部动画，弹幕多的那张判成影视截图，
    弹幕少的那张就漏判，于是「有时本地定稿、有时送云端」。

    只统计从最外往里**连续**的近黑列，遇到第一列不够黑就停，
    免得一张夜景图被判成整张黑边。
    """
    try:
        from PIL import Image
        import numpy as np
        with Image.open(path) as im:
            g = im.convert("L")
            if max(g.size) > 480:
                g.thumbnail((480, 480), Image.BILINEAR)
            a = np.asarray(g, dtype=np.float32)
        if a.ndim != 2 or a.size == 0:
            return 0.0, 0.0
        w = a.shape[1]
        cols = a.mean(axis=0)
        left = 0
        for v in cols:
            if v <= dark:
                left += 1
            else:
                break
        right = 0
        for v in cols[::-1]:
            if v <= dark:
                right += 1
            else:
                break
        return left / w, right / w
    except Exception:  # noqa: BLE001
        return 0.0, 0.0


def _ratio(path: str) -> float:
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
        return (w / h) if h else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def _is_wide(ratio: float, tol: float) -> tuple:
    """是不是影视画幅。

    以前只认 16:9 / 2.35:1 / 4:3 三个名字，容差 0.15：一张 1920×1080 被 QQ 转存成
    1.5 左右的图就「画幅不对」，四条判据只剩黑边一条，整条漏判——正片截图于是
    靠满屏弹幕混进了目标群。现在先按「明显是横的」收口（1.30–2.80），
    再尽量报一个好看的名字给人看。
    """
    if not ratio or ratio < 1.30 or ratio > 2.80:
        return False, ""
    for std, name in ((16 / 9, "16:9"), (2.35, "2.35:1"), (1.5, "3:2"), (4 / 3, "4:3")):
        if abs(ratio - std) <= tol:
            return True, name
    return True, f"{ratio:.2f}:1"


def _clusters(boxes: list, gap: float = 0.055) -> list:
    """按纵坐标把文本框聚成「行」。返回 [[box,...], ...]，从上到下。"""
    rows = sorted(boxes, key=lambda b: float((b.get("box") or [0, 0, 0, 0])[1]))
    out = []
    for b in rows:
        y = float((b.get("box") or [0, 0, 0, 0])[1])
        if out and y - float((out[-1][-1].get("box") or [0, 0, 0, 0])[1]) <= gap:
            out[-1].append(b)
        else:
            out.append([b])
    return out


def _band_rows(boxes: list, band: float) -> list:
    """底部 band（默认下 20%）里的文字行。

    先剔掉播放器自己的界面字：右下角的「2.8万+人正在看」、左下角的「弹幕/全屏」
    都贴在最底部，不剔就会把它们当成字幕，然后把一句「x 万人正在看」送去判分享性。
    """
    low = [b for b in boxes if float((b.get("box") or [0, 0, 0, 0])[1]) >= (1.0 - band)]
    low = [b for b in low if not RE_UI.search(str(b.get("text") or ""))]
    return _clusters(low)


def _subtitle_band(boxes: list, band: float) -> dict:
    """底部 band 区域里的文字，是不是「一行字幕」的样子。

    只挑**最靠底的那一组**来判。以前要求 band 里所有框都居中，满屏弹幕一进来
    这条永远不成立——弹幕本来就散布在整幅画面上。
    """
    if not boxes:
        return {"rows": 0, "centered": False, "width": 0.0, "ok": False, "text": ""}
    rows = _band_rows(boxes, band)
    if not rows:
        return {"rows": 0, "centered": False, "width": 0.0, "ok": False, "text": ""}
    # 取最靠底的一到两组：字幕是画面里最低的那行字
    pick = rows[-1]
    if len(rows) >= 2:
        prev_y = float((rows[-2][-1].get("box") or [0, 0, 0, 0])[1])
        cur_y = float((pick[-1].get("box") or [0, 0, 0, 0])[1])
        if cur_y - prev_y <= 0.075:            # 两行字幕贴得很近，算同一条字幕
            pick = rows[-2] + pick
    xs = [float((b.get("box") or [0, 0, 0, 0])[0]) for b in pick]
    xe = [float((b.get("box") or [0, 0, 0, 0])[2]) for b in pick]
    widest = max(max(xe) - min(xs), 0.0) if pick else 0.0
    centered = abs((min(xs) + max(xe)) / 2 - 0.5) <= 0.16
    text = " ".join(str(b.get("text") or "") for b in pick).strip()
    # 宽度下限放到 0.10：短字幕（「你先回去吧」五个字）只占画面一成，
    # 卡在 0.28 会把最常见的一类过场对白漏掉。上限仍留着，
    # 是为了排除「一整行铺满画面」的标题字/水印。
    return {"rows": len(rows), "centered": centered, "width": round(widest, 3),
            "ok": 1 <= len(pick) <= 3 and centered and 0.10 <= widest <= 0.98,
            "text": text}


def _danmaku(boxes: list, size: list | None = None) -> dict:
    """满屏滚动小字（弹幕/评论）——这是「在看视频」最硬的证据之一。

    判据：文本框多（≥8）、纵向铺得很开（≥0.30）、单个框都不高（中位数 ≤0.12）。
    真实聊天截图虽然也字多，但字大、成块、贴边，不会横跨整幅画面铺满上半屏。
    """
    out = {"ok": False, "boxes": len(boxes or []), "spread": 0.0, "h": 0.0}
    if not boxes or len(boxes) < 8:
        return out
    # 先排除「一屏左对齐的文字列表」：评论区/帖子/动态截图同样框多、纵向铺得开、
    # 字还更小，三项全中；但它是排在容器里的文字，不是飘在画面上的弹幕。
    tl = _text_list(boxes)
    if tl.get("ok"):
        out.update({"spread": 0.0, "h": 0.0, "text_list": tl.get("why")})
        return out
    ys = [float((b.get("box") or [0, 0, 0, 0])[1]) for b in boxes]
    # 反向保护：起始 x 挤在同一列（≥50% 的框相差不到 0.04）= 排版文字，不是弹幕。
    # 真弹幕是随机起落的，实测左侧对齐率只有 0.15~0.27；把这条放在「框多/铺得开/
    # 字小」三项之前，避免一张文字推文靠这三项混进「视频截图」。
    xs0 = [float((b.get("box") or [0, 0, 0, 0])[0]) for b in boxes]
    lc = max(sum(1 for y in xs0 if abs(y - x) <= 0.04) for x in xs0)
    if lc / len(boxes) >= 0.5:
        out.update({"spread": 0.0, "h": 0.0, "text_list": f"左对齐 {lc / len(boxes):.0%}"})
        return out
    hs = []
    for b in boxes:
        bx = b.get("box") or [0, 0, 0, 0]
        hs.append(float(bx[3]) - float(bx[1]))
    hs.sort()
    med = hs[len(hs) // 2] if hs else 0.0
    spread = max(ys) - min(ys)
    out.update({"spread": round(spread, 3), "h": round(med, 3)})
    out["ok"] = spread >= 0.30 and med <= 0.13
    return out


# 评论区 / 帖子 / 动态里的固定字样与时间戳。它们说明「这是别人说的话排成一列」，
# 而不是「视频画面上飘过的字」。
LIST_WORDS = (
    "回复", "条回复", "展开", "收起", "查看全部", "楼主", "举报", "置顶",
    "楼中楼", "发布于", "编辑于", "赞同", "关注了", "转发微博", "全部评论", "热门评论",
    # 社交平台的固定字样（简繁都收）：X / 微博 / Telegram 的推文截图只有这些，
    # 一个「回复/展开」都没有，光靠上面那组会把整块正文当弹幕。
    "自动发送", "自動發送", "转推", "轉推", "转发", "轉發", "喜欢", "喜歡",
    "点赞", "點讚", "分享", "评论", "評論", "查看翻译", "查看翻譯",
    "显示更多", "顯示更多", "引用", "关注", "關注",
)
RE_TIME_MARK = re.compile(
    r"(\d+\s*(?:秒|秒鐘|分钟|分鐘|小时|小時|天|周|个月|個月|年)前|刚刚|剛剛|昨天|前天|"
    # 不带「前」的相对时间：X 的「·20 小時」、微博的「3小时」、B 站的「2 分钟前」
    r"·?\s*\d{1,2}\s*(?:秒|秒鐘|分钟|分鐘|小时|小時)|"
    r"\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}月\d{1,2}日)")


def _text_list(boxes: list, extra_text: str = "") -> dict:
    """一屏「左对齐、一行行往下排」的文字 —— 评论区/帖子/聊天，不是影视画面。

    为什么需要它：弹幕判据只看「框多 + 纵向铺得开 + 字小」，而一张 B 站评论区截图
    三项全中（12 个框、纵跨 83%、字号比弹幕还小），再叠上深色背景造成的「上下黑边」，
    就凑够了强证据、被钉成影视截图。两者真正的差别只有一个：
    弹幕是**飘在画面上**的，左右随意起落；列表是**排在容器里**的，左边齐。

    extra_text 是整条消息的 OCR 全文（连发的第二张图也在里面）：那几张图没有坐标，
    版面判不出来，但「回复/楼主/展开」这些字眼本身就能说明问题。
    """
    n = len(boxes or [])
    out = {"ok": False, "left": 0.0, "why": ""}
    text = " ".join(str(b.get("text") or "") for b in boxes) + " " + str(extra_text or "")
    hits = [w for w in LIST_WORDS if w in text]
    times = RE_TIME_MARK.findall(text)
    if n < 4:
        # 没有坐标也要判：一张评论区截图被 OCR 切成了一整块，位置信息全丢，
        # 这时只剩「字样」这一条线索了。
        if len(hits) >= 2:
            out.update({"words": hits[:3], "times": len(times), "ok": True,
                        "why": f"含「{'」「'.join(hits[:3])}」等列表字样（无坐标）"})
        return out
    xs = [float((b.get("box") or [0, 0, 0, 0])[0]) for b in boxes]
    cnt = 0
    for x in xs:
        c = sum(1 for y in xs if abs(y - x) <= 0.04)
        if c > cnt:
            cnt = c
    # 起始列左对齐比例极高 → 这是「排在容器里的文字」，不是飘在画面上的弹幕。
    left = cnt / n
    out.update({"left": round(left, 3), "words": hits[:3], "times": len(times)})
    hs = sorted(float((b.get("box") or [0, 0, 0, 0])[3]) - float((b.get("box") or [0, 0, 0, 0])[1])
                for b in boxes)
    med_h = hs[len(hs) // 2] if hs else 0.0
    widest = max(float((b.get("box") or [0, 0, 0, 0])[2]) - float((b.get("box") or [0, 0, 0, 0])[0])
                 for b in boxes)
    out.update({"med_h": round(med_h, 3), "widest": round(widest, 3)})
    # 纯版面判据：一屏字块左对齐成列、字号还不小、每行都挺宽 —— 推文/帖子/公告。
    # 不加这条的话，只有「回复/展开」这类字样能认出来；X、微博、Telegram 的
    # 普通推文截图一个列表词都没有，于是整块正文被当成弹幕（2026-12-05 实测：
    # 一张推文截图 10 框·纵跨 88%·字高 0.049，真弹幕的左侧对齐率只有 0.15~0.27）。
    if left >= 0.5 and n >= 5 and med_h >= 0.045 and widest >= 0.5:
        out["ok"] = True
        out["why"] = f"左对齐文字块 {left:.0%}·中位字高 {med_h:.3f}"
        return out
    # 左对齐只是必要条件，光看它会把竖排字幕也吃掉；再要一条列表证据。
    if left >= 0.5 and n >= 5 and (len(hits) >= 1 or len(times) >= 2):
        out["ok"] = True
        out["why"] = (f"左对齐 {left:.0%}"
                      + (f"·含「{hits[0]}」" if hits else "")
                      + (f"·{len(times)} 处时间戳" if times else ""))
        return out
    # 版面被 OCR 切得稀碎、看不出左对齐时的兜底：「回复」「展开」「楼主」这类字样
    # 本身就不出现在影视画面上，两个以上就够说明这是评论区/帖子。
    if len(hits) >= 2:
        out["ok"] = True
        out["why"] = f"含「{'」「'.join(hits[:3])}」等列表字样"
    return out


# 播放器 UI 的固定字样。出现在 OCR 里，基本可以断定这是「正在看视频」的截图，
# 而不是一张被转出来的剧照。命中只要一条就够，不需要凑数。
PLAYER_WORDS = (
    "弹幕", "全屏", "倍速", "画质", "超清", "蓝光", "1080p", "720p", "4k",
    "发送弹幕", "已开启", "选集", "自动连播", "投屏", "播放", "暂停",
    "bilibili", "哔哩哔哩", "腾讯视频", "爱奇艺", "优酷", "芒果tv", "抖音",
)


def _player_ui(text: str) -> str:
    t = str(text or "").lower()
    for w in PLAYER_WORDS:
        if w.lower() in t:
            return w
    return ""


# --------------------------------------------------------------------------
# 台词判据（只用来判「值不值得搬」）
# --------------------------------------------------------------------------
def _strip_speaker(text: str) -> tuple:
    """去掉每行的「张三：」前缀，返回 (正文, 去掉的行数)。"""
    rows = [x for x in str(text or "").replace("\r", "").split("\n")]
    out, n = [], 0
    for r in rows:
        m = RE_SPEAKER.match(r)
        if m:
            n += 1
            out.append(r[m.end():])
        else:
            out.append(r)
    return "\n".join(out), n


def _bare(text: str) -> str:
    """去标点、去空白的裸文本，用来比过场句和数字数。"""
    return RE_PUNCT.sub("", str(text or ""))


def shareability(text: str) -> dict:
    """这句话脱离原作品，还有没有分享性。

    返回 {level: pass|ask|low, score: 命中点数, cats: [(类名, 标签, 命中词)], why}。
    纯本地、0 token、可解释——每一项都能对着词表说出「凭什么是这一档」。
    """
    body, speakers = _strip_speaker(text)
    bare = _bare(body)
    if not bare:
        return {"level": "low", "score": 0, "cats": [], "bare": "",
                "why": "图内没字，脱离画面读不出任何东西"}

    cats = []
    for key, label, words in SIGNALS:
        hits = [w for w in words if w in bare]
        if hits:
            cats.append((key, label, hits[:4]))
    # 同类最多算 2 分：一句话里堆三个「其实/根本/永远」不等于三条独立信息
    score = sum(min(2, len(h[2])) for h in cats)

    # 过场句：裸文本命中，且整句短到不可能承载别的内容
    flat_hit = ""
    if len(bare) <= FLAT_MAX:
        for f in FLAT_LINES:
            if f in bare:
                flat_hit = f
                break

    if flat_hit and score < 2:
        return {"level": "low", "score": score, "cats": cats, "bare": bare, "flat": flat_hit,
                "why": f"过场对白「{flat_hit}」，剧情推进用，没有可转述的点"}

    if score >= 2:
        detail = "；".join(f"{label}：{'、'.join(h[2])}" for _, label, h in
                          [(c[0], c[1], c) for c in cats])
        return {"level": "pass", "score": score, "cats": cats, "bare": bare, "flat": "",
                "why": detail}
    if score == 1:
        label = cats[0][1]
        return {"level": "ask", "score": score, "cats": cats, "bare": bare, "flat": flat_hit,
                "why": f"只有一个信号（{label}：{'、'.join(cats[0][2])}），拿不准"}
    return {"level": "ask", "score": 0, "cats": cats, "bare": bare, "flat": "",
            "why": "没有可测的信号，交给模型按分享性判" +
                   ("" if speakers == 0 else f"（已剥掉 {speakers} 行说话人）")}


def hint_for(level: str) -> str:
    """给模型追加的判据（只加在判不准的那一档，pass 不必多花字）。"""
    if level != "ask":
        return ""
    return ("请按**分享性**判它：把台词单独拿出来、"
            "不知道原剧情的人看到，能不能看懂、有没有反应、值不值得转给别人。"
            "只在以下之一成立时才给 5 分以上：观点金句 / 涨知识 / 说清了一段前因后果 / "
            "已经被玩成梗的经典台词 / 情绪足够强。"
            "只是剧情推进的对白（问路、叫人、答应、道别、追问）一律 3 分以下。")


def has_punchline(text: str, lines: list = None) -> tuple:
    """旧接口保留：返回 (是否有分享性, 证据)。

    语义已从「有没有爆点」改成「有没有分享性」——level 为 pass 才算 True。
    外部若还有调用（工具脚本、旧测试），行为不变，只是判据更严。
    """
    r = shareability(text)
    return r["level"] == "pass", r["why"]


def screen(path: str, recon: dict | None = None, cfg: dict | None = None) -> dict:
    """判这张图是不是影视截图，以及要不要放行。

    recon 传 OCR 报告（含 boxes / size）；不传就只做黑边与画幅，精度会降一档。
    返回：
      hit        像不像影视截图
      hits       命中的画面判据（给人看的）
      score      命中几条（0–4）
      mode       当前档位
      action     pass | ask | low
      share      台词分享性的点数
      share_level pass | ask | low
      hint       给模型的追加判据（只在 ask 时非空）
      punch      兼容旧字段 = share_level == "pass"
      why / share_why  人话解释
      metrics    各项实测值，方便调阈值
      text_list  是否是一屏左对齐的文字列表（评论区/帖子），上层据此拒绝「影视截图」这个名义
    """
    o = _opts(cfg)
    out = {"hit": False, "hits": [], "score": 0, "mode": o["mode"], "action": "pass",
           "share": 0, "share_level": "", "share_cats": [], "hint": "", "text_list": False,
           "punch": False, "punch_why": "", "share_why": "", "why": "", "metrics": {}}
    if o["mode"] == "off" or not path:
        return out

    recon = recon or {}
    top, bot = _bar_ratio(path, o["dark"])
    left, right = _side_bars(path, o["dark"])
    ratio = _ratio(path)

    # 竖图直接排除：手机截图、微信聊天截图都是竖的，画幅这一条足以把它们和剧照分开。
    # 这条不做成配置项——"竖着的电影"不存在，留个开关只会让人关掉后误杀一堆聊天截图。
    if 0 < ratio < 1.05:
        out["metrics"] = {"ratio": round(ratio, 3), "excluded": "竖图"}
        return out

    wide, ratio_name = _is_wide(ratio, o["ratio_tol"])
    boxes = recon.get("boxes") or []
    # 字幕一定字数很少，OCR 常常判「质量不合格」而不把它拼进 recon.text。
    # 直接用 boxes 里的原文兜底，否则「有没有分享性」这一步永远看到空字符串。
    text = recon.get("text") or " ".join(str(b.get("text") or "") for b in boxes)
    chars = int(recon.get("chars") or len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text)))
    band = _subtitle_band(boxes, o["subtitle_band"])
    tl = _text_list(boxes, text)
    dm = _danmaku(boxes, recon.get("size"))
    player = _player_ui(text)

    # 强证据：真正说明「这是一帧视频画面」的东西。
    # 画幅单独放在 strong 之外——它是**辅助**：一张横图本来就可能是照片、海报、
    # 拼图，光看宽高比比不出任何事。以前把画幅算进 min_hits，一张 1.6:1 的
    # 无黑边图凑够三条就被判成剧照，等于拿「横着的图」当证据。
    strong = []
    letterbox = max(top, bot) >= o["black_bar"] or (top + bot) >= o["black_bar"] * 1.5
    if letterbox:
        strong.append(f"黑边 {top:.0%}/{bot:.0%}")
    # 左右黑边：宽画幅 + 底部有居中字幕，或者画幅本身超宽（≥2.0）。
    # 超宽是一个独立的实锤：2.2:1 / 2.35:1 的横图基本只可能是电影/动画片源，
    # 手机拍的、海报、拼图不会是这个比例。加这一条是因为字幕 OCR 会漏
    # （字被弹幕挤开、被水印盖住），只靠字幕的话同一部动画会时中时不中。
    side_box = max(left, right) >= o["black_bar"] * 1.5
    if side_box and wide and (band["ok"] or ratio >= 2.0):
        strong.append(f"左右黑边 {left:.0%}/{right:.0%}")
    if band["ok"]:
        strong.append(f"底部字幕 {band['rows']} 行·居中")
    if chars and chars < o["chars_below"] and 0 < len(boxes) <= o["boxes_max"]:
        strong.append(f"字少（{chars} 字 {len(boxes)} 框）")
    elif chars == 0 and letterbox:
        strong.append("整张无字")
    # 弹幕：满屏小字铺开，是「正在看视频」最硬的证据。它替代「字少」——
    # 一屏弹幕的截图字一点也不少，以前正是卡在「字少」这条上漏判的。
    if dm["ok"]:
        strong.append(f"满屏弹幕（{dm['boxes']} 框·纵跨 {dm['spread']:.0%}）")
    # 播放器 UI（弹幕开关/画质/倍速/平台水印）命中就是一条实锤
    if player:
        strong.append(f"播放器「{player}」")

    hits = list(strong)
    if wide:
        hits.append(f"画幅 {ratio_name}")
    out["score"] = len(strong)
    out["hits"] = hits
    # 判定口径：凑够 min_hits 条强证据；或者「有播放器实锤 + 至少一条画面证据」；
    # 或者「满屏弹幕 + 黑边」——后两种都是明确的视频截图，不该因为少一条就放过。
    out["hit"] = (len(strong) >= o["min_hits"]
                  or (bool(player) and len(strong) >= 1)
                  or (dm["ok"] and letterbox)
                  or (side_box and wide and (band["ok"] or ratio >= 2.0)))
    out["metrics"] = {"top": round(top, 3), "bottom": round(bot, 3),
                      "left": round(left, 3), "right": round(right, 3), "ratio": round(ratio, 3),
                      "chars": chars, "boxes": len(boxes), "band": band,
                      "danmaku": dm, "player": player, "text_list": tl,
                      "ratio_name": ratio_name}
    # 一屏左对齐的文字列表（评论区 / 帖子 / 动态）= 把别人的话截下来，不是影视画面。
    # 不跟「底部字幕」妥协：列表最下面那一行照样居中、够宽，带字幕的判据也会点头，
    # 真按「有字幕就算剧照」放行，等于这个否决从来没生效。
    out["text_list"] = bool(tl.get("ok"))
    if tl.get("ok"):
        out["hit"] = False
        out["why"] = f"文字列表截图（{tl['why']}）：是评论区/帖子，不是影视画面"
        return out
    if not out["hit"]:
        return out

    # ---- 是剧照：只看台词判值不值得搬
    if o["mode"] == "drop":
        out.update({"action": "low", "share_level": "low",
                    "why": "影视截图（drop 档直接压分）"})
        return out

    # 台词只看**底部字幕**，不看弹幕。
    # 弹幕是别人的吐槽，不是这一帧的内容；以前把满屏弹幕一起喂给「分享性」，
    # 结果「玄骨还在发力」这种弹幕梗把一张纯看剧截图抬成了 6 分。
    subtitle = str(band.get("text") or "").strip() if band.get("ok") else ""
    if dm["ok"] or player:
        # 满屏弹幕 / 播放器界面 = 群友正在看剧的实时截图，不是一张值得单传的剧照。
        # 这一档只认「台词本身够硬」（至少两条分享性信号）才放行；
        # 「说不准」不再交给云端——云端看得见弹幕，十有八九会按弹幕梗给 5-6 分。
        if not subtitle:
            out.update({"action": "low", "share_level": "low",
                        "share_why": "满屏弹幕/播放器界面，底部没有可读的字幕",
                        "why": "视频截图：只有弹幕和播放器界面，没有可转述的台词"})
            out["punch"] = False
            out["punch_why"] = out["share_why"]
            return out
        r = shareability(subtitle)
        if r["level"] != "pass":
            out["share"] = r["score"]
            out["share_level"] = r["level"]
            out["share_why"] = r["why"]
            out["punch"] = False
            out["punch_why"] = r["why"]
            out.update({"action": "low",
                        "why": f"视频截图，台词没有分享性（{r['why']}）→ 压到 {o['low_cap']:g} 分"})
            return out
        out["share"] = r["score"]
        out["share_level"] = r["level"]
        out["share_cats"] = [[c[0], c[1], c[2]] for c in r["cats"]]
        out["share_why"] = r["why"]
        out["punch"] = True
        out["punch_why"] = r["why"]
        out.update({"action": "pass", "why": f"视频截图但台词本身够硬（{r['why']}）"})
        return out

    r = shareability(subtitle or text)
    out["share"] = r["score"]
    out["share_level"] = r["level"]
    out["share_cats"] = [[c[0], c[1], c[2]] for c in r["cats"]]
    out["share_why"] = r["why"]
    out["punch"] = r["level"] == "pass"        # 兼容旧字段：以前叫「有爆点」
    out["punch_why"] = r["why"]
    if r["level"] == "low":
        out.update({"action": "low", "why": f"像影视截图但没分享性（{r['why']}）"})
    elif r["level"] == "ask":
        out.update({"action": "ask", "hint": hint_for("ask"),
                    "why": f"像影视截图，台词判不准（{r['why']}）→ 不压分，交模型判"})
    else:
        out.update({"action": "pass", "why": f"影视截图且有分享性（{r['why']}）"})
    return out


def status(cfg: dict | None = None) -> dict:
    o = _opts(cfg)
    words = sum(len(w) for _, _, w in SIGNALS)
    return {"opts": o, "flat_lines": len(FLAT_LINES), "signal_words": words,
            "signal_kinds": [label for _, label, _ in SIGNALS],
            "flat_sample": list(FLAT_LINES[:10])}


# --------------------------------------------------------------------------
# 自测：台词部分纯函数，不需要图
# --------------------------------------------------------------------------
if __name__ == "__main__":
    print("== 台词分享性 ==")
    for t in (
        "你再说一遍？",
        "我们走吧",
        "你先回去",
        "其实人活着就是为了争一口气，你越怕什么就越来什么。",
        "后来我才知道，那天他根本没来。",
        "这个原理叫做巴甫洛夫条件反射，狗听到铃声就开始分泌唾液。",
        "我靠，原来这玩意儿是这么用的？",
        "人生就是这样，你想要的东西，永远在别人手里。",
        "张三：闭嘴，你再多说一个字我让你后悔。",
        "我看见了",
        "？？？？",
    ):
        r = shareability(t)
        print(f"  [{r['level']:<4}] {r['score']} 点  {t[:34]:36s} {r['why']}")
