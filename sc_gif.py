# -*- coding: utf-8 -*-
"""GIF（动图）多帧取样工具。

以前 OCR / 器官检测 / 本地安全预筛 / 云端看图全都只取 GIF 首帧，
首帧干净、后面几帧露点或出现敏感领导人就会整条漏过去。
这里统一提供「按帧取样 + 拼成一张联系表」的能力，所有读图入口共用。

2026-12-18 第 8 条：动图取样口径改为「中段三帧、非连续」。
  · 三次元（real）动图在采集入口就整条转审核群，不走这里的取样（见 shicurator）；
  · 二次元 / 3D 动图取中段 [30%, 70%] 里相邻至少隔 1 帧的 3 帧：
    首帧常是黑场/片头，末帧常是片尾/循环回弹，中段信息量最大；
    非连续是为了「这一帧没露、下一帧才露」的内容不漏。
"""
import base64
import math
import os
import tempfile
from io import BytesIO

MIDDLE_FRAMES = 3   # 动图统一取中段 3 帧


def _is_animated_im(im) -> bool:
    try:
        return bool(getattr(im, "is_animated", False) and int(getattr(im, "n_frames", 1) or 1) > 1)
    except Exception:  # noqa: BLE001
        return False


def is_animated(path: str) -> bool:
    if not path or not str(path).lower().endswith((".gif", ".webp", ".apng")):
        return False
    try:
        from PIL import Image
        with Image.open(path) as im:
            return _is_animated_im(im)
    except Exception:  # noqa: BLE001
        return False


def middle_indices(n: int, k: int = MIDDLE_FRAMES) -> list:
    """从 n 帧里挑 k 帧「中段、非连续」的帧序号（0 起）。

    · 区间：默认取 [30%, 70%]，避开片头/黑场与片尾回弹；
    · 非连续：相邻两帧序号至少差 2（中间隔一帧）；
    · 帧数不够（n <= k 或实在拉不开间隔）时退化成能取几个取几个 / 均匀取。
    """
    n = int(n or 0)
    if n <= 0:
        return []
    k = max(1, min(int(k or MIDDLE_FRAMES), n))
    if n <= k:
        return list(range(n))
    lo = int(n * 0.30)
    hi = min(n - 1, int(math.ceil(n * 0.70)) - 1)
    if hi - lo + 1 < k:
        lo, hi = 0, n - 1
    if k == 1:
        return [(lo + hi) // 2]
    span = float(hi - lo)
    pos = [lo + int(round(i * span / (k - 1))) for i in range(k)]
    # 相邻的往后拉开：间隔至少 2
    for i in range(1, k):
        if pos[i] <= pos[i - 1] + 1:
            pos[i] = pos[i - 1] + 2
    # 拉出界了就整体往前顶
    if pos[-1] > hi:
        pos[-1] = hi
        for i in range(k - 2, -1, -1):
            if pos[i] >= pos[i + 1] - 1:
                pos[i] = pos[i + 1] - 2
    if pos[0] < 0 or pos[-1] > n - 1 or len(set(pos)) < k:
        # 帧数太少实在拉不开：退回均匀取 k 帧
        pos = [int(round(i * (n - 1) / float(k - 1))) for i in range(k)]
    return [max(0, min(n - 1, int(x))) for x in pos]


# 兼容旧名字（外部工具脚本可能还在调）
_frame_indices = middle_indices


def _read_frames(path: str, idxs: list) -> list:
    out = []
    try:
        from PIL import Image
        with Image.open(path) as im:
            for i in idxs:
                try:
                    if i:
                        im.seek(i)
                    out.append(im.convert("RGB").copy())
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        return []
    return out


def frames(path: str, max_frames: int = MIDDLE_FRAMES) -> tuple:
    """返回 (RGB 帧列表, 是否动图)。

    动图取「中段非连续」帧（默认 3 帧，见 middle_indices）；max_frames 只用于
    取更少（< 3 时生效），大于 3 一律按 3 算。静止图就是 1 帧。出错返回 ([], False)。
    """
    try:
        from PIL import Image
        with Image.open(path) as im:
            animated = _is_animated_im(im)
            n = int(getattr(im, "n_frames", 1) or 1) if animated else 1
        if not animated:
            return _read_frames(path, [0]), False
        k = int(max_frames or MIDDLE_FRAMES)
        if k < 1:
            k = MIDDLE_FRAMES
        k = min(k, MIDDLE_FRAMES, n)
        idxs = middle_indices(n, k)
        return _read_frames(path, idxs), True
    except Exception:  # noqa: BLE001
        return [], False


def middle_frames(path: str, k: int = MIDDLE_FRAMES) -> tuple:
    """直接按「中段非连续」取帧，返回 (RGB 帧列表, 帧序号列表)；非动图返回 ([首帧], [0])。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            animated = _is_animated_im(im)
            n = int(getattr(im, "n_frames", 1) or 1) if animated else 1
        if not animated:
            return _read_frames(path, [0]), [0]
        idxs = middle_indices(n, k)
        return _read_frames(path, idxs), idxs
    except Exception:  # noqa: BLE001
        return [], []


def frame_paths(path: str, max_frames: int = MIDDLE_FRAMES) -> tuple:
    """把取样帧写成临时 PNG，返回 (路径列表, 需清理的临时路径列表)。
    不是动图直接返回 ([path], [])。"""
    if not is_animated(path):
        return [path], []
    pics, _animated = frames(path, max_frames=max_frames)
    paths, tmp = [], []
    for im in pics:
        try:
            fd, p = tempfile.mkstemp(prefix="scgif_", suffix=".png")
            os.close(fd)
            im.save(p, format="PNG")
            paths.append(p)
            tmp.append(p)
        except Exception:  # noqa: BLE001
            continue
    if not paths:
        return [path], []
    return paths, tmp


def contact_sheet(path: str, max_frames: int = MIDDLE_FRAMES, max_side: int = 768):
    """动图取样拼成一张网格图（静止图返回单帧原图）；失败返回 None。
    云端看图、本地安全预筛用：一张图里能看到动图各个时间点。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return None
    pics, animated = frames(path, max_frames=max_frames)
    if not pics:
        return None
    if not animated or len(pics) == 1:
        return pics[0]
    n = len(pics)
    cols = 2 if n <= 4 else 3
    rows = (n + cols - 1) // cols
    cell_w = max(64, int(max_side) // cols)
    cell_h = max(64, int(max_side) // rows)
    sheet = Image.new("RGB", (cell_w * cols, cell_h * rows), (24, 24, 24))
    for i, im in enumerate(pics):
        try:
            w, h = im.size
            r = min(cell_w / float(w), cell_h / float(h))
            nw, nh = max(1, int(w * r)), max(1, int(h * r))
            th = im.resize((nw, nh), Image.LANCZOS)
            x = (i % cols) * cell_w + (cell_w - nw) // 2
            y = (i // cols) * cell_h + (cell_h - nh) // 2
            sheet.paste(th, (x, y))
        except Exception:  # noqa: BLE001
            continue
    return sheet


def contact_b64(path: str, max_frames: int = MIDDLE_FRAMES, max_side: int = 768,
                quality: int = 85) -> str:
    """动图联系表 / 静止单帧 → JPEG base64。"""
    sheet = contact_sheet(path, max_frames=max_frames, max_side=max_side)
    if sheet is None:
        return ""
    try:
        if max(sheet.size) > max_side:
            sheet.thumbnail((max_side, max_side))
        buf = BytesIO()
        sheet.save(buf, format="JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception:  # noqa: BLE001
        return ""
