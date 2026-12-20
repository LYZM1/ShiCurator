#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载「二次元角色识别」用的 WD14 tagger 模型（可选，0 token、纯 CPU）。

默认下 SmilingWolf/wd-vit-tagger-v3（ViT-tagger v3，448×448，10861 个 Danbooru 标签）：
  · model.onnx         约 361MB
  · selected_tags.csv  约 300KB（标签名 + 类别；category=4 是角色）
  · lbpcascade_animeface.xml  约 240KB（可选：动漫人脸级联，给「画面里有没有二次元
    人物」预检用；从 nagadomi/lbpcascade_animeface 下载，装好后才做「无迹象不深扫」，
    没有它也能跑，只是预检只剩风格线索一路）

同系列其它 v3 骨干也能下（标签表格式一样，程序直接认，在配置里把 vision.anime_role_dir
指到对应目录即可）：
  --model vit          wd-vit-tagger-v3       361MB  默认，速度/体积/精度平衡
  --model swinv2       wd-swinv2-tagger-v3    446MB  同量级，官方验证 F1 略高
  --model convnext     wd-convnext-tagger-v3  377MB  同量级，纯卷积
  --model vit-large    wd-vit-large-tagger-v3 1.2GB  更大更准，CPU 推理慢几倍
  --model eva02-large  wd-eva02-large-tagger-v3 1.2GB 同系列精度最高，CPU 最慢

下载到 <脚本目录>/models/<模型名>/（sc_anime 会自动找到；也可在配置里把
vision.anime_role_dir 指到别处）。不装也能跑：这一步会自动跳过，只是少一路
「画面证据」，画面里有动漫角色的梗图/拼图/小图识别率会低一些。

用法：
  python tools/fetch_anime_tagger.py            # 默认走 hf-mirror（国内可达），8 线程分片
  python tools/fetch_anime_tagger.py --model swinv2
  python tools/fetch_anime_tagger.py --jobs 4   # 限速/限连接
  python tools/fetch_anime_tagger.py --source hf  # 直连 huggingface.co
  python tools/fetch_anime_tagger.py --dest D:/Ai/Models/wd-vit-tagger-v3
  python tools/fetch_anime_tagger.py --check    # 只检查已装文件是否完整

断点续传：每个分片按 Range 续，下完校验字节数后合并，失败的分片自动重试。
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

REPO = "SmilingWolf/wd-vit-tagger-v3"
MIRROR = "https://hf-mirror.com"
HF = "https://huggingface.co"
FILES = [
    # (文件名, 精确字节数；0 = 不校验精确大小只用下限)
    ("model.onnx", 378_536_310),
    ("selected_tags.csv", 0),
]
MIN_CSV = 100_000
# 动漫人脸级联（预检「有没有二次元人物」用）：OpenCV LBP 级联，约 240KB，
# 不在 HuggingFace 上，单独从 GitHub/jsDelivr 取；失败不影响主模型安装。
FACE_XML = "lbpcascade_animeface.xml"
FACE_URLS = (
    "https://cdn.jsdelivr.net/gh/nagadomi/lbpcascade_animeface@master/lbpcascade_animeface.xml",
    "https://raw.githubusercontent.com/nagadomi/lbpcascade_animeface/master/lbpcascade_animeface.xml",
)
MIN_XML = 100_000
# --model 选项 → (HuggingFace 仓库, 目录名, model.onnx 精确字节数)
MODELS = {
    "vit": ("SmilingWolf/wd-vit-tagger-v3", "wd-vit-tagger-v3", 378_536_310),
    "swinv2": ("SmilingWolf/wd-swinv2-tagger-v3", "wd-swinv2-tagger-v3", 467_460_978),
    "convnext": ("SmilingWolf/wd-convnext-tagger-v3", "wd-convnext-tagger-v3", 394_990_732),
    "vit-large": ("SmilingWolf/wd-vit-large-tagger-v3", "wd-vit-large-tagger-v3", 1_260_645_673),
    "eva02-large": ("SmilingWolf/wd-eva02-large-tagger-v3", "wd-eva02-large-tagger-v3", 1_260_435_999),
}


def _select_model(name: str) -> str:
    """切换要下载的模型（改模块级 REPO / FILES），返回默认安装目录名。"""
    global REPO, FILES
    repo, dname, onnx_size = MODELS[name]
    REPO = repo
    FILES = [("model.onnx", onnx_size), ("selected_tags.csv", 0)]
    return dname


def _human(n: int) -> str:
    return f"{n / 1048576:.1f}MB"


def _base_url(source: str) -> str:
    return (MIRROR if source == "mirror" else HF).rstrip("/")


def _file_url(base: str, name: str) -> str:
    return f"{base}/{REPO}/resolve/main/{name}?download=true"


def _check_dir(dest: str) -> list:
    """返回缺失/大小不对的文件说明列表；空列表 = 已装好。"""
    bad = []
    for name, want in FILES:
        p = os.path.join(dest, name)
        if not os.path.isfile(p):
            bad.append(f"缺 {name}")
            continue
        sz = os.path.getsize(p)
        if want and sz != want:
            bad.append(f"{name} 大小不对（{sz} ≠ {want}）")
        elif not want and sz < MIN_CSV:
            bad.append(f"{name} 太小（{sz} 字节）")
    return bad


def _ensure_face_xml(dest: str) -> bool:
    """下载动漫人脸级联（可选，失败不报错）。返回是否就绪。"""
    final = os.path.join(dest, FACE_XML)
    if os.path.isfile(final) and os.path.getsize(final) >= MIN_XML:
        return True
    for url in FACE_URLS:
        try:
            if _need_requests():
                import requests
                r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=(15, 40))
                r.raise_for_status()
                data = r.content
            else:
                import urllib.request
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=40) as resp:
                    data = resp.read()
            if len(data) < MIN_XML:
                continue
            with open(final + ".part", "wb") as fh:
                fh.write(data)
            os.replace(final + ".part", final)
            print(f"  [完成] {FACE_XML}（{_human(len(data))}）", flush=True)
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"  [跳过] {FACE_XML} 下载失败（{type(exc).__name__}），稍后可重跑本脚本补下", flush=True)
    return False


def _need_requests():
    try:
        import requests  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _download(name: str, want: int, url: str, dest: str, jobs: int = 8) -> bool:
    """分片 Range 下载（可续传）。返回是否成功。"""
    parts_dir = os.path.join(dest, ".parts_" + name)
    final = os.path.join(dest, name)
    if os.path.isfile(final):
        sz = os.path.getsize(final)
        if (want and sz == want) or (not want and sz >= MIN_CSV):
            print(f"  [跳过] {name} 已存在（{_human(sz)}）", flush=True)
            return True
        os.remove(final)
    os.makedirs(parts_dir, exist_ok=True)

    if want <= 0:
        # 小文件不分片：单连接下载
        if _need_requests():
            import requests
            req = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=(20, 60))
            req.raise_for_status()
            tmp = final + ".part"
            with open(tmp, "wb") as fh:
                fh.write(req.content)
            os.replace(tmp, final)
        else:
            import urllib.request
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as r, open(final + ".part", "wb") as fh:
                fh.write(r.read())
            os.replace(final + ".part", final)
        print(f"  [完成] {name}（{_human(os.path.getsize(final))}）", flush=True)
        return True

    if not _need_requests():
        # 没装 requests：退回单线程 urllib（慢但不至于下不了）
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        tmp = final + ".part"
        have = os.path.getsize(tmp) if os.path.isfile(tmp) else 0
        if have:
            req.add_header("Range", f"bytes={have}-")
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "ab" if have else "wb") as fh:
            got = have if have else 0
            while True:
                blk = r.read(1 << 20)
                if not blk:
                    break
                fh.write(blk)
                got += len(blk)
                sys.stdout.write(f"\r  {name} {_human(got)} / {_human(want)}")
                sys.stdout.flush()
        print("", flush=True)
        if os.path.getsize(tmp) != want:
            print(f"  [失败] {name} 大小不对（{os.path.getsize(tmp)} ≠ {want}）", flush=True)
            return False
        os.replace(tmp, final)
        return True

    import requests
    n = max(1, min(16, int(jobs)))
    chunk = (want + n - 1) // n
    errors = []
    best = [0]
    lock = threading.Lock()

    def work(i: int):
        a = i * chunk
        b = min(want - 1, a + chunk - 1)
        need = b - a + 1
        fp = os.path.join(parts_dir, f"p{i}")
        for attempt in range(6):
            try:
                have = os.path.getsize(fp) if os.path.isfile(fp) else 0
                if have >= need:
                    with lock:
                        best[0] += have
                    return
                h = {"Range": f"bytes={a + have}-{b}", "User-Agent": "Mozilla/5.0"}
                with requests.get(url, headers=h, stream=True, timeout=(20, 90)) as r:
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {r.status_code}")
                    with open(fp, "ab") as fh:
                        for blk in r.iter_content(1 << 20):
                            if blk:
                                fh.write(blk)
                                with lock:
                                    best[0] += len(blk)
            except Exception as exc:  # noqa: BLE001
                print(f"\n  分片 {i} 重试（{type(exc).__name__}: {str(exc)[:60]}）", flush=True)
                time.sleep(1.5)
        errors.append(i)

    base = [os.path.getsize(os.path.join(parts_dir, f"p{i}"))
            for i in range(n) if os.path.isfile(os.path.join(parts_dir, f"p{i}"))]
    best[0] = sum(base)
    ths = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(n)]
    for t in ths:
        t.start()
    t0 = time.time()
    while any(t.is_alive() for t in ths):
        time.sleep(0.5)
        with lock:
            got = best[0]
        el = max(0.1, time.time() - t0)
        sys.stdout.write(f"\r  {name} {_human(got)} / {_human(want)}  "
                         f"({_human(got / el)}/s)   ")
        sys.stdout.flush()
    for t in ths:
        t.join()
    print("", flush=True)
    if errors:
        print(f"  [失败] {name} 有分片没下完：{sorted(errors)}（重跑本脚本会续传）", flush=True)
        return False
    sum_ok = all(os.path.isfile(os.path.join(parts_dir, f"p{i}"))
                 and os.path.getsize(os.path.join(parts_dir, f"p{i}")) ==
                 min(want - 1, (i + 1) * chunk - 1) - i * chunk + 1 for i in range(n))
    if not sum_ok:
        print(f"  [失败] {name} 分片大小校验未过（重跑本脚本会续传）", flush=True)
        return False
    tmp = final + ".merging"
    with open(tmp, "wb") as out:
        for i in range(n):
            with open(os.path.join(parts_dir, f"p{i}"), "rb") as fh:
                while True:
                    blk = fh.read(4 << 20)
                    if not blk:
                        break
                    out.write(blk)
    os.replace(tmp, final)
    if os.path.getsize(final) != want:
        print(f"  [失败] {name} 合并后大小不对（{os.path.getsize(final)} ≠ {want}）", flush=True)
        return False
    for i in range(n):
        try:
            os.remove(os.path.join(parts_dir, f"p{i}"))
        except OSError:
            pass
    try:
        os.rmdir(parts_dir)
    except OSError:
        pass
    print(f"  [完成] {name}（{_human(os.path.getsize(final))}）", flush=True)
    return True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="下载 WD14 二次元角色标签模型（可选）")
    ap.add_argument("--model", choices=tuple(MODELS), default="vit",
                    help="WD14 v3 骨干：vit（默认）/ swinv2 / convnext / vit-large / eva02-large")
    ap.add_argument("--dest", default=None,
                    help="安装目录（默认 <脚本目录>/models/<模型名>）")
    ap.add_argument("--source", choices=("mirror", "hf"), default="mirror",
                    help="下载源：mirror=hf-mirror.com（默认，国内可达）；hf=huggingface.co")
    ap.add_argument("--jobs", type=int, default=8, help="分片线程数（默认 8，范围 1–16）")
    ap.add_argument("--check", action="store_true", help="只检查是否已装好，不下载")
    args = ap.parse_args(argv)

    dname = _select_model(args.model)
    dest = os.path.abspath(args.dest or os.path.join(ROOT, "models", dname))
    bad = _check_dir(dest)
    if args.check:
        xml_ok = os.path.isfile(os.path.join(dest, FACE_XML)) and os.path.getsize(os.path.join(dest, FACE_XML)) >= MIN_XML
        if not bad:
            print(f"已装好：{dest}（动漫脸预检：{'有' if xml_ok else '缺 ' + FACE_XML + '，可选'}）")
            return 0
        print(f"未装好：{dest}（{'; '.join(bad)}）")
        return 1
    if not bad:
        _ensure_face_xml(dest)
        print(f"已装好：{dest}")
        return 0
    print(f"下载 {REPO} → {dest}")
    base = _base_url(args.source)
    os.makedirs(dest, exist_ok=True)
    ok = True
    for name, want in FILES:
        if not _download(name, want, _file_url(base, name), dest, jobs=args.jobs):
            ok = False
            break
    xml_ok = _ensure_face_xml(dest) if ok else False
    bad = _check_dir(dest)
    if ok and not bad:
        print(f"\n装好了：{dest}")
        print("  · 程序会自动找到它（或配置 vision.anime_role_dir 指到这里）")
        print(f"  · 动漫脸预检：{'已装 ' + FACE_XML if xml_ok else '没下到 ' + FACE_XML + '（可选，不影响识别）'}")
        print("  · 需要 onnxruntime + numpy + Pillow：pip install onnxruntime numpy pillow")
        return 0
    print(f"\n失败：{'; '.join(bad) or '下载中断'}。重跑本脚本可续传。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
