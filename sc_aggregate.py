"""连发聚合（第 3 条）：把同一个人的一梭子消息当成一条「史」。

逐条判的问题不是费钱，是**漏判**：一个人发了 2 张图 + 几句吐槽配文，
拆开看每张图都没头没尾，单条分全在 3 分上下；合成一条看，
「图 + 配文 + 前后文」才成立，分数才上得去。

触发条件（2026-11-28 定稿）：**必须有图片消息才开窗**。
  · 纯文字自己不触发聚合，当场逐条判——「哎」这种碎片起个窗口没意义。
  · 一旦有图开了窗，窗口内同一个人发的相关文字讨论会并进这一包，
    跟图一起判、一起发，不丢也不各自直判。
  · 别人插的话只记为 context 喂裁判，**永不发布**。

窗口只按「这一条现在完不完整」定，不猜这个人是搬运还是原创（2026-12-14 取消）：
  · 有图有配文 = 已经能独立成立 → 静默 gap_done（8 秒）就发，别拖着；
  · 只有图、没有配文 = 明显还在等解释 → image_wait_gap（10 秒）到期才发。
条数上限（max_parts）/ 时间上限（max_window）是两个独立可配参数，默认 0 = 不限制：
等这个人这一梭子发完（静默到期、或两条间隔超过 join_gap）再整包结清；用户设了上限就按上限提前结清。

「两条还算不算同一梭子」由 join_gap（90 秒）封顶：隔一分半以上的两条，
即使同一个人，也已经是另一件事了。

一包到底是不是「一条史」，由判定端看画面与配文的关系决定（提示词里的成套判据）。
聚合器只把「可能有关」的先放在一起：有图才开窗、只合同一个人、
相邻两条各自完整且配文不像就拆开；纯图没配文的连发（同一梭子，例如两张二次元美图中间隔一张）
不再硬拆，直接并成同一包／同一 cid 交给判定端联合判定判分（第 20 条）——
本地没有视觉模型，判不出真关系，宁可交给判定端，也不在这里替它下结论。
"""
from __future__ import annotations

import hashlib
import time

# 会被当「有实质内容」的段类型（决定单条是否已经完整、不必再等）
_MEDIA = ("image", "mface")


def _warn(msg: str) -> None:
    """静默失败也要留痕，但日志系统本身坏了不能在这里再炸一次。"""
    try:
        from sc_bus import emit_log
        emit_log(msg)
    except Exception:  # noqa: BLE001
        pass


def _opts(cfg: dict | None) -> dict:
    """唯一读取点。跟 keywords 那次教训一样，别在流水线里再读一遍配置。"""
    a = ((cfg or {}).get("aggregate") or {})
    return {
        "enabled": bool(a.get("enabled", True)),
        # 有图有配文：这一条已经能独立成立，静默这么久就发，别拖着。
        "gap_done": max(2.0, float(a.get("gap_done", 8) or 8)),
        # 只有图没有配文：明显还在等解释，给它更长的窗口。
        "image_wait_gap": max(2.0, float(a.get("image_wait_gap", 10) or 10)),
        # 两条之间最长还算同一梭子。隔一分半以上，同一个人也是另一件事了。
        "join_gap": max(10.0, float(a.get("join_gap", 90) or 90)),
        # 2026-12-23 第 5 条：条数上限 / 时间上限恢复成两个独立可配参数，代码层不写死。
        # 0 = 不限制（默认，等这一梭子发完再结清）；>0 由用户自己设置上限。
        "max_parts": max(0, int(a.get("max_parts", 0) or 0)),
        "max_window": max(0.0, float(a.get("max_window", 0) or 0)),
        # 一包最多几张图：一个人甩九张「史」，九张挤成一条会被判成「内容杂乱」。
        # 拆开各自判，分数才准；一个史本来也很少超过 4 张。
        "max_images": max(1, int(a.get("max_images", 4) or 4)),
        # 「图 + 自己的配文」= 一条自足的史。相邻两条都是这种形态 → 多半是
        # 搬运的人在连着发好几个不同的史，不该揉成一包。
        "split_complete": bool(a.get("split_complete", True)),
        "split_text_chars": max(2, int(a.get("split_text_chars", 12) or 12)),
        # 两条「图+配文」的配文如果说的是一回事（同一段话、同一个梗），
        # 那多半是同一个史分几条发，不该拆。相似度到这个数就并包（0=不比）。
        "split_similar_max": max(0.0, min(1.0, float(a.get("split_similar_max", 0.55)
                                                    if a.get("split_similar_max") is not None else 0.55))),
        "same_sender_only": bool(a.get("same_sender_only", True)),
        "context_enabled": bool(a.get("context_enabled", True)),
        "context_max_msgs": max(0, int(a.get("context_max_msgs", 6) or 6)),
        "context_chars": max(0, int(a.get("context_chars", 400) or 400)),
        "persist": bool(a.get("persist", True)),
        # ---- 2026-12-15 第 13 条：省 token 两道闸 ----
        # 闸 A：集中搬运型连发（一个人一次甩出很多互不相同的史）→ 整包转审核群，
        # 不逐条调云端。阈值：条数 > flood_min_parts 且本地估计「能转发」的不同史
        # 数量 > flood_distinct_max。
        "flood_enabled": bool(a.get("flood_enabled", True)),
        "flood_min_parts": max(2, int(a.get("flood_min_parts", 10) or 10)),
        "flood_distinct_max": max(1, int(a.get("flood_distinct_max", 3) or 3)),
        "flood_cooldown_min": max(0, int(a.get("flood_cooldown_min", 10) or 0)),
        # 闸 B：同条/同种/同类史（超过 same_min_parts 条，本地指纹判为同一串）→
        # 整串只判一次，共用代表分；二分探测相似度，最多 bisect_max_calls 次。
        "same_enabled": bool(a.get("same_enabled", True)),
        "same_min_parts": max(2, int(a.get("same_min_parts", 6) or 6)),
        "same_sim_hi": max(0.0, min(1.0, float(a.get("same_sim_hi", 0.75)))),
        "same_sim_lo": max(0.0, min(1.0, float(a.get("same_sim_lo", 0.45)))),
        "bisect_max_calls": max(1, int(a.get("bisect_max_calls", 4) or 4)),
    }


def _segs_of(evt) -> list:
    return evt.get("message") or []


def _has_media(evt) -> bool:
    for s in _segs_of(evt):
        if isinstance(s, dict) and s.get("type") in _MEDIA:
            return True
        if isinstance(s, dict) and s.get("type") == "forward":
            return True
    return False


def _text_of(evt) -> str:
    bits = []
    for s in _segs_of(evt):
        if isinstance(s, dict) and s.get("type") == "text":
            bits.append(str((s.get("data") or {}).get("text") or ""))
    return " ".join(b.strip() for b in bits if b.strip()).strip()


def _n_media(evt) -> int:
    return sum(1 for s in _segs_of(evt)
               if isinstance(s, dict) and (s.get("type") in _MEDIA or s.get("type") == "forward"))


def _shingles(text: str, n: int = 2) -> set:
    t = "".join(str(text or "").split())
    if len(t) < n:
        return {t} if t else set()
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def _similar(a: str, b: str) -> float:
    """两条配文有多像（字符 2-gram Jaccard）。"""
    x, y = _shingles(a), _shingles(b)
    if not x or not y:
        return 0.0
    return len(x & y) / len(x | y)


def _complete(evt, min_chars: int = 12) -> bool:
    """「图 + 自己的配文」= 一条能独立成立的史。

    一条一图配一句、连着发五条，就是五个史（每条自己都完整）；
    一张图 + 后面跟着聊，配文往往很短甚至没有——那种更像同一件事，要并进一包。
    2026-12-19 第 3 条：单条消息自带 ≥2 张图（多图/九宫格/图文混排）也直接算独立一条——
    以前只认配文字数（≥8/12 字），搬运型连发里每条「单条多图/图文混排」配文短或没配文，
    全被判成「不完整」焊成一包：前两条被合在一起、后面几条跟着没发出去。
    """
    n = _n_media(evt)
    if n <= 0:
        return False
    if n >= 2:
        return True
    return len(_text_of(evt)) >= max(2, int(min_chars))


def _evt_img_sigs(evt) -> list:
    """一条消息的图片指纹（本地 0 token）：优先 file/url/id 字符串，太长取哈希。"""
    out = []
    for s in _segs_of(evt):
        if isinstance(s, dict) and s.get("type") in _MEDIA:
            d = s.get("data") or {}
            raw = str(d.get("file") or d.get("url") or d.get("id") or "")
            if raw:
                if len(raw) > 200:
                    raw = "h:" + hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()
                out.append(raw)
    return out


def _evt_forward(evt) -> bool:
    return any(isinstance(s, dict) and s.get("type") in ("forward", "node")
               for s in _segs_of(evt))


def _evt_forwardable(evt, cfg: dict, o: dict) -> bool:
    """「这条估计能转发」的本地代理（0 token，保守口径）。

    不调云端、不看画面：有内容（图或够长的文字）、没命中广告/敏感词/窄硬规则
    就当"可能能转发"。只用于集中搬运闸的计数，宁可漏触发也别误触发。
    """
    try:
        if _evt_forward(evt):
            return True
        txt = _text_of(evt)
        has_img = bool(_evt_img_sigs(evt))
        if not has_img and len("".join(txt.split())) < 12:
            return False
        if txt:
            try:
                import sc_lex
                if sc_lex.ad_hit(txt, cfg or {}).get("hit"):
                    return False
                if sc_lex.sensitive_hit(txt).get("words"):
                    return False
            except Exception:  # noqa: BLE001
                pass
            try:
                import sc_safety
                if sc_safety.hard_hits(txt, cfg or {}):
                    return False
            except Exception:  # noqa: BLE001
                pass
        return True
    except Exception:  # noqa: BLE001
        return True


def _pair_same(a, b, o: dict) -> bool:
    """两条源消息是不是「同一条/同种/同类史」（本地相似度，0 token）。

    规则：
      · 两边都有像样配文：字符 bigram 相似度 ≥ same_sim_hi → 同；
        < same_sim_lo → 只在图片指纹相同（同一张图重复发）时算同；灰区同理只看图。
      · 没有配文：只能看图片指纹是否相同；不同则无法证明同类 → 不算同。
    这是保守的「同」：拿不准就各判各的，不把不同内容硬继承同一份分数。
    """
    ta, tb = _text_of(a), _text_of(b)
    ia, ib = set(_evt_img_sigs(a)), set(_evt_img_sigs(b))
    same_img = bool(ia & ib)
    if ta and tb:
        ts = _similar(ta, tb)
        if ts >= o["same_sim_hi"]:
            return True
        return same_img
    if ia and ib:
        return same_img
    return False


def _series_same(evts: list, o: dict) -> bool:
    """二分探测整串是否同一条/种/类史；最多 bisect_max_calls 次本地比较。

    先比首尾：同 → 整段同；异 → 中点切两半递归，仅对两半都同且代表还同的才认。
    探测次数超上限按「不同」处理（走正常逐包判定，宁可贵一点不误继承）。
    """
    n = len(evts)
    if n < 2:
        return False
    cap = max(1, int(o.get("bisect_max_calls", 4) or 4))
    probes = [0]

    def same(i, j) -> bool:
        probes[0] += 1
        return _pair_same(evts[i], evts[j], o)

    def homog(lo: int, hi: int) -> bool:
        ln = hi - lo
        if ln <= 1:
            return True
        if probes[0] >= cap:
            return False
        if same(lo, hi - 1):
            return True
        if ln == 2:
            return False
        mid = (lo + hi) // 2
        if not homog(lo, mid):
            return False
        if not homog(mid, hi):
            return False
        if probes[0] >= cap:
            return False
        return same(lo, mid)

    return homog(0, n)


def _group_events(evts: list, o: dict) -> list:
    """正常的拆包分组：按「消息边界 / 内容独立性」拆成 A/B/C 各自的独立内容。

    2026-12-22 需求 7（连发多条独立判定）：一包可能同时含
      · A 多图内容（多条图凑成一条 / 一条消息多张图）
      · B 单图或单条文字段（独立一条）
      · C 图片 + 文字消息联合成套
    这里只做**保守的本地边界切分**，每组自己产出一个事件 → 各自一个 cid；
    判「是不是同一件事」仍交给判定端，但不允许再把互不相关的几条揉进同一 cid。
    老规则：图满 max_images / 上一条完整且配文不像就另起。
    新增：当前组已经是完整内容（图+配文）时，后面跟来的**够长的独立文字消息**
    （≥ split_text_chars，且和组内文字不像重复）另起 B 组；
    与图相邻的短配文（哈哈哈/绷不住了）仍并进 C 组。
    """
    groups, cur, imgs_in = [], [], 0
    for e in evts:
        if cur:
            start = False
            if imgs_in >= o["max_images"]:
                start = True
            elif o["split_complete"] and _complete(e, o["split_text_chars"]):
                for p in cur:
                    if not _complete(p, o["split_text_chars"]):
                        continue
                    same = (o["split_similar_max"] > 0
                            and _similar(_text_of(p), _text_of(e)) >= o["split_similar_max"])
                    if not same:
                        start = True
                        break
            # 需求 7：单独的成段文字（没有图）在「当前组已经完整」时自成一条 B。
            # 放成一条独立 cid 才不会被前一条图的分类/分数连坐。
            if (not start and o["split_complete"] and _n_media(e) == 0
                    and _text_of(e) and len(_text_of(e)) >= o["split_text_chars"]):
                _cur_done = any(_complete(p, o["split_text_chars"]) for p in cur)
                if _cur_done:
                    _ct = " ".join(_text_of(p) for p in cur)
                    _same_txt = (o["split_similar_max"] > 0
                                 and _similar(_text_of(e), _ct) >= o["split_similar_max"])
                    if not _same_txt:
                        start = True
            # 需求 7：当前组只有独立文字（B，没有任何图），后面来的带图消息自成一条
            # （C / A），不能把文字段和下一张图焊在一起。
            if (not start and _n_media(e) > 0
                    and not any(_n_media(p) > 0 for p in cur)):
                start = True
            # 2026-12-23 第 20 条：连续多张纯图（二次元美图/三次元美图连发）不再按
            # 「没配文就各成一条」硬拆——本地看不见画面，硬拆会把同一套/同类的多张图
            # 拆成好几个 cid，各自判分、互不相关。现在整梭子纯图并成一包（受 max_images
            # 上限约束），由判定端看画面后联合判定、一起打分。
            # 一条消息自带多图仍算一套、不拆；不同类别的多图如何分 cid 交给判定端。
            if start:
                groups.append(cur)
                cur, imgs_in = [], 0
        cur.append(e)
        imgs_in += _n_media(e)
    if cur:
        groups.append(cur)
    return groups


class Aggregator:
    """按 (群, 发送者) 分组的时间窗缓冲。

    线程模型：所有方法都在调度线程 + WS 线程里调，内部一把锁够了。
    """

    def __init__(self, cfg_getter):
        import threading
        self._cfg_getter = cfg_getter
        self._lock = threading.RLock()
        self._bufs: dict = {}
        self._store = None
        # 集中搬运闸的冷却：key → 上次整包转审核群的时间戳
        self._flood_last: dict = {}

    # ---------------------------------------------------------------- 持久化
    def bind_store(self, save, load, clear):
        """把落库能力注入进来（避免 sc_aggregate 反向 import shicurator）。

        save(key, rec)  /  load() -> list[rec]  /  clear(key)
        """
        self._store = {"save": save, "load": load, "clear": clear}

    def restore(self) -> int:
        if not self._store:
            return 0
        try:
            recs = self._store["load"]()
        except Exception:  # noqa: BLE001
            return 0
        now = time.time()
        n = 0
        with self._lock:
            for rec in recs or []:
                try:
                    buf = {"key": rec["key"], "group": rec["group"], "sender": rec["sender"],
                           "first_ts": float(rec.get("first_ts") or now),
                           "last_ts": float(rec.get("last_ts") or now),
                           "evts": list(rec.get("evts") or []),
                           "context": list(rec.get("context") or [])}
                except Exception:  # noqa: BLE001
                    continue
                if not buf["evts"]:
                    continue
                # 重启后不等满窗口：把时间戳前移到「已经静默够久」，下一 tick 立刻处理
                buf["last_ts"] = min(buf["last_ts"], now - 3600)
                self._bufs[buf["key"]] = buf
                n += 1
        return n

    def _persist(self, buf) -> None:
        if not self._store or not self._opts()["persist"]:
            return
        try:
            self._store["save"](buf["key"], buf)
        except Exception as exc:  # noqa: BLE001
            # 落盘失败不会当场出事，但重启后这个窗口的去重记忆就没了，
            # 同一梭子会被重发一次。不吵，但必须留痕。
            _warn(f"[aggregate] 连发窗口落盘失败（重启后可能重发同一梭子）：{exc}")

    def _forget(self, key) -> None:
        if self._store:
            try:
                self._store["clear"](key)
            except Exception:  # noqa: BLE001
                pass

    def _opts(self) -> dict:
        return _opts(self._cfg_getter())

    # ---------------------------------------------------------------- 入口
    def feed(self, evt: dict, skip: bool = False, ts: float | None = None) -> list:
        """喂一条消息。返回「现在就该处理」的事件列表。

        触发条件（2026-11-28 定稿）：**窗口里必须已经有图片消息**，
        连发聚合才成立。纯文字不自己开窗：
          · 带图 → 开窗 / 并入 / 续窗
          · 纯文字 + 已有带图窗口 → 并进去当配文，窗口转 slow 等后续图
          · 纯文字 + 没有图片窗口 → 当场放行，逐条判（用户明确不要纯文字聚合）
        skip=True 是强制直通逃生口，调用方明确不参与聚合时用。
        ts=原始发送时间（秒）。启动补采离线期间的历史时用：消息是几分钟前
        甚至几小时前发的，如果按「现在」算，几十条不同人的消息会在一瞬间
        全被当成连发并成一包；用真实时间戳，隔了几分钟的就不会误并。
        """
        o = self._opts()
        if not o["enabled"] or skip:
            return [evt]

        has_media = _has_media(evt)
        group = int(evt.get("group_id") or 0)
        sender = int(evt.get("user_id") or 0)
        # 补采时用历史时间戳：间隔算的是「当初真实隔了多久」，不是「刚才一口气灌进来」
        now = float(ts) if ts else time.time()
        out = []

        with self._lock:
            key = (group, sender) if o["same_sender_only"] else (group, 0)
            buf = self._bufs.get(key)

            # 补采的旧消息撞上实时窗口：别把「几小时前那张图」并进「刚刚这张图」，
            # 那会把两条无关的史焊成一条，还会让 span 变成负数。各走各的。
            if ts and buf is not None and float(buf.get("last_ts") or 0) > now + 1:
                return [evt]


            # 别人的消息：记进所有活跃 buffer 的 context，然后原样放行
            if o["context_enabled"] and o["context_max_msgs"] > 0:
                txt = _text_of(evt)
                if txt:
                    for other_key, other in list(self._bufs.items()):
                        if other_key == key:
                            continue
                        if int(other.get("group") or 0) != group:
                            continue
                        nick = ((evt.get("sender") or {}).get("card")
                                or (evt.get("sender") or {}).get("nickname") or "")
                        other["context"].append({"who": nick[:12], "text": txt[:120],
                                                 "ts": now})
                        if len(other["context"]) > o["context_max_msgs"]:
                            del other["context"][:-o["context_max_msgs"]]
                        self._persist(other)

            if not has_media:
                # 纯文字只在「已经有一个带图窗口」时搭便车当配文。
                # 没有图片窗口就当场放行：别让「哎」这种碎片自己起个 90 秒窗口。
                if buf is None or not any(_has_media(e) for e in buf["evts"]):
                    return [evt]
                gap = now - buf["last_ts"]
                if gap > o["join_gap"]:
                    out.extend(self._flush(buf, f"配文间隔 {gap:.0f}s 超过窗口"))
                    return out + [evt]
                buf["evts"].append(evt)
                buf["last_ts"] = now
                self._persist(buf)
                if o["max_parts"] and len(buf["evts"]) >= o["max_parts"]:
                    out.extend(self._flush(buf, f"已满 {o['max_parts']} 条"))
                return out

            # ---- 带图：开窗 / 并入 ----
            if buf is None:
                # 第一条：只起缓冲，不判
                buf = {"key": key, "group": group, "sender": sender,
                       "first_ts": now, "last_ts": now, "evts": [evt], "context": []}
                self._bufs[key] = buf
                self._persist(buf)
                return []

            gap = now - buf["last_ts"]
            # 两条之间最多隔 join_gap（90 秒）：第一张图后隔几十秒的第二张图
            # 仍算同一梭子（灵笼双图案例：两图隔约 60 秒）；隔一分半以上就不等了。
            if gap > o["join_gap"]:
                out.extend(self._flush(buf, f"间隔 {gap:.0f}s 超过窗口"))
                buf = {"key": key, "group": group, "sender": sender,
                       "first_ts": now, "last_ts": now, "evts": [evt], "context": []}
                self._bufs[key] = buf
                self._persist(buf)
                return out

            # 2026-12-15：不在 feed 里急着按「满 max_images / 上一条完整」拆包，
            # 先整梭子攒完（静默到期 / 两条间隔超过 join_gap），在 _flush 里统一过两道省 token 闸
            # （集中搬运型连发 → 整包转审核；同条/同种/同类史 → 整串只判一次），
            # 闸都没触发时再按老规则拆。不设条数 / 时长上限，不会中途截断一梭子。
            buf["evts"].append(evt)
            buf["last_ts"] = now
            self._persist(buf)
            if o["max_parts"] and len(buf["evts"]) >= o["max_parts"]:
                out.extend(self._flush(buf, f"已满 {o['max_parts']} 条"))
            return out

    def tick(self) -> list:
        """定时调用（建议 1 秒一次）：把到期的 buffer flush 成合并事件。

        到期只看「这一条现在完不完整」，不猜发送者是搬运还是原创：
          · 有图有配文 → 已经能独立成立，静默 gap_done 秒就发；
          · 只有图、没有配文 → 还在等解释，等满 image_wait_gap 秒。
        不设条数 / 时长上限：只要人还在连续发就继续接着，静默到期才整包结清。
        """
        o = self._opts()
        now = time.time()
        out = []
        with self._lock:
            for key, buf in list(self._bufs.items()):
                if not buf:
                    continue
                idle = now - buf["last_ts"]
                age = now - buf["first_ts"]
                # 包内有没有配文——这是唯一判据（图 + 文 = 一条完整内容）。
                # 纯文字不自己开窗，所以这里为空一定是「只有图」。
                has_text = any(_text_of(e) for e in buf["evts"])
                wait = o["gap_done"] if has_text else o["image_wait_gap"]
                if idle >= wait:
                    out.extend(self._flush(
                        buf, f"{'图文齐' if has_text else '纯图'}静默 {idle:.0f}s"))
                elif o["max_window"] and age >= o["max_window"]:
                    out.extend(self._flush(buf, f"到上限 {age:.0f}s"))
        return out

    def flush_all(self, why: str = "退出前结清") -> list:
        with self._lock:
            out = []
            for b in list(self._bufs.values()):
                if b:
                    out.extend(self._flush(b, why))
        return out

    def pending(self) -> int:
        with self._lock:
            return sum(1 for b in self._bufs.values() if b)

    # ---------------------------------------------------------------- 合并
    def _flush(self, buf, why: str = "") -> list:
        """把一个 buffer 结清：先过两道省 token 闸，没触发再按老规则拆包。

        闸 A（集中搬运型连发）：parts > flood_min_parts 且本地估计能转发的
        不同史 > flood_distinct_max → 整包合成一条事件（下游转审核群，不调云端）。
        闸 B（同条/同种/同类史）：parts > same_min_parts 且本地二分判为同一串
        → 整串合成一条事件，只判一次、共用代表分。
        最后才走正常拆包（按消息边界 / max_images）。
        """
        evts = buf["evts"]
        self._bufs.pop(buf["key"], None)
        self._forget(buf["key"])
        o = self._opts()
        cfg = self._cfg_getter() or {}

        segs, n_text, n_img = [], 0, 0
        for e in evts:
            for s in _segs_of(e):
                if not isinstance(s, dict):
                    continue
                t = s.get("type")
                if t == "text":
                    n_text += 1
                elif t in _MEDIA:
                    n_img += 1
                segs.append(s)

        base = dict(evts[0])
        # 2026-12-22 需求 7：不再往每个子事件里塞「整包所有段」。
        # 以前 _bundle_segs 带着整包内容，任意一条被隔离时会把同批无关的 A/B/C
        # 一起下载打包发审核群——那就是连坐。现在每条独立 cid 只带自己的内容
        # （_emit_group 里按组重设；下游 _bundle_review_nodes 只看 evt["message"]）。
        parts = len(evts)
        agg = {
            "parts": parts,
            "images": n_img,
            "texts": n_text,
            "has_text": n_text > 0,
            "span": round(max(0.0, buf["last_ts"] - buf["first_ts"]), 1),
            "why": why,
            "context": list(buf.get("context") or []),
            # 这一包里有没有合并聊天记录卡。有 = 一张卡就是一条史（拆开没意义）；
            # 没有 = 同一个人连甩的几条，互不相干的可能性更大。判定端靠它决定
            # 「整组同进同退」要不要生效（2026-12-14 用户纠正：不相干的几条不许一刀切）。
            "forward": any(isinstance(s, dict) and s.get("type") in ("forward", "node")
                           for s in segs),
        }
        key = buf.get("key") or (int(base.get("group_id") or 0),
                                 int(base.get("user_id") or 0))

        # ---- 闸 A：集中搬运型连发 → 整包转审核群 ----
        if o["flood_enabled"] and parts > o["flood_min_parts"]:
            reps = []
            for e in evts:
                if not _evt_forwardable(e, cfg, o):
                    continue
                if any(_pair_same(e, r, o) for r in reps):
                    continue
                reps.append(e)
            distinct = len(reps)
            if distinct > o["flood_distinct_max"]:
                now_ts = time.time()
                last = float(self._flood_last.get(key) or 0.0)
                if now_ts - last >= o["flood_cooldown_min"] * 60:
                    self._flood_last[key] = now_ts
                    a = dict(agg)
                    a["flood"] = {
                        "parts": parts,
                        "distinct": distinct,
                        "previews": [
                            (_text_of(e)[:24] or f"[{max(1, _n_media(e))} 图]")
                            for e in evts[:10]],
                    }
                    ev = dict(base)
                    ev["message"] = segs
                    ev["_agg"] = a
                    _warn(f"[aggregate] 集中搬运型连发：{parts} 条 / 本地估计能转发的"
                          f"不同史 {distinct} 个（>{o['flood_distinct_max']}）→ 整包转审核群，"
                          f"不调云端")
                    return [ev]

        # ---- 闸 B：同条/同种/同类史 → 整串只判一次（共用代表分）----
        if o["same_enabled"] and parts > o["same_min_parts"] and _series_same(evts, o):
            a = dict(agg)
            a["same_series"] = True
            ev = dict(base)
            ev["message"] = segs
            ev["_agg"] = a
            _warn(f"[aggregate] 同条/同种/同类史：{parts} 条本地二分判为同一串 → "
                  f"整串只判一次、共用代表分")
            return [ev]

        # ---- 正常拆包：A/B/C 各自独立成一个事件 → 各自一个 cid ----
        # batch 记录「同一次连发里的第几条/共几条」，只用于转发时判断是否并入同一张卡
        # 与界面展示；判定、隔离、投放全都按各自 cid 走，互不连坐（需求 7）。
        out = []
        groups = _group_events(evts, o)
        total = len(groups)
        for gi, g in enumerate(groups, 1):
            out.extend(self._emit_group(g, agg, o,
                                        batch={"of": gi, "total": total} if total > 1 else None))
        return out

    def _emit_group(self, evts: list, agg: dict, o: dict, batch: dict | None = None) -> list:
        """把一组源消息按消息边界 / max_images 切成「一条独立内容」的事件。

        每个事件只携带自己的内容（message / _bundle_segs 不再跨组泄漏），
        下游 process_source_event 会给它建独立 raw_messages + candidate_pool cid。
        """
        segs, n_text, n_img = [], 0, 0
        for e in evts:
            for s in _segs_of(e):
                if not isinstance(s, dict):
                    continue
                t = s.get("type")
                if t == "text":
                    n_text += 1
                elif t in _MEDIA:
                    n_img += 1
                segs.append(s)
        base = dict(evts[0])
        a = dict(agg)
        a.update({
            "parts": len(evts),
            "images": n_img,
            "texts": n_text,
            "has_text": n_text > 0,
            "forward": any(isinstance(s, dict) and s.get("type") in ("forward", "node")
                           for s in segs),
        })
        if batch:
            a["batch"] = dict(batch)
        cap = o["max_images"]
        if n_img > cap:
            # 按「消息边界」切，不按总图数硬切。
            # 用户 2026-12-14 的原话：一个人连发四个史（每个史两三张图），
            # 硬切会把两个史切进同一组——判的时候一张露点，无关的那几张一起被带走。
            # 一条消息自己的图仍按 cap 切（九图连发那种只能这么切）。
            blocks, orphan = [], []
            for e in evts:
                mp = [s for s in _segs_of(e)
                      if isinstance(s, dict) and s.get("type") in _MEDIA]
                op = [s for s in _segs_of(e)
                      if not (isinstance(s, dict) and s.get("type") in _MEDIA)]
                if mp:
                    blocks.append((e, op, mp))
                elif op:
                    orphan.extend(op)      # 纯文字消息的配文，别在拆包时丢掉
            chunks = []
            for e, op, mp in blocks:
                for i in range(0, len(mp), cap):
                    chunks.append((e, op if i == 0 else [], mp[i:i + cap]))
            if orphan and chunks:
                chunks[0] = (chunks[0][0], orphan + chunks[0][1], chunks[0][2])
            total = len(chunks)
            out = []
            for k, (e, ops, chunk) in enumerate(chunks, 1):
                ev = dict(base)
                ev["message"] = ops + chunk
                ev["_bundle_segs"] = [list(ev["message"])]
                # 每一页记下「自己来自哪条消息」。一个人连发三张聊天记录卡时，
                # 三张卡拆出来的页必须各用各的 message_id，否则会被当成同一张卡、
                # 一条出问题其余全被隔离（2026-12-14）。
                if e.get("message_id"):
                    ev["_origin_mid"] = int(e["message_id"])
                aa = dict(a)
                aa["images"] = len(chunk)
                aa["split"] = {"of": k, "total": total}
                ev["_agg"] = aa
                out.append(ev)
            return out

        base["message"] = segs
        base["_bundle_segs"] = [list(segs)]
        base["_agg"] = a
        return [base]


def context_text(agg: dict, cfg: dict | None = None) -> str:
    """把 context 拼成一段给裁判看的参考文本。截断由配置控制。"""
    o = _opts(cfg)
    if not agg or not o["context_enabled"]:
        return ""
    rows = agg.get("context") or []
    if not rows:
        return ""
    bits = []
    used = 0
    for r in rows[-o["context_max_msgs"]:]:
        line = f"{r.get('who') or '别人'}：{(r.get('text') or '').strip()}"
        if not line:
            continue
        if used + len(line) > o["context_chars"]:
            break
        bits.append(line)
        used += len(line)
    return "\n".join(bits)


def agg_brief(agg: dict) -> str:
    """日志/证据用的一句话。"""
    if not agg:
        return ""
    parts = int(agg.get("parts", 1) or 1)
    imgs = int(agg.get("images", 0) or 0)
    texts = int(agg.get("texts", 0) or 0)
    if parts <= 1:
        tag = "单条"
    elif imgs and texts:
        tag = "图文成套"
    elif imgs:
        tag = "纯图"
    else:
        tag = "纯文"
    return (f"{tag} {parts} 条（{imgs} 图 "
            f"{texts} 文，跨度 {agg.get('span', 0)}s）")


# --------------------------------------------------------------------------
# 自测：纯内存，不碰网络与数据库
# --------------------------------------------------------------------------
if __name__ == "__main__":
    CFG = {"aggregate": {"enabled": True, "gap_done": 8, "image_wait_gap": 10,
                         "join_gap": 90,
                         "max_images": 4, "split_complete": True,
                         "split_text_chars": 12, "split_similar_max": 0.55,
                         "same_sender_only": True, "context_enabled": True,
                         "context_max_msgs": 6, "context_chars": 400}}

    def mk(uid, text="", img=False):
        segs = []
        if text:
            segs.append({"type": "text", "data": {"text": text}})
        if img:
            segs.append({"type": "image", "data": {"url": "http://x/1.jpg"}})
        return {"post_type": "message", "message_type": "group", "group_id": 111,
                "user_id": uid, "sender": {"nickname": f"u{uid}"}, "message": segs}

    a = Aggregator(lambda: CFG)

    print("== 一条史：5 秒内连发 3 条 ==")
    print(" 1:", len(a.feed(mk(1, "看这个", True))))
    time.sleep(0)
    b = a._bufs[(111, 1)]
    b["last_ts"] = time.time() - 3          # 模拟 3 秒后
    print(" 2:", len(a.feed(mk(1, "", True))), "parts=", len(a._bufs[(111, 1)]["evts"]))
    a._bufs[(111, 1)]["last_ts"] = time.time() - 2
    print(" 3:", len(a.feed(mk(1, "哈哈哈", True))), "parts=", len(a._bufs[(111, 1)]["evts"]))
    a._bufs[(111, 1)]["last_ts"] = time.time() - 9
    out = a.tick()
    print(" 到期 flush:", len(out), out[0]["_agg"] if out else "")

    print("\n== 单张裸图：等图窗口 10 秒，不拖到 90 秒 ==")
    a.feed(mk(2, "", True))
    a._bufs[(111, 2)]["last_ts"] = time.time() - 30
    out = a.tick()
    print(" flush:", len(out), out[0]["_agg"]["why"] if out else "")

    print("\n== 单条纯文字：不自己开窗，当场放行 ==")
    out = a.feed(mk(3, "今天这事儿有点离谱"))
    print(" 放行:", len(out), "| 有无缓冲:", bool(a._bufs.get((111, 3))))

    print("\n== 有图触发后，同人文字讨论并进这一包 ==")
    a.feed(mk(6, "官宣图", True))
    a._bufs[(111, 6)]["last_ts"] = time.time() - 2
    print(" 配文并入:", len(a.feed(mk(6, "感觉一坨"))), "(0=并进包里)")
    a._bufs[(111, 6)]["last_ts"] = time.time() - 60
    print(" 隔 60 秒第二张图:", len(a.feed(mk(6, "", True))), "(0=没被挤出)")
    a._bufs[(111, 6)]["last_ts"] = time.time() - 100
    out = a.tick()
    print(" flush:", len(out), out[0]["_agg"] if out else "")
    print(" 投放正文:", " / ".join(str((s.get("data") or {}).get("text") or "")
                                   for s in (out[0]["message"] if out else [])
                                   if isinstance(s, dict) and s.get("type") == "text"))

    print("\n== 他人插话只进 context ==")
    a.feed(mk(4, "我先发一条", True))
    outs = a.feed(mk(9, "别人插一句"))
    print(" 别人放行:", len(outs), "| context 收集:", len(a._bufs[(111, 4)]["context"]))
    a._bufs[(111, 4)]["last_ts"] = time.time() - 30
    out = a.tick()
    print(" flush context_text:", repr(context_text(out[0]["_agg"], CFG)))

    print("\n== 关掉聚合退回逐条 ==")
    a2 = Aggregator(lambda: {"aggregate": {"enabled": False}})
    print(" 直接放行:", len(a2.feed(mk(1, "x", True))))

    print("\n== 不设条数上限：连发 15 条仍一起等，静默到期整包结清 ==")
    a3 = Aggregator(lambda: CFG)
    kept = 0
    for i in range(15):
        kept += len(a3.feed(mk(5, f"第{i}条", True)))
    print(" 中途放行:", kept, "| 包内条数:", len(a3._bufs[(111, 5)]["evts"]))
    a3._bufs[(111, 5)]["last_ts"] = time.time() - 20
    o3 = a3.tick()
    print(" 静默到期结清:", len(o3), o3[0]["_agg"]["why"] if o3 else "")
