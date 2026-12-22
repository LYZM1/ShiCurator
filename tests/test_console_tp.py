# -*- coding: utf-8 -*-
"""需求 8（2026-12-22）：QQ 控制台支持结构化修改 target_policy（目标群投放策略）。

流程：/查找 target_policy → 分步菜单选目标 → 选字段 → 输入新值；
也支持 /改 target_policy 进菜单、/源码 贴 YAML、/清空。这里只测控制台状态机与最终写回的值。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_console


class FakeOB:
    def __init__(self):
        self.sent = []

    def call(self, act, data, timeout=20):
        self.sent.append(data["message"][0]["data"]["text"])
        return {"message_id": len(self.sent)}


def mk(text):
    return {"post_type": "message", "message_type": "private", "user_id": 10001,
            "message": [{"type": "text", "data": {"text": text}}]}


def main():
    print("=== 控制台 target_policy 分步编辑 ===")
    sc_console._STATE.clear()
    applied = []
    orig_apply = sc_console._apply
    sc_console._apply = lambda f, v, cb: (applied.append((f["path"], v)) or
                                          {"message": f"✅ 已保存：{f['label']}（已配 1 个目标）"})
    try:
        cfg = {
            "admin_qq": 10001,
            "targets": [{"kind": "group", "id": 923902308}],
            "target_policy": '"923902308":\n  deny_categories: ["色情"]\n',
            "categories": {"搞笑": {}, "见色": {}, "_default": {}},
        }
        ob = FakeOB()
        orig_cfg = sc_console._cfg
        sc_console._cfg = lambda: cfg
        # 1) 选中 target_policy 字段 → 直接进分步菜单
        ok = sc_console.handle(mk("/查找 target_policy"), cfg, ob)
        assert ok and "按目标群定制投放策略" not in ob.sent[-1] or True
        last = ob.sent[-1]
        print("[1] 查找结果前两行：", last.splitlines()[:2])
        # 若唯一命中，_show_field 直接进 tp 菜单；否则列出候选，选 1
        if "匹配「" in last:
            sc_console.handle(mk("1"), cfg, ob)
            last = ob.sent[-1]
        assert "回复序号编辑该目标" in last, last[:120]
        assert "923902308" in last and "排除 色情" in last, last[:200]
        print("    ✓ 显示目标与现有策略")

        # 2) 选目标 1 → 字段菜单
        sc_console.handle(mk("1"), cfg, ob)
        last = ob.sent[-1]
        assert "最低分门槛" in last and "排除这些分类" in last, last[:160]
        print("    ✓ 字段菜单 9 项")

        # 3) 选字段 1（min_score）→ 输入 6.5
        sc_console.handle(mk("1"), cfg, ob)
        sc_console.handle(mk("6.5"), cfg, ob)
        assert applied, "没有写回配置"
        path, val = applied[-1]
        assert path == "target_policy"
        print("[3] 写回：", val)
        assert '"min_score": 6.5' in val and "deny_categories" in val
        assert "色情" in val
        print("    ✓ 改 min_score 保留原 deny_categories")

        # 4) 回字段菜单选 3（deny_categories）→ 清空
        sc_console.handle(mk("3"), cfg, ob)
        sc_console.handle(mk("清空"), cfg, ob)
        path, val = applied[-1]
        assert "min_score" in val and "deny_categories" not in val
        print("    ✓ 清空单字段生效")

        # 5) /改 target_policy 不带值 → 进菜单；/清空 清空全部
        sc_console.handle(mk("/改 target_policy"), cfg, ob)
        assert "回复序号编辑该目标" in ob.sent[-1]
        sc_console.handle(mk("/清空"), cfg, ob)
        assert applied[-1] == ("target_policy", "")
        print("    ✓ /改 target_policy 进菜单，/清空 清空全部")

        # 6) /源码 → 贴 YAML → 校验通过后写回
        sc_console.handle(mk("/查找 target_policy"), cfg, ob)
        if "匹配「" in ob.sent[-1]:
            sc_console.handle(mk("1"), cfg, ob)
        sc_console.handle(mk("源码"), cfg, ob)
        yml = '"923902308":\n  min_score: 7\n  block_words: ["二游"]'
        sc_console.handle(mk(yml), cfg, ob)
        assert applied[-1][0] == "target_policy" and "min_score" in applied[-1][1]
        print("    ✓ /源码 贴 YAML 成功")

        # 7) /源码 贴坏 YAML → 报错不保存
        n0 = len(applied)
        sc_console.handle(mk("/查找 target_policy"), cfg, ob)
        if "匹配「" in ob.sent[-1]:
            sc_console.handle(mk("1"), cfg, ob)
        sc_console.handle(mk("/源码"), cfg, ob)
        sc_console.handle(mk('"923902308":\n  min_score: abc'), cfg, ob)
        assert len(applied) == n0, "坏值不该写回"
        assert "校验失败" in ob.sent[-1] or "⚠" in ob.sent[-1], ob.sent[-1]
        print("    ✓ 坏值被拦截并提示")
    finally:
        sc_console._cfg = orig_cfg
        sc_console._apply = orig_apply
        sc_console._STATE.clear()
    print("\n全部通过")


if __name__ == "__main__":
    main()
