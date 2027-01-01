# -*- coding: utf-8 -*-
"""回归：影视截图还是会被分错类、还能被换个名义发出去。

用户实测（2026-11-29 20:03 / 20:22）三条截图全从目标群出去了，候选卡上写着
「属影视截图上限 5 分｜以见闻名义发」。同一批里还有一条被判成
「二次元图 5 分 · 差 1.0 分」——理由里明明写着「按规则降为影视截图」。

拆开是四层问题：

  [清单] 影视截图在 categories 里 enabled:false，prompt_categories 就把它从
         候选名里摘掉了。可系统提示词里写着「必须强制归类为影视截图」——
         模型只能把结论写进 reason，category 照填 二次元图 / 见闻。
  [兜底] llm_score 见到不在清单里的名字会改写成副标签或 见闻，把模型的
         正确结论当场抹掉。
  [改名] resolve_category 只护着敏感类，影视截图 5 分没过自己的线（7）时，
         会被副标签 见闻（5 分线）接走——「过场不给过」这条规矩直接作废。
  [压分] 本地 2.5 的压分只改了 share（决定峰谷路由），云端给的回 5 分原样落库。

覆盖：
  [1] 复现：#207 的 影视截图+见闻 副标签 5 分，不再被改名
  [2] 本地命中优先于模型的「好看」判断：精致国漫 → 影视截图
  [3] 反例：模型说「不是影视截图」时不锁、不改，普通美图不受影响
  [4] 过场帧压的是最终分，不是路由分
  [5] 有图时 影视截图 一定进候选清单（即使配置里关掉）；纯文字不进
  [6] 副标签不能反向把 见闻 升级成 影视截图
  [7] 门槛：影视截图 出厂 7 分线，5 分的过场帧过不去
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import shicurator as S

OK = 0


def ok(msg):
    global OK
    OK += 1
    print(f"  ok  {msg}")


def _cfg():
    cfg = sc_config.defaults()
    (cfg.setdefault("offpeak", {}))["enabled"] = False  # 峰谷关着：llm_score 不做峰段跳过
    S._cfg = cfg
    return cfg


# ---------------------------------------------------------------- [1] 复现
def case_screenshot_not_renamed():
    print("\n[1] #207 复现：影视截图 5 分 + 副标签 见闻，不许改成 见闻")
    _cfg()
    # 旧逻辑：影视截图 5 分 < 7 分线 → 副标签 见闻 5 分过线 → 以见闻名义发
    got = S.resolve_category("影视截图", ["见闻"], 5)
    print(f"    影视截图 5 分 → {got}")
    assert got == "影视截图", f"改名就是把「过场不给过」作废：{got}"
    # 够线的时候更不该改
    got = S.resolve_category("影视截图", ["见闻", "搞笑"], 8)
    print(f"    影视截图 8 分 → {got}")
    assert got == "影视截图", got
    ok("影视截图这个名义钉死，副标签抢不走")


# ---------------------------------------------------------------- [2] 本地优先
def case_local_hit_beats_model():
    print("\n[2] 本地命中截图特征时，模型说的「二次元图」不算数")
    _cfg()
    ss = {"hit": True, "action": "pass", "hits": ["黑边 5%/5%", "播放器「弹幕」"]}
    cat, locked, why = S._screenshot_lock("二次元图", "画面为3D国漫角色截图，画风精致", ss)
    print(f"    → {cat} / locked={locked} / {why}")
    assert cat == "影视截图" and locked is True, (cat, locked)
    # 锁定之后，即使分数只够 见闻 的线也换不走
    got = S.resolve_category(cat, ["见闻"], 5, locked=locked)
    print(f"    锁定后 resolve → {got}")
    assert got == "影视截图", got
    ok("本地 0 token 的构图判据优先于模型的画面评价")


# ---------------------------------------------------------------- [3] 反例
def case_negation():
    print("\n[3] 反例：模型说「不是影视截图」时不许误锁")
    _cfg()
    for reason in ("不是影视截图，这是原画立绘", "并非剧照，是画师同人图"):
        cat, locked, why = S._screenshot_lock("二次元图", reason)
        print(f"    「{reason}」→ {cat} / locked={locked}")
        assert cat == "二次元图" and locked is False, (reason, cat, locked)
    # 明确说了是截图的，才锁
    cat, locked, _ = S._screenshot_lock("二次元图", "国漫截图，属影视截图上限5分")
    print(f"    「属影视截图上限5分」→ {cat} / locked={locked}")
    assert cat == "影视截图" and locked is True, (cat, locked)
    ok("否定句不误伤，肯定句不漏")


# ---------------------------------------------------------------- [4] 压分
def case_low_cap_final_score():
    print("\n[4] 过场帧压的是最终分，云端给 5 分也压到 2.5")
    cfg = _cfg()
    cap = float((cfg.get("screenshot") or {}).get("low_cap", 2.5))
    score, capped = S._screenshot_cap({"hit": True, "action": "low"}, 5)
    print(f"    5 分 → {score}（capped={capped}）")
    assert capped is True and score == cap, (score, capped)
    # 台词判不准（ask）绝不压：金句不能被当成过场砍掉
    score, capped = S._screenshot_cap({"hit": True, "action": "ask"}, 8)
    print(f"    ask 8 分 → {score}（capped={capped}）")
    assert capped is False and score == 8, (score, capped)
    # 没命中截图的普通图，一分不动
    score, capped = S._screenshot_cap({"hit": False, "action": "pass"}, 9)
    assert capped is False and score == 9
    ok("低分否决落在最终分上，ask / 普通图不受影响")


# ---------------------------------------------------------------- [5] 清单
def case_always_in_prompt():
    print("\n[5] 有图时 影视截图 必须出现在候选清单里")
    cfg = _cfg()
    cfg["categories"]["影视截图"]["enabled"] = False
    img_cats = S.prompt_categories(has_images=True)
    txt_cats = S.prompt_categories(has_images=False)
    print(f"    有图：{'/'.join(img_cats)}")
    print(f"    纯文字：{'/'.join(txt_cats)}")
    assert "影视截图" in img_cats, "硬规则点名的分类必须能被说出来，否则它只能被写进 reason"
    assert "影视截图" not in txt_cats, "纯文字消息没有截图这回事"
    # 老配置里压根没有这一档（分类是后加的）：清单照样要有，
    # 而且不能掉进 _default 被关死，否则它会变成一堆永远发不出去的废件。
    cfg["categories"].pop("影视截图", None)
    img_cats = S.prompt_categories(has_images=True)
    print(f"    老配置：{'/'.join(img_cats)} 门槛 {S.effective_floor('影视截图')}")
    assert "影视截图" in img_cats, "老配置下模型照样会答这个名字"
    assert S.cat_rule("影视截图")["enabled"] is True, "老配置不该把它关死"
    assert S.cat_exists("影视截图") is True, "面板会把它标成「分类已删」"
    ok("认得出 vs 发不发，是两件事")


# ---------------------------------------------------------------- [6] 反向
def case_tag_not_promote():
    print("\n[6] 副标签里的 影视截图 不能反向把 见闻 升级")
    _cfg()
    got = S.resolve_category("见闻", ["影视截图"], 8)
    print(f"    见闻 + 副标签影视截图 → {got}")
    assert got == "见闻", got  # 8 分是见闻的尺子打的，拿去比截图的门槛是两把尺子对不上
    ok("副标签只做旁证，不抢名义")


# ---------------------------------------------------------------- [7] 门槛
def case_floor():
    print("\n[7] 影视截图 出厂 7 分线：5 分的过场帧过不去")
    cfg = _cfg()
    rule = cfg["categories"]["影视截图"]
    print(f"    enabled={rule['enabled']} floor={S.effective_floor('影视截图')}")
    assert rule["enabled"] is True, "关掉它等于这类内容一条都不发"
    assert S.effective_floor("影视截图") >= 7, S.effective_floor("影视截图")
    assert not S._cat_usable("影视截图", 5), "5 分不该过线"
    assert S._cat_usable("影视截图", 8), "台词真有梗的应该能过"
    ok("门槛与「过场最高 5 分」的口径对得上")


# ---------------------------------------------------------------- [8] 云端兜底
class _Resp:
    status_code = 200
    text = ""

    def __init__(self, content):
        self._c = content

    def json(self):
        return {"choices": [{"message": {"content": self._c}}], "usage": {}}


def case_llm_keeps_screenshot_name():
    print("\n[8] 模型答「影视截图」时，不许在解析层被改写成 见闻")
    tmp = tempfile.mkdtemp()
    cfg = _cfg()
    # 2026-12-13：deepseek_api_key / base / model 三个字段已删，文本终审与看图
    # 兜底统一走 API 池第一行（sc_vlmapi.primary）。这里给池子一行占位，
    # requests.post 下面会被拦掉，不会真打网络。
    cfg["vlm_api"] = {"enabled": True,
                      "items": ["测试 | http://127.0.0.1:9/v1 | test-model | sk-test"],
                      "auto_fallback": True}
    cfg["disable_thinking"] = True
    cfg["db_path"] = os.path.join(tmp, "t.db")
    cfg["image_dir"] = os.path.join(tmp, "img")
    os.makedirs(cfg["image_dir"], exist_ok=True)
    S.init_db()
    body = ('{"category":"影视截图","tags":["见闻"],"reason":"满屏弹幕的国漫截图",'
            '"score":5,"roast":"","sensitive_kind":"","role":"","fictional":true}')
    old = S.requests.post
    S.requests.post = lambda *a, **k: _Resp(body)
    try:
        got = S.llm_score("配文", images=[], has_images=True)["category"]
        got_txt = S.llm_score("一段纯文字", images=[], has_images=False)["category"]
    finally:
        S.requests.post = old
    print(f"    有图 → {got}｜纯文字 → {got_txt}")
    assert got == "影视截图", f"有图时这个名字必须合法，否则结论只能写进 reason：{got}"
    assert got_txt == "见闻", f"纯文字消息不该拿到截图分类：{got_txt}"
    ok("解析层的「不在候选里就改写」不再吃掉正确分类")


def main():
    case_screenshot_not_renamed()
    case_local_hit_beats_model()
    case_negation()
    case_low_cap_final_score()
    case_always_in_prompt()
    case_tag_not_promote()
    case_floor()
    case_llm_keeps_screenshot_name()
    print(f"\n全部通过（{OK} 项）")


if __name__ == "__main__":
    main()
