# -*- coding: utf-8 -*-
"""本地鉴图漏斗：风格 → 器官检测，全部 0 token。

为什么需要它：云端 VLM 是整条链里最贵的一环，而「这张图根本不值得发」这件事
往往在看清画面之前就能判掉 —— 一张糊图、一张露点的图，不需要任何语言模型参与。

两段，按成本从低到高排：

  ① 风格（EfficientNetV2-S，约 60ms）：anime / rendered / real。
     它的作用不是分类内容，而是决定「后面几步要不要跑」：
     real/anime 分别决定器官检测走哪条轨，也是真人图成批转审的依据。
  ② 器官检测（双轨，15–60ms）：直接输出「有没有明确暴露的部位」。
     它只认部位（胸 / 生殖器 / 肛门，臀默认不算），不判「行为」——
     「没露点但明显是性行为」那类交给本地 VLM 的安全预筛（见 sc_local.SAFETY_PROMPT）

【已弃用】原来中间还有一层「图库 23 类分类模型」（SigLIP，判别图片属于哪个
收藏夹栏目）。该模型权重与栏目标签不随公开分发版提供，2026-12-20 起在分发版中
整层移除：配置项、模型加载、判定分支和面板开关都已删掉。下游代码里对
action（pass_funny / pass_knowledge / pass_content / pass_cloud / pass_single /
figure）的判断保留着，现在只可能收到 block / none 两种。

模型都是懒加载：第一次用到才载入，一批处理完可以立刻释放（release_all）。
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
_STATE = {"style": "", "last_used": 0.0, "released_at": 0.0}
_FREE = {"at": 0.0, "gb": 0.0}
# 视觉推理跑在子进程里。为什么不在主进程里跑：torch + 风格模型载入后 RSS 会到
# 2.2GB（release 在 Windows 上还不掉——分配器不把内存还给系统）。搬屎本身常驻，
# 用户看到的就是「什么都没干却占着几个 G」。子进程一杀，内存整块归还。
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
        _STATE["style"] = ""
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

# 风格模型「有把握」的线。算不算真人照片（决定器官检测走哪条轨、要不要按真人图
# 转审核）都看这一条，别在多处各写一遍。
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
        "release_after": bool(v.get("release_after", False)),
        "idle_release_s": float(v.get("idle_release_s", 300) or 0),
        "max_images": max(1, int(v.get("max_images", 3) or 3)),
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
        # 连续帧聚成一组，每组只精读一张（风格），组内其余只跑器官检测。
        # 为什么敢这么做：同套图的画风几乎一样，风格判定大概率同轨；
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


def _get(kind: str, path: str):
    with _LOCK:
        cur = _MODELS.get(kind)
        if cur and cur.get("path") == path:
            return cur
        t0 = time.time()
        if kind == "style":
            m = _load_style(path)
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
        _STATE["style"] = ""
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


def judge_one(style: dict, ns: dict, cfg: dict | None = None,
              *, text: str = "", ocr: str = "") -> dict:
    """把鉴图结果压成一个动作。纯函数，方便回归。

    图库 23 类分类模型已在分发版弃用，现在只由器官检测出结论：
      block   器官检测判出**明确**暴露，或疑似但没人能复核（兜底），进隔离区
      none    交给后面的本地裁判 / 云端；器官疑似时带 nude_hint + cloud=True，
              表示「本地不定罪，交云端连图带文字判」

    text / ocr 只给「器官疑似」的兜底用（_nude_fallback）：判断这张图是不是
    纯图、有没有上下文能让云端或人来复核。其余判定不看它们。
    """
    # ---- 双轨器官检测：部位框是直接证据 ----
    # 它只回答「有没有明确暴露的部位、多大、多确信」，算不算主体仍交给 sc_safety。
    #
    # 两个出口（2026-12-13 定稿）：
    #   explicit     露得明确 → 本地直接拦，进隔离区。这一档不再看有没有配 key。
    #   suggestive/hint 像露但没到线 → **不在本地定罪**，只记 nude_hint、标 cloud=True，
    #                交云端连图带文字一起判（实测这一档常有误报：黑枣/红果实/半裸男）。
    #                唯一例外是兜底（_nude_fallback）：没配 key + 纯图 + 框够大，
    #                没人复核又不能当没看见，才退回隔离。
    #   ok=False 不冒充 clean：直接交给后面的流程。
    og = (ns or {}).get("organ") or {}
    if og.get("ok"):
        og_level = str(og.get("level") or "")
        og_score = float(og.get("score") or 0)
        if og_level in ("explicit", "suggestive", "hint"):
            strong = og_level == "explicit"
            top = next((x for x in (og.get("parts") or []) if x.get("hard")), {})
            where = top.get("cls") or "部位"
            if og_level == "hint":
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
            return {"action": "none", "category": "", "hits": [], "why": "",
                    "nude_hint": why, "organ_level": og_level, "cloud": True}
    # 风格参数保留在签名里只为兼容旧调用方；图库分类弃用后本函数只看器官检测。
    _ = style
    return {"action": "none", "category": "", "hits": [], "why": ""}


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
        # 每张都起风格推理要重新载入模型，慢。这里把每个史收成一组，只精读组首；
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
           "publishable": [p for p in (paths or []) if p]}
    if not o["enabled"] or not paths:
        res["ms"] = int((time.time() - t0) * 1000)
        return res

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
        # 图库分类模型已弃用：这里只有风格判定 + 真人图成批判断要用的 real_photo。
        st_label = str(st.get("label") or "")
        st_conf = float(st.get("conf") or 0)
        real_photo = st_label == "real" and bool(st.get("ok")) and st_conf >= STYLE_CONFIDENT
        nude = _nude_for(p, cfg, st_label, real_photo)
        one = judge_one(st, nude, cfg, text=text, ocr=ocr_text)
        one.update({"path": p, "style": st, "nude": nude, "person": pe})
        res["images"].append(one)
        actions.append(one)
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
            st_label = str(st.get("label") or "")
            st_conf = float(st.get("conf") or 0)
            real_photo = st_label == "real" and bool(st.get("ok")) and st_conf >= STYLE_CONFIDENT
            pe = sc_person.detect(p, cfg) if o["person"] else {"ok": False, "has": None}
            nude = _nude_for(p, cfg, st_label, real_photo)
            one = judge_one(st, nude, cfg, text=text, ocr=ocr_text)
            one.update({"path": p, "style": st, "nude": nude,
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
    res["ms"] = int((time.time() - t0) * 1000)
    return _finish(res, cfg)


_IDLE = {"timer": None}


def _finish(res: dict, cfg) -> dict:
    """一批跑完之后的收尾。

    默认不是「立刻卸掉」——队列是连续的，每条消息一批，立刻卸就等于每条都重新
    载入模型，比省下的内存贵得多。默认改成「空闲 N 秒后退出」：
    连着来十条只起一次进程，安静下来了再整块还内存（子进程一杀，内存真的会消失，
    不像在主进程里 release 完还剩一半）。真想每条都放就把 idle 设成 0。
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

    这里才 import torch / timm。主进程永远不碰这两个库，
    所以「空闲时占内存」这件事从根上没了。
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
                  "| nude", (im.get("nude") or {}).get("organ", {}).get("level"),
                  (im.get("nude") or {}).get("organ", {}).get("score"))
