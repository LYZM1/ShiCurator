# -*- coding: utf-8 -*-
"""回归：多图全是真人 → 转人工，张数门槛可配。

为什么要有这条测试：
  这段判据以前写死 `len(images) >= 2`，也就是「两张真人照片就整条转人工」。
  群友互发两张截图都会踩到，等于把正常内容往审核群推。现在门槛走
  `review.real_batch_min`（出厂 3），面板上能改，所以下面几点必须钉住：

  · 2 张真人 + 出厂配置 → 不拦（这是这次改动的目的，不能回退）
  · 3 张真人 → 拦，理由写清张数
  · 门槛设回 2 → 2 张也拦（用户想恢复旧行为时能恢复）
  · 九图里夹 2 张真人、其余二次元 → 不算成批，不拦
  · 真人但没拍到人（风景/物品）→ 不拦
  · 资源包（磁力/网盘/番号）→ 2 张也照拦，不受张数门槛影响
  · review.real_batch=false → 真人那条整体关掉
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_config
import shicurator as S

FAIL = []


def check(name, got, want):
    good = got == want
    print(("  OK  " if good else "  FAIL") + f" {name}: {got!r}")
    if not good:
        FAIL.append(f"{name}: 期望 {want!r}，实际 {got!r}")


def img(path, label="real", conf=0.9, person=True):
    return {"path": path,
            "style": {"label": label, "conf": conf},
            "person": {"has": person}}


def gate(images, vt_images, cfg, body="", ocr_text=""):
    vt = {"images": vt_images}
    return S._real_batch_gate([i["path"] for i in images], vt, cfg, body, ocr_text)


def main():
    cfg = sc_config.defaults()
    print("review 出厂值:", cfg.get("review"))

    print("[1] 两张真人：出厂门槛 3 → 不该拦")
    two = [img("a.jpg"), img("b.jpg")]
    check("2 张", gate(two, two, cfg), "")

    print("[2] 三张真人：够门槛 → 拦")
    three = [img("a.jpg"), img("b.jpg"), img("c.jpg")]
    check("3 张", gate(three, three, cfg), "3 张全是真人且都拍到人（阈值 3 张），先人工过一眼")

    print("[3] 门槛设回 2：2 张也拦（可恢复旧行为）")
    c2 = dict(cfg); c2["review"] = {"real_batch": True, "real_batch_min": 2}
    check("门槛 2", gate(two, two, c2), "2 张全是真人且都拍到人（阈值 2 张），先人工过一眼")

    print("[4] 九图里夹两张真人，其余二次元 → 不算成批")
    mixed = [img("a.jpg"), img("b.jpg")] + [img(f"x{i}.jpg", "anime") for i in range(7)]
    check("混图", gate(mixed, mixed, cfg), "")

    print("[5] 三张真人但都没拍到人（风景/物品）→ 不拦")
    nobody = [img("a.jpg", person=False), img("b.jpg", person=False), img("c.jpg", person=False)]
    check("没人", gate(nobody, nobody, cfg), "")

    print("[6] 资源包：2026-12-25 起删 pack_gate_mode，固定「先过分类门槛才转审」")
    body = "打包好了 magnet:?xt=urn:btih:deadbeef 提取码 4f2a"
    # 这道真人成批闸门不再按图数/外链拦截资源包，统一交给判定收口「过分类门槛才转审」
    check("闸门不拦资源包（图文）", gate(two, two, cfg, body), "")
    check("闸门不拦资源包（单图 OCR）", gate([img("a.jpg")], [img("a.jpg")], cfg, "", "magnet:?xt=urn:btih:deadbeef"), "")
    check("配置里已无 pack_gate_mode", "pack_gate_mode" in sc_config.defaults().get("review", {}), False)
    check("源码不再读 pack_gate_mode", 'get("pack_gate_mode")' in open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "shicurator.py"), encoding="utf-8").read().split("def _real_batch_gate")[1].split("\ndef ")[0], False)

    print("[7] 真人成批整体关掉 → 3 张也不拦")
    c3 = dict(cfg); c3["review"] = {"real_batch": False, "real_batch_min": 3}
    check("关开关", gate(three, three, c3), "")

    print("[8] 单图永远不在这条闸门里（走后面的流程）")
    one = [img("a.jpg")]
    check("1 张", gate(one, one, cfg), "")

    print("[9] 写回配置：新参数落在 review: 下，不是散在 sensitive 里")
    s = sc_config.save(cfg, os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp_cfg.yaml"))
    try:
        txt = open(s, encoding="utf-8").read()
        # 面板上 review 这一组并进「图片分类模型」页（真人图成批是看图的一环），
        # 但配置文件里的命名空间还是 review:，不能因为合并段落就把路径改掉。
        check("review 命名空间还在", "\nreview:" in txt or txt.startswith("review:"), True)
        check("real_batch_min 在 review 段内",
              "  real_batch_min: 3" in txt, True)
    finally:
        os.remove(s)

    print()
    if FAIL:
        print(f"失败 {len(FAIL)} 项")
        for x in FAIL:
            print("  -", x)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
