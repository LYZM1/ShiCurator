"""界面截图判定：商品页、配置单、票务选座、行情 App。这类图转发出去没有内容价值。

为什么单独一层，而不是靠「图库」或「云端」：

  · 图库（23 类二次元栏目）对这类图只会硬塞一个「趣图」——softmax 没有「都不是」这个选项，
    于是「商品页」被当成了「搞笑图」，还带着 90% 的置信度过 65% 的笑话线。
  · 云端能判对，但要花钱，而且一天能撞上好几条。
  · 这类的特征全在文字里，0 token 就能看：商品页必然成片出现「加入购物车 / 立即购买 /
    领券 / 到手价 / 免息 / 价保 / 已售 / 结算」，并且带 ¥ 价格。别的内容不会同时具备这两样。

实测（2026-12-03~05，候选池 85 条真实 OCR）：
  · 商品页/配置单：控件词 3–13 个，价格 2–10 个；非商品内容 0–1 个控件词。
  · 硬件配置单：硬件词 4–10 个，非配置单 0 个（这条线最干净）。
  · 行情界面：行情词 6 个（BTC/查看行情/价格提醒/USDT…），非行情内容最多 2 个。
  · 票务选座：票务词 3 个，其余 0 个。

**直播界面不拦**：负样本里有 11 条「直播间/舰长」是虚拟主播画面，属于要发的内容；
带这两个词就拦会误杀一整类，所以直播词不进判据。
**新闻里的价格不拦**：只出现价格（票房、工资）没有控件词，那是新闻，正是该发的东西。
"""
from __future__ import annotations

import re

# 商品页的控件文字。单个词都可能出现在别处（新闻里也有「评价」），
# 所以判据是「成片出现」，不是「出现一个」。
CONTROLS = (
    "加入购物车", "立即购买", "已售", "优惠券", "领券", "免息", "价保", "到手价",
    "自营", "店铺", "运费", "收藏", "加购", "包邮", "现货", "秒杀", "满减",
    "旗舰店", "购物车", "预售", "分期", "赠品", "客服", "销量", "下单", "付款",
    "结算", "券后", "原价", "发货", "开售", "定金", "尾款", "以旧换新", "晒单",
    # 订单/结算页专用（配置单、购物车合计也在这里出现），普通新闻不会成片出现
    "实付", "优惠前", "共减", "应付", "已优惠", "合计", "小计", "白条",
)

# 电商详情页的属性词：淘宝/闲鱼的商品页经常没有「加入购物车」，只有一列
# 「颜色分类 / 有货 / 缺货 / 尺码」的规格选择器。实测一条虚拟主播周边商品页，
# 控件词 0 个、价格只有 1 个 ￥590，被判成二次元图送进了云端（白花一次调用）。
ATTR = ("颜色分类", "缺货", "有货", "库存", "规格", "尺码", "款式", "型号",
        "商品详情", "买家秀", "问大家", "发货地", "拍下", "一口价", "已选",
        "半身大", "展示板", "亚克力", "挂画", "桌垫", "徽章", "立牌", "色卡")

# 平台名只作加权，不作判据：新闻里也会出现「京东」「淘宝」。
PLATFORMS = ("京东", "淘宝", "天猫", "拼多多", "苏宁", "唯品会", "1688",
             "抖音商城", "闲鱼", "得物", "亚马逊")

# ---------- 下面三组是「界面形态」判据，各自独立成条，不混进 CONTROLS ----------
# 硬件配置单：群里聊装机时发的清单，控件词往往不够 3 个（没有购物车按钮），
# 但硬件名词+长数字成片出现。实测非配置单 0 命中，是分离度最高的一条线。
HARDWARE = ("CPU", "显卡", "内存", "硬盘", "电源", "机箱", "散热", "主板", "整机",
            "显示器", "固态", "核显", "水冷", "风道", "跑分")

# 行情 App：币价/股价卡片。特征是「查看行情/价格提醒/涨跌幅」这类界面按钮，
# 不是新闻里的「比特币一度跌至」（那种只有 1–2 个词，不该拦）。
# 界面按钮词单独列出来：行情页的数字常常被 OCR 认花（$68,000 → 0 个可识别数字），
# 只要出现真按钮，就不再要求数字。
MARKET = ("价格提醒", "查看行情", "涨跌幅", "24小时", "24h", "成交额", "市值",
          "自选", "K线", "USDT", "BTC", "ETH", "币价", "买入", "卖出", "走势",
          "跌破", "涨幅")

# 票务选座：电影票/景区票。实测见闻里那条真票务页命中 3 个词，其余 0 个。
TICKET = ("场次", "选座", "座位", "余票", "票价", "特惠区", "普通区", "影院",
          "放映", "已选", "换座", "购票", "验票", "每张票", "儿童票", "成人票",
          "退票", "改签", "取票", "陪同一", "先验票")

MARKET_UI = ("价格提醒", "查看行情", "涨跌幅", "自选", "K线", "买入", "卖出", "走势")

# 小说阅读页：群里甩的「已加书架/番茄/免费阅读」，也不是内容。
# SSR/UR/SP 这类**不进**词表：实测 8 条虚拟主播截图带这三种等级，
# 加进来会把一整类二次元图误杀（它们同时也有「直播间/舰长」）。
READER = ("已加书架", "加入书架", "书架", "目录", "章节", "番茄", "起点", "晋江",
          "推荐票", "月票", "在读", "免费阅读", "全书", "第几章")

PRICE_RX = re.compile(r"[¥￥]\s?\d[\d,]*(?:\.\d+)?")
# 「1234 元」这种写法也认，但要求数字 ≥2 位，避免「1 元」这种噪声
YUAN_RX = re.compile(r"\d{2,}(?:\.\d+)?\s*元")
# 配置单/购物车里常把价格印成纯数字（15499、79800），没有 ¥ 也没有「元」。
# 单独出现说明不了什么（票房、币价也是长数字），要配合大量控件词一起看。
BIG_NUM_RX = re.compile(r"\d{4,}")
# 界面里的金额常常是小数（69.9、4.2万），既没有 ¥ 也不到 4 位，单独认一下。
DECIMAL_RX = re.compile(r"\d+\.\d{1,2}")


def opts(cfg: dict | None = None) -> dict:
    v = (cfg or {}).get("shop") or {}
    return {
        "enabled": bool(v.get("enabled", True)),
        # 至少命中几个控件词才算商品页
        "min_controls": max(1, int(v.get("min_controls", 3) or 3)),
        # 至少出现几个价格
        "min_prices": max(1, int(v.get("min_prices", 2) or 2)),
        # 配置单形态：没有价格符号，但一堆长数字 + 一堆控件词
        "min_controls_plain": max(3, int(v.get("min_controls_plain", 6) or 6)),
        "min_big_numbers": max(3, int(v.get("min_big_numbers", 6) or 6)),
        # 界面形态：三组词各自成条。阈值取实测命中的下限再留一格余量。
        "min_hw_terms": max(2, int(v.get("min_hw_terms", 4) or 4)),
        "min_market_terms": max(2, int(v.get("min_market_terms", 3) or 3)),
        "min_ticket_terms": max(2, int(v.get("min_ticket_terms", 3) or 3)),
        "min_reader_terms": max(2, int(v.get("min_reader_terms", 2) or 2)),
        # 界面形态还要有「数字」佐证：价格或 4 位以上数字，至少几个。
        # 只出现「显卡/内存」这种词不算——那是群友在聊天，不是截图。
        # 1 个就够：界面词已经要求成片（≥3/≥4），数字只是排除「纯聊天」。
        "min_ui_numbers": max(1, int(v.get("min_ui_numbers", 1) or 1)),
    }


def judge_text(text: str, cfg: dict | None = None) -> dict:
    """按 OCR 文字判一张图像不像界面截图（商品页/配置单/票务/行情）。不读图、不花 token。"""
    o = opts(cfg)
    t = text or ""
    out = {"hit": False, "kind": "", "controls": [], "prices": 0, "platforms": [],
           "score": 0}
    if not t.strip():
        return out
    ctrl = [w for w in CONTROLS if w in t]
    prices = len(PRICE_RX.findall(t)) + len(YUAN_RX.findall(t))
    plat = [w for w in PLATFORMS if w in t]
    big = len(BIG_NUM_RX.findall(t))
    hw = [w for w in HARDWARE if w in t]
    mk = [w for w in MARKET if w in t]
    tk = [w for w in TICKET if w in t]
    rd = [w for w in READER if w in t]
    at = [w for w in ATTR if w in t]
    out.update({"controls": ctrl, "prices": prices, "platforms": plat,
                "big_numbers": big, "hardware": hw, "market": mk, "ticket": tk,
                "reader": rd, "attr": at})
    # 界面形态的「数字」佐证：¥/元 价格、4 位以上数字、小数金额，三种都算。
    nums = prices + big + len(DECIMAL_RX.findall(t))
    # 五种形态，都要「界面词 + 数字」两样同时成立：
    #   ① 标准商品页：控件词成片 + 带 ¥/元 的价格
    #   ② 配置单/购物车：控件词成片 + 一堆纯数字价格（没有 ¥ 和「元」）
    #   ③ 硬件清单：硬件名词成片 + 数字（控件词往往不够，见模块注释）
    #   ④ 行情界面：行情按钮词成片 + 数字
    #   ⑤ 票务选座：票务词成片 + 数字
    # 只有价格没有界面词的不算——票房、币价、工资都是价格，那是新闻。
    if len(ctrl) >= o["min_controls"] and prices >= o["min_prices"]:
        out["kind"] = "商品页"
        out["score"] = min(len(ctrl), 9) + min(prices, 9) + (1 if plat else 0)
    elif len(ctrl) >= o["min_controls_plain"] and big >= o["min_big_numbers"]:
        out["kind"] = "配置单"
        out["score"] = min(len(ctrl), 9) + min(big, 9) + (1 if plat else 0)
    elif len(hw) >= o["min_hw_terms"] and nums >= o["min_ui_numbers"]:
        out["kind"] = "硬件清单"
        out["score"] = min(len(hw), 9) + min(nums, 9)
    elif len(mk) >= o["min_market_terms"] and (any(w in t for w in MARKET_UI)
                                              or nums >= o["min_ui_numbers"]):
        out["kind"] = "行情界面"
        out["score"] = min(len(mk), 9) + min(nums, 9)
    # 票务不要求数字：景区价目表可能只有「8分/次」这种 OCR 认不出的写法，
    # 而「场次+选座+余票+影院」四个词同时出现在一张图里，基本不可能是聊天。
    elif len(tk) >= o["min_ticket_terms"]:
        out["kind"] = "票务界面"
        out["score"] = min(len(tk), 9) + min(nums, 9)
    elif len(rd) >= o["min_reader_terms"]:
        out["kind"] = "小说阅读页"
        out["score"] = min(len(rd), 9)
    # ⑥ 电商详情页：没有购物车按钮，只有「颜色分类/有货/缺货/规格」这一列，
    #    外加一个价格。要求属性词 ≥2 且至少一个价格：单个「有货」在聊天里
    #    也会出现（图里有人打字「有货吗」），成片出现才是界面。
    elif len(at) >= 2 and prices >= 1:
        out["kind"] = "商品页"
        out["score"] = min(len(at), 9) + min(prices, 9) + (1 if plat else 0)
    out["hit"] = bool(out["kind"])
    return out


def screen_many(recon: dict | None, paths: list, cfg: dict | None = None) -> dict:
    """对一条消息里的每张图分别判，返回哪些图是商品页。

    逐张判、不合并判：一条消息里「一张商品页 + 一张群里真正在聊的东西」很常见，
    整条丢掉会误杀。上层据 drop 列表只摘掉商品页那几张。

    返回：
      hit        这一条里有没有商品页
      drop       被判定为商品页的图片路径（按原顺序）
      all_shop   是否全部图都是商品页（上层据此决定「整条丢」还是「摘几张」）
      detail     每张图的判据，给人看的
      why        人话解释
    """
    o = opts(cfg)
    paths = [p for p in (paths or []) if p]
    out = {"hit": False, "drop": [], "all_shop": False, "detail": [], "why": "", "ok": False}
    if not o["enabled"] or not paths:
        return out
    details = (recon or {}).get("details") or []
    out["ok"] = bool(details)
    for i, p in enumerate(paths):
        d = details[i] if i < len(details) else {}
        r = judge_text(d.get("text") or "", cfg)
        names = (r["controls"] or r.get("hardware") or r.get("market")
                 or r.get("ticket") or r.get("reader") or [])
        out["detail"].append({"path": p, "hit": r["hit"], "kind": r["kind"],
                              "controls": len(r["controls"]), "prices": r["prices"],
                              "names": names[:4]})
        if r["hit"]:
            out["drop"].append(p)
    out["hit"] = bool(out["drop"])
    out["all_shop"] = bool(out["drop"]) and len(out["drop"]) == len(paths)
    if out["hit"]:
        n = len(out["drop"])
        kinds = list(dict.fromkeys(d["kind"] for d in out["detail"] if d["hit"]))
        out["why"] = f"{n}/{len(paths)} 张是界面截图（{'、'.join(kinds)}）"
    return out


def self_test() -> list:
    """内置用例：五种界面形态 + 四类不该误杀的内容。"""
    cases = [
        ("商品页-显卡", "加入购物车 立即购买 已售 2.3万 优惠券 免息 到手价 ¥15499 原价 ￥16999 店铺 赠品 客服", True),
        ("商品页-主机", "领券 免息 价保 到手价 旗舰店 购物车 赠品 结算 ¥16297 ￥15499", True),
        ("商品页-整机", "免息 价保 到手价 自营 旗舰店 购物车 赠品 下单 结算 ¥31795 ￥29999", True),
        ("配置单-硬件", "CPU 显卡 内存 硬盘 电源 机箱 散热 主板 整机 15499 79800 24999 3299", True),
        ("行情界面", "价格提醒 查看行情 涨跌幅 24小时 成交额 市值 自选 K线 67890 4.2万", True),
        ("票务界面", "场次 选座 余票 票价 特惠区 普通区 影院 69.9 79.9 2张", True),
        ("票房新闻", "票房突破 12.3 亿，同比上涨 40%，观影人次约 2800 万", False),
        ("币价快讯", "比特币一度跌至 4.2 万美元附近，24 小时跌幅超 16%", False),
        ("八卦长文", "她当时说评价很高，后来还是分了。收藏这段文字的人很多。", False),
        # 直播界面是虚拟主播画面，属于要发的内容：带「直播间/舰长」不能拦
        ("直播截图", "直播间 舰长 醒目留言 弹幕 在线人数 12.3万 礼物 粉丝团", False),
        # 群友在聊硬件，不是截图：只有词、没有成片数字
        ("装机闲聊", "这个显卡配 32G 内存够不够，机箱散热也要换", False),
    ]
    rows = []
    for name, text, want in cases:
        got = judge_text(text)["hit"]
        rows.append((name, got, want, got == want))
    return rows


if __name__ == "__main__":
    bad = 0
    for name, got, want, ok in self_test():
        print(f"{'OK  ' if ok else 'FAIL'} {name:12s} 判为界面截图={got} 期望={want}")
        bad += 0 if ok else 1
    print("全部通过" if not bad else f"{bad} 条不符")
