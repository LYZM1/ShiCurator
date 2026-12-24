#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
selfcheck —— 装完先跑这个，能少踩 90% 的坑

  python selfcheck.py            只做静态检查（秒级）
  python selfcheck.py --live     额外拉起一个临时面板，跑一遍 API 往返

它不发送任何 QQ 消息，也不调云端模型（除非你加 --live 且配了 key，仍然只用测试 prompt）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

import sc_config

ROOT = os.path.dirname(os.path.abspath(__file__))
OK, BAD, WARN = "[ OK ]", "[FAIL]", "[WARN]"


def check_imports() -> bool:
    print("\n== 依赖 ==")
    ok = True
    for mod, pipname in (("requests", "requests"), ("yaml", "pyyaml"), ("websocket", "websocket-client"),
                         ("PIL", "pillow")):
        try:
            __import__(mod)
            print(f"{OK} {mod}")
        except Exception:  # noqa: BLE001
            ok = False
            print(f"{BAD} {mod} 缺失 → pip install {pipname}")
    for mod, pipname in (("rapidocr_onnxruntime", "rapidocr-onnxruntime"), ("easyocr", "easyocr")):
        try:
            __import__(mod)
            print(f"{OK} {mod}（本地 OCR 可用）")
        except Exception:  # noqa: BLE001
            print(f"{WARN} {mod} 未安装（可选）→ pip install {pipname}")
    return ok


def check_config() -> bool:
    print("\n== 配置 ==")
    try:
        import sc_config
        cfg = sc_config.load()
        n = sum(1 for _ in sc_config.all_fields())
        print(f"{OK} config.yaml 可解析，{n} 个参数")
        if not cfg.get("source_groups"):
            print(f"{WARN} source_groups 为空，采集不到任何消息")
        if not cfg.get("targets"):
            print(f"{WARN} targets 为空，投不出去")
        if not cfg.get("staging_group"):
            print(f"{WARN} staging_group 为空，中转审核链路不可用")
        if not cfg.get("deepseek_api_key"):
            print(f"{WARN} 没有云端 Key，将运行在纯本地模式（省钱，但文案朴素）")
        lm = cfg.get("local_model") or {}
        _rl = lm.get("roles") or {}
        print(f"     本地模型：{lm.get('base')} · 裁判 {_rl.get('judge')} / 视觉 {_rl.get('ocr_fallback')}")
        # 谷时段统一由 offpeak.windows / windows_text 决定，旧 start/end 已删。
        import sc_pricing
        _info = sc_pricing.info(cfg)
        print(f"     峰谷：{'开' if _info.get('enabled') else '关'} "
              f"当前 {_info.get('label')} · 下一段 {_info.get('start')}–{_info.get('end')}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 配置读取失败：{exc}")
        return False


def check_config_roundtrip() -> None:
    """配置写出去能不能读回来 + 分类增删是否真生效。

    这两件事都是「面板上点一下保存，整个 config.yaml 就废了」级别的事故，
    以前只靠人眼看不出来，所以放进自检。
    """
    print("\n== 配置往返 / 分类增删 ==")
    import tempfile

    import sc_config

    tmp = tempfile.mkdtemp()
    p = os.path.join(tmp, "config.yaml")

    def _save(cfg):
        # 先删再写：避免 save() 把每份临时配置都备份到 data/config_backup
        if os.path.exists(p):
            os.remove(p)
        sc_config.save(cfg, p)

    try:
        cfg = sc_config.defaults()
        cfg["local_model"]["models_root"] = r"D:\Models\TestModels"
        _save(cfg)
        back = sc_config.load(p)

        if isinstance(back["local_model"].get("roles"), dict):
            print(f"{OK} roles 往返后仍是 dict")
        else:
            print(f"{BAD} roles 被写成字符串了 —— 下次启动取角色会 TypeError")

        if back["local_model"].get("models_root") == r"D:\Models\TestModels":
            print(f"{OK} Windows 路径往返无损")
        else:
            print(f"{BAD} 路径反斜杠被吃：{back['local_model'].get('models_root')!r}")

        # 删一个普通分类：保存后不能又被默认值补回来
        cats = dict(back["categories"])
        cats.pop("搞笑", None)
        back["categories"] = cats
        _save(back)
        back2 = sc_config.load(p)
        if "搞笑" not in back2["categories"]:
            print(f"{OK} 删掉的分类不会复活")
        else:
            print(f"{BAD} 删掉的「搞笑」又被补回来了（setdefault 老坑）")

        # 安全分类删了必须补回，且保持关闭
        for k in ("色情", "政治"):
            back2["categories"].pop(k, None)
        _save(back2)
        back3 = sc_config.load(p)
        if all(k in back3["categories"] for k in ("色情", "政治")):
            print(f"{OK} 安全分类删不掉，自动补回")
        else:
            print(f"{BAD} 安全分类被删掉了 —— 提示词里的低分口径会一起消失")

        # 自定义分类 + 描述：要落盘，也要进提示词
        back3["categories"]["整活"] = {"enabled": True, "weight": 1.0, "min_score": 5,
                                    "desc": "群友互损、整蛊翻车",
                                    "rule": "群友互相挖苦、整蛊翻车，score 5-8"}
        _save(back3)
        back4 = sc_config.load(p)
        got = back4["categories"].get("整活") or {}
        if got.get("desc") == "群友互损、整蛊翻车":
            print(f"{OK} 自定义分类的描述落盘了")
        else:
            print(f"{BAD} 自定义分类描述丢失：{got}")
        if got.get("rule", "").startswith("群友互相挖苦"):
            print(f"{OK} 自定义分类的判定口径落盘了")
        else:
            print(f"{BAD} 自定义分类 rule 丢失：{got}")

        # 敏感词不能出现在保存出来的 config.yaml 里（分发/截图事故）
        text = open(p, encoding="utf-8").read()
        leaks = [w for w in ("法轮", "习近平", "六四", "全能神") if w in text]
        if not leaks:
            print(f"{OK} 敏感词没有写进 config.yaml")
        else:
            print(f"{BAD} config.yaml 里出现敏感词：{leaks} —— 分发出去就是事故")

        # 老配置把「邪教」放在永不发送里：开启新闻放行后应自动移出
        mig = sc_config.normalize({"sensitive": {"never_release_kinds": ["邪教", "色情"],
                                                 "cult_news_ok": True}})
        if "邪教" not in mig["sensitive"]["never_release_kinds"]:
            print(f"{OK} 老配置的「邪教·永不发送」已迁移成只拦传教")
        else:
            print(f"{BAD} 邪教仍在 never_release_kinds，新闻放行永远不生效")

        import shicurator
        keep = shicurator._cfg
        try:
            shicurator._cfg = back4
            prompt = shicurator.build_system_prompt("测试群")
            if "整活=群友互损、整蛊翻车" in prompt:
                print(f"{OK} 自定义描述进了提示词图例")
            else:
                print(f"{BAD} 提示词里没有自定义分类描述，模型永远不会给这个标签")
        finally:
            shicurator._cfg = keep

        # 老面板按逗号切分，谷时段会被切成三个碎片，这里要能自动拼回
        frag = sc_config.normalize({"offpeak": {"windows_text": ["11:00-14:00", "0.5", "5.0"],
                                               "enabled": True}})
        fixed = frag["offpeak"]["windows_text"]
        if fixed == ["11:00-14:00 0.5 5.0"]:
            print(f"{OK} 被逗号切碎的谷时段自动拼回一行")
        else:
            print(f"{BAD} 谷时段碎片没拼回去：{fixed}")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 配置往返自检异常：{type(exc).__name__}: {exc}")


def check_ocr() -> None:
    print("\n== 本地 OCR ==")
    try:
        import glob
        import sc_ocr
        st = sc_ocr.engine_status()
        print(f"{OK if st['usable'] else WARN} 可用引擎：{', '.join(st['usable']) or '无'}")
        pics = sorted(glob.glob(os.path.join(ROOT, "data", "images", "*.jpg"))) + \
            sorted(glob.glob(os.path.join(ROOT, "data", "images", "*.png")))
        if not pics:
            print(f"{WARN} data/images 里还没有图，跳过实测（跑一会儿再来）")
            return
        r = sc_ocr.recon(pics[-1], {"ocr": {"enabled": True, "engine": "auto", "max_side": 1280,
                                            "min_conf": 0.55, "min_chars": 8},
                                    "keywords": {"enabled": True, "top": 6}})
        print(f"{OK if r['ok'] else WARN} 实测：{r['engine']} · {r['chars']} 字 · 质量 {r['quality']} · "
              f"{r['ms']}ms · 关键词 {r['keywords']}")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} OCR 自检异常：{exc}")


def check_local_model() -> None:
    print("\n== 本地模型 ==")
    try:
        import sc_config
        import sc_local
        cfg = sc_config.load()
        st = sc_local.detect(cfg, force=True)
        if st.get("ok"):
            print(f"{OK} {st.get('backend')} @ {st.get('base')} · 文本 {st.get('text_model')} · "
                  f"视觉 {st.get('vision_model') or '无'} · {st.get('latency_ms')}ms")
            print(f"     候选模型：{', '.join(st.get('models') or [])[:160]}")
        else:
            print(f"{WARN} 没连上：{st.get('error')}")
            print("     解决：打开 LM Studio → Developer → Start Server（或用面板的「拉起本地模型服务」）")
            print("     不影响运行：会自动降级为启发式打分，仍然 0 token。")
        # 用和面板同一个源：读 GGUF 头，量化/上下文/层数才是真的
        try:
            import sc_models
            models = sc_models.scan((cfg.get("local_model") or {}).get("models_root", ""))
        except Exception:  # noqa: BLE001
            models = []
        if not models:
            models = sc_local.scan_models((cfg.get("local_model") or {}).get("models_root", ""))
        if models:
            print(f"     模型库发现 {len(models)} 个 GGUF：")
            for m in models[:6]:
                gb = m.get("size_gb") or (m.get("size_mb") or 0) / 1024
                tail = "  ".join(str(x) for x in (m.get("quant"), 
                                                  f"ctx {m['ctx_train']}" if m.get("ctx_train") else "",
                                                  f"{m['n_layer']} 层" if m.get("n_layer") else "") if x)
                print(f"       · {m['name']}  {'视觉' if m['vision'] else '文本'}  {gb:.1f}GB  {tail}")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 本地模型自检异常：{exc}")


def check_share_logic() -> None:
    print("\n== 分享值逻辑 ==")
    try:
        import sc_config
        import sc_local
        import sc_pricing
        cfg = sc_config.load()
        good = sc_local.heuristic("我同学他们学校神人，拉屎拉睡着了，被室友拍了照片发群里，醒来第一句是「别发别发」",
                                  "拉屎拉睡着了 别发别发", ["拉屎", "社死", "室友"])
        bad = sc_local.heuristic("今天天气不错，出去走了走，心情很好", "", [])
        print(f"{OK} 高价值样本：{good['share']} 分（新{good['freshness']}/增{good['info']}/乐{good['delight']}）")
        print(f"{OK} 平淡样本：  {bad['share']} 分 —— 应当明显更低")
        # 启发式只在本地模型不可用时兜底：分只用于排队，不单独决定投放。
        # 权重硬编码（不再暴露给用户调），这里只验量级没跑偏。
        one_peak = sc_local._blend(9, 2, 2)
        balanced = sc_local._blend(5, 5, 5)
        weak = sc_local._blend(6, 2, 2)
        if one_peak >= 5.5 and weak < 5.5:
            print(f"{OK} 启发式兜底：单项 9 分 {one_peak}（过线），单项 6 分 {weak}（不过线）")
        else:
            print(f"{BAD} 启发式口径不对：9/2/2→{one_peak}，6/2/2→{weak}")
        if 4.0 <= balanced <= 7.0:
            print(f"{OK} 三项均衡 5/5/5 → {balanced}（没有把中等内容顶到天上）")
        else:
            print(f"{BAD} 均衡样本跑偏：{balanced}")
        if good.get("score_kind") != "heuristic":
            print(f"{BAD} 启发式结果没标 score_kind，上层会把它当模型分用掉")
        else:
            print(f"{OK} 启发式结果标了 score_kind=heuristic，会被改送云端")
        p = sc_pricing.info(cfg)
        print(f"{OK} 当前 {p['label']}，下次切换 {p['next_change']}（{p['next_change_in'] // 60} 分钟后）")
        for share in (3, 6, 8):
            d = sc_pricing.decide(share, cfg)
            print(f"     分享值 {share} → {d['route']:<12} {d['reason']}")

        # 四段式回归：任何时段都不该出现「低分因为半价就进云端」
        print("\n== 峰谷四段式（回归） ==")
        # 这两条线是 sc_pricing 里的固定常量（不是面板参数），直接引用，
        # 免得自检里另写一份数字，改了不同步。
        api_floor = sc_pricing.API_FLOOR
        reject_floor = sc_pricing.REJECT_FLOOR
        low = round(reject_floor - 0.5, 1)
        mid = round((api_floor + reject_floor) / 2, 1)
        d_low = sc_pricing.decide(low, cfg)
        d_mid = sc_pricing.decide(mid, cfg)
        if d_low["route"] != "reject_dead":
            print(f"{BAD} {low} 分应判死（reject_dead），实际 {d_low['route']}")
        elif d_mid["route"] == "api":
            print(f"{BAD} {mid} 分低于 api_floor {api_floor} 却进了云端（BUG-1 回归）")
        else:
            print(f"{OK} 死亡线 {reject_floor} / 云端线 {api_floor} 分段正确"
                  f"（{low}→{d_low['route']}，{mid}→{d_mid['route']}）")

        # disposition / sensitive_status 口径
        print("\n== 状态与敏感分流（回归） ==")
        import shicurator as S
        cases = [
            ("staged", "仅中转待你确认"),
            ("quarantined", "本地隔离待处理"),
            ("blocked", "敏感已拦截"),
        ]
        bad = [s for s, want in cases if S.disposition_of(s) != want]
        if bad:
            print(f"{BAD} disposition 文案不符：{bad}")
        else:
            print(f"{OK} disposition 文案正确（staged/quarantined/blocked）")

        # 单尺（方案一）：门槛取大、提示词锚点、reason 先于 score
        keep = S._cfg
        try:
            t = sc_config.defaults()
            t["score_threshold"] = 5
            t["categories"]["整活"] = {"enabled": True, "weight": 1.0, "min_score": 3}
            t["categories"]["争议"]["min_score"] = 7
            S._cfg = t
            f_low, f_high = S.effective_floor("整活"), S.effective_floor("争议")
            if f_low == 5.0 and f_high == 7.0:
                print(f"{OK} 门槛取大：分类填 3 → {f_low}（被共享线顶住），填 7 → {f_high}")
            else:
                print(f"{BAD} 门槛取大失灵：整活 {f_low}、争议 {f_high}")
            sp = S.build_system_prompt("测试群")
            # 断言「锚点在不在」，不是断言原话：措辞会为了控字数调整，刻度不能丢。
            miss = [x for x in ("评分锚点", "先写 reason", "10=忍不住想转", "4-5=平平/见过",
                   "0-3=低质凑数") if x not in sp]
            if miss:
                print(f"{BAD} 提示词缺分数锚点：{miss}")
            else:
                print(f"{OK} 提示词写了分数锚点")
            if sp.index('"reason"') < sp.index('"score"'):
                print(f"{OK} JSON 模板里 reason 在 score 前（先想理由再给分）")
            else:
                print(f"{BAD} JSON 模板 score 在 reason 前，模型会先拍数再圆场")
            if "freshness" not in sp and "delight" not in sp:
                print(f"{OK} 提示词已不再要求 freshness/info/delight 三维")
            else:
                print(f"{BAD} 提示词里还残留三维打分字段")
            # 主力分类也要有尺子，否则「搞笑」和「日常」共用一把尺
            miss2 = [c for c in ("搞笑", "离谱", "见闻", "知识") if f"{c}：" not in sp]
            if miss2:
                print(f"{BAD} 这些主力分类没有判定口径（模型只能瞎猜）：{miss2}")
            else:
                print(f"{OK} 主力分类都有自己的打分尺子")

            # 本地模型不可用 → 借云端；关键词命中不借
            heur = {"score_kind": "heuristic"}
            model = {"score_kind": "model"}
            # 2026-12-15 起云端家是「接口池」：有 key 现在要看 vlm_api.items 里有没有一家可用的。
            S._cfg = dict(t, vlm_api={"enabled": True, "items": [
                "测试接口 | https://api.deepseek.com/v1 | deepseek-chat | sk-test"]})
            cases = [
                (S.should_escalate_to_cloud("local", heur, False), True, "本地挂了+有key"),
                (S.should_escalate_to_cloud("local", model, False), False, "本地模型正常"),
                (S.should_escalate_to_cloud("local", heur, True), False, "关键词命中"),
                (S.should_escalate_to_cloud("api", heur, False), False, "本来就是云端"),
            ]
            S._cfg = dict(t, vlm_api={"enabled": False, "items": []})
            cases.append((S.should_escalate_to_cloud("local", heur, False), False, "本地挂了但没key"))
            wrong = [n for got, want, n in cases if got != want]
            if wrong:
                print(f"{BAD} 升级云端判错：{wrong}")
            else:
                print(f"{OK} 升级云端：本地挂了且有 key 才借，关键词命中与无 key 都不借")
        finally:
            S._cfg = keep

        enf = (cfg.get("sensitive") or {}).get("enforcement", "quarantine")
        # 2026-12-24：色情分类默认关着（分类关 = 一刀切拦截，优先于档位）；这里验的是
        # 「分类开着时」档位 → 分流的映射，所以用一份临时把色情打开的配置副本测，不改默认值。
        _c_cfg = dict(cfg)
        _c_cats = {k: dict(v) for k, v in (cfg.get("categories") or {}).items()}
        if "色情" in _c_cats:
            _c_cats["色情"]["enabled"] = True
        _c_cfg["categories"] = _c_cats
        st_color = S.sensitive_status("色情", _c_cfg)
        st_cult = S.sensitive_status("邪教", cfg)
        st_normal = S.sensitive_status("搞笑", cfg)
        if st_cult == "blocked":
            print(f"{BAD} 邪教被判成 blocked —— 新版只拦传教，新闻该能进来，检查 never_release_kinds 是否还留着「邪教」")
        elif enf == "quarantine" and st_color != "quarantined":
            print(f"{BAD} 档位 quarantine 下「色情」应落 quarantined，实际 {st_color}")
        elif st_normal != "pending":
            print(f"{BAD} 普通分类不该被分流，实际 {st_normal}")
        else:
            print(f"{OK} 敏感分流正确（档位 {enf}：色情→{st_color}，邪教→{st_cult}，搞笑→{st_normal}）")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 分享值自检异常：{exc}")


def check_live_panel(port: int = 8799) -> None:
    print("\n== 面板 API（临时实例）==")
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "shicurator.py"),
                             "--panel-only", "--no-browser", "--port", str(port)],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        import requests
        base = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                if requests.get(base + "/api/health", timeout=1).ok:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.4)
        else:
            print(f"{BAD} 面板 15 秒内没起来")
            return
        print(f"{OK} /api/health 通")
        b = requests.get(base + "/api/bootstrap", timeout=6).json()
        print(f"{OK} /api/bootstrap：{sum(len(s['fields']) for s in b['schema']['sections'])} 字段 · "
              f"v{b['status']['version']}")
        st = requests.get(base + "/api/stats", timeout=6).json()
        print(f"{OK} /api/stats：今日投放 {st['stats']['today']['published']} 条 · "
              f"待投 {st['stats']['pending']}")
        # 热更新拿 score_threshold 验：它是唯一生效的门槛字段。
        # 以前这里测的是 share.threshold，那个字段引擎从来没读过，测了也证明不了热更新。
        old = int(b["config"]["score_threshold"])
        new = 6 if old != 6 else 5
        r = requests.post(base + "/api/config", json={"patch": {"score_threshold": new}}, timeout=10).json()
        print(f"{OK} /api/config：改了 {len(r.get('changed') or [])} 项，热更新 "
              f"{'成功' if r.get('applied') else '失败'}")
        requests.post(base + "/api/config", json={"patch": {"score_threshold": old}}, timeout=10)
        html = requests.get(base + "/", timeout=5).text
        print(f"{OK} 首页 {len(html)} 字节 · 静态资源 "
              + ", ".join(n for n in ("app.js", "style.css") if n in html))
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 面板自检异常：{type(exc).__name__}: {exc}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()


def check_roles_and_safety() -> None:
    print("\n== 角色分配与安全预筛（回归） ==")
    try:
        import sc_config
        import sc_local
        cfg = sc_config.load()
        live = ["Qwen2.5-7B-Instruct-Q4_K_M.gguf", "qwen2.5-vl-7b-instruct"]
        r = sc_local.resolve_roles(cfg, live, with_meta=True)
        ok = True
        if not r.get("judge"):
            ok = False
            print(f"{BAD} 裁判没解析出来")
        elif sc_local.is_vision_name(r["judge"]):
            ok = False
            print(f"{BAD} 裁判落到了视觉模型（{r['judge']}），纯文本判断会慢一倍")
        else:
            print(f"{OK} 裁判 → {r['judge']}")
        if not r.get("safety"):
            ok = False
            print(f"{BAD} 安全预筛没解析出来（应当挑到多模态）")
        elif not sc_local.is_vision_name(r["safety"]):
            ok = False
            print(f"{BAD} 安全预筛落到了非多模态模型（{r['safety']}），等于看不了图")
        else:
            print(f"{OK} 安全预筛 → {r['safety']}")
        cfg2 = {"local_model": {"roles": {"judge": "根本没有这个模型"}}}
        r2 = sc_local.resolve_roles(cfg2, live, with_meta=True)
        if r2.get("judge_src") == "fallback" and r2.get("judge"):
            print(f"{OK} 写错模型名 → 退回 auto（{r2['judge']}），不报错")
        else:
            ok = False
            print(f"{BAD} 写错模型名的兜底不对：{r2}")
        r3 = sc_local.resolve_roles({}, ["qwen2.5-7b-instruct"], with_meta=False)
        if r3.get("safety") == "":
            print(f"{OK} 没有多模态 → 安全预筛留空，图片预筛自动跳过")
        else:
            ok = False
            print(f"{BAD} 没有多模态却给安全预筛塞了 {r3['safety']}")
        cases = {"minor": "high", "nude": "high", "gore": "high",
                 "violence": "mid", "drugs": "mid", "hate": "mid"}
        bad = [k for k, v in cases.items() if sc_local._safety_risk([k]) != v]
        if bad or sc_local._safety_risk([]) != "none":
            ok = False
            print(f"{BAD} 风险映射不对：{bad}")
        else:
            print(f"{OK} 风险映射：未成年/裸露/血腥=high，其余=mid，空=none")
        sf = sc_local.safety_screen("", cfg)
        if sf.get("skipped") and sf.get("risk") == "none":
            print(f"{OK} 没有模型时安全预筛跳过，不阻塞搬运")
        else:
            ok = False
            print(f"{BAD} 没模型时安全预筛行为不对：{sf}")
        if not ok:
            print("     角色/预筛有问题，先别开自动投放。")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 角色/预筛自检异常：{exc}")


def check_keyword_switches() -> None:
    """关键词五开关（keywords.*）：每个开关都得真的起作用，不能只是面板上摆着。"""
    print("\n== 关键词开关（回归） ==")
    try:
        import sc_ocr
        import shicurator
        sample = "加我vx：abc123 扫码进群领福利 我同学他们学校神人 拉屎拉睡着了"
        lines = ["加我vx：abc123", "扫码进群领福利"]
        off = {"keywords": {"enabled": False, "top": 6}}
        if sc_ocr.extract_keywords(sample, 6, lines, off):
            print(f"{BAD} 总闸关掉还在抽词")
        else:
            print(f"{OK} 总闸关掉 → 不抽词、不加载 jieba")
        on = {"keywords": {"enabled": True, "top": 3}}
        kws = sc_ocr.extract_keywords(sample, 6, lines, on)
        if len(kws) == 3:
            print(f"{OK} keywords.top=3 生效（{kws}）")
        else:
            print(f"{BAD} keywords.top 没生效：{kws}")
        legacy = sc_ocr.kw_opts({"ocr": {"keyword_top": 9, "keywords_in_log": False}})
        if legacy["top"] == 9 and legacy["in_log"] is False:
            print(f"{OK} 老配置 ocr.keyword_top / keywords_in_log 仍认（迁到 keywords 段）")
        else:
            print(f"{BAD} 老配置没兼容上：{legacy}")

        shicurator._cfg = {"keywords": {"in_log": False, "to_cloud": False, "in_panel": False}}
        if shicurator._kw_text(["神人"]) or shicurator._kw_list(["神人"]):
            print(f"{BAD} in_log / in_panel 关掉后还在往外发关键词")
        elif "关键词：" in shicurator._extra_brief({"text": "正文"}, ["神人"], {}):
            print(f"{BAD} to_cloud 关掉后提示词里还有关键词")
        else:
            print(f"{OK} in_log / in_panel / to_cloud 关掉后：日志、面板、提示词都不带关键词")
        shicurator._cfg = {"keywords": {}}
        if ("#神人" not in shicurator._kw_text(["神人"])
                or "关键词：" not in shicurator._extra_brief({"text": "正文"}, ["神人"], {})
                or shicurator._kw_list(["神人"]) != ["神人"]):
            print(f"{BAD} 开关全开时反而没带关键词")
        else:
            print(f"{OK} 开关全开：日志有 #标签、提示词有关键词行、面板载荷带标签")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 关键词开关自检异常：{exc}")


def check_sensitive_matrix() -> None:
    """
    二维判定回归：七类 × 主体/擦边项 = 14 条，预期结果写死在这里。

    这是整个项目里最不能"差不多对"的一段：判松了是法律风险，判紧了是搬屎业务
    直接变成隔离区回收站。所以每种组合都钉一个期望值。
    """
    print("\n== 二维判定（七类 × 主体/擦边项） ==")
    try:
        import sc_safety
        # 分发默认档：隔离 + 四类零容忍；邪教单独按「话题/传教」判
        dist = {"sensitive": {"enforcement": "quarantine", "cult_news_ok": True,
                              "never_release_kinds": ["色情", "毒品", "赌博", "血腥"],
                              "unknown_goes_staging": False}}
        # 个人档：不设零容忍，允许擦边项进中转
        mine = {"sensitive": {"enforcement": "allow", "cult_news_ok": True,
                              "never_release_kinds": [],
                              "side_allow_kinds": ["政治", "暴力"], "side_allow_in_target": True}}
        bad = []
        for kind in sc_safety.KINDS:
            for role in ("main", "side"):
                d = sc_safety.decide(kind, role, False, dist)
                if kind == "邪教":
                    # 新闻/报道放行，主体宣传只隔离；擦边项/提及不关
                    want = "quarantined" if role == "main" else "pending"
                elif kind == "色情":
                    # 色情不进目标群，但也不删图：隔离区留档，等你复核尺度。
                    # 「永不发送」在分发侧封的是出口（stage/release 都拒），不是删除。
                    want = "quarantined"
                elif kind == "政治":
                    # 2026-12-12 起：政治类开「一律进隔离区」时，主体/附带/只提一嘴都隔离，
                    # 不再对主体直接拦死——拦死会顺手删图，审核群就只剩一行字，没法复核。
                    want = "quarantined"
                elif kind == "血腥" and role == "main":
                    # 血腥硬控制（2026-12-19 第 11 条）：不看档位/零容忍，强制隔离留图
                    want = "quarantined"
                elif role == "main" or kind in ("毒品", "赌博", "血腥"):
                    want = "blocked"
                else:
                    want = "quarantined"
                if d["status"] != want:
                    bad.append(f"分档 {kind}/{role} → {d['status']}（应 {want}）")
        if bad:
            print(f"{BAD} 分发档 14 条里有 {len(bad)} 条不符：{bad[:4]}")
        else:
            print(f"{OK} 分发档 14 条全部落在期望状态（零容忍 + 主体必拦 + 色情/政治留档不发出 + 邪教分话题）")

        # 个人档：擦边项直投、主体照拦、判不准隔离；邪教新闻放行
        # 政治主体 → quarantined（一律隔离，不删图）；附图那条「政治 side → pending」
        # 是个人档自己开了「直投白名单」，属显式 opt-in，不算漏。
        # 2026-12-16 口径：allow 档下政治类「非国内负面」按主看点打分放行，国内负面才隔离；
        # 主体/附带同理。下面单独钉一条国内负面 = quarantined。
        cases = [("色情", "side", "staged"), ("政治", "side", "pending"),
                 ("暴力", "side", "pending"), ("政治", "main", "pending"),
                 ("邪教", "side", "pending"), ("邪教", "main", "staged"),
                 ("色情", "unknown", "quarantined")]
        _dom = sc_safety.decide("政治", "main", False, mine, political_domestic=True)["status"]
        if _dom != "quarantined":
            wrong.append(f"政治/main(国内负面)→{_dom}")
        wrong = [f"{k}/{r}→{sc_safety.decide(k, r, False, mine)['status']}" for k, r, want in cases
                 if sc_safety.decide(k, r, False, mine)["status"] != want]
        if wrong:
            print(f"{BAD} 个人档不符：{wrong}")
        else:
            print(f"{OK} 个人档：擦边项可直投、主体照拦、unknown 隔离、邪教只进中转")

        # 虚构：影视血腥不算真实血腥（但要挡得住真血）
        f1 = sc_safety.decide("血腥", "main", True, {"sensitive": {"enforcement": "quarantine",
                                                                  "never_release_kinds": []}})
        f2 = sc_safety.decide("血腥", "main", False, {"sensitive": {"enforcement": "quarantine",
                                                                   "never_release_kinds": []}})
        if (f1["status"] != "quarantined" or "硬规则" in (f1.get("why") or "")
                or f2["status"] != "quarantined" or "硬规则" not in (f2.get("why") or "")):
            print(f"{BAD} 虚构判定不对：虚构 {f1['status']}/{f1.get('why')} / "
                  f"真实 {f2['status']}/{f2.get('why')}")
        else:
            print(f"{OK} 虚构血腥不触发硬控制；真实主体血腥走硬控制强制隔离（留图）")

        # 窄硬规则：行为信号拦、正常内容不误伤
        pos = {"冰毒制作方法": "tutorial", "加我微信一手货源": "channel",
               "初中生 私房 写真": "minor", "开膛 碎尸": "gore"}
        miss = [t for t, code in pos.items() if code not in sc_safety.hard_hits(t, dist)]
        neg = ["今天食堂的红烧肉真香，笑死", "周末去爬山了，风景不错",
               "这个游戏的血腥特效做得挺假", "赌到倾家荡产的乐子"]
        hurt = [t for t in neg if sc_safety.hard_hits(t, dist)]
        if miss or hurt:
            print(f"{BAD} 硬规则漏判 {miss} / 误伤 {hurt}")
        else:
            print(f"{OK} 窄硬规则：4 条行为信号全拦，4 条正常聊天零误伤")

        # 角标文案
        b1 = sc_safety.badge("色情", "side", "quarantined")
        b2 = sc_safety.badge("血腥", "main", "blocked")
        if "擦边项" in b1 and "已隔离" in b1 and "主体" in b2 and "已拦截" in b2:
            print(f"{OK} 角标：{b1} / {b2}")
        else:
            print(f"{BAD} 角标文案不对：{b1} / {b2}")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 二维判定自检异常：{exc}")


def check_text_only() -> None:
    """纯文字三档回归（第 2 条）：判错的方向必须一致 —— 宁可 uncertain，不许把闲聊当成能搬的。"""
    print("\n== 文本段子（纯文字：能独立成段 vs 闲聊） ==")
    try:
        import sc_text
        cfg = {"text_only": {"enabled": True, "mode": "copypasta_only", "min_chars": 30,
                             "cloud_min_share": 5.0, "chat_block": True}}
        cases = [
            ("冷知识：章鱼有三个心脏，血液是蓝色的，因为用的是含铜的血蓝蛋白而不是铁血红蛋白。", "copypasta"),
            ("据说人的头发一天最多掉100根，超过这个数才算脱发。原理是毛囊有生长周期，脱落期持续两三个月。", "copypasta"),
            ("1. 先把水烧开 2. 下面条 3. 三分钟后捞出来过凉水 4. 拌酱", "copypasta"),
            ("哈哈哈笑死 我也在 等我一下", "chat"),
            ("在吗", "chat"),
            ("收到，晚点说", "chat"),
            ("今天好热啊", "chat"),
            ("我妈今天又买了三斤排骨，说给我补补，结果全让她自己吃了，还说我最近胖。", "uncertain"),
        ]
        bad = []
        for text, want in cases:
            got = sc_text.classify(text, cfg)["kind"]
            if got != want:
                bad.append(f"「{text[:12]}…」→ {got}（应 {want}）")
        if bad:
            print(f"{BAD} {len(bad)}/{len(cases)} 条判错：{bad[:3]}")
        else:
            print(f"{OK} 8 条样例全部落在期望档（能搬 3 / 闲聊 4 / 判不准 1）")

        # uncertain 必须只走本地，不能猜着花云端
        r = sc_text.classify("我妈今天又买了三斤排骨，说给我补补，结果全让她自己吃了，还说我最近胖。", cfg)
        if r["kind"] == "uncertain" and sc_text.route_hint(r, cfg) == "local_only":
            print(f"{OK} 判不准 → 只走本地，不送云端")
        else:
            print(f"{BAD} 判不准没锁住云端：kind={r['kind']} hint={sc_text.route_hint(r, cfg)}")

        # 总闸关掉 → 退回老规则（不丢，交给上层按 20 字判）
        off = {"text_only": {"enabled": False}}
        drop, _ = sc_text.should_drop(sc_text.classify("哈哈哈", off), off)
        print(f"{OK} 总闸关掉 → 不做闲聊拦截（交回 20 字老规则）" if not drop
              else f"{BAD} 总闸关掉还在拦")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 纯文字自检异常：{exc}")


def check_aggregate() -> None:
    """连发聚合：图片触发、同人配文并入、按完整性收口、旁人对白、开关、重启。"""
    print("\n== 连发聚合（必须有图才触发） ==")
    try:
        import time as _t

        import sc_aggregate
        cfg = {"aggregate": {"enabled": True, "gap_done": 8, "image_wait_gap": 25,
                             "join_gap": 90,
                             "same_sender_only": True, "context_enabled": True,
                             "context_max_msgs": 6, "context_chars": 400}}

        def mk(uid, text="", img=False):
            segs = []
            if text:
                segs.append({"type": "text", "data": {"text": text}})
            if img:
                segs.append({"type": "image", "data": {"url": "http://x/1.jpg"}})
            return {"post_type": "message", "message_type": "group", "group_id": 1,
                    "user_id": uid, "sender": {"nickname": f"u{uid}"}, "message": segs}

        a = sc_aggregate.Aggregator(lambda: cfg)
        a.feed(mk(1, "看这个", True))
        a._bufs[(1, 1)]["last_ts"] = _t.time() - 3
        a.feed(mk(1, "", True))
        if len(a._bufs[(1, 1)]["evts"]) == 2:
            print(f"{OK} 8 秒内第二张图 → 并进同一包（不再区分搬运/原创）")
        else:
            print(f"{BAD} 第二张图没并进来：{len(a._bufs[(1, 1)]['evts'])} 条")
        a._bufs[(1, 1)]["last_ts"] = _t.time() - 9
        out = a.tick()
        if len(out) == 1 and out[0]["_agg"]["parts"] == 2:
            print(f"{OK} 静默 9 秒 → 合成 1 条（{out[0]['_agg']['why']}）")
        else:
            print(f"{BAD} 到期没结清：{out}")

        # 单张图：等图窗口 25 秒，不卡满 90 秒
        a.feed(mk(2, "", True))
        a._bufs[(1, 2)]["last_ts"] = _t.time() - 9
        if not a.tick():
            print(f"{OK} 单图 9 秒时仍在等第二张图（没被 8 秒拆走）")
        else:
            print(f"{BAD} 单图 9 秒就被发了")
        a._bufs[(1, 2)]["last_ts"] = _t.time() - 30
        out = a.tick()
        if out and out[0]["_agg"]["parts"] == 1:
            print(f"{OK} 单图 30 秒等不到第二张 → 单独发（{out[0]['_agg']['why']}）")
        else:
            print(f"{BAD} 单图窗口不对：{out}")

        # 触发条件：没有图片消息时，纯文字连发不聚合，各自当场放行
        a.feed(mk(3, "哎"))
        a.feed(mk(3, "这个我是一点都不期待"))
        a.feed(mk(3, "感觉一坨"))
        if not a._bufs.get((1, 3)):
            print(f"{OK} 无图纯文字不自己开窗，3 条全部当场放行")
        else:
            print(f"{BAD} 纯文字居然起了聚合窗口：{a._bufs.get((1, 3))}")

        # 灵笼双图案例：图 → 3 条吐槽配文 → 隔 60 秒第二张图，
        # 应聚成 1 包（2 图 4 文），而不是被拆成两条各判
        b = sc_aggregate.Aggregator(lambda: cfg)
        outs = b.feed(mk(7, "12月5日初PV", True))       # 第一张图
        b._bufs[(1, 7)]["last_ts"] = _t.time() - 3
        outs += b.feed(mk(7, "哎"))                       # 配文
        b._bufs[(1, 7)]["last_ts"] = _t.time() - 3
        outs += b.feed(mk(7, "这个我是一点都不期待"))
        b._bufs[(1, 7)]["last_ts"] = _t.time() - 3
        outs += b.feed(mk(7, "感觉一坨"))
        b._bufs[(1, 7)]["last_ts"] = _t.time() - 60
        outs += b.feed(mk(7, "", True))                   # 第二张图
        if not outs and b._bufs.get((1, 7)) and len(b._bufs[(1, 7)]["evts"]) == 5:
            print(f"{OK} 两图间隔 60 秒仍并进同一窗口（没被 8 秒判超时挤出）")
        else:
            print(f"{BAD} 第二张图把窗口挤掉了：outs={len(outs)} buf={b._bufs.get((1, 7))}")
        b._bufs[(1, 7)]["last_ts"] = _t.time() - 100
        out = b.tick()
        agg = out[0]["_agg"] if out else {}
        if len(out) == 1 and agg.get("parts") == 5 and agg.get("texts") == 4 and agg.get("images") == 2:
            print(f"{OK} 一梭子聚成 1 包（2 图 4 文，{agg.get('why')}）")
        else:
            print(f"{BAD} 连发聚合没成：parts={agg.get('parts')} texts={agg.get('texts')} images={agg.get('images')}")

        # 关键：窗口内同人的文字讨论要作为正文字段一起发，不能只做 context / 各自直判
        segs = out[0].get("message") if out else []
        texts = [str((s.get("data") or {}).get("text") or "") for s in segs
                 if isinstance(s, dict) and s.get("type") == "text"]
        joined = " ".join(texts)
        if all(w in joined for w in ("哎", "一点都不期待", "感觉一坨", "12月5日初PV")):
            print(f"{OK} 3 条吐槽配文 + 首图文全部进投放正文（共 {len(texts)} 段）")
        else:
            print(f"{BAD} 文字讨论没进投放正文：{joined!r}")

        # 他人插话只进 context，不进这一包的正文
        c = sc_aggregate.Aggregator(lambda: cfg)
        c.feed(mk(8, "官宣图", True))
        c._bufs[(1, 8)]["last_ts"] = _t.time() - 2
        c.feed(mk(9, "楼上说得对"))                      # 别人（uid 不同）插话
        c._bufs[(1, 8)]["last_ts"] = _t.time() - 30
        o2 = c.tick()
        body2 = " ".join(str((s.get("data") or {}).get("text") or "")
                         for s in (o2[0].get("message") if o2 else [])
                         if isinstance(s, dict) and s.get("type") == "text")
        ctx2 = sc_aggregate.context_text(o2[0]["_agg"], cfg) if o2 else ""
        if "楼上说得对" not in body2 and "楼上说得对" in ctx2:
            print(f"{OK} 他人插话只喂裁判不进正文")
        else:
            print(f"{BAD} 他人插话串进正文了：body={body2!r} ctx={ctx2!r}")

        # 他人插话只进 context，不改变窗口
        a.feed(mk(4, "我先发一条", True))
        a.feed(mk(9, "别人插一句"))
        ctx = a._bufs[(1, 4)]["context"]
        if len(ctx) == 1 and "别人插一句" in ctx[0]["text"]:
            print(f"{OK} 旁人对白进 context，不截断窗口")
        else:
            print(f"{BAD} context 没收到：{ctx}")
        a._bufs[(1, 4)]["last_ts"] = _t.time() - 30
        out = a.tick()
        ct = sc_aggregate.context_text(out[0]["_agg"], cfg) if out else ""
        if "别人插一句" in ct:
            print(f"{OK} context 能拼进提示词：{ct[:30]}")
        else:
            print(f"{BAD} context_text 为空")

        # 不设条数上限：连发 15 条也不中途截断，静默到期整包结清
        a3 = sc_aggregate.Aggregator(lambda: cfg)
        mid = sum(len(a3.feed(mk(5, str(i), True))) for i in range(15))
        if mid == 0 and len(a3._bufs[(1, 5)]["evts"]) == 15:
            print(f"{OK} 不设条数上限：连发 15 条仍在同一包，不中途截断")
        else:
            print(f"{BAD} 连发中途被截断：mid={mid} parts={len(a3._bufs.get((1, 5), {}).get('evts', []))}")
        a3._bufs[(1, 5)]["last_ts"] = _t.time() - 30
        o3 = a3.tick()
        if o3 and o3[0]["_agg"]["parts"] == 15:
            print(f"{OK} 静默到期整包结清（{o3[0]['_agg']['why']}）")
        else:
            print(f"{BAD} 静默到期没整包结清：{o3}")

        # 关掉聚合 → 逐条
        a4 = sc_aggregate.Aggregator(lambda: {"aggregate": {"enabled": False}})
        if len(a4.feed(mk(6, "x", True))) == 1:
            print(f"{OK} 关掉聚合 → 退回逐条模式")
        else:
            print(f"{BAD} 关掉聚合还在缓冲")

        # 中途重启：缓冲要还在（D7）。以前只存在内存里，杀进程就等于把半条内容丢了。
        box = {}
        store = (lambda k, b: box.__setitem__(k, b), lambda: list(box.values()),
                 lambda k: box.pop(k, None))
        a5 = sc_aggregate.Aggregator(lambda: cfg)
        a5.bind_store(*store)
        a5.feed(mk(7, "", True))            # 单条带图，还在等图窗口里
        a6 = sc_aggregate.Aggregator(lambda: cfg)   # 模拟重启后的新实例
        a6.bind_store(*store)
        restored = a6.restore()
        out6 = a6.tick()
        if restored == 1 and out6 and out6[0]["_agg"]["parts"] == 1:
            print(f"{OK} 重启后缓冲还在（恢复 {restored} 组），且立刻结清不等满窗口")
        else:
            print(f"{BAD} 缓冲没恢复：restored={restored} out={len(out6)}")

        # 不设时长上限：隔很久才发的新图也接着等，不因「攒太久」被硬拆
        a7 = sc_aggregate.Aggregator(lambda: cfg)
        a7.feed(mk(8, "官宣图", True))
        k8 = (1, 8)
        a7._bufs[k8]["first_ts"] = _t.time() - 500      # 这包已经攒了很久
        a7._bufs[k8]["last_ts"] = _t.time() - 5         # 但 5 秒前刚有新动静（还没到静默线）
        out7 = a7.tick()
        if not out7 and len(a7._bufs.get(k8, {}).get("evts", [])) == 1:
            print(f"{OK} 不设时长上限：刚有新动静就继续等，不硬拆")
        else:
            print(f"{BAD} 仍被时长上限硬拆：{out7}")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 聚合自检异常：{exc}")


def check_shareability() -> None:
    """影视截图台词：口径是「分享性」而不是「爆点」。

    这一段是纯函数表驱动，不造图、不 OCR，所以判据本身对不对能一眼看穿。
    造图那部分（黑边/画幅/竖图）在 check_screenshot，两者分开是因为
    「像不像剧照」和「值不值得搬」本来就是两件事，混在一起测会互相掩盖。
    """
    print("\n== 影视台词分享性（不是爆点） ==")
    try:
        import sc_screen

        cases = [
            # (台词, 期望档位, 说明)
            ("你再说一遍？", "low", "过场对白，五个维度一个都不占"),
            ("我们走吧", "low", "道别"),
            ("你先回去吧", "low", "打发人"),
            ("然后呢？", "low", "追问"),
            ("好的，我知道了", "low", "应答"),
            ("其实人活着就是为了争一口气，你越怕什么就越来什么。", "pass", "观点金句"),
            ("后来我才知道，那天他根本没来。", "pass", "前因后果"),
            ("这个原理叫做巴甫洛夫条件反射，狗听到铃声就分泌唾液。", "pass", "涨知识"),
            ("我靠，原来这玩意儿是这么用的？", "pass", "玩成梗 + 转折"),
            ("人生就是这样，你想要的东西，永远在别人手里。", "pass", "金句"),
            ("张三：闭嘴，你再多说一个字我让你后悔。", "ask", "有冲突但只有一个信号"),
            ("我看见了", "ask", "判不准，交给模型"),
        ]
        bad = []
        for text, want, why in cases:
            r = sc_screen.shareability(text)
            mark = "✓" if r["level"] == want else "✗"
            print(f"  {mark} [{r['level']:<4}] {r['score']} 点  {text[:28]:30s} {why}")
            if r["level"] != want:
                bad.append((text[:20], want, r["level"], r["why"]))
        if bad:
            print(f"{BAD} 台词分享性判错 {len(bad)} 条：")
            for b in bad:
                print(f"      {b[0]} 期望 {b[1]} 得到 {b[2]}（{b[3]}）")
        else:
            print(f"{OK} 台词分享性：过场句压分、金句/知识/故事放行、拿不准不硬压")

        # 长度门：长句里出现「你再说一遍」不算过场——后面往往还跟着一句狠话
        long_one = "你再说一遍试试，你信不信我让你在这个行业里再也站不起来"
        r = sc_screen.shareability(long_one)
        if r["level"] != "low":
            print(f"{OK} 长句里的「你再说一遍」不按过场砍（{r['level']}）")
        else:
            print(f"{BAD} 长句被当短过场砍了，会误杀有内容的台词")

        # ask 档必须带判据，否则模型不知道按什么标准判
        h = sc_screen.hint_for("ask")
        if h and "分享性" in h and sc_screen.hint_for("pass") == "":
            print(f"{OK} ask 档带判据（{len(h)} 字），pass 档不追加（不多花 token）")
        else:
            print(f"{BAD} 判据拼接不对：pass 档不该有、ask 档必须有")

        if sc_screen.has_punchline("你再说一遍？")[0] is False and \
                sc_screen.has_punchline("其实人活着就是为了争一口气")[0] is True:
            print(f"{OK} 旧接口 has_punchline 语义已跟着变严")
        else:
            print(f"{BAD} 旧接口还在按老口径放行过场句")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 台词分享性自检异常：{exc}")


def check_screenshot() -> None:
    """影视截图（第 4 条）：造图验证「像不像剧照」四条判据。

    台词判据在 check_shareability 里单独测；这里只管结构——
    有黑边算剧照、无黑边且画幅不对不算、竖图排除、off 档不判、过场句压分。
    """
    print("\n== 影视截图结构判定 ==")
    try:
        import os
        import tempfile

        import sc_screen
        from PIL import Image, ImageDraw, ImageFont

        cfg = {"screenshot": {"mode": "needs_punchline", "subtitle_band": 0.2, "black_bar": 0.06,
                              "ocr_chars_below": 40, "ocr_boxes_max": 3, "ratio_tolerance": 0.15,
                              "min_hits": 3, "low_cap": 2.5}}
        tmp = tempfile.mkdtemp(prefix="scshot_")

        def mk(name, w, h, bar, sub, bars=True):
            im = Image.new("RGB", (w, h), (150, 150, 168))
            d = ImageDraw.Draw(im)
            for y in range(h):
                c = int(150 + 60 * (y / h))
                d.line([(0, y), (w, y)], fill=(c // 2, c // 2, c))
            if bars:
                bh = int(h * bar)
                d.rectangle([0, 0, w, bh], fill=(0, 0, 0))
                d.rectangle([0, h - bh, w, h], fill=(0, 0, 0))
            try:
                font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", int(h * 0.055))
            except Exception:  # noqa: BLE001
                font = ImageFont.load_default()
            tw = d.textlength(sub, font=font)
            d.text(((w - tw) / 2, h - int(h * bar) - int(h * 0.09)), sub, font=font,
                   fill=(240, 240, 240))
            p = os.path.join(tmp, name + ".jpg")
            im.save(p, quality=92)
            return p

        import sc_ocr
        ocfg = {"ocr": {"enabled": True}, "keywords": {"enabled": False}}

        punch = mk("punch", 1280, 544, 0.11, "我靠 原来这玩意儿是这么用的？")
        dull = mk("dull", 1280, 544, 0.11, "你先回去吧")
        # 无黑边那张改用 1.6:1：它不在 16:9 / 2.35:1 / 4:3 任何一档的容差内，
        # 所以「画幅」这条不中，加上只有「字少」「字幕带」两条 → 不到 min_hits=3。
        # 早先这里用 16:9 无黑边，靠的是「字幕短到 OCR 认不出框」才没命中，
        # 那是运气不是判据——字幕一长就翻车，这次顺手换成靠画幅排除。
        nobar = mk("nobar", 1280, 800, 0.0, "我靠 原来这玩意儿是这么用的？", bars=False)
        vert = mk("vert", 720, 1280, 0.08, "我靠 原来这玩意儿是这么用的？")

        r_p = sc_ocr.recon(punch, ocfg)
        r_d = sc_ocr.recon(dull, ocfg)
        s_p = sc_screen.screen(punch, r_p, cfg)
        s_d = sc_screen.screen(dull, r_d, cfg)
        s_n = sc_screen.screen(nobar, sc_ocr.recon(nobar, ocfg), cfg)
        s_v = sc_screen.screen(vert, sc_ocr.recon(vert, ocfg), cfg)

        if s_p["hit"] and s_p["action"] == "pass" and s_p["share"] >= 2:
            print(f"{OK} 有黑边 + 台词有分享性 → 放行（{s_p['why']}）")
        else:
            print(f"{BAD} 有梗那帧没放行：{s_p['hit']} {s_p['action']} {s_p['why']}")
        if s_d["hit"] and s_d["action"] == "low":
            print(f"{OK} 有黑边 + 过场对白 → 压分（{s_d['why']}）")
        else:
            print(f"{BAD} 纯对白没压分：{s_d['hit']} {s_d['action']}")
        if not s_n["hit"]:
            print(f"{OK} 无黑边 → 不判成影视截图（{s_n['score']}/4）")
        else:
            print(f"{BAD} 无黑边也判成了影视截图")
        if not s_v["hit"]:
            print(f"{OK} 竖图直接排除（手机截图不是剧照）")
        else:
            print(f"{BAD} 竖图被当成影视截图")

        off = {"screenshot": {"mode": "off"}}
        if not sc_screen.screen(punch, r_p, off)["hit"]:
            print(f"{OK} mode=off → 完全不判")
        else:
            print(f"{BAD} mode=off 还在判")
        print(f"     （测试图在 {tmp}，可自行查看）")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 影视截图自检异常：{exc}")


def check_modes() -> None:
    """三种搬运模式 / 关键词直通 / 邪教新闻口径 / 敏感词只读。"""
    print("\n== 搬运模式与口径 ==")
    try:
        import sc_config
        import sc_lex
        import sc_safety
        import shicurator as S

        cfg = sc_config.normalize({
            "mode": {"engine": "兼容模式", "keywords": ["猫 翻车", "抽象"]},
            "sensitive": {"enforcement": "quarantine", "cult_news_ok": True},
        })
        keep = S._cfg
        try:
            S._cfg = cfg
            mo = S.mode_opts()
            if mo["keyword_on"] and mo["hybrid"]:
                print(f"{OK} 兼容模式解析：{mo['engine']}，词 {mo['keywords']}")
            else:
                print(f"{BAD} 模式解析不对：{mo}")
            hit = S.keyword_hits("今天猫又翻车了，太抽象", mo)
            miss = S.keyword_hits("只有猫，没有别的", mo)
            if len(hit) == 2 and not miss:
                print(f"{OK} 关键词组合匹配：{hit}；单词不全不命中")
            else:
                print(f"{BAD} 关键词匹配异常：hit={hit} miss={miss}")
            rule = S.cat_rule("关键词")
            if rule["enabled"] and rule["min_score"] == 0:
                print(f"{OK} 关键词虚拟分类可过门槛（enabled/min_score={rule['min_score']}）")
            else:
                print(f"{BAD} 关键词分类被门槛挡住了：{rule}")

            # 空词表时不能把关键词模式当成「全丢」
            empty = sc_config.normalize({"mode": {"engine": "关键词模式", "keywords": []}})
            S._cfg = empty
            if not S.mode_opts()["keyword_on"]:
                print(f"{OK} 词表为空时关键词模式自动失效（不会全丢）")
            else:
                print(f"{BAD} 空词表仍开启关键词模式 —— 所有消息都会被丢")
            S._cfg = cfg

            prompt = S.build_system_prompt("测试群")
            if "当乐子" not in prompt and "不发布内容" in prompt:
                print(f"{OK} 提示词已去掉「搬到别的群当乐子」的口径")
            else:
                print(f"{BAD} 提示词里仍有高风险表述（当乐子/缺发布声明）")
        finally:
            S._cfg = keep

        news = "据日本媒体报道，警方调查山上彻也事件，法院今日判决"
        scfg = {"sensitive": {"enforcement": "quarantine", "cult_news_ok": True,
                              "never_release_kinds": ["色情"]}}
        d_news = sc_safety.decide("邪教", "main", False, scfg,
                                  cult_news=sc_safety.looks_like_news(news))
        d_prop = sc_safety.decide("邪教", "main", False, scfg, cult_news=False)
        d_side = sc_safety.decide("邪教", "side", False, scfg)
        if d_news["status"] == "pending" and d_prop["status"] != "pending" and d_side["status"] == "pending":
            print(f"{OK} 邪教：新闻放行 / 主体隔离 / 提及放行（{d_prop['why']}）")
        else:
            print(f"{BAD} 邪教口径不对：news={d_news['status']} main={d_prop['status']} side={d_side['status']}")

        # 敏感词不接受配置覆盖，也不出现在面板样例里
        leaked = sc_lex.words("sensitive", {"lex": {"sensitive_words": ["测试词"],
                                                    "sensitive_no_builtin": True}})
        st = sc_lex.status({})
        if "测试词" not in leaked and st["sensitive"]["hidden"] and not st["sensitive"]["sample"]:
            print(f"{OK} 敏感词只读内置，面板不展示样例（{st['sensitive']['effective']} 个）")
        else:
            print(f"{BAD} 敏感词仍可被配置覆盖或展示：{leaked[:3]} / {st['sensitive']['sample'][:3]}")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 模式自检异常：{type(exc).__name__}: {exc}")


def check_category_turn() -> None:
    """分类之间不比分：类内比分、类间比等待、副标签只决定名义。"""
    print("\n== 分类轮转与名义归属 ==")
    try:
        import sc_config
        import shicurator as S
        keep = S._cfg
        try:
            t = sc_config.defaults()
            t["score_threshold"] = 5
            t["categories"].update({
                "搞笑": {"enabled": True, "weight": 1.0, "min_score": None},
                "见闻": {"enabled": True, "weight": 1.0, "min_score": 5},
                "日常": {"enabled": True, "weight": 0.0, "min_score": 7},
                "色情": {"enabled": False, "weight": 0.8, "min_score": 6},
            })
            S._cfg = t

            tags = S._clean_tags(["色情", "见闻", "不存在的分类", "搞笑"], "搞笑")
            if tags == ["见闻"]:
                print(f"{OK} 副标签只留真实存在、非敏感、不等于主分类的：{tags}")
            else:
                print(f"{BAD} 副标签清洗不对：{tags}")
            if S._clean_tags(["见闻", "离谱", "知识"], "搞笑") == ["见闻", "离谱"]:
                print(f"{OK} 副标签最多两个（再多就是凑名头，不是属性）")
            else:
                print(f"{BAD} 副标签没截到两个")

            # 主分类够格就保持主分类，够不着才换名义——这不是比分数，是找够得着的名义
            cases = [
                (("见闻", ["搞笑"], 8), "见闻", "主分类过线"),
                (("日常", ["见闻"], 6), "见闻", "主分类门槛 7 够不着，6 分改用见闻（门槛 5）"),
                (("日常", ["见闻"], 4), "日常", "副标签也不够格，保留主分类"),
            ]
            bad = []
            for args, want, label in cases:
                got = S.resolve_category(*args)
                if got != want:
                    bad.append(f"{label}: 期望 {want}，实际 {got}")
            if bad:
                print(f"{BAD} 名义归属不对：{bad}")
            else:
                print(f"{OK} 名义归属：主分类优先，够不着才换副标签，都不够格不改名义")
        finally:
            S._cfg = keep
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 分类轮转自检异常：{type(exc).__name__}: {exc}")


def check_peakvalley_days() -> None:
    """工作日/周末时段：前缀解析、命中、跨午夜归属、专日优先。"""
    print("\n== 峰谷：工作日 / 周末 ==")
    try:
        from datetime import datetime
        import sc_config
        import sc_pricing as P

        cases = [
            ("00:30-08:30 0.5 5.0", "all"),
            ("工作日 00:30-08:30 0.5 5.0", "weekday"),
            ("周末 00:30-10:00 0.45 4.5", "weekend"),
            ("每天 12:00-14:00", "all"),
        ]
        bad = []
        for line, want in cases:
            got = (sc_config.parse_window_line(line) or {}).get("days")
            if got != want:
                bad.append(f"{line!r} 期望 {want}，实际 {got}")
        if bad:
            print(f"{BAD} 时段前缀解析不对：{bad}")
        else:
            print(f"{OK} 前缀解析：不写 = 每天，工作日 / 周末 / 每天 都认")

        sat_9 = datetime(2026, 11, 28, 9, 0)   # 周六
        fri_9 = datetime(2026, 11, 27, 9, 0)   # 周五
        if (P.in_window(sat_9, "00:30", "10:00", "weekend")
                and not P.in_window(sat_9, "00:30", "10:00", "weekday")):
            print(f"{OK} 周末段只在周末命中（周六 09:00）")
        else:
            print(f"{BAD} 周末 / 工作日判定串了")
        if P.in_window(fri_9, "00:30", "10:00", "weekend"):
            print(f"{BAD} 周五被算成周末")
        else:
            print(f"{OK} 周五不会被周末段命中")

        # 跨午夜按「开始那天」归属：周六凌晨 1 点属于周五晚上开的窗口
        sat_1 = datetime(2026, 11, 28, 1, 0)
        if (P.in_window(sat_1, "22:00", "02:00", "weekday")
                and not P.in_window(sat_1, "22:00", "02:00", "weekend")):
            print(f"{OK} 跨午夜按开始那天归属（周六 01:00 算周五晚）")
        else:
            print(f"{BAD} 跨午夜的适用日归属错了")

        cfg = sc_config.normalize({"offpeak": {
            "enabled": True,
            "windows_text": ["00:30-08:30 0.5 5.0", "周末 00:30-10:00 0.45 4.5"]}})
        info = P.info(cfg, sat_9)
        if info["phase"] == "offpeak" and abs(float(info["segment_min_share"]) - 4.5) < 1e-6:
            print(f"{OK} 专日段优先于通用段（周六 09:00 → {info['label']}，门槛 {info['segment_min_share']}）")
        else:
            print(f"{BAD} 通用段抢了周末段：{info['label']}，门槛 {info['segment_min_share']}")

        if P._zhe(0.45) == "4.5" and P._zhe(0.5) == "5":
            print(f"{OK} 折扣显示保留一位小数（0.45 → 4.5 折，不是 4 折）")
        else:
            print(f"{BAD} 折扣显示四舍五入错了：0.45 → {P._zhe(0.45)}")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 峰谷自检异常：{type(exc).__name__}: {exc}")


def check_privacy() -> None:
    """隐私只有一个总开关，且迁移不会把已经遮住的放开。

    这组是为一个真出过的问题写的：面板上「投放行为 → 抹掉发言人信息」和
    「敏感内容与隐私 → 转发时匿名发送者」是两个字段，引擎只读前者。
    用户看着后者是「开」，实际按前者的 false 把昵称原样转发出去。
    """
    print("\n隐私总开关")
    try:
        import sc_config
        import shicurator as S

        # ① 字段只剩一套：顶层不能再有 anonymize
        paths = [f["path"] for _, f in sc_config.all_fields()]
        dup = [p for p in paths if p in ("anonymize", "privacy.strip_avatar",
                                         "privacy.log_mask_ids")]
        if dup:
            print(f"{BAD} 还留着死开关：{dup}")
        else:
            print(f"{OK} 隐私字段只剩 privacy.anonymize_sender / strip_qq_number / keep_raw_source_text")

        # ② 两个老开关都关 → 关；任一为开 → 开
        cases = [
            ({"anonymize": False, "privacy": {"anonymize_sender": False}}, False),
            ({"anonymize": True, "privacy": {"anonymize_sender": False}}, True),
            ({"anonymize": False, "privacy": {"anonymize_sender": True}}, True),
            ({"privacy": {"anonymize_sender": True}}, True),
            ({"privacy": {"anonymize_sender": False}}, False),
        ]
        bad = []
        for raw, want in cases:
            got = sc_config.normalize(dict(raw))["privacy"]["anonymize_sender"]
            if bool(got) != want:
                bad.append((raw, want, got))
        if bad:
            print(f"{BAD} 合并逻辑不对：{bad}")
        else:
            print(f"{OK} 老配置合并：任一为开就开，不把已遮住的放开")

        # ③ 真的会抹：昵称、发送者号、正文里的号码
        keep = S._cfg
        S._cfg = dict(keep)
        S._cfg["privacy"] = {"anonymize_sender": True, "strip_qq_number": True}
        got = S.anonymize("小明说加我QQ:123456789 或者群号 987654321", 0, "小明")
        # ④ 边界：5 位以下的裸数字不是号码（步数、年份、价格），不能被吃掉
        small = S.anonymize("我走了12345步，2026年再说", 0, "小明")
        # ⑤ 图内 OCR/资料卡：#1440 那种 QQ:号 + 昵称 + ID 要整段脱敏、并被扫出隐私
        card = "测试昵称 昵称：TestUser QQ:100004（ID:rkfake512) 已确认死亡 他的QQ空间 加好友"
        scr = S.scrub_pii(card, 0, "")
        scan = S.pii_scan(card)
        plain = S.pii_scan("已确认死亡 52岁 神椿市 初音未来")
        S._cfg = keep
        if "小明" in got or "123456789" in got or "987654321" in got:
            print(f"{BAD} 没抹干净：{got!r}")
        elif "12345" not in small or "2026" not in small:
            print(f"{BAD} 把日常数字也抹了（P7 回归）：{small!r}")
        elif (any(x in scr for x in ("TestUser", "100004", "rkfake512", "测试昵称"))
              or not scan["hit"] or plain["hit"]):
            print(f"{BAD} 图内个人信息脱敏/扫描不对：{scr!r} {scan} {plain}")
        else:
            print(f"{OK} 正文匿名：{got!r}；5 位以下不误伤：{small!r}")
            print(f"{OK} 图内资料卡扫描：{scan['why']}；脱敏后：{scr[:36]!r}…")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 隐私自检异常：{type(exc).__name__}: {exc}")


def check_retention() -> None:
    """保留期真的会删：候选、原始消息、没人引用的图片。

    以前 cleanup() 只删 raw_messages，而且 `status='scored'` 一律跳过，
    候选池等于只进不出、图一张不删。用户的原话是「史保留时间也需要加上，
    过期直接删除」——所以这里验的是「删了」，不是「配置里有个数字」。
    """
    print("\n保留期清理")
    try:
        import shutil
        import sqlite3
        import tempfile

        import shicurator as S

        tmp = tempfile.mkdtemp(prefix="sc_ret_")
        db = os.path.join(tmp, "t.db")
        img = os.path.join(tmp, "images")
        os.makedirs(img)
        keep = S._cfg
        S._cfg = dict(keep)
        S._cfg.update({"db_path": db, "image_dir": img,
                       "candidate_retention_days": 7, "retention_days": 30})
        S.init_db()

        def mk(name: str, ts: str, status: str) -> int:
            path = os.path.join(img, name)
            with open(path, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")
            with sqlite3.connect(db) as c:
                c.execute("INSERT INTO raw_messages (source_group,message_type,content_text,"
                          "image_path,image_paths,status,created_at) VALUES (900009,'image',?,?,?,?,?)",
                          (name, path, '["%s"]' % name.replace("\\", "\\\\"), status, ts))
                rid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
                c.execute("INSERT INTO candidate_pool (raw_message_id,category,score,source_group,"
                          "status,created_at) VALUES (?,?,?,?,?,?)",
                          (rid, "搞笑", 6, 900009, status, ts))
            return rid

        old_ts = "2026-09-01 10:00:00"
        new_ts = time.strftime("%Y-%m-%d %H:%M:%S")
        mk("old.png", old_ts, "staged")
        mk("new.png", new_ts, "staged")
        os.utime(os.path.join(img, "old.png"), (0, 0))   # 老图：文件时间也老
        orphan = os.path.join(img, "orphan.png")
        with open(orphan, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        os.utime(orphan, (0, 0))          # 一小时前的孤图才删，刚下下来的先放过

        r = S.cleanup()
        S._cfg = keep
        with sqlite3.connect(db) as c:
            left = [x[0] for x in c.execute(
                "SELECT r.content_text FROM candidate_pool p "
                "LEFT JOIN raw_messages r ON r.id = p.raw_message_id")]
        ok = (r["candidates"] == 1 and not os.path.exists(os.path.join(img, "old.png"))
              and os.path.exists(os.path.join(img, "new.png")) and not os.path.exists(orphan)
              and "new.png" in left)
        if ok:
            print(f"{OK} 旧候选连图一起删、新条目保留、孤图清掉（候选 -{r['candidates']} 图 -{r['files']}）")
        else:
            print(f"{BAD} 清理结果不对：{r} 剩={left}")
        shutil.rmtree(tmp, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 保留期自检异常：{type(exc).__name__}: {exc}")


def check_gate_regate() -> None:
    """门槛改了，池子里的结论要跟着改。

    这是「改了配置没反应」最典型的形态：分数在判分那一刻定死，门槛却是随时
    会改的配置。以前只有新消息走新门槛，老条目卡在 rejected_low 里永远出不来，
    把分类门槛从 6 降到 5，面板上一条都不动。这里验三件事：
      ① 门槛降到够线的位置，低分记录能捞回 pending；
      ② 分类关着的时候不捞（捞回来也发不出去）；
      ③ 分类删掉之后，那条候选不算待投、也不会被 pick 出去。
    """
    print("\n门槛重判")
    try:
        import shutil
        import sqlite3
        import tempfile

        import shicurator as S

        tmp = tempfile.mkdtemp(prefix="sc_reg_")
        db = os.path.join(tmp, "t.db")
        img = os.path.join(tmp, "images")
        os.makedirs(img)
        keep = S._cfg
        S._cfg = dict(keep)
        S._cfg.update({"db_path": db, "image_dir": img, "score_threshold": 5,
                       "categories": {"见闻": {"enabled": True, "weight": 1.0, "min_score": 5},
                                      "广告": {"enabled": False, "weight": 1.0, "min_score": 5},
                                      "孤儿": {"enabled": True, "weight": 1.0, "min_score": 5}}})
        S.init_db()

        def mk(cat: str, score: float, status: str = "rejected_low") -> int:
            with sqlite3.connect(db) as c:
                c.execute("INSERT INTO candidate_pool (category,score,share,route,status,created_at) "
                          "VALUES (?,?,?,?,?,?)",
                          (cat, score, score, "reject_low", status, "2026-11-28 10:00:00"))
                return c.execute("SELECT last_insert_rowid()").fetchone()[0]

        low = mk("见闻", 4.0)          # 差 1 分
        shut = mk("广告", 5.0)         # 分类关着
        # ① 门槛降到 4：见闻那条该复活
        S._cfg["score_threshold"] = 4
        S._cfg["categories"]["见闻"]["min_score"] = 4
        r = S.regate_pool()
        with sqlite3.connect(db) as c:
            st_low = c.execute("SELECT status FROM candidate_pool WHERE id=?", (low,)).fetchone()[0]
            st_shut = c.execute("SELECT status FROM candidate_pool WHERE id=?", (shut,)).fetchone()[0]
        ok1 = st_low == "pending" and st_shut == "rejected_low" and r["revived"] == 1

        # ② 删掉「见闻」分类：待投计数不再把它算进去，pick 也不会挑它
        del S._cfg["categories"]["见闻"]
        exists = S.cat_exists("见闻")
        disp = S.disposition_of("pending", 4.0, "见闻")
        ok2 = (not exists) and ("分类已删" in disp)

        # ③ 面板文案：staged 要跟着门槛走，别恒返回一句话看不出变化
        d_hi = S.disposition_of("staged", 6.0, "孤儿")
        d_lo = S.disposition_of("staged", 4.0, "孤儿")
        ok3 = d_hi != d_lo and "差" in d_lo

        # ④ 「降了总及格线却一条没捞回」要能说出是被谁压着：
        #    孤儿 min_score=6 > 及格线 3，一条 4 分记录够 3 却够不到 6 → 进 stuck，不复活
        S._cfg["score_threshold"] = 3
        S._cfg["categories"]["孤儿"]["min_score"] = 6
        low2 = mk("孤儿", 4.0)
        r2 = S.regate_pool()
        with sqlite3.connect(db) as c:
            st_low2 = c.execute("SELECT status FROM candidate_pool WHERE id=?", (low2,)).fetchone()[0]
        ok4 = (st_low2 == "rejected_low" and r2["revived"] == 0
               and r2["stuck"].get("孤儿") == 1 and r2["base"] == 3)

        S._cfg = keep
        shutil.rmtree(tmp, ignore_errors=True)
        if ok1 and ok2 and ok3 and ok4:
            print(f"{OK} 降门槛捞回 {r['revived']} 条、关着的分类不动、删掉分类后不算待投、"
                  f"staged 文案随门槛变（{d_hi} / {d_lo}）、"
                  f"被分类门槛压住的能报出来（孤儿 {r2['stuck'].get('孤儿')} 条）")
        else:
            print(f"{BAD} 重判不对：低分={st_low} 关闭={st_shut} 分类在={exists} "
                  f"文案={disp!r}/{d_hi!r}/{d_lo!r} 压住={st_low2}/{r2.get('stuck')}/"
                  f"base={r2.get('base')}")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 重判自检异常：{type(exc).__name__}: {exc}")


def check_config_wiring() -> None:
    """每个配置字段都得有人读。

    定义了却没人读的字段，是「改了没反应」的源头——面板上摆着一个输入框，
    填了、保存了、什么都不会发生。image_keep_days / llm_max_images /
    panel.max_log_lines / panel.keep_awake_minutes 都栽过这个坑。
    这里扫一遍源码：字段路径或它的末段名，必须在某个 py/js 里出现过。
    """
    print("\n配置接线")
    try:
        import glob
        import io
        import re

        src = ""
        for p in glob.glob(os.path.join(ROOT, "*.py")):
            if os.path.basename(p) in ("sc_config.py", "selfcheck.py"):
                continue
            src += io.open(p, encoding="utf-8").read()
        for p in glob.glob(os.path.join(ROOT, "web", "*.js")):
            src += io.open(p, encoding="utf-8").read()

        # lex.* 是拼出来的键名（f"{kind}_words"），offpeak.windows 由 windows_text 派生
        derived = ("lex.", "offpeak.windows")
        dead = []
        for _grp, f in sc_config.all_fields():
            path = f["path"]
            if any(path.startswith(d) for d in derived):
                continue
            leaf = path.split(".")[-1]
            if re.search(r'["\']%s["\']' % re.escape(path), src) \
                    or re.search(r'["\']%s["\']' % re.escape(leaf), src):
                continue
            dead.append(path)
        if dead:
            print(f"{BAD} 这些字段定义了但没人读（改了不会生效）：{'、'.join(dead)}")
        else:
            n = sum(1 for _ in sc_config.all_fields())
            print(f"{OK} {n} 个字段全部有读取方（含面板前端）")
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 接线自检异常：{type(exc).__name__}: {exc}")


def main() -> None:
    print("ShiCurator 自检")
    print(f"目录：{ROOT}")
    print(f"Python：{sys.version.split()[0]}  ({sys.executable})")
    if not check_imports():
        print("\n依赖不全，先跑「安装依赖.bat」，再回来自检。")
        return
    check_config()
    check_config_roundtrip()
    check_ocr()
    check_local_model()
    check_share_logic()
    check_roles_and_safety()
    check_keyword_switches()
    check_sensitive_matrix()
    check_text_only()
    check_aggregate()
    check_shareability()
    check_screenshot()
    check_modes()
    check_category_turn()
    check_peakvalley_days()
    check_privacy()
    check_retention()
    check_gate_regate()
    check_config_wiring()
    if "--live" in sys.argv:
        check_live_panel()
    print("\n自检结束。启动：双击「启动搬屎.bat」，面板会自动打开。")


if __name__ == "__main__":
    main()
