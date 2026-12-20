# -*- coding: utf-8 -*-
"""2026-12-20 二次元角色识别（sc_anime，WD14 tagger，0 token 纯 CPU）单测。

不依赖真实模型文件：
  [1] 关开关 / 没装模型 / 图不存在 → skipped=True（调用方当没发生）
  [2] _pick/_format：角色标签 + 作品映射成「[二次元角色] 五条悟（Gojou Satoru）｜作品：咒术回战」
  [3] 推理布局：NHWC 输入形状按 [1,448,448,3] 送、NCHW 按 [1,3,448,448] 送
  [4] deep=False 不做头像/分块深扫；有二次元人物迹象 + deep=True 才扫（用假 _run 计数）
  [4b] 预检门控：动漫脸 / 风格线索任一命中才算有迹象；无迹象不深扫、整图门槛提到 0.55
  [5] sc_meme._role_terms 把角色文本拆成梗图检索搜索词
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
from PIL import Image

import sc_anime
import sc_meme


def test_skip_cases(tmp_path):
    img = tmp_path / "a.png"
    Image.new("RGB", (64, 64), (255, 255, 255)).save(img)
    miss = {"vision": {"anime_role_dir": str(tmp_path / "nope")}}
    r = sc_anime.identify(str(img), miss)
    assert not r["ok"] and r["skipped"], r
    off = {"vision": {"anime_role_enabled": False,
                      "anime_role_dir": str(tmp_path / "nope")}}
    r = sc_anime.identify(str(img), off)
    assert r["skipped"] and "关闭" in r["error"], r
    r = sc_anime.identify(str(tmp_path / "missing.png"), miss)
    assert r["skipped"], r
    print("  ok 关开关/没装模型/图不存在 → skipped")


def test_pick_format():
    tags = [("1boy", 0), ("jujutsu_kaisen", 0), ("gojou_satoru", 4),
            ("ryoumen_sukuna_(jujutsu_kaisen)", 4), ("monochrome", 0), ("meowth", 4)]
    scores = np.array([0.9, 0.7, 0.812, 0.64, 0.95, 0.2], dtype=np.float32)
    chars, series = sc_anime._pick(scores, tags, 0.35)
    assert [c[1] for c in chars] == ["gojou_satoru", "ryoumen_sukuna_(jujutsu_kaisen)"]
    assert series == ["咒术回战"]
    fmt = sc_anime._format(chars, series)
    assert fmt["text"] == "[二次元角色] 五条悟（Gojou Satoru）、两面宿傩（Ryoumen Sukuna）｜作品：咒术回战", fmt
    assert "五条悟" in fmt["keywords"] and "咒术回战" in fmt["keywords"]
    # 低于阈值的一个都不要（宁缺毋滥）
    chars2, _ = sc_anime._pick(scores, tags, 0.85)
    assert chars2 == []
    print("  ok 角色标签 → 中文名/英文名/作品格式化 + 阈值过滤")


def test_prep_layout():
    im = Image.new("RGB", (100, 50), (10, 20, 30))
    a = sc_anime._prep(im, 448, nhwc=True)
    b = sc_anime._prep(im, 448, nhwc=False)
    assert a.shape == (1, 448, 448, 3) and b.shape == (1, 3, 448, 448), (a.shape, b.shape)
    # 白底补方：补出来的区域是 255
    assert int(a[0, 0, 0, 0]) == 255
    print("  ok 预处理：NHWC / NCHW 两种输入布局 + 白底补方")


def test_presence_gate(tmp_path):
    """「有没有二次元人物」预检：动漫脸 / 风格线索，两路都没条件时不拦。"""
    im = Image.new("RGB", (640, 640), (240, 240, 240))
    old_faces = sc_anime._anime_faces
    try:
        sc_anime._anime_faces = lambda img, d: 0
        r = sc_anime.presence(im, str(tmp_path), {"label": "anime", "conf": 0.9})
        assert r["hit"] and r["strong"] and "风格=anime" in r["why"] and r["available"], r
        # 风格模型判 real（融合梗图常被误判）→ 单靠风格不触发，但不算命中
        r = sc_anime.presence(im, str(tmp_path), {"label": "real", "conf": 0.99})
        assert not r["hit"] and not r["strong"] and r["available"] and not r["why"], r
        # 动漫脸 ≥2 → 强迹象：即使风格判 real 也按正常阈值触发（融合梗图/拼图能覆盖）
        sc_anime._anime_faces = lambda img, d: 2
        r = sc_anime.presence(im, str(tmp_path), {"label": "real", "conf": 0.99})
        assert r["hit"] and r["strong"] and "动漫脸×2" in r["why"] and r["faces"] == 2, r
        # 只有 1 张动漫脸且风格判 real → 弱迹象：允许深扫但门槛提到 0.55（防真人脸误触发）
        sc_anime._anime_faces = lambda img, d: 1
        r = sc_anime.presence(im, str(tmp_path), {"label": "real", "conf": 1.0})
        assert r["hit"] and not r["strong"] and "动漫脸×1" in r["why"], r
        # 两路都没条件（没级联文件 + 没风格线索）→ 不能拦，按有/强处理
        sc_anime._anime_faces = lambda img, d: -1
        r = sc_anime.presence(im, str(tmp_path), None)
        assert r["hit"] and r["strong"] and not r["available"], r
    finally:
        sc_anime._anime_faces = old_faces
    print("  ok 预检门控：动漫脸/风格线索证据，两路都缺时按有处理不误关")


def test_deep_flag(tmp_path):
    img = tmp_path / "m.png"
    Image.new("RGB", (640, 640), (240, 240, 240)).save(img)
    tags = [("gojou_satoru", 4), ("jujutsu_kaisen", 0)]
    calls = {"n": 0, "boxes": 0}
    sc = {"v": [0.0, 0.0]}

    def fake_run(meta, im, bgr=False):
        calls["n"] += 1
        return np.array(sc["v"], dtype=np.float32)

    class Meta(dict):
        pass

    meta = Meta(sess=None, input="input", size=448, tags=tags, nhwc=True)
    old = (sc_anime._load, sc_anime._run, sc_anime._avatar_boxes, sc_anime._tiles,
           sc_anime._CACHE, sc_anime._anime_faces)
    sc_anime._CACHE = {}
    sc_anime._load = lambda d: meta
    sc_anime._run = fake_run
    sc_anime._anime_faces = lambda im, d: 0
    sc_anime._avatar_boxes = lambda im, limit=4: (calls.__setitem__("boxes", calls["boxes"] + 1) or [])
    sc_anime._tiles = lambda w, h: []
    cfg = {"vision": {"anime_role_dir": str(tmp_path), "anime_role_min_score": 0.35}}
    (tmp_path / "model.onnx").write_bytes(b"x")
    (tmp_path / "selected_tags.csv").write_text("tag_id,name,category\n", encoding="utf-8")
    hit = {"label": "anime", "conf": 0.99}
    miss = {"label": "real", "conf": 0.99}
    try:
        sc_anime._CACHE.clear()
        sc_anime.identify(str(img), cfg, deep=False, style_hint=hit)
        assert calls["boxes"] == 0, "deep=False 不该做头像裁剪深扫"
        assert calls["n"] == 2, f"整图只该试 RGB/BGR 两次，实际 {calls['n']}"
        sc_anime._CACHE.clear()
        calls["boxes"] = 0
        r = sc_anime.identify(str(img), cfg, deep=True, style_hint=hit)
        assert calls["boxes"] == 1, "有二次元迹象 + deep=True 应进入头像裁剪深扫"
        assert r["presence"]["hit"], r
        # 没有二次元迹象：deep=True 也不深扫；整图只认高置信（0.55），0.45 的弱命中不要
        sc_anime._CACHE.clear()
        calls["boxes"] = 0
        calls["n"] = 0
        sc["v"] = [0.45, 0.0]
        r = sc_anime.identify(str(img), cfg, deep=True, style_hint=miss)
        assert calls["boxes"] == 0, "无二次元人物迹象不该深扫"
        assert not r["ok"] and r["characters"] == [], r
        # 非常高置信的角色标签（≥0.55）即使在无迹象图里也保留（网页小缩略图等）
        sc_anime._CACHE.clear()
        sc["v"] = [0.60, 0.0]
        r = sc_anime.identify(str(img), cfg, deep=True, style_hint=miss)
        assert r["ok"] and r["characters"] and r["characters"][0]["raw"] == "gojou_satoru", r
        assert calls["boxes"] == 0
        # 弱迹象（单张动漫脸 + 风格 real）：不深扫，仍按 0.55 门槛——0.408 这种弱命中不要
        sc_anime._CACHE.clear()
        sc_anime._anime_faces = lambda im, d: 1
        calls["boxes"] = 0
        sc["v"] = [0.408, 0.0]
        r = sc_anime.identify(str(img), cfg, deep=True, style_hint=miss)
        assert r["presence"]["hit"] and not r["presence"]["strong"], r
        assert calls["boxes"] == 0, "弱迹象不该深扫（真人脸误触发，白跑 CPU）"
        assert not r["ok"] and r["characters"] == [], r
        sc_anime._anime_faces = lambda im, d: 0
    finally:
        (sc_anime._load, sc_anime._run, sc_anime._avatar_boxes,
         sc_anime._tiles, sc_anime._CACHE, sc_anime._anime_faces) = old
    print("  ok deep 开关 + 预检门控：强迹象才深扫；弱/无迹象不深扫、门槛 0.55")


def test_meme_role_terms():
    t = "[二次元角色] 五条悟（Gojou Satoru）、两面宿傩（Ryoumen Sukuna）｜作品：咒术回战"
    terms = sc_meme._role_terms(t)
    assert "五条悟" in terms and "咒术回战" in terms, terms
    assert sc_meme._role_terms("") == []
    q = sc_meme.build_query("地图共享位置", caption="", ocr_text="", role_text=t)
    assert "五条悟" in q or "咒术回战" in q, q
    print("  ok 梗图检索搜索词：角色名/作品名优先，长度受限", len(q))


def test_cloud_extra_has_role():
    """角色识别结果也要进云端战报（不只本地裁判能看到）。"""
    import shicurator as S
    t = "[二次元角色] 五条悟（Gojou Satoru）｜作品：咒术回战"
    a = S._extra_brief({"text": "群主：招募"}, [], {}, role_text=t)
    assert "二次元角色" in a and "五条悟" in a and "咒术回战" in a, a
    assert "[二次元角色]" not in a.split("二次元角色", 2)[1][:10], a
    b = S._extra_brief({"text": "群主：招募"}, [], {})
    assert "二次元角色" not in b, b
    # 提示词里要告诉云端怎么用这一行
    assert "二次元角色：" in S.DEFAULT_IMAGE_BLOCK and "本地标签模型" in S.DEFAULT_IMAGE_BLOCK
    print("  ok 云端战报带角色识别行（role_text）+ 提示词口径")


def test_variant_dirs_and_tool():
    for n in ("wd-swinv2-tagger-v3", "wd-convnext-tagger-v3",
              "wd-vit-large-tagger-v3", "wd-eva02-large-tagger-v3"):
        assert n in sc_anime._DIR_NAMES, n
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "tools", "fetch_anime_tagger.py")
    src = open(p, encoding="utf-8").read()
    assert "wd-swinv2-tagger-v3" in src and "wd-eva02-large-tagger-v3" in src
    assert "lbpcascade_animeface.xml" in src, "下载脚本要一并取动漫人脸级联（预检用）"
    print("  ok 同系列变体目录可识别 + 下载脚本支持 --model / 动漫脸级联")


def main():
    import tempfile
    from pathlib import Path
    import inspect
    sig = inspect.signature(test_skip_cases)
    with tempfile.TemporaryDirectory() as d:
        if "tmp_path" in sig.parameters:
            test_skip_cases(Path(d))
            test_deep_flag(Path(d))
        else:
            test_skip_cases()
    test_pick_format()
    test_prep_layout()
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d2:
        test_presence_gate(Path(d2))
    test_meme_role_terms()
    test_cloud_extra_has_role()
    test_variant_dirs_and_tool()
    print("全部通过")


if __name__ == "__main__":
    main()
