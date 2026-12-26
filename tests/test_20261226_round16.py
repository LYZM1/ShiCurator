# -*- coding: utf-8 -*-
"""2026-12-26 第十八轮：敏感口径只能加严 + 提示词输出精简档。

  1) check_sensitive_rule_relaxation：色情/暴力/血腥/政治的封顶只能降不能升/删；
  2) _prompt_verbosity 三档：conservative 全开、balanced 关 punch、aggressive 关 punch+keep。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import shicurator as S  # noqa: E402

ok_n = 0


def chk(cond, msg):
    global ok_n
    if cond:
        ok_n += 1
        print("  [ OK ]", msg)
    else:
        print("  [FAIL]", msg)


print("== 1. 敏感分类口径只能加严 ==")
# 色情内置 ≤1：放宽到 ≤3 → 拒绝
errs = S.check_sensitive_rule_relaxation({"色情": "只认全裸/露点/性行为特写，≤3"})
chk(any("色情" in e and "放宽" in e for e in errs), "色情 ≤1→≤3 判放宽")
# 色情删除封顶 → 拒绝
errs = S.check_sensitive_rule_relaxation({"色情": "只认全裸/露点/性行为特写"})
chk(any("色情" in e and "删掉了" in e for e in errs), "色情删封顶判放宽")
# 色情加严 ≤1 → ≤0.5 → 放行
errs = S.check_sensitive_rule_relaxation({"色情": "只认全裸/露点/性行为特写，≤0.5"})
chk(errs == [], "色情 ≤1→≤0.5 加严放行")
# 暴力内置 ≤2：加严到 ≤1 → 放行
errs = S.check_sensitive_rule_relaxation({"暴力": "没笑点的打斗，≤1"})
chk(errs == [], "暴力 ≤2→≤1 加严放行")
# 政治内置 ≤2：放宽到 ≤5 → 拒绝
errs = S.check_sensitive_rule_relaxation({"政治": "严肃政治 ≤5"})
chk(any("政治" in e for e in errs), "政治 ≤2→≤5 判放宽")
# 非敏感分类（搞笑）随便改 → 不拦
errs = S.check_sensitive_rule_relaxation({"搞笑": "真好笑 10 分"})
chk(errs == [], "非敏感分类不拦")

print("== 2. _prompt_verbosity 档位读取 ==")
S._cfg = {"llm": {"prompt_verbosity": "balanced"}}
chk(S._prompt_verbosity() == "balanced", "balanced 读回")
S._cfg = {"llm": {"prompt_verbosity": "aggressive"}}
chk(S._prompt_verbosity() == "aggressive", "aggressive 读回")
S._cfg = {"llm": {}}
chk(S._prompt_verbosity() == "conservative", "缺省回 conservative")
S._cfg = {"llm": {"prompt_verbosity": "乱写"}}
chk(S._prompt_verbosity() == "conservative", "非法值回 conservative")

print("== 3. 档位对 json_format 的影响 ==")
# 构造一个最小 cats，直接调 _prompt_ctx 看 punch/keep 是否按档位注入
def _fmt(v, has_images=True):
    S._cfg = {"categories": {"搞笑": {"enabled": True}},
              "llm": {"prompt_verbosity": v, "roast_enabled": True, "keep_images": True}}
    ctx = S._prompt_ctx(["搞笑"], "", has_images)
    return ctx["json_format"]

c = _fmt("conservative")
chk('"punch"' in c and '"keep"' in c, "conservative 含 punch+keep")
b = _fmt("balanced")
chk('"punch"' not in b and '"keep"' in b, "balanced 关 punch、留 keep")
a = _fmt("aggressive")
chk('"punch"' not in a and '"keep"' not in a, "aggressive 关 punch+keep")
# aggressive 且纯文字：本来就没有 keep，也不该有 punch
a2 = _fmt("aggressive", has_images=False)
chk('"punch"' not in a2 and '"keep"' not in a2, "aggressive 纯文字无 punch/keep")

print(f"\n通过 {ok_n} / 14")
sys.exit(0 if ok_n == 14 else 1)
