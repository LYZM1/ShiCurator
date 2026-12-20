# -*- coding: utf-8 -*-
"""sc_anime —— 本地二次元角色/作品识别（WD14 tagger ONNX，0 token，纯 CPU）。

为什么需要它：本地 VLM（Gemma/Qwen 小模型）看得懂「画面里有什么」，但经常认错
或认不出动漫角色——截图角落、拼图里的小图、头像框、贴纸里的角色都可能被描述成
别的东西或干脆略过，裁判只拿到这句不准确的描述，好梗就被判成「梗较弱」。WD14
tagger 是在 Danbooru 标签上训练的多标签模型，直接输出角色名
（如 gojou_satoru / ryoumen_sukuna_(jujutsu_kaisen)）和作品标签，只跑 ONNX CPU，
不占显存、不花 token。

做法（通用，不针对某一种版式）：
  0) 先做「画面里有没有二次元人物」预检（0 token、几十毫秒）：动漫人脸检测 +
     调用方给的风格线索（风格只当加分项，对融合梗图/截图并不可靠，不单独否决）；
  1) 整图先跑一次；
  2) 有二次元人物迹象、且整图认不出角色时，找图里「近方形/圆形的小块区域」裁出来
     放大再认——亮底框、暗底框两类都找（头像框、贴纸、表情、截图里嵌的小图、图标框
     都算）；找不到再按 2×2 带重叠分块扫一遍（任何角落、任何版式的小角色都覆盖）；
     没有迹象的图不做深扫，整图也只认高置信角色（≥0.55）——三次元人物图、无人物图
     不会乱认，也省掉多块裁剪推理；
  3) 置信度够的角色标签映射成「中文名（英文名 / 作品）」拼成一行 `[二次元角色]`，
     交给本地裁判当画面证据，同时把角色名/作品名喂给梗图检索当搜索词。

边界：模型没安装 / 没装 onnxruntime / 图读不出来 → ok=False 并说明原因，调用方
当这一步没发生，不影响搬运。模型约定目录（任一即可，自动找）：
  <models_root>/wd-vit-tagger-v3、<脚本目录>/models/wd-vit-tagger-v3、
  <脚本目录>/data/models/wd-vit-tagger-v3
目录里放 model.onnx + selected_tags.csv（下载见 tools/fetch_anime_tagger.py）。
同系列其它 WD v3 骨干（wd-swinv2-tagger-v3 / wd-convnext-tagger-v3 /
wd-vit-large-tagger-v3 / wd-eva02-large-tagger-v3）标签表格式一样，换目录即可直接跑，
输入尺寸/通道排布按 ONNX 输入形状自适应（在视觉「角色标签模型目录」里指过去就行）。
配置：vision.anime_role_enabled / anime_role_dir / anime_role_min_score。
"""
from __future__ import annotations

import csv
import os
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))

_LOCK = threading.RLock()
_MODELS: dict = {}
_CACHE: dict = {}
_CACHE_MAX = 64
_DIR_NAMES = ("wd-vit-tagger-v3", "wd14-tagger-v3", "wd14", "wd14-tagger",
              "wd-swinv2-tagger-v3", "wd-convnext-tagger-v3",
              "wd-vit-large-tagger-v3", "wd-eva02-large-tagger-v3")

# 二次元人物存在性预检用的动漫人脸级联（lbpcascade_animeface.xml，约 240KB，OpenCV 跑）。
# 它只回答「画面里有没有二次元脸」——看的是脸部结构（大眼、小嘴、线稿），和整体画风/
# 背景无关，所以「动漫人物 + 三次元截图/实景」的融合梗图也能认；没装 cv2 或没这个文件
# 就退回风格线索；两路都没条件时按「有」处理，不让缺模型把这一步关掉。
_FACE_XML = "lbpcascade_animeface.xml"
_FACE_SCALE = 1.05
_FACE_NEIGHBORS = 2
_FACE_MIN = 12
_FACE_MAX_SIDE = 900
_GATE_STYLE_CONF = 0.6
# 预检没有二次元人物迹象时整图只认这么高置信的角色标签：
# 实测三次元/无人图偶尔会冒出 0.35–0.45 的误报（直播截图被认成 Chris Redfield 0.408），
# 0.55 能把这类压掉，同时保留网页列表小缩略图那种「确实有但很弱」的命中（0.56–0.58）。
_GATE_MISS_MIN = 0.55
_CASCADE: dict = {}

# 常用角色 → (中文名, 作品中文)。没收录的角色会退成英文原名（去下划线首字母大写），
# 本地裁判与搜索引擎大多也认得；这里只补最常被转成梗图、中文名更直观的一批。
_CHAR_MAP = {
    "gojou_satoru": ("五条悟", "咒术回战"),
    "ryoumen_sukuna_(jujutsu_kaisen)": ("两面宿傩", "咒术回战"),
    "itadori_yuuji": ("虎杖悠仁", "咒术回战"),
    "fushiguro_megumi": ("伏黑惠", "咒术回战"),
    "kugisaki_nobara": ("钉崎野蔷薇", "咒术回战"),
    "monkey_d_luffy": ("路飞", "海贼王"),
    "roronoa_zoro": ("索隆", "海贼王"),
    "nami_(one_piece)": ("娜美", "海贼王"),
    "sanji_(one_piece)": ("山治", "海贼王"),
    "uzumaki_naruto": ("漩涡鸣人", "火影忍者"),
    "uchiha_sasuke": ("宇智波佐助", "火影忍者"),
    "haruno_sakura": ("春野樱", "火影忍者"),
    "hatake_kakashi": ("旗木卡卡西", "火影忍者"),
    "uchiha_itachi": ("宇智波鼬", "火影忍者"),
    "son_goku": ("孙悟空", "龙珠"),
    "kurosaki_ichigo": ("黑崎一护", "死神"),
    "kamado_tanjiro": ("灶门炭治郎", "鬼灭之刃"),
    "kamado_nezuko": ("灶门祢豆子", "鬼灭之刃"),
    "agatsuma_zenitsu": ("我妻善逸", "鬼灭之刃"),
    "hashibira_inosuke": ("嘴平伊之助", "鬼灭之刃"),
    "eren_yeager": ("艾伦·耶格尔", "进击的巨人"),
    "mikasa_ackerman": ("三笠·阿克曼", "进击的巨人"),
    "levi_(snk)": ("利威尔", "进击的巨人"),
    "denji_(chainsaw_man)": ("电次", "电锯人"),
    "makima_(chainsaw_man)": ("玛奇玛", "电锯人"),
    "power_(chainsaw_man)": ("帕瓦", "电锯人"),
    "anya_(spy_x_family)": ("阿尼亚", "间谍过家家"),
    "yor_briar": ("约尔·福杰", "间谍过家家"),
    "midoriya_izuku": ("绿谷出久", "我的英雄学院"),
    "bakugou_katsuki": ("爆豪胜己", "我的英雄学院"),
    "kujo_jotaro": ("空条承太郎", "JOJO的奇妙冒险"),
    "jotaro_kujo": ("空条承太郎", "JOJO的奇妙冒险"),
    "dio_brando": ("迪奥·布兰度", "JOJO的奇妙冒险"),
    "hatsune_miku": ("初音未来", "VOCALOID"),
    "frieren": ("芙莉莲", "葬送的芙莉莲"),
    "fern_(sousou_no_frieren)": ("菲伦", "葬送的芙莉莲"),
}

_SERIES_CN = {
    "jujutsu_kaisen": "咒术回战",
    "one_piece": "海贼王",
    "naruto": "火影忍者",
    "bleach": "死神",
    "dragon_ball": "龙珠",
    "kimetsu_no_yaiba": "鬼灭之刃",
    "demon_slayer": "鬼灭之刃",
    "shingeki_no_kyojin": "进击的巨人",
    "attack_on_titan": "进击的巨人",
    "chainsaw_man": "电锯人",
    "spy_x_family": "间谍过家家",
    "boku_no_hero_academia": "我的英雄学院",
    "my_hero_academia": "我的英雄学院",
    "jojo_no_kimyou_na_bouken": "JOJO的奇妙冒险",
    "vocaloid": "VOCALOID",
    "sousou_no_frieren": "葬送的芙莉莲",
    "frieren": "葬送的芙莉莲",
}


def _v(cfg: dict | None) -> dict:
    return ((cfg or {}).get("vision") or {})


def enabled(cfg: dict | None) -> bool:
    return bool(_v(cfg).get("anime_role_enabled", True))


def _has_model(d: str) -> bool:
    return bool(d and os.path.isfile(os.path.join(d, "model.onnx"))
                and os.path.isfile(os.path.join(d, "selected_tags.csv")))


def model_dir(cfg: dict | None = None) -> str:
    """找角色标签模型目录：先看配置，再按 models_root / 脚本目录自动找。"""
    p = str(_v(cfg).get("anime_role_dir") or "").strip()
    if p:
        return p if os.path.isabs(p) else os.path.join(ROOT, p)
    roots = []
    lr = str(((cfg or {}).get("local_model") or {}).get("models_root") or "").strip()
    if lr:
        roots.append(lr)
    roots += [os.path.join(ROOT, "models"), os.path.join(ROOT, "data", "models")]
    for r in roots:
        for name in _DIR_NAMES:
            d = os.path.join(r, name)
            if _has_model(d):
                return d
    return os.path.join(ROOT, "models", "wd-vit-tagger-v3")


def available(cfg: dict | None = None) -> dict:
    if not enabled(cfg):
        return {"ok": False, "why": "二次元角色识别已关闭", "dir": ""}
    d = model_dir(cfg)
    if not _has_model(d):
        return {"ok": False, "why": f"没有角色标签模型（{os.path.join(d, 'model.onnx')}）", "dir": d}
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "why": f"缺依赖：{type(exc).__name__}（需要 onnxruntime + numpy）",
                "dir": d}
    return {"ok": True, "why": "", "dir": d}


def _face_xml(d: str) -> str:
    """找动漫人脸级联文件：优先模型目录，其次 third_party / models。找不到返回空。"""
    for p in (os.path.join(d or "", _FACE_XML),
              os.path.join(ROOT, "third_party", _FACE_XML),
              os.path.join(ROOT, "models", _FACE_XML)):
        if p and os.path.isfile(p):
            return p
    return ""


def _cascade(xml: str):
    key = os.path.abspath(xml)
    with _LOCK:
        if key in _CASCADE:
            return _CASCADE[key]
        try:
            import cv2
            c = cv2.CascadeClassifier(xml)
            if c.empty():
                c = None
        except Exception:  # noqa: BLE001
            c = None
        _CASCADE[key] = c
        return c


def _anime_faces(img, d: str) -> int:
    """检测画面里的二次元人脸个数；没装 cv2 / 没有级联文件 → -1（表示没做预检）。"""
    xml = _face_xml(d)
    if not xml:
        return -1
    c = _cascade(xml)
    if c is None:
        return -1
    try:
        import cv2
        import numpy as np
        from PIL import Image
        g = img.convert("L")
        w, h = g.size
        if max(w, h) > _FACE_MAX_SIDE:
            s = _FACE_MAX_SIDE / float(max(w, h))
            g = g.resize((max(1, int(w * s)), max(1, int(h * s))), Image.BILINEAR)
        a = cv2.equalizeHist(np.ascontiguousarray(np.asarray(g)))
        faces = c.detectMultiScale(a, scaleFactor=_FACE_SCALE,
                                   minNeighbors=_FACE_NEIGHBORS,
                                   minSize=(_FACE_MIN, _FACE_MIN))
        return int(len(faces))
    except Exception:  # noqa: BLE001
        return -1


def presence(img, d: str, style_hint: dict | None = None) -> dict:
    """「画面里有没有二次元人物」预检（0 token，几十毫秒）。

    两路信号，命中任一即算有（宁松勿严：误触只是多跑一次识别，漏掉才是真损失）：
      · 动漫人脸检测（lbpcascade_animeface.xml）：专门认二次元脸，和整体画风/背景无关，
        「动漫人物 + 三次元截图/实景/拼贴」的融合梗图也能认出来；
      · 风格线索（调用方从本地鉴图漏斗拿到的 style）：anime/rendered 且置信度 ≥0.6。
        注意风格模型对融合梗图并不准（实测大量二次元图/截图被判 real），只当加分项，
        不能单独拿来否决——否则融合梗图会被整批跳过。
    返回 {hit, strong, why, faces, available}：
      · hit：有二次元人物迹象；
      · strong：迹象够强（风格像动漫，或动漫脸 ≥2 张）——按正常阈值 0.35 认角色，允许深扫；
        只有 1 张动漫脸且风格判 real 算「弱迹象」（级联对真人脸偶尔也会误触发，如直播
        截图/真人照）：不深扫（实测白跑 6–11 秒），角色标签门槛提到 0.55；
        无迹象则同样不深扫、门槛 0.55。
      · available=False 表示两路都没条件做（没装 cv2、没有级联文件、调用方也没给风格
        线索），此时 hit=True/strong=True，调用方按原来的方式照常识别。
    """
    why = []
    faces = _anime_faces(img, d)
    style_ok = isinstance(style_hint, dict)
    strong = False
    if faces > 0:
        why.append(f"动漫脸×{faces}")
        if faces >= 2:
            strong = True
    if style_ok:
        lab = str(style_hint.get("label") or "")
        try:
            cf = float(style_hint.get("conf") or 0)
        except (TypeError, ValueError):
            cf = 0.0
        if lab in ("anime", "rendered") and cf >= _GATE_STYLE_CONF:
            why.append(f"风格={lab}({cf:.2f})")
            strong = True
    available = faces >= 0 or style_ok
    if not available:
        strong = True
    return {"hit": bool(why) or not available, "strong": strong, "why": "、".join(why),
            "faces": max(0, faces), "available": available}


def _load(d: str):
    """加载 ONNX 会话 + 标签表（缓存）。"""
    key = os.path.abspath(d)
    with _LOCK:
        hit = _MODELS.get(key)
        if hit:
            return hit
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 2) // 2))
        so.inter_op_num_threads = 1
        so.log_severity_level = 3
        sess = ort.InferenceSession(os.path.join(d, "model.onnx"), sess_options=so,
                                    providers=["CPUExecutionProvider"])
        inp = sess.get_inputs()[0]
        shape = list(getattr(inp, "shape", []) or [])
        size = 448
        if len(shape) >= 4 and isinstance(shape[2], int) and shape[2] > 0:
            size = int(shape[2])
        # 通道在前 [N,3,H,W] 还是通道在后 [N,H,W,3]：SmilingWolf 官方导出是 NHWC，
        # 社区镜像 NCHW/NHWC 都有，按输入形状决定，不猜。
        nhwc = bool(len(shape) >= 4 and shape[3] == 3 and shape[1] != 3)
        tags = []
        with open(os.path.join(d, "selected_tags.csv"), encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                try:
                    cat = int(row.get("category") or 0)
                except (TypeError, ValueError):
                    cat = 0
                tags.append((str(row.get("name") or "").strip(), cat))
        meta = {"sess": sess, "input": inp.name, "size": size, "tags": tags, "nhwc": nhwc}
        _MODELS[key] = meta
        return meta


def _prep(img, size: int, bgr: bool = False, nhwc: bool = False):
    """白底补方 + 缩到模型尺寸，返回 float32（0–255，WD14 不归一化）。"""
    import numpy as np
    from PIL import Image
    img = img.convert("RGB")
    w, h = img.size
    side = max(w, h)
    canvas = Image.new("RGB", (side, side), (255, 255, 255))
    canvas.paste(img, ((side - w) // 2, (side - h) // 2))
    if side != size:
        canvas = canvas.resize((size, size), Image.BICUBIC)
    arr = np.asarray(canvas, dtype=np.float32)
    if bgr:
        arr = arr[:, :, ::-1]
    if nhwc:
        return np.ascontiguousarray(arr[None, ...])
    return np.ascontiguousarray(arr.transpose(2, 0, 1)[None, ...])


def _run(meta, img, bgr: bool = False):
    """返回与 tags 对齐的概率向量（float32）。"""
    import numpy as np
    x = _prep(img, meta["size"], bgr=bgr, nhwc=bool(meta.get("nhwc")))
    try:
        y = meta["sess"].run(None, {meta["input"]: x})[0]
    except Exception:
        # 万一元数据没识别出布局：换另一种排布再试一次
        x2 = _prep(img, meta["size"], bgr=bgr, nhwc=not bool(meta.get("nhwc")))
        y = meta["sess"].run(None, {meta["input"]: x2})[0]
        meta["nhwc"] = not bool(meta.get("nhwc"))
    p = np.asarray(y, dtype=np.float32).reshape(-1)
    if p.size != len(meta["tags"]):
        # 个别镜像导出会多/少一行 rating；截到标签表长度
        p = p[:len(meta["tags"])]
    if p.size and (float(p.max()) > 1.001 or float(p.min()) < -0.001):
        p = 1.0 / (1.0 + np.exp(-p))
    return np.clip(p, 0.0, 1.0)


def _components(mask):
    """纯 numpy/Python 的 8 邻域连通域（mask 很小，几百×几百），返回 (x,y,w,h,area)。"""
    h, w = mask.shape
    seen = mask.copy()
    out = []
    for yy in range(h):
        row = seen[yy]
        for xx in range(w):
            if not row[xx]:
                continue
            stack = [(yy, xx)]
            seen[yy, xx] = False
            x0 = x1 = xx
            y0 = y1 = yy
            area = 0
            while stack:
                cy, cx = stack.pop()
                area += 1
                if cx < x0:
                    x0 = cx
                if cx > x1:
                    x1 = cx
                if cy < y0:
                    y0 = cy
                if cy > y1:
                    y1 = cy
                for dy in (-1, 0, 1):
                    ny = cy + dy
                    if ny < 0 or ny >= h:
                        continue
                    for dx in (-1, 0, 1):
                        nx = cx + dx
                        if nx < 0 or nx >= w:
                            continue
                        if seen[ny, nx]:
                            seen[ny, nx] = False
                            stack.append((ny, nx))
            out.append((x0, y0, x1 - x0 + 1, y1 - y0 + 1, area))
    return out


def _avatar_boxes(img, limit: int = 4):
    """找图里「近方形/圆形」的小块区域（头像框、贴纸、小图、图标框都算）。

    通用启发式：亮底框（像素 >212）和暗底框（像素 <40）两类连通域都扫，
    按宽高比 + 填充率筛掉文字行/大背景，返回原图坐标裁剪框；找不到返回空，不报错。
    """
    import numpy as np
    from PIL import Image
    w, h = img.size
    if min(w, h) < 160:
        return []
    g = img.convert("L")
    scale = 1.0
    if max(w, h) > 360:
        scale = 360.0 / max(w, h)
        g = g.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.BILINEAR)
    sw, sh = g.size
    a = np.asarray(g)
    cands = []
    min_side = max(14, int(min(sw, sh) * 0.075))
    max_side = int(min(sw, sh) * 0.34)
    # 亮底框 + 暗底框：深浅两套 UI 都能覆盖（仍按近方形+填充率筛，不会把整块背景当框）
    for mask in (a > 212, a < 40):
        for (x, y, bw, bh, area) in _components(mask):
            if bw < min_side or bh < min_side or bw > max_side or bh > max_side:
                continue
            ar = bw / float(max(1, bh))
            fill = area / float(max(1, bw * bh))
            if 0.72 <= ar <= 1.42 and fill >= 0.35:
                # 边框本身算进裁剪：向四周多留 8%
                pad_x, pad_y = int(bw * 0.08), int(bh * 0.08)
                cands.append((area, x, y, bw, bh, pad_x, pad_y))
    cands.sort(reverse=True)
    boxes = []
    inv = 1.0 / scale
    for (_, x, y, bw, bh, px, py) in cands:
        x0 = max(0, int((x - px) * inv))
        y0 = max(0, int((y - py) * inv))
        x1 = min(w, int((x + bw + px) * inv))
        y1 = min(h, int((y + bh + py) * inv))
        box = (x0, y0, x1, y1)
        if any(abs(x0 - b[0]) < 12 and abs(y0 - b[1]) < 12 for b in boxes):
            continue
        boxes.append(box)
        if len(boxes) >= limit:
            break
    return boxes


def _tiles(w: int, h: int):
    """2×2 带 18% 重叠的切块，兜底找小脸。"""
    out = []
    for gy in (0, 1):
        for gx in (0, 1):
            x0 = max(0, int(w * (0.5 * gx - 0.09)))
            y0 = max(0, int(h * (0.5 * gy - 0.09)))
            x1 = min(w, int(w * (0.5 * gx + 0.59)))
            y1 = min(h, int(h * (0.5 * gy + 0.59)))
            if x1 - x0 >= 64 and y1 - y0 >= 64:
                out.append((x0, y0, x1, y1))
    return out


def _pretty(tag: str) -> str:
    """hatsune_miku → Hatsune Miku；去掉括号里的作品限定。"""
    t = tag.split("(")[0].strip("_")
    words = [w for w in t.replace("-", "_").split("_") if w]
    out = []
    for w in words:
        if w.isupper() or (len(w) <= 3 and w.isalpha() and w.lower() in ("ex", "vs", "d", "x")):
            out.append(w)
        else:
            out.append(w[:1].upper() + w[1:])
    return " ".join(out) or tag


def _pick(scores, tags, min_score: float, top_chars: int = 4):
    """从整段概率里挑角色标签（category 4），同时收集相关作品名。"""
    chars = []
    series = []
    for i, (name, cat) in enumerate(tags):
        if i >= len(scores):
            break
        if cat != 4:
            continue
        sc = float(scores[i])
        if sc < min_score or not name:
            continue
        chars.append((sc, name))
    chars.sort(reverse=True)
    chars = chars[:top_chars]
    for sc, name in chars:
        cn = _CHAR_MAP.get(name)
        if cn:
            if cn[1] and cn[1] not in series:
                series.append(cn[1])
        if "(" in name and name.endswith(")"):
            inner = name[name.find("(") + 1:-1].strip()
            cn_s = _SERIES_CN.get(inner)
            label = cn_s or _pretty(inner)
            if label and label not in series:
                series.append(label)
    # 通用标签里也常直接带作品名（如 jujutsu_kaisen）
    for i, (name, cat) in enumerate(tags):
        if i >= len(scores) or cat != 0:
            continue
        if float(scores[i]) < max(0.4, min_score + 0.05):
            continue
        cn_s = _SERIES_CN.get(name)
        if cn_s and cn_s not in series:
            series.append(cn_s)
    return chars, series[:3]


def _merge(base, extra):
    """按元素取最大，合并多次推理的角色/作品概率。"""
    import numpy as np
    return np.maximum(base, extra)


def _format(chars, series) -> dict:
    names_cn, names_en, labels = [], [], []
    for sc, raw in chars:
        cn = _CHAR_MAP.get(raw)
        if cn:
            cn_name = cn[0]
            en = _pretty(raw)
            if cn_name not in names_cn:
                names_cn.append(cn_name)
            if en and en.lower() not in [x.lower() for x in names_en]:
                names_en.append(en)
            labels.append(f"{cn_name}（{en}）" if en else cn_name)
        else:
            en = _pretty(raw)
            if en and en not in names_cn:
                names_cn.append(en)
            labels.append(en)
    if not labels:
        return {"text": "", "keywords": []}
    text = "、".join(dict.fromkeys(labels))
    if series:
        text += "｜作品：" + "、".join(series[:3])
    kws = []
    for x in names_cn + series:
        x = str(x or "").strip()
        if x and len(x) <= 12 and x not in kws:
            kws.append(x)
    return {"text": "[二次元角色] " + text, "keywords": kws[:5]}


def identify(path: str, cfg: dict | None = None, deep: bool = False,
             style_hint: dict | None = None) -> dict:
    """识别图片里的二次元角色/作品。返回：
    {"ok","characters":[{"name","raw","score"}],"series":[...],"text","keywords",
     "model","ms","error","skipped","presence":{"hit","why","faces"}}
    ok=False 只表示这一步没结果，调用方当没发生即可。
    deep=True：有二次元人物迹象、且整图认不出时，再做「局部小块区域裁剪 + 2×2 分块」
    深扫（每块一次 CPU 推理，约 0.3–1 秒）；调用方只在本来就要看图/文字很薄时开。
    style_hint：调用方从本地鉴图漏斗拿到的该图风格 {"label","conf"}（可空），只用来当
    预检加分项；没有二次元人物迹象的图不做深扫，整图也只用更高的阈值（0.55）认角色。
    """
    cfg = cfg or {}
    out = {"ok": False, "characters": [], "series": [], "text": "", "keywords": [],
           "model": "", "ms": 0, "error": "", "skipped": False,
           "presence": {"hit": True, "strong": True, "why": "", "faces": 0}}
    t0 = time.time()
    if not enabled(cfg):
        out.update({"skipped": True, "error": "二次元角色识别已关闭"})
        return out
    try:
        st = os.stat(path)
    except Exception:
        out.update({"skipped": True, "error": "图片不存在"})
        return out
    if not os.path.isfile(path):
        out.update({"skipped": True, "error": "图片不存在"})
        return out
    d = model_dir(cfg)
    if not _has_model(d):
        out.update({"skipped": True, "error": "没有角色标签模型（可选功能，未安装）"})
        return out
    try:
        import numpy as np
        from PIL import Image
        meta = _load(d)
    except Exception as exc:  # noqa: BLE001
        out.update({"skipped": True, "error": f"角色标签模型加载失败：{type(exc).__name__}: {str(exc)[:80]}"})
        return out
    ck = (os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size), bool(deep),
          f"{str((style_hint or {}).get('label') or '')}:{float((style_hint or {}).get('conf') or 0):.2f}"
          if isinstance(style_hint, dict) else "")
    with _LOCK:
        hit = _CACHE.get(ck)
        if hit:
            hit = dict(hit)
            hit["ms"] = int((time.time() - t0) * 1000)
            return hit
    try:
        min_score = float(_v(cfg).get("anime_role_min_score", 0.35) or 0.35)
        with Image.open(path) as im:
            img = im.convert("RGB")
        # 二次元人物预检：有动漫脸 / 风格像动漫（且置信够）才做深扫；否则整图只认高置信角色
        _pre = presence(img, d, style_hint)
        _hit = bool(_pre.get("hit"))
        _strong = bool(_pre.get("strong"))
        _eff_min = min_score if _strong else max(min_score, _GATE_MISS_MIN)
        out["presence"] = {"hit": _hit, "strong": _strong,
                           "why": str(_pre.get("why") or ""),
                           "faces": int(_pre.get("faces") or 0)}
        # 模型输入是 RGB 还是 BGR：用同一张图两种都试，选有角色/标签更多的那种——
        # 对普通图两者差不多；对细线头像，训练时的通道顺序差别很明显（多数 WD14 导出是 RGB）。
        best_scores = None
        for bgr in (False, True):
            try:
                sc = _run(meta, img, bgr=bgr)
            except Exception:
                continue
            chars, series = _pick(sc, meta["tags"], _eff_min)
            if best_scores is None or len(chars) > 0:
                best_scores = sc
            if chars:
                break
        if best_scores is None:
            raise RuntimeError("ONNX 推理失败")
        chars, series = _pick(best_scores, meta["tags"], _eff_min)
        # 整图没认出角色 → （强二次元人物迹象 + deep）裁图里的局部小块区域 / 2×2 分块再认
        if not chars and deep and _strong:
            for box in _avatar_boxes(img):
                try:
                    sc = _run(meta, img.crop(box), bgr=False)
                except Exception:
                    continue
                best_scores = _merge(best_scores, sc)
            chars, series = _pick(best_scores, meta["tags"], _eff_min)
        if not chars and deep and _strong:
            w, h = img.size
            if min(w, h) >= 320:
                for box in _tiles(w, h):
                    try:
                        sc = _run(meta, img.crop(box), bgr=False)
                    except Exception:
                        continue
                    best_scores = _merge(best_scores, sc)
                chars, series = _pick(best_scores, meta["tags"], _eff_min)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        out["ms"] = int((time.time() - t0) * 1000)
        return out
    fmt = _format(chars, series)
    out["characters"] = [{"name": _CHAR_MAP.get(raw, (_pretty(raw), ""))[0],
                          "raw": raw, "score": round(sc, 3)} for sc, raw in chars]
    out["series"] = series
    out["text"] = fmt["text"]
    out["keywords"] = fmt["keywords"]
    out["model"] = os.path.basename(os.path.normpath(d)) or "wd-vit-tagger-v3"
    out["ok"] = bool(fmt["text"])
    if not out["ok"]:
        out["error"] = ""
    out["ms"] = int((time.time() - t0) * 1000)
    with _LOCK:
        _CACHE[ck] = dict(out)
        if len(_CACHE) > _CACHE_MAX:
            for k in list(_CACHE.keys())[:max(1, len(_CACHE) - _CACHE_MAX)]:
                _CACHE.pop(k, None)
    return out


def release() -> dict:
    """释放模型会话（急停/卸载时用）。"""
    with _LOCK:
        n = len(_MODELS)
        _MODELS.clear()
        _CACHE.clear()
    return {"released": n}
