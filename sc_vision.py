# -*- coding: utf-8 -*-
"""本地鉴图漏斗：风格 → 图片分类模型 → 器官检测，全部 0 token。

为什么需要它：云端 VLM 是整条链里最贵的一环，而「这张图根本不值得发」这件事
往往在看清画面之前就能判掉 —— 一张纯壁纸、一张不符合审美的糊图、一张露点的图，
不需要任何语言模型参与。

三段，按成本从低到高排：

  ① 风格（EfficientNetV2-S，约 60ms）：anime / rendered / real。
     它的作用不是分类内容，而是决定「后面几步要不要跑」：
     real 的照片不必过二次元分类模型，real/anime 分别决定器官检测走哪条轨。
  ② 图片分类模型（SigLIP 23 类，约 1.1s）：你训练的那套图片分类模型分类规则。
     命中「不符合审美」直接丢；命中「趣图 / 思维视野扩充 / 内容派」按栏目抬分或交云端，
     连本地裁判和云端都不用跑；其余高分二次元图打上「二次元图」。
     注意：这 23 个标签是**图片分类模型栏目名**，不是画风标签 —— 「趣图」「思维，视野扩充」
     里本来就有真人截图、表情包、新闻图。所以 real 照片也要过这一层，
     只是只采信「跨风格」的标签（审美/语录/趣图/思维视野），
     二次元专属的栏目（内容派、百合、壁纸…）在 real 上不采信。
  ③ 器官检测（双轨，15–60ms）：直接输出「有没有明确暴露的部位」。
     它只认部位（胸 / 生殖器 / 肛门，臀默认不算），不判「行为」——
     「没露点但明显是性行为」那类交给本地 VLM 的安全预筛（见 sc_local.SAFETY_PROMPT）。
     2026-12-12 之前这里还有一层 i3（整图 porn/hentai 五分类），已整条删除：
     83 张样本上它对二次元「多抓 0 张、多冤枉 0 张」，对真人 19 张露点只抓到 3 张，
     还要为它维护 9 个旋钮、一个 exe 路径和 89MB 模型。

三个模型都是懒加载：第一次用到才载入，一批处理完可以立刻释放（release_all）。
在 8G 显存/内存都紧张的机器上，「用完就放」比「常驻」安全得多——尤其当用户
同时还在打游戏的时候。

任何一步失败都只记一笔，继续往下走：鉴图是加速器，不是闸门。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import sc_organ
import sc_person
import sc_vlmapi

ROOT = os.path.dirname(os.path.abspath(__file__))

_LOCK = threading.RLock()
_MODELS: dict = {}
_STATE = {"siglip": "", "style": "",
          "last_used": 0.0, "released_at": 0.0}
_FREE = {"at": 0.0, "gb": 0.0}
# 视觉推理跑在子进程里。为什么不在主进程里跑：torch + SigLIP 载入后 RSS 会到
# 2.2GB（mmap 读 checkpoint 之前是 3.7GB），release 在 Windows 上还不掉——
# 分配器不把内存还给系统。搬屎本身常驻，用户看到的就是「什么都没干却占着 2G」。
# 子进程一杀，内存整块归还。
_WORKER = {"proc": None, "pid": 0, "started_at": 0.0, "loaded": [], "last_error": ""}
# 一次只允许一个请求在途：多条消息并发时，两个线程各写一行、各读一行会把结果配错。
_W_LOCK = threading.Lock()
# 风格（子进程 torch）与人体检测（主进程 onnxruntime）并行跑。
# 两个 worker 就够：再多人也不会有第三个模型要同时起。
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vt")


def _free_gb() -> float:
    """空闲显存，60 秒缓存。只有真的用 CUDA 推理时才需要它。"""
    if time.time() - _FREE["at"] < 60:
        return _FREE["gb"]
    gb = 0.0
    try:
        import sc_env
        gb = float((sc_env.gpu() or {}).get("free_gb") or 0)
    except Exception:  # noqa: BLE001
        gb = 0.0
    _FREE.update({"at": time.time(), "gb": gb})
    return gb


def _cuda() -> bool:
    """主进程里不主动 import torch —— 那一下就是 200MB，而且会连带动到模型库。
    显存闸门在子进程里做；这里只在 torch 已经因为别的原因载入时才回答。"""
    mod = sys.modules.get("torch")
    if mod is None:
        return False
    try:
        return bool(mod.cuda.is_available())
    except Exception:  # noqa: BLE001
        return False


def _worker_env() -> dict:
    """子进程环境：继承系统变量，但把「别的宿主工具注入的 Python 变量」全摘掉。

    2026-12-14 的「视觉进程无响应（进程提前退出）」就是这么来的：搬屎是从某个
    宿主（WorkBuddy/编辑器）里的终端拉起来的，那个终端往环境里塞了 PYTHONPATH
    （指向它自己的 sitecustomize.py）和一堆 CODEBUDDY_*/CLAUDE_* 会话变量。
    子进程 python 一启动就被那份 sitecustomize 接管，秒退、stderr 一个字都不写、
    退出码 5 —— 看起来像「缺 DLL」，其实是环境被污染。

    worker 是自给自足的脚本，只需要 PATH/SystemRoot/TEMP 这些系统变量，
    上面这些对它百害无一利，所以一律不传（显式设置的三项除外）。
    """
    drop_prefix = ("CODEBUDDY_", "CLAUDE_", "GENIE_")
    drop_exact = ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONEXECUTABLE")
    env = {k: v for k, v in os.environ.items()
           if k not in drop_exact and not k.startswith(drop_prefix)}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # 子进程只跑推理，别让它再开一堆线程和主进程抢 CPU
    env.setdefault("OMP_NUM_THREADS", "4")
    env.setdefault("MKL_NUM_THREADS", "4")
    return env


def _worker_start() -> subprocess.Popen | None:
    """起（或复用）视觉子进程。stdout 只走 JSON 协议，stderr 落到文件里。

    stderr 以前直接 DEVNULL：子进程一崩，云端只看到「进程提前退出」，
    真正的 Traceback（缺 DLL、显存不够、import 失败）全被扔掉，只能靠人手动复现。
    现在写进 data/logs/vision_worker.err，崩了就把它最后几行打出来。
    """
    with _LOCK:
        p = _WORKER.get("proc")
        if p is not None and p.poll() is None:
            return p
        try:
            cmd = [sys.executable, "-u", os.path.join(ROOT, "sc_vision.py"), "--worker"]
            err_path = os.path.join(ROOT, "data", "logs", "vision_worker.err")
            os.makedirs(os.path.dirname(err_path), exist_ok=True)
            err_f = open(err_path, "a", encoding="utf-8", errors="replace")
            err_f.write(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} 启动 pid 即将分配 ====\n")
            err_f.flush()
            p = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=err_f, cwd=ROOT, env=_worker_env(),
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as exc:  # noqa: BLE001
            _WORKER["last_error"] = f"{type(exc).__name__}: {exc}"
            return None
        _WORKER.update({"proc": p, "pid": p.pid, "started_at": time.time(),
                        "loaded": [], "last_error": ""})
        return p


def _worker_tail(lines: int = 12) -> str:
    """子进程崩了时给日志看的最后几行 stderr（读不到就空串，别影响主流程）。"""
    try:
        path = os.path.join(ROOT, "data", "logs", "vision_worker.err")
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            rows = [r.rstrip() for r in f.readlines()[-lines:] if r.strip()]
        return " / ".join(rows[-6:])[:600]
    except Exception:  # noqa: BLE001
        return ""


def _worker_stop() -> None:
    """杀掉子进程并等它退出。只有进程没了，那 3G 内存才真的还给系统。"""
    with _LOCK:
        p = _WORKER.get("proc")
        _WORKER.update({"proc": None, "pid": 0, "loaded": []})
        _MODELS.clear()
        for k in ("style", "gallery"):
            _STATE[k] = ""
    if p is None:
        return
    try:
        if p.poll() is None:
            p.kill()
    except Exception:  # noqa: BLE001
        pass
    try:
        p.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def _worker_call(cmd: str, path: str, cfg: dict | None, timeout: float,
                 extra: dict | None = None) -> dict:
    """发一条请求，读一行 JSON。超时就杀进程——卡住的 worker 不能留着占内存。"""
    req = {"cmd": cmd, "path": path,
           "cfg": ((cfg or {}).get("vision_triage") or {})}
    if extra:
        req.update(extra)
    p = _worker_start()
    if p is None:
        return {"ok": False, "error": f"视觉进程启动失败：{_WORKER.get('last_error') or '未知'}"}
    killed = {"on": False}

    def _kill():
        killed["on"] = True
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass

    timer = threading.Timer(max(5.0, timeout), _kill)
    timer.daemon = True
    timer.start()
    try:
        with _W_LOCK:
            p.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            p.stdin.flush()
            line = p.stdout.readline()
    except Exception as exc:  # noqa: BLE001
        _worker_stop()
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    finally:
        timer.cancel()
    if not line:
        _worker_stop()
        why = "超时被杀" if killed["on"] else "进程提前退出"
        tail = "" if killed["on"] else _worker_tail()
        if tail:
            why += f"：{tail}"
        return {"ok": False, "error": f"视觉进程无响应（{why}）"}
    try:
        res = json.loads(line)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"视觉进程返回的不是 JSON：{exc}"}
    if isinstance(res, dict):
        if res.get("loaded"):
            _WORKER["loaded"] = list(res["loaded"])
        if res.get("ok"):
            _STATE[cmd] = path
            _STATE["last_used"] = time.time()
            with _LOCK:
                _MODELS[cmd] = {"path": path, "ms": int(res.get("load_ms") or 0),
                                "pid": _WORKER.get("pid")}
    return res if isinstance(res, dict) else {"ok": False, "error": "返回格式不对"}


def _worker_rss_mb() -> float:
    pid = int(_WORKER.get("pid") or 0)
    if not pid:
        return 0.0
    try:
        import psutil
        return round(psutil.Process(pid).memory_info().rss / 1048576, 0)
    except Exception:  # noqa: BLE001
        return 0.0

# 图片分类模型 checkpoint 里的标签（顺序必须与 standard_classes 一致）。
# 这里只作为「checkpoint 读不出来」时的兜底；真正用的时候读 checkpoint。
DEFAULT_CLASSES = [
    "tho（内容派）", "v.c.内容派", "▼◆▼（VOCALOID）", "不符合审美", "丝启足玉",
    "人外｜机娘（进阶）", "修女", "可可爱爱", "壁纸", "夹杂了一些奇怪东西的语录",
    "女仆", "巨撩人心", "思维，视野扩充", "撩人心弦", "无色之色",
    "此生无悔入东方，来世愿生幻想乡！", "百合花开", "百合花开（内容派）",
    "短篇_单图", "神椿", "聚人心", "褐色美学", "趣图",
]

# 这些标签命中就算「认出来了」：分类可以直接采纳，不必再让文本模型重新猜。
# 「短篇_单图」单独一条：它跟百合花开/内容派共用一个下限时，谁也调不动——
# 二者误判率不是一个量级（用户 2026-12-05：其余二次元图、IP 向、百合花开/内容派
# 的图片分类模型判定可靠，误判高的是短篇_单图/趣图/思维视野）。分开才能各给各的分。
#
# 2026-12-13 按用户点名的清单重新分成两组（23 栏全覆盖，别再漏项）：
#   PASS_CONTENT = 认得出就能直发：这些栏的判定实测可靠，抬分下限之后按本地分走。
PASS_CONTENT = (
    "tho（内容派）", "v.c.内容派", "百合花开", "百合花开（内容派）",
    "巨撩人心", "可可爱爱", "此生无悔入东方，来世愿生幻想乡！",
    "丝启足玉", "人外｜机娘（进阶）", "褐色美学", "聚人心",
)
#   PASS_CLOUD = 认得出也不算数：栏目本身跟「值不值得发」无关（壁纸/女仆/修女/
#   无色之色/神椿/撩人心弦），本地分给多少都不能定稿，只采纳分类、交云端判。
#   趣图/短篇_单图/思维视野本来就在这一档，见下面各自的常量。
PASS_CLOUD = ("撩人心弦", "壁纸", "女仆", "修女", "无色之色", "神椿")
PASS_SINGLE = ("短篇_单图",)
DROP_SPAM = ("夹杂了一些奇怪东西的语录",)
PASS_KNOWLEDGE = ("思维，视野扩充",)
PASS_FUNNY = ("趣图",)
DROP_UGLY = ("不符合审美",)

# 图片分类模型栏目名是「收藏夹名字」，不是画风标签：趣图里有真人表情包，思维视野里有新闻截图。
# 所以 real 照片也过图片分类模型，但只用下面这几组「跨风格」的结论；二次元专属栏目不采信。
REAL_MARGIN = 0.05      # 真人图与 23 类图片分类模型天然不匹配，softmax 容易给个虚高，阈值抬一点
# 风格模型「有把握」的线。三处判定共用同一条：算不算真人照片、算不算 i3 的域内
# anime、域内要不要跳过翻转复核。以前这个 0.6 在 5 个地方各写一遍，改一处漏四处
# 就会出现「real 判定松了但翻转复核还按老的走」这种半新半旧的状态。
STYLE_CONFIDENT = 0.6


def _cfg_block(cfg: dict | None) -> dict:
    return ((cfg or {}).get("vision_triage") or {})


def opts(cfg: dict | None = None) -> dict:
    """唯一读取点。别在别处再读一遍 vision_triage.*，否则面板改了不生效。"""
    v = _cfg_block(cfg)
    return {
        "enabled": bool(v.get("enabled", True)),
        "style": bool(v.get("style_enabled", True)),
        "style_path": str(v.get("style_model") or ""),
        # 2026-12-17 第 7 条：色情分类关闭（一刀切档）时，本地图片分类模型（SigLIP 图库 23 栏）
        # 不启用，避免本地误判把正常内容按擦边一刀切掉。
        "gallery": (bool(v.get("gallery_enabled", True))
                    and bool(((((cfg or {}).get("categories") or {}).get("色情") or {})
                              .get("enabled", True)))),
        "gallery_path": str(v.get("gallery_model") or ""),
        "gallery_on_real": bool(v.get("gallery_on_real", True)),
        "gallery_min_free_gb": float(v.get("gallery_min_free_gb", 2.0) or 0),
        "release_after": bool(v.get("release_after", False)),
        "idle_release_s": float(v.get("idle_release_s", 300) or 0),
        "max_images": max(1, int(v.get("max_images", 3) or 3)),
        "ugly_conf": float(v.get("gallery_drop_conf", 0.70) or 0.70),
        "spam_conf": float(v.get("gallery_spam_conf", 0.60) or 0.60),
        "pass_conf": float(v.get("gallery_pass_conf", 0.50) or 0.50),
        # 真人图的「趣图」单独一条线。为什么不能靠 REAL_MARGIN 统一抬：
        # REAL_MARGIN 同时作用于 spam_conf，一抬就会把语录刷屏那几张表情包放回来
        # （实测 0.71 的两张正是该丢的）。所以只动「采信搞笑」这一类。
        # 实测依据：猫眼选座截图 0.62 被判「趣图」→ 当成搞笑，其实是整屏文字截图。
        "funny_conf_real": float(v.get("funny_conf_real", 0.65) or 0.65),
        # 抬分下限。图片分类模型那 23 类是栏目名，不是可发判定：只对「图片分类模型确实看得出来」
        # 的两类（内容派/百合、其余二次元栏目）给底线，其余一律按本地/云端判。
        # 趣图、短篇_单图、思维视野 这三类实测误判率高（商品页/票务/币价/直播界面
        # 都能被塞进「趣图」），已经改成「不抬分、直接交云端」，参数也删了。
        # 抬分下限已停用（2026-12-13）：图片分类模型那 23 类是栏目名，不是可发判定。
        # 实测「其余二次元图」抬到 7.0，会把糊成一团的 3D 渲染、动画宣发海报直接送出去。
        # 仍返回 0 只是让老调用方不用改。
        "floor_content": 0.0,
        "floor_figure": 0.0,
        # scan_all = 每张图都过一遍漏斗。默认开：采样漏掉的那几张，正是
        # 「九图连发里夹着一张不能发的」最容易出事的地方——省下的几秒不值这个险。
        # 关掉才退回 sample_max 的预算采样（这时没看过的图也不投放，见 plan/triage）。
        "scan_all": bool(v.get("scan_all", True)),
        # 没被模型看过的图要不要跟着发。开着 = 不发（宁缺勿滥）；
        # 只有明确要「凑张数」时才关掉，关掉等于承认「没看过也能发」。
        "publish_checked_only": bool(v.get("publish_checked_only", True)),
        # 0 = 不设上限（全看）。别用 `or 6`：那会把用户明确写的 0 又翻回 6。
        "sample_max": max(0, int(v.get("sample_max") if v.get("sample_max") is not None else 6)),
        "sample_similar": max(0, int(v.get("sample_similar", 12) or 0)),
        # 同史折叠：合并聊天里图片一多（>fold_min），先用 dHash 把「同一个史」的
        # 连续帧聚成一组，每组只精读一张（风格+图片分类模型），组内其余只跑器官检测。
        # 为什么敢这么做：同套图的画风、题材、构图几乎一样，图片分类模型给同一类的概率极高；
        # 但器官检测必须逐张跑——同一套图里「第 3 张才露」是最常见的情况。
        "fold": bool(v.get("fold_same_series", True)),
        "fold_min": max(2, int(v.get("fold_min", 10) or 10)),
        "fold_similar": max(0, int(v.get("fold_similar", 10) or 10)),
        # 人体检测：只对 real 图当闸门。
        # i3 删除后「没人就跳过 NSFW」这条已随之消失；保留开关是因为
        # 真人图分流和后续判定还要用「有没有人」。
        "person": bool(v.get("person_enabled", True)),
        # 双轨器官检测（sc_organ）。这是**唯一**的真人/二次元裸露检测：
        # 旧的 sc_nudity（NudeNet 拉伸变形版）已在 2026-12-12 删除——同一个
        # onnx 文件、同一套 18 类标签，这里多做了等比 letterbox、裁边、第二意见，
        # 实测同一批 35 张（19 正 / 16 负）：误报 0 对 3，召回 17/19 对 12/19。
        # 整图的 i3（porn/hentai 五分类）同一天也删了：它在这批样本上对二次元
        # 多抓 0 张、多冤枉 0 张，对真人 19 张露点只抓到 3 张。
        "organ": bool(v.get("organ_enabled", True)),
    }


def available(cfg: dict | None = None) -> dict:
    """面板用：哪几个模型现在真的能跑。路径不存在就提前说，不要等跑的时候才报错。"""
    o = opts(cfg)
    return {
        "enabled": o["enabled"],
        "style": bool(o["style"] and o["style_path"] and os.path.isdir(o["style_path"])),
        "gallery": bool(o["gallery"] and o["gallery_path"] and os.path.isfile(o["gallery_path"])),
        "gallery_on_real": o["gallery_on_real"],
        "loaded": _loaded_kinds(),
        # 视觉推理在子进程里：面板要能看出「有没有进程在跑、吃多少内存」，
        # 否则用户只会在任务管理器里看到一个 3G 的 python 进程，不知道是谁。
        "worker": {"pid": int(_WORKER.get("pid") or 0),
                   "rss_mb": _worker_rss_mb(),
                   "started_at": float(_WORKER.get("started_at") or 0),
                   "last_error": _WORKER.get("last_error") or ""},
        # 面板上「在跑：无」不等于掉线：默认空闲 900 秒就会主动释放。
        # 这两个时间戳让界面能说清「是空闲释放，还是根本没配好」。
        "last_used": float(_STATE.get("last_used") or 0),
        "released_at": float(_STATE.get("released_at") or 0),
        # 双轨器官检测：有没有开、两条轨道各选了谁、模型在不在。
        # 面板拿这个渲染「实测」页的模型清单，缺哪个直接标红并给下载命令。
        "organ": sc_organ.available(cfg),
    }


# ---------------------------------------------------------------- 图片预处理
def _open_rgb(path: str):
    from PIL import Image
    im = Image.open(path)
    if im.mode != "RGB":
        im = im.convert("RGB")
    return im


def _load_style(path: str):
    """EfficientNetV2-S：anime / rendered / real。"""
    import timm
    from safetensors.torch import load_file

    meta = {}
    cj = os.path.join(path, "config.json")
    if os.path.exists(cj):
        with open(cj, "r", encoding="utf-8") as f:
            meta = json.load(f) or {}
    arch = str(meta.get("model_type") or "tf_efficientnetv2_s")
    n = int(meta.get("num_classes") or 3)
    model = timm.create_model(arch, pretrained=False, num_classes=n)
    sf = os.path.join(path, "model.safetensors")
    if not os.path.exists(sf):
        raise RuntimeError(f"找不到 {sf}")
    model.load_state_dict(load_file(sf))
    model.eval()
    labels = list(meta.get("labels") or ["anime", "real", "rendered"])
    tf = timm.data.create_transform(**timm.data.resolve_data_config({}, model=model))
    return {"model": model, "tf": tf, "labels": labels, "arch": arch}


def _load_siglip(path: str):
    """你的 SigLIP 图片分类模型分类器：vision tower + 三层分类头。

    结构是照训练脚本推出来的（Dropout → Linear(1152,512) → GELU → Dropout → Linear(512,N)），
    权重键名能完全对上，不用重新训练或转换。
    """
    import torch
    import torch.nn as nn
    from transformers import SiglipVisionConfig, SiglipVisionModel

    # mmap=True：1.6G 的 checkpoint 不整个读进堆，只按页映射；load_state_dict 时才
    # 把权重拷进模型。不然「读进来一份 + 模型里一份」峰值就是 3.2G。
    try:
        ck = torch.load(path, map_location="cpu", weights_only=True, mmap=True)
    except (TypeError, RuntimeError):
        ck = torch.load(path, map_location="cpu", weights_only=False)
    sd = ck["model_state_dict"]
    labels = list(ck.get("standard_classes") or DEFAULT_CLASSES)
    n = int(ck.get("num_classes") or len(labels))
    vcfg = SiglipVisionConfig(hidden_size=1152, intermediate_size=4304, num_hidden_layers=27,
                              num_attention_heads=16, image_size=384, patch_size=14)
    tower = SiglipVisionModel(vcfg)
    tower.load_state_dict({k[len("siglip_vision."):]: v
                           for k, v in sd.items() if k.startswith("siglip_vision.")}, strict=True)
    head = nn.Sequential(nn.Dropout(0.3), nn.Linear(1152, 512), nn.GELU(),
                         nn.Dropout(0.2), nn.Linear(512, n))
    head.load_state_dict({k[len("classifier."):]: v
                          for k, v in sd.items() if k.startswith("classifier.")}, strict=True)
    tower.eval()
    head.eval()
    # checkpoint 本身就有 1.6G，权重又拷进模型一份；不主动放掉就是两份常驻（3.2G）。
    # 权重已经 load 进 module 了，这里可以安全删掉原始 state_dict。
    del sd, ck
    try:
        import gc
        gc.collect()
    except Exception:  # noqa: BLE001
        pass
    return {"tower": tower, "head": head, "labels": labels}


def _get(kind: str, path: str):
    with _LOCK:
        cur = _MODELS.get(kind)
        if cur and cur.get("path") == path:
            return cur
        t0 = time.time()
        if kind == "style":
            m = _load_style(path)
        elif kind == "gallery":
            m = _load_siglip(path)
        else:
            raise RuntimeError(f"未知模型 {kind}")
        m["path"] = path
        m["ms"] = int((time.time() - t0) * 1000)
        _MODELS[kind] = m
        _STATE[kind] = path
        _STATE["last_used"] = time.time()
        return m


def selftest() -> dict:
    """自检：视觉子进程到底死在哪一步。

    「视觉进程无响应（进程提前退出）」这句日志没有信息量 —— stderr 空、退出码也没留下。
    这个函数一次问清三件事：① 运行环境（哪个 python、有没有可疑环境变量）
    ② 起一个最小子进程（`python -c print`）成不成 ③ 真 worker 的退出码。
    三者一对，就能把「环境/安全策略的问题」和「worker 自己的问题」分开。

    注意：会先把现有 worker 杀掉（本来也是要重启的），跑完由调用方决定要不要再载。
    """
    info = {
        "exe": sys.executable or "",
        "exe_exists": os.path.exists(sys.executable or ""),
        "py": sys.version.split()[0],
        "cwd": os.getcwd(),
        "root": ROOT,
        "env": {k: (os.environ.get(k) or "")[:120] for k in
                ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "PYTHONUTF8",
                 "VIRTUAL_ENV", "CONDA_PREFIX", "SystemRoot")},
        "path_len": len(os.environ.get("PATH") or ""),
        # 宿主注入的变量（会让子进程被别人的 sitecustomize 接管），摘掉后不传给 worker
        "poison": sorted(k for k in os.environ
                         if k in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
                                  "PYTHONEXECUTABLE")
                         or k.startswith(("CODEBUDDY_", "CLAUDE_", "GENIE_")))[:20],
    }
    # ① 最小子进程：这一步过了，说明「python 能在本进程里再起 python」。
    #    环境用 _worker_env()（已摘掉宿主注入的 PYTHONPATH / CODEBUDDY_*），
    #    和真 worker 完全一致；不然测的是「被污染的环境」而不是 worker。
    try:
        r = subprocess.run(
            [sys.executable or "python", "-u", "-c", "print('ctl-ok')"],
            capture_output=True, text=True, timeout=30, env=_worker_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        info["control"] = {"ok": r.returncode == 0, "rc": r.returncode,
                           "out": (r.stdout or "").strip()[:200],
                           "err": (r.stderr or "").strip()[-400:]}
    except Exception as exc:  # noqa: BLE001
        info["control"] = {"ok": False, "rc": None, "out": "",
                           "err": f"{type(exc).__name__}: {exc}"}

    # ①b 起点矩阵：同一次自检里把常见几种起法都试一遍。
    #     「control 失败」只说明「起不来」，矩阵才说明「哪种起法能起来」——
    #     比如只有 pythonw 失败、python 正常，那就是 pythonw 这条 exe 的问题；
    #     连 cmd /c echo 都失败，那就是这个进程根本没有创建进程的权限（安全软件/作业对象）。
    pyw = sys.executable or "python"
    py = os.path.join(os.path.dirname(pyw), "python.exe")
    probe_py = os.path.join(ROOT, "data", "logs", "_probe_child.py")
    try:
        with open(probe_py, "w", encoding="utf-8") as f:
            f.write("import sys\nsys.stderr.write('probe-child-ok\\n')\nprint('probe-child-ok')\n")
    except Exception:  # noqa: BLE001
        probe_py = ""
    matrix = []
    for tag, cmd in (
        ("pythonw -c", [pyw, "-c", "print('ok')"]),
        ("pythonw -u -c", [pyw, "-u", "-c", "print('ok')"]),
        ("python -c", [py, "-c", "print('ok')"] if os.path.exists(py) else None),
        ("pythonw 脚本", [pyw, probe_py] if probe_py else None),
        ("cmd echo", ["cmd", "/c", "echo ok"]),
    ):
        if not cmd:
            continue
        try:
            rr = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                                env=_worker_env(), stdin=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            matrix.append({"tag": tag, "rc": rr.returncode,
                           "out": (rr.stdout or "").strip()[:80],
                           "err": (rr.stderr or "").strip()[-160:]})
        except Exception as exc:  # noqa: BLE001
            matrix.append({"tag": tag, "rc": None, "error": f"{type(exc).__name__}: {exc}"})
    info["matrix"] = matrix

    # ② 真 worker：pid、存活、退出码、这段时间新写进来的 stderr
    err_path = os.path.join(ROOT, "data", "logs", "vision_worker.err")
    before = os.path.getsize(err_path) if os.path.exists(err_path) else 0
    _worker_stop()
    p = _worker_start()
    wk = {"pid": 0, "alive": False, "rc": None, "err_new_bytes": 0, "tail": ""}
    if p is None:
        wk["error"] = f"启动失败：{_WORKER.get('last_error') or '未知'}"
    else:
        wk["pid"] = p.pid
        for _ in range(30):  # 最多等 6 秒，看它是秒退还是活着
            if p.poll() is not None:
                break
            time.sleep(0.2)
        wk["rc"] = p.poll()
        wk["alive"] = wk["rc"] is None
        size = os.path.getsize(err_path) if os.path.exists(err_path) else 0
        wk["err_new_bytes"] = max(0, size - before)
        if wk["alive"]:
            wk["ping"] = _worker_call("ping", "", None, 15)
            proc = _WORKER.get("proc")
            wk["alive"] = proc is not None and proc.poll() is None
            wk["rc"] = None if wk["alive"] else (proc.poll() if proc is not None else rc)
        wk["tail"] = _worker_tail()
    info["worker"] = wk

    # ③ 结论：把「环境不行」和「worker 不行」分开说
    rc = wk.get("rc")
    mat = {m["tag"]: m for m in info.get("matrix") or []}
    cmd_ok = (mat.get("cmd echo") or {}).get("rc") == 0
    pyc_ok = (mat.get("python -c") or {}).get("rc") == 0
    pyw_ok = (mat.get("pythonw -c") or {}).get("rc") == 0
    if rc is None and wk.get("alive"):
        info["hint"] = "worker 起来了并回了 ping —— 现在的鉴图是好的。"
    elif not cmd_ok:
        info["hint"] = ("连 `cmd /c echo` 都起不来：这个进程（搬屎主进程）本身没有创建子进程的权限，"
                        "被安全软件/作业对象按住了。换成用户桌面上双击「启动搬屎.bat」拉起主进程即可。")
    elif pyc_ok and not pyw_ok:
        info["hint"] = ("python.exe 能起、pythonw.exe 起不来：主进程是 pythonw（无控制台），"
                        "再拉 pythonw 子进程在这台机器上被拦。把 worker 改成用 python.exe 起。")
    elif not pyc_ok:
        info["hint"] = ("两种 python 都起不来（rc 看 matrix），但 cmd 正常："
                        "多半是这套 Python 安装被安全策略限制了这个父进程，"
                        "或 PATH/SystemRoot 被改写。看 matrix 里各条的 rc 和 err。")
    elif wk.get("err_new_bytes", 0) == 0:
        info["hint"] = (f"python 能起、worker 秒退（退出码 {rc}）且一句 stderr 都没写："
                        "加载器阶段就没了（缺 DLL / 被安全软件掐 / exe 不是真 python）。")
    else:
        info["hint"] = f"worker 退出码 {rc}，stderr 有新内容，按 tail 里的 Traceback 修。"
    return info


def release_all() -> dict:
    """释放显存/内存：杀掉视觉子进程，内存整块还给系统。下次要用会重新起进程。"""
    with _LOCK:
        freed = [k for k, v in _MODELS.items() if v]
        _MODELS.clear()
        for k in ("style", "gallery"):
            _STATE[k] = ""
        _STATE["released_at"] = time.time()
        timer = _IDLE.get("timer")
        if timer:
            timer.cancel()
            _IDLE["timer"] = None
    _worker_stop()
    # 器官检测跑在主进程的 onnxruntime 里（每个模型几十 MB 常驻），
    # 跟人形检测一样属于「用完该还」的那一类。
    organ = sc_organ.release()
    sc_person.release()
    try:
        import gc
        gc.collect()
    except Exception:  # noqa: BLE001
        pass
    return {"released": freed + list(organ.get("freed") or []),
            "memory": "子进程已退出，内存已归还"}


# ---------------------------------------------------------------- 三段推理
def _style_here(path: str, cfg: dict) -> dict:
    """真正在「视觉子进程」里跑的推理。主进程不再 import torch/timm。"""
    o = opts(cfg)
    out = {"ok": False, "label": "", "conf": 0.0, "ms": 0, "error": ""}
    if not (o["style"] and o["style_path"] and os.path.isdir(o["style_path"])):
        out["error"] = "未配置风格模型"
        return out
    t0 = time.time()
    try:
        import torch
        m = _get("style", o["style_path"])
        x = m["tf"](_open_rgb(path)).unsqueeze(0)
        with torch.no_grad():
            prob = torch.softmax(m["model"](x), dim=1)[0]
        i = int(prob.argmax())
        out.update({"ok": True, "label": str(m["labels"][i]), "conf": round(float(prob[i]), 3)})
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
    out["ms"] = int((time.time() - t0) * 1000)
    return out


def _gallery_here(path: str, cfg: dict) -> dict:
    o = opts(cfg)
    out = {"ok": False, "label": "", "conf": 0.0, "top": [], "ms": 0, "error": ""}
    if not (o["gallery"] and o["gallery_path"] and os.path.isfile(o["gallery_path"])):
        out["error"] = "未配置分类模型"
        return out
    # 显存闸门只在这里做：主进程没有 torch，拿不到显存信息。
    if o["gallery_min_free_gb"] > 0:
        try:
            import torch
            if torch.cuda.is_available():
                free = torch.cuda.mem_get_info()[0] / (1024 ** 3)
                if 0 < free < o["gallery_min_free_gb"]:
                    out["error"] = (f"显存不足（空闲 {free:.1f}G < "
                                    f"{o['gallery_min_free_gb']:.1f}G），跳过图片分类模型")
                    return out
        except Exception:  # noqa: BLE001
            pass
    t0 = time.time()
    try:
        import numpy as np
        import torch
        m = _get("gallery", o["gallery_path"])
        im = _open_rgb(path).resize((384, 384))
        x = torch.tensor(np.asarray(im), dtype=torch.float32).permute(2, 0, 1) / 255.0
        x = ((x - 0.5) / 0.5).unsqueeze(0)
        with torch.no_grad():
            o_ = m["tower"](pixel_values=x)
            feat = o_.pooler_output if o_.pooler_output is not None else o_.last_hidden_state[:, 0, :]
            prob = torch.softmax(m["head"](feat), dim=1)[0]
        top = torch.topk(prob, min(3, prob.shape[0]))
        out.update({"ok": True,
                    "label": str(m["labels"][int(top.indices[0])]),
                    "conf": round(float(top.values[0]), 3),
                    "top": [{"label": str(m["labels"][int(i)]), "p": round(float(v), 3)}
                            for v, i in zip(top.values, top.indices)]})
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:100]}"
    out["ms"] = int((time.time() - t0) * 1000)
    return out


def _loaded_kinds() -> list:
    return sorted(k for k, v in _MODELS.items() if v)


def _style(path: str, cfg: dict) -> dict:
    """主进程入口：把风格推理丢给子进程。首次会顺带把模型载入（约 1 秒）。"""
    if not opts(cfg)["style"]:
        return {"ok": False, "label": "", "conf": 0.0, "ms": 0, "error": "未配置风格模型"}
    r = _worker_call("style", path, cfg, 90.0)
    r.setdefault("label", "")
    r.setdefault("conf", 0.0)
    r["loaded"] = _loaded_kinds()
    return r


def style_of(path: str, cfg: dict | None = None) -> dict:
    """单张图的风格判定（anime / rendered / real）。给「动图先看是不是三次元」等
    只需要风格、不想跑整套 triage 的地方用（2026-12-18 第 8 条）。"""
    return _style(path, cfg or {})


def _gallery(path: str, cfg: dict) -> dict:
    """主进程入口：图片分类模型推理也走子进程。首次载入 SigLIP 约 20 秒，超时给足 4 分钟。"""
    if not opts(cfg)["gallery"]:
        return {"ok": False, "label": "", "conf": 0.0, "top": [], "ms": 0,
                "error": "未配置分类模型"}
    r = _worker_call("gallery", path, cfg, 240.0)
    r.setdefault("label", "")
    r.setdefault("conf", 0.0)
    r.setdefault("top", [])
    r["loaded"] = _loaded_kinds()
    return r


# ---------------------------------------------------------------- 规则判定
# 器官检测「疑似」在没配云端 key 时退回隔离，至少要求疑似框占画面这个比例：
# 0.6%–1.2% 那两档实测全是误报（红果实 0.6%、推特半裸男 1.2%），6.1% 的黑枣是
# 特写，误报也该隔离。3% 是「这个框大到不能当没看见」的线，不是定罪线。
NUDE_FALLBACK_AREA = 0.03


def _nude_fallback(cfg: dict | None, og: dict, text: str, ocr: str) -> str:
    """器官疑似还有没有「必须本地隔离」的出口。返回空串 = 交云端判。

    三个条件同时成立才隔离：没配云端 key（没人复核）、纯图（没有正文也没有
    OCR，云端看不见任何上下文，本地也拿不到「只是玩笑」的证据）、疑似框够大。
    少一条都交云端——用户 2026-12-13 定的口径是「疑似不本地定罪」，
    这里只是「没有人的时候替人看一眼」的兜底，不是第二套判据。
    """
    if sc_vlmapi.primary(cfg):
        return ""
    if str(text or "").strip() or str(ocr or "").strip():
        return ""
    area = float(og.get("area") or 0)
    if area < NUDE_FALLBACK_AREA:
        return ""
    return (f"没配云端模型 + 纯图（无正文无 OCR），疑似框占画面 {area:.1%}，"
            f"没人能复核 → 先隔离，你一眼就放行")


def judge_one(style: dict, gal: dict, ns: dict, cfg: dict | None = None,
              *, text: str = "", ocr: str = "") -> dict:
    """把三段结果压成一个动作。纯函数，方便回归。

    text / ocr 只给「器官疑似」的兜底用（_nude_fallback）：判断这张图是不是
    纯图、有没有上下文能让云端或人来复核。其余判定不看它们。

    返回 action：
      drop           直接丢（不符合审美 / 语录刷屏）
      block           器官检测判出**明确**暴露，或疑似但没人能复核（兜底），进隔离区
      （器官疑似时 action 不一定非要是 block：会继续走图库分类，返回的 dict 上
        带 nude_hint + cloud=True，表示「本地不定罪，交云端连图带文字判」）
      pass_funny     趣图 → 搞笑
      pass_knowledge 思维视野 → 见闻/知识
      pass_content   内容派/百合花开等 11 栏 → 二次元图，抬分后可直接走本地分
      pass_cloud     壁纸/女仆/修女/无色之色/神椿/撩人心弦 → 只采纳分类，交云端判
      pass_single    短篇_单图 → 二次元图（下限单列，误判率跟内容派不是一个量级）
      figure         高分二次元图 → 二次元图
      none           交给后面的本地裁判 / 云端
    """
    o = opts(cfg)
    label = str((gal or {}).get("label") or "")
    conf = float((gal or {}).get("conf") or 0)
    st = str((style or {}).get("label") or "")
    st_conf = float((style or {}).get("conf") or 0)
    # 明确是真人照片（风格模型有把握）→ 只采信跨风格标签。
    # 「有把握的 real」才这样：风格模型自己都在犹豫时，宁可当二次元图继续看。
    real_photo = st == "real" and st_conf >= STYLE_CONFIDENT
    tag = "真人图·" if real_photo else ""
    # 真人图的阈值统一抬 5 个点：图片分类模型 23 类是为二次元栏目训的，
    # 拿真人截图去 softmax，Top-1 的置信度会虚高，不抬就会把路人照认成「趣图」。
    m = REAL_MARGIN if real_photo else 0.0
    # ---- 器官检测：整条判定里唯一一条「扛硬证据」的裸检 ----
    # 旧注释里那句「i3 判真人等于没判」在 2026-12-12 之后可以彻底删掉：
    # i3 整条已经删了（83 张样本上二次元多抓 0 张、真人 19 张只抓 3 张）。
    # 现在只剩器官检测，三个出口都不许静默，失败也不能当「干净」
    # （ok=False 直接走图片分类模型/后面的流程，不冒充 clean）：
    #   explicit   露得明确 → 拦，进隔离区
    #   suggestive 像露但没到线 → 本地不定罪，交云端判（见下面 organ 段）
    #   clean      才允许继续
    # 图片分类模型已经判死的（刷屏 / 不符合审美）先行：这张图本来就不发，裸露检测没有安全收益，
    # 却会把「该丢」升级成「推审核群」。实测两个卡通表情包被判「疑似」0.475，正是
    # 这一路：风格模型把卡通判成 real(1.00) → 人形框 73% → 部位检测误报。
    gal_drop = False
    if (gal or {}).get("ok"):
        gal_drop = ((label in DROP_UGLY and conf >= min(1.0, o["ugly_conf"] + m))
                    or (label in DROP_SPAM and conf >= min(1.0, o["spam_conf"] + m)))
    # ---- 双轨器官检测：部位框是直接证据 ----
    # 它只回答「有没有明确暴露的部位、多大、多确信」，算不算主体仍交给 sc_safety。
    #
    # 2026-12-13 拆成两个出口（用户定稿）：
    #   explicit   露得明确 → 本地直接拦，进隔离区。这一档不再看有没有配 key。
    #   suggestive/hint 像露但没到线 → **不在本地定罪**，只记 nude_hint、标 cloud=True，
    #              交云端连图带文字一起判。当天三条器官命中全是这一档、且全是副模型
    #              独报（黑枣 37%/原神红果 33%/推特半裸男 37%，主模型都判 0），
    #              本地拿分数分不开「真擦边」和「红果实/黑枣」，云端看得见图也看得见
    #              「射在你体内」这种正文，让它判比本地猜准。
    #              唯一例外是兜底（_nude_fallback）：没配 key + 纯图 + 框够大，
    #              没人复核又不能当没看见，才退回隔离。
    og = (ns or {}).get("organ") or {}
    if og.get("ok") and not gal_drop:
        og_level = str(og.get("level") or "")
        og_score = float(og.get("score") or 0)
        if og_level in ("explicit", "suggestive", "hint"):
            strong = og_level == "explicit"
            top = next((x for x in (og.get("parts") or []) if x.get("hard")), {})
            where = top.get("cls") or "部位"
            if og_level == "hint":
                # 副模型独报疑似带（sc_organ 已降级）：本地不定罪，但一样要交云端看一眼。
                # 三条实测全部落在这一档，其中推特半裸男那张是真擦边——只留痕不上云
                # 等于把它悄悄放出去了。
                why = "器官检测 " + str(og.get("hint_why") or "单一模型报到疑似带，本地不定罪")
            else:
                why = (f"器官检测 {og_score:.0%}（{where}，"
                       f"{og.get('model')}·{og.get('kind')}轨，"
                       f"{'明确' if strong else '疑似，需人看一眼'}）")
            if strong:
                return {"action": "block", "category": "", "hits": ["nude"],
                        "nude_trusted": True, "organ_level": og_level, "why": why}
            hold = _nude_fallback(cfg, og, text, ocr)
            if hold:
                return {"action": "block", "category": "", "hits": ["nude"],
                        "nude_trusted": False, "organ_level": og_level,
                        "why": (why + "；" + hold)}
            r = _gal_verdict(gal, o, label, conf, st, real_photo, m, tag)
            r.update(nude_hint=why, organ_level=og_level, cloud=True)
            return r
    return _gal_verdict(gal, o, label, conf, st, real_photo, m, tag)



def _gal_verdict(gal: dict, o: dict, label: str, conf: float, st: str,
                real_photo: bool, m: float, tag: str) -> dict:
    """图库 23 栏的出口 + 「都没命中」的解释。纯逻辑，judge_one 的两个分支共用。

    抽出来是因为「器官检测疑似」也要走这一遍：不能因为器官报了疑似，
    就把一张图库判死的语录图（该 drop）升级成隔离；也不能让一张
    内容派/壁纸图丢掉它本该有的分类（真要交云端，分类也得跟着走）。
    """
    if (gal or {}).get("ok"):
        # 23 个栏目全部采信。栏目名虽然是收藏夹名字，但训练时的正样本就是它们，
        # 阈值（0.5 / 0.6 / 0.7）已经把「没把握」的那部分挡在外面了。
        if label in DROP_UGLY and conf >= min(1.0, o["ugly_conf"] + m):
            return {"action": "drop", "category": "", "hits": [],
                    "why": f"{tag}图片分类模型判「{label}」{conf:.0%}"}
        if label in DROP_SPAM and conf >= min(1.0, o["spam_conf"] + m):
            return {"action": "drop", "category": "", "hits": [],
                    "why": f"{tag}图片分类模型判「{label}」{conf:.0%}（防刷屏）"}
        # A 组（PASS_CLOUD）：栏目名只说明「像哪一栏」，不说明值不值得发。
        # 壁纸/女仆/修女/无色之色/神椿/撩人心弦 连分数都不可信 → 只采纳分类、交云端。
        # 真人照片被分到这些二次元栏目只是噪声，连分类都不采信（落到下面 note 交裁判）。
        if label in PASS_CLOUD and conf >= min(1.0, o["pass_conf"] + m):
            if not real_photo:
                return {"action": "pass_cloud", "category": "二次元图", "hits": [],
                        "why": f"图片分类模型判「{label}」{conf:.0%}"
                               f"（这一类本地判不准，只采纳分类、交云端）"}
        if label in PASS_KNOWLEDGE and conf >= min(1.0, o["pass_conf"] + m):
            return {"action": "pass_knowledge", "category": "见闻", "hits": [],
                    "why": f"{tag}图片分类模型判「{label}」{conf:.0%}"}
        # 「趣图」是唯一一个真人图也采信的跨风格栏目——真人表情包确实是搞笑图。
        # 但真人截图（选座、抽奖、账单）的置信度天然虚高，所以真人走单独的线，
        # 不跟 pass_conf + REAL_MARGIN 走，也不许借道把 spam 线一起抬高。
        if label in PASS_FUNNY:
            funny_need = o["funny_conf_real"] if real_photo else o["pass_conf"]
            if conf >= min(1.0, funny_need):
                return {"action": "pass_funny", "category": "搞笑", "hits": [],
                        "why": f"{tag}图片分类模型判「{label}」{conf:.0%}（线 {funny_need:.0%}）"}
        # 下面两类只在「画出来的东西」上成立：
        # 内容派 / 壁纸 / 女仆 这些是二次元栏目名，真人照片被分到它们只是噪声。
        if not real_photo:
            if label in PASS_SINGLE and conf >= o["pass_conf"]:
                return {"action": "pass_single", "category": "二次元图", "hits": [],
                        "why": f"图片分类模型判「{label}」{conf:.0%}"}
            if label in PASS_CONTENT and conf >= o["pass_conf"]:
                return {"action": "pass_content", "category": "二次元图", "hits": [],
                        "why": f"图片分类模型判「{label}」{conf:.0%}"}
            if st in ("anime", "rendered") and conf >= o["pass_conf"]:
                return {"action": "figure", "category": "二次元图", "hits": [],
                        "why": f"图片分类模型判「{label}」{conf:.0%}（{st}）"}
    # 走到这里 = 图片分类模型没给出可采信的结论。这件事必须能解释，否则面板上
    # 就是「跑了一秒、什么都没发生」，用户只能猜是坏了还是没配。
    # 23 类是 softmax，永远有 top1，所谓「不符合 23 项分类」在数学上不存在；
    # 真实情况只有三种：置信度不够、真人图命中二次元专属栏目、图片分类模型压根没跑。
    note = ""
    if (gal or {}).get("ok"):
        if real_photo and label:
            note = (f"图片分类模型判「{label}」{conf:.0%}，但这是真人图——"
                    f"23 类是二次元栏目名，真人图只采信「趣图/思维视野」这类跨风格结论")
        elif label:
            need = min(1.0, o["pass_conf"] + m)
            note = (f"图片分类模型判「{label}」{conf:.0%}，没够着采信线 {need:.0%}，"
                    f"不当结论，交后面的裁判/云端")
        else:
            note = "图片分类模型没给出标签"
    elif (gal or {}).get("error"):
        note = f"图片分类模型没跑（{gal.get('error')}）"
    elif not (gal or {}).get("ok"):
        note = "图片分类模型没跑（未配置，或按开关跳过）"
    return {"action": "none", "category": "", "hits": [], "why": "",
            "gallery_note": note}


# ---------------------------------------------------------------- 多图采样
def _dhash(path: str):
    """8x8 差值哈希。只用来判断「这两张是不是同一套图」，不做内容识别。

    dHash 对「同一个角色换个姿势」也会给较大距离，所以阈值别调太小；
    它的作用是**发现叙事断层**，不是精确聚类。
    """
    try:
        from PIL import Image
        im = Image.open(path).convert("L").resize((9, 8))
        px = list(im.getdata())
        bits = 0
        for y in range(8):
            row = y * 9
            for x in range(8):
                bits = (bits << 1) | (1 if px[row + x] > px[row + x + 1] else 0)
        return bits
    except Exception:  # noqa: BLE001
        return None


def _hdist(a: int, b: int) -> int:
    return bin(int(a) ^ int(b)).count("1")


def plan(paths, cfg: dict | None = None) -> dict:
    """这一批图该看哪几张。纯本地计算（每张几毫秒），不花 token。

    默认 **scan_all=全看**。为什么改掉采样：一批九图里「第 5 张是不能发的那张」
    发生得太频繁，抽样省下的几秒，换来的是一条夹着敏感图的内容被投出去。
    分类看漏一张只是「归类不准」，安全看漏一张就是事故——这两件事不能用同一个预算。

    想省时间才把 scan_all 关掉（或 sample_max 设成非 0 且 scan_all=false）：
      1. 前 N 张（max_images，默认 3）必看，它们决定「这是什么」；
      2. 最后一张必看，收尾图经常是整活的落点；
      3. 剩下的预算均匀撒在中间，按 dHash 叙事段取代表，而不是从第 4 张顺着往后取。
      4. 这种模式下**没被选中的图不投放**（见 triage 的 publishable），
         不会出现「模型没看过、但跟着发出去」的情况。
    """
    o = opts(cfg)
    # 同一路径可能出现两次（同一条消息里挂了两次同一个 URL）——
    # 按路径去重，否则「同史折叠」会把同一个键覆盖掉，统计也跟着虚高。
    ps = list(dict.fromkeys([p for p in (paths or []) if p]))
    n = len(ps)
    if n == 0:
        return {"picked": [], "n": 0, "head": 0, "segments": 0, "budget": 0,
                "index": [], "skipped": [], "groups": [], "folded": False,
                "why": "没有图"}

    head = min(o["max_images"], n)
    all_seen = (o["scan_all"] or o["sample_max"] <= 0 or n <= max(head, o["sample_max"]))
    thr = o["sample_similar"]
    # 先把 dHash 一次算完（每张几毫秒），后面「段数」和「同史折叠」都用它。
    hashes = [_dhash(p) if thr > 0 else None for p in ps]

    def _segments(t):
        """把相邻且 dHash 距离 ≤ t 的图算作同一段。"""
        out = [[0]]
        for i in range(1, n):
            a, b = hashes[i - 1], hashes[i]
            if a is None or b is None or _hdist(a, b) > t:
                out.append([i])
            else:
                out[-1].append(i)
        return out

    segs = _segments(thr)
    if all_seen:
        # 段信息仍然算出来：面板要显示「这批里有几个不同的史」，
        # 混档时用户一眼能看出「九个图其实是四个帖子拼的」。
        #
        # 同史折叠：合并聊天一进来就是十几二十张，其实只是三四个史，
        # 每张都跑 SigLIP 要 20 秒起步。这里把每个史收成一组，只精读组首；
        # 组内其余图**仍然逐张跑器官检测**（triage 里做），安全不下预算。
        if o["fold"] and n >= o["fold_min"]:
            fthr = o["fold_similar"] or thr
            fgrp = _segments(fthr) if fthr > 0 else [[i] for i in range(n)]
            picks = [g[0] for g in fgrp]
            if len(fgrp) < n:
                return {"picked": [ps[i] for i in picks], "n": n, "head": head,
                        "segments": len(segs), "budget": len(picks),
                        "index": picks,
                        "skipped": [i for i in range(n) if i not in set(picks)],
                        "groups": [[ps[i] for i in g] for g in fgrp],
                        "folded": True,
                        "why": (f"合并批次 {n} 张 → 收成 {len(fgrp)} 个史，"
                                f"每个史精读 1 张、其余只跑器官检测")}
        return {"picked": list(ps), "n": n, "head": head, "segments": len(segs),
                "budget": n, "index": list(range(n)), "skipped": [],
                "groups": [[ps[i]] for i in range(n)], "folded": False,
                "why": f"全看 {n} 张（{len(segs)} 段）"}

    # 采样模式：segs 上面已经算好，直接用。
    must = set(range(head)) | {n - 1}          # 前三 + 尾张
    budget = max(len(must), min(o["sample_max"], n))
    slots = max(0, budget - len(must))

    # 每个「还没被 must 覆盖到」的叙事段，挑一个代表（段首 → 段中 → 段尾）。
    anchors = []
    for s in segs:
        if set(s) <= must:
            continue
        for i in (s[0], s[len(s) // 2], s[-1]):
            if i not in must and i not in anchors:
                anchors.append(i)
                break

    if slots <= 0 or not anchors:
        chosen = []
    elif slots >= len(anchors):
        chosen = list(anchors)
    else:
        # 等距抽段：2 个名额分给 10 段时，取第 3、第 8 段，而不是第 1、第 2 段。
        # 公式把每个名额放在它那一段区间的中点，避免总是从头开始。
        chosen = []
        for j in range(slots):
            k = int(round((j + 0.5) * len(anchors) / slots - 0.5))
            k = max(0, min(len(anchors) - 1, k))
            if anchors[k] not in chosen:
                chosen.append(anchors[k])

    picked = sorted(must | set(chosen))
    skipped = [i for i in range(n) if i not in set(picked)]
    return {
        "picked": [ps[i] for i in picked],
        "n": n, "head": head, "segments": len(segs), "budget": budget,
        "index": picked, "skipped": skipped,
        # 采样模式不折叠：每一张被选中的图都单独成组，语义和原来一致。
        "groups": [[ps[i]] for i in picked], "folded": False,
        "why": (f"{n} 张看 {len(picked)} 张（前 {head} + 尾 1 + 中间 {len(chosen)}，"
                f"共 {len(segs)} 段，跳过 {len(skipped)} 张，预算 {budget}）"),
    }


def _nude_for(p: str, cfg, st_label: str, real_photo: bool) -> dict:
    """跑对应轨道的器官检测，返回 {ok, skipped, organ, ...}。

    2026-12-12 之前这里叫 _nsfw_for，里面还有一整段 i3（整图 porn/hentai）
    和「没人就跳过 NSFW」的闸门。i3 删掉后，这段只剩器官检测一件事，
    名字改成 _nude_for 免得以后有人以为这里还在跑 NSFW 分类器。

    「走哪条轨」由调用方算好的 real_photo 决定（风格模型没把握时它已经是 False，
    宁可当二次元轨多看一遍）。
    """
    o = opts(cfg)
    ns = {"ok": False, "skipped": True}
    # 材质分流（real/anime）已经由风格模型给出，这里只选轨道。
    # 器官框是直接证据，不需要再等任何整图分类。
    track = ("real" if real_photo
             else ("anime" if st_label in ("anime", "rendered") else ""))
    og = {"ok": False, "error": "未启用" if not o["organ"] else "风格判不出是哪条轨"}
    if o["organ"] and track:
        og = sc_organ.detect(p, cfg, track)

    def keep(d: dict) -> dict:
        # 器官检测的结果必须跟出去，不管成功还是失败：
        # 「没开」「模型没下载」「读图失败」要和「判了、干净」区分开，
        # 否则模型缺失那天看起来就是「所有图都没事」。
        return {**d, "organ": og} if (o["organ"] and track) else d

    if og.get("ok") and og.get("level") == "explicit":
        return keep({"ok": True, "skipped": False,
                     "why": f"器官检测明确暴露（{og.get('model')}）"})
    return keep(ns)


def triage(paths, cfg: dict | None = None, ocr_text: str = "", text: str = "") -> dict:
    """一批图过一次漏斗。返回聚合结论，任何一步失败都不抛异常。

    text 是这条消息的正文（不含图内 OCR）。只用于「器官疑似」的兜底判据：
    有正文就说明云端/人有上下文，不必在本地一刀切。
    """
    o = opts(cfg)
    t0 = time.time()
    res = {"ok": True, "enabled": o["enabled"], "images": [], "action": "none",
           "category": "", "hits": [], "drop": False, "block": False, "why": "",
           "ms": 0, "release": {},
           # 器官检测报了「疑似」的那些图：本地不定罪，但必须交给云端连图带文字判。
           # cloud=True 是给 shicurator 的路由信号（_apply_vt_floor 之外单独或进去）。
           "cloud": False, "nude_hints": [],
           # 这三项决定「这条最后能发哪几张图」：
           #   checked     模型真的看过的       unchecked  鉴图关着/被跳过没看的
           #   excluded    看过且判死不该发的   publishable 最终可发
           "checked": [], "unchecked": [], "excluded": [],
           # hints：留给「报了但没采信」的提示（i3 时代是翻转不复现，现在没有
           # 来源了，但面板还在读这个键，留着免得下游 KeyError）。
           "hints": [],
           # gallery_notes：图片分类模型没给出结论的原因（置信度不够 / 真人图 / 没跑）。
           # 不产生动作，只用来回答「跑了一秒怎么什么都没判」。
           "gallery_notes": [],
           "publishable": [p for p in (paths or []) if p]}
    if not o["enabled"] or not paths:
        res["ms"] = int((time.time() - t0) * 1000)
        return res

    # 显存闸门在子进程里（主进程没有 torch，拿不到显存）；这里只保留一个占位，
    # 免得以后有人以为「主进程能判断显存」。
    gate = ""

    actions = []
    pl = plan(paths, cfg)
    res["plan"] = {k: v for k, v in pl.items() if k != "picked"}
    # 同史折叠：组里的图按「代表图」的路径归并，代表精读，其余只跑器官检测。
    reuse = {}
    for g in (pl.get("groups") or []):
        for q in g[1:]:
            reuse[q] = g[0]
    res["folded"] = bool(pl.get("folded"))
    res["reused"] = []

    for p in pl["picked"]:
        # 风格（子进程/torch）与人体检测（主进程/onnxruntime）并行：
        # 两个都不算快，但互不抢 GIL，合起来能省 40–60ms/张。
        st, pe = {"ok": False, "label": ""}, {"ok": False, "has": None}
        if o["style"] or o["person"]:
            f_st = _POOL.submit(_style, p, cfg) if o["style"] else None
            f_pe = _POOL.submit(sc_person.detect, p, cfg) if o["person"] else None
            if f_st:
                st = f_st.result()
            if f_pe:
                pe = f_pe.result()
        # real 的照片也过图片分类模型，但只采信跨风格标签（judge_one 里筛）。
        # 为什么不让 real 直接跳过：图片分类模型 23 个标签是「栏目名」，
        # 「趣图」「思维，视野扩充」里本来就有真人截图/表情包/新闻图；
        # 跳过等于把真人趣图和真人知识图全判成「没结论」，白跑一趟。
        # 只有用户明确关掉 gallery_on_real 时才恢复旧的「real 不跑图片分类模型」。
        gal = {"ok": False, "label": "", "conf": 0.0}
        st_label = str(st.get("label") or "")
        st_conf = float(st.get("conf") or 0)
        real_photo = st_label == "real" and bool(st.get("ok")) and st_conf >= STYLE_CONFIDENT
        if (o["gallery"] and not gate
                and (not real_photo or o["gallery_on_real"])):
            gal = _gallery(p, cfg)
        nude = _nude_for(p, cfg, st_label, real_photo)
        one = judge_one(st, gal, nude, cfg, text=text, ocr=ocr_text)
        one.update({"path": p, "style": st, "gallery": gal, "nude": nude, "person": pe})
        res["images"].append(one)
        actions.append(one)
        if one.get("gallery_note") and one["gallery_note"] not in res["gallery_notes"]:
            res["gallery_notes"].append(one["gallery_note"])
        # 已经判出「进隔离区」就没必要再看后面：一张 block 就够定罪，
        # 九图连发时这一步能省掉一大半推理。drop 不能提前 ——
        # 「只有全部该丢才丢」，少看一张就可能把能发的丢掉。
        if one["action"] == "block":
            res["early_stop"] = True
            break

    # 折叠组里没精读的那几张：分类直接复用代表图，但器官检测 **逐张跑**。
    # 为什么不能复用：同一套图里「第 3 张才露」是最常见的情况，
    # 拿第 1 张的结论代替第 3 张，等于给整套图开了免检。
    if reuse and not res.get("early_stop"):
        done = {a["path"] for a in actions}
        for p, rep in reuse.items():
            if p in done:
                continue
            base = next((a for a in actions if a["path"] == rep), None)
            if not base:
                continue
            st = base.get("style") or {"ok": False, "label": ""}
            gal = base.get("gallery") or {"ok": False}
            st_label = str(st.get("label") or "")
            st_conf = float(st.get("conf") or 0)
            real_photo = st_label == "real" and bool(st.get("ok")) and st_conf >= STYLE_CONFIDENT
            pe = sc_person.detect(p, cfg) if o["person"] else {"ok": False, "has": None}
            nude = _nude_for(p, cfg, st_label, real_photo)
            one = judge_one(st, gal, nude, cfg, text=text, ocr=ocr_text)
            one.update({"path": p, "style": st, "gallery": gal, "nude": nude,
                        "person": pe, "reused_from": rep})
            res["images"].append(one)
            actions.append(one)
            res["reused"].append(p)

    # 每张图的去向要留痕：drop 的图不能跟着发，没看过的图默认也不发。
    # 这是「九图里夹一张」的关键——以前聚合只看整批要不要丢，
    # 部分判死的图会原样留在 image_paths 里，最后一起投出去。
    all_paths = list(dict.fromkeys([p for p in (paths or []) if p]))
    seen = {a["path"] for a in actions}
    dropped = {a["path"] for a in actions if a["action"] == "drop"}
    res["checked"] = [p for p in all_paths if p in seen]
    res["unchecked"] = [p for p in all_paths if p not in seen]
    res["excluded"] = [p for p in all_paths if p in dropped]
    publishable = [p for p in all_paths if p not in dropped]
    if o["publish_checked_only"]:
        publishable = [p for p in publishable if p in seen]
    res["publishable"] = publishable

    # 器官疑似：本地不定罪，但这几张必须上云端连图带文字判。
    # 收在这里而不是只留在 images 里，是因为 shicurator 的路由要读 vt["cloud"]，
    # 日志和面板要读 nude_hints——否则「疑似没拦」在面板上看起来就是「判它干净」。
    res["nude_hints"] = [a["nude_hint"] for a in actions if a.get("nude_hint")]
    res["cloud"] = any(a.get("cloud") for a in actions) or bool(res["nude_hints"])

    # 聚合：任何一张过线就是过线（宁可放走，不可错杀）；只有全部该丢才丢。
    #
    # block 改成「一张就算」：器官检测判出**明确**暴露时，这条消息里其余图洗不白它。
    # 以前要求「全部 block」才拦，九图连发时第 5 张露点、前 4 张正常，整条会带着
    # 那张一起发出去（early_stop 的注释写着「一张 block 就够定罪」，聚合却要求全部）。
    blocks = [a for a in actions if a["action"] == "block"]
    if blocks:
        res.update(block=True, action="block", publishable=[],
                   why=next((a["why"] for a in blocks if a.get("why")), ""),
                   hits=sorted({h for a in blocks for h in (a.get("hits") or [])}),
                   ms=int((time.time() - t0) * 1000))
        return _finish(res, cfg)
    if actions and all(a["action"] == "drop" for a in actions):
        res["drop"] = True
        res["action"] = "drop"
        res["why"] = next((a["why"] for a in actions if a["why"]), "")
        res["hits"] = sorted({h for a in actions for h in (a.get("hits") or [])})
        res["ms"] = int((time.time() - t0) * 1000)
        return _finish(res, cfg)
    # 采信取最具体的一条
    for act in ("pass_single", "pass_cloud", "pass_content", "pass_knowledge", "pass_funny", "figure"):
        for a in actions:
            if a["action"] == act:
                res["action"] = act
                res["category"] = a.get("category") or ""
                res["why"] = a.get("why") or ""
                res["ms"] = int((time.time() - t0) * 1000)
                return _finish(res, cfg)
    res["ms"] = int((time.time() - t0) * 1000)
    return _finish(res, cfg)


_IDLE = {"timer": None}


def _finish(res: dict, cfg) -> dict:
    """一批跑完之后的收尾。

    默认不是「立刻卸掉」——队列是连续的，每条消息一批，立刻卸就等于每条都重载
    SigLIP（约 20 秒），比省下的内存贵得多。默认改成「空闲 N 秒后退出」：
    连着来十条只起一次进程，安静下来了再整块还内存（子进程一杀，3G 真的会消失，
    不像在主进程里 release 完还剩 2G）。真想每条都放就把 idle 设成 0。
    """
    o = opts(cfg)
    if o["release_after"]:
        res["release"] = release_all()
    elif o["idle_release_s"] > 0 and _MODELS:
        with _LOCK:
            if _IDLE.get("timer"):
                _IDLE["timer"].cancel()
            t = threading.Timer(o["idle_release_s"], release_all)
            t.daemon = True
            _IDLE["timer"] = t
            t.start()
    return res


def status(cfg: dict | None = None) -> dict:
    av = available(cfg)
    av["state"] = dict(_STATE)
    return av


def _worker_main() -> None:
    """子进程主循环：一行一个 JSON 请求，一行一个 JSON 结果。

    这里才 import torch / transformers / timm。主进程永远不碰这三个库，
    所以「空闲时占 3G」这件事从根上没了。
    """
    # 启动留痕：子进程如果「静默退出」，这一行是唯一能分辨「根本没进来」和
    # 「进来了但 stdin 立刻 EOF」的证据（2026-12-14 排查「视觉进程无响应」用）。
    try:
        sys.stderr.write(f"[worker] start pid={os.getpid()} stdin={sys.stdin!r}\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        cmd = str(req.get("cmd") or "")
        if cmd == "exit":
            break
        cfg = {"vision_triage": req.get("cfg") or {}}
        path = str(req.get("path") or "")
        if cmd == "style":
            res = _style_here(path, cfg)
        elif cmd == "gallery":
            res = _gallery_here(path, cfg)
        elif cmd == "ping":
            res = {"ok": True}
        elif cmd == "release":
            _MODELS.clear()
            try:
                import gc
                gc.collect()
            except Exception:  # noqa: BLE001
                pass
            res = {"ok": True}
        else:
            res = {"ok": False, "error": f"未知命令 {cmd}"}
        res["loaded"] = sorted(k for k, v in _MODELS.items() if v)
        res["pid"] = os.getpid()
        try:
            sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            break


if __name__ == "__main__":  # 手工跑：python sc_vision.py 图1 图2
    import sys as _sys
    if "--worker" in _sys.argv:
        _worker_main()
        raise SystemExit(0)
    import yaml
    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
    for p in _sys.argv[1:]:
        t0 = time.time()
        r = triage([p], cfg)
        print(f"{p}\n  {r['action']} {r['category']} {r['why']}  {r['ms']}ms")
        for im in r["images"]:
            print("   style", im["style"].get("label"), im["style"].get("conf"),
                  "| gal", im["gallery"].get("label"), im["gallery"].get("conf"),
                  "| nude", (im.get("nude") or {}).get("organ", {}).get("level"),
                  (im.get("nude") or {}).get("organ", {}).get("score"))
