# -*- coding: utf-8 -*-
"""2026-12-27 第 3 轮（待办 2：ngl 降档 / 首字慢）回归测试。

实测结论（RTX 5060 8G + Gemma-4-E4B-Uncensored-HauhauCS-Aggressive，见 logs/_ngl_probe/）：
- 全层上 GPU（-ngl 99，-fit off -fa on）：正常载入，ctx 16384 才占 ~5.0G，首字 ~0.1–0.4s；
- 部分层上 GPU（-ngl 20）：必崩 GGML_ASSERT(n_inputs < GGML_SCHED_MAX_SPLIT_INPUTS)。
旧代码把 KV 按「全部层 × 全上下文 × 缺省 32 头 × 128 维」算，对 Gemma4 高估十几倍 →
plan() 总判「全层放不下」→ 给部分层 ngl → 崩 → 断言后又 0.6× 连环降档（99→59→35→21→12）

测试点：
1. _kv_bytes 按真实元数据算（SWA 层只算 min(ctx, swa)、共享 KV 层不重复算、GQA 头数生效）。
2. plan() 在 6G+ 空闲时给「全层上 GPU」，不再给部分层；显存真不够才退部分层。
3. Server.start：部分层 sched_assert → 下一次重试用全层 ngl=99（ctx 不变），不再往下降。
4. Server.start：全层 OOM（非断言）→ 先砍 ctx 保全层（ctx > 4096 时）。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import sc_models  # noqa: E402

n_ok = n_fail = 0


def chk(cond, msg):
    global n_ok, n_fail
    if cond:
        n_ok += 1
        print(f"  [ OK ] {msg}")
    else:
        n_fail += 1
        print(f"  [FAIL] {msg}")


# Gemma-4-E4B 的真实元数据（从 GGUF 读出来）
GEMMA4 = {
    "n_layer": 42, "n_head": 8, "n_head_kv": 2, "emb_dim": 2560,
    "key_len": 512, "val_len": 512, "swa": 512,
    "key_len_swa": 256, "val_len_swa": 256, "shared_kv": 18,
    "swa_pattern": [True] * 5 + [False] + ([True] * 5 + [False]) * 6,
    "ctx_train": 131072,
}
LLAMA8B = {"n_layer": 32, "n_head": 32, "n_head_kv": 8, "emb_dim": 4096, "ctx_train": 8192}


class _FakeServer(sc_models.Server):
    def __init__(self, cfg, results):
        super().__init__(cfg)
        self.results = list(results)
        self.calls = []

    def _launch(self, server, model, ctx, ngl, port, lm):
        self.calls.append({"ctx": ctx, "ngl": ngl})
        return self.results.pop(0) if self.results else {"ok": False, "error": "no more"}

    def _watch(self, *a, **k):
        return None


def run_start(model, results, free=8.0, **lm_extra):
    cfg = {"local_model": dict({"port": 19999, "ctx_max": 32768, "ngl": 0,
                                "oom_retry": 3, "min_free_vram_gb": 0.0,
                                "models_root": ""}, **lm_extra)}
    s = _FakeServer(cfg, results)
    old_find = sc_models.find_server
    try:
        sc_models.find_server = lambda: "fake-llama-server"
        r = s.start(model, free)
    finally:
        sc_models.find_server = old_find
    return r, s.calls


print("[1] _kv_bytes 按真实元数据算")
kv4 = sc_models._kv_bytes(GEMMA4, 4096)
kv16 = sc_models._kv_bytes(GEMMA4, 16384)
chk(kv4 < 200 * 1024 * 1024,
    f"Gemma4 ctx4096 KV 估算 {kv4 / 1024 ** 2:.0f}MB（旧公式 2.6G）")
chk(kv16 > kv4, "ctx 越大 KV 越多")
chk(kv16 < 1024 * 1024 * 1024,
    f"Gemma4 ctx16384 KV 估算 {kv16 / 1024 ** 2:.0f}MB，仍 <1G（实测总占用 ~5.0G）")
# GQA：n_head_kv 减半 → KV 减半
g1 = dict(LLAMA8B)
g2 = dict(LLAMA8B, n_head_kv=4)
chk(abs(sc_models._kv_bytes(g2, 8192) * 2 - sc_models._kv_bytes(g1, 8192)) < 1024,
    "n_head_kv 8→4 时 KV 正好减半")
chk(abs(sc_models._kv_bytes(LLAMA8B, 8192) / 1024 ** 2 - 1024) < 2,
    f"llama 8B(GQA 8 头) ctx8192 KV ≈ 1G（实际 {sc_models._kv_bytes(LLAMA8B, 8192) / 1024 ** 2:.0f}MB）")
# 没有元数据的兜底：不崩、仍给正数
kv_old = sc_models._kv_bytes({"n_layer": 32}, 4096)
chk(kv_old > 0, "缺元数据时仍能兜底估算")
# SWA 层超过 swa 窗口后不再涨
kv_swa_8 = sc_models._kv_bytes({"n_layer": 4, "n_head_kv": 2, "emb_dim": 512, "n_head": 4,
                                "key_len": 256, "swa": 512}, 8192)
kv_swa_16 = sc_models._kv_bytes({"n_layer": 4, "n_head_kv": 2, "emb_dim": 512, "n_head": 4,
                                 "key_len": 256, "swa": 512}, 16384)
chk(kv_swa_8 == kv_swa_16, "纯 SWA 模型 ctx 超过 swa 窗口后 KV 不再增长")

print("[2] plan() 优先全层上 GPU")
p = sc_models.plan(GEMMA4, 4.97, 6.2, 16384)
chk(p["full_offload"] is True and p["ngl"] == 99, f"空闲 6.2G → 全层上 GPU（{p}）")
chk(p["ctx"] >= 8192, f"ctx 不被无谓砍到 4096（{p['ctx']}）")
p2 = sc_models.plan(GEMMA4, 4.97, 6.0, 16384)
chk(p2["full_offload"] is True and p2["ngl"] == 99, f"空闲 6.0G（余量更紧）仍是全层（{p2}）")
p3 = sc_models.plan(GEMMA4, 4.97, 4.8, 16384)
chk(p3["full_offload"] is False and p3["ngl"] < 42,
    f"空闲 4.8G 真放不下全层 → 才退部分层（{p3}）")
chk(p3["ctx"] == 4096, f"部分层时 ctx 保底 4096（{p3['ctx']}）")
p4 = sc_models.plan(LLAMA8B, 4.9, 8.0, 8192)
chk(p4["full_offload"] is True, f"普通 llama 8B 8G 卡 ctx_max 8192 → 全层（{p4}）")

print("[3] sched_assert 时先试全层，不连环降档")
r, calls = run_start(dict(GEMMA4, name="g", size_gb=4.97, port=19999),
                     [{"ok": False, "error": "GGML_ASSERT(n_inputs < ...)", "sched_assert": True},
                      {"ok": True, "port": 19999, "ctx": 8192, "ngl": 99}],
                     free=4.8)
chk(r.get("ok") is True, f"第二次尝试成功（{r.get('ok')}）")
chk(len(calls) == 2, f"共 2 次启动（实际 {len(calls)}）")
chk(calls[0]["ngl"] < 42, f"第一次是部分层（ngl={calls[0]['ngl']}）")
chk(calls[1]["ngl"] == 99, f"第二次改为全层 ngl=99（实际 {calls[1]['ngl']}）")
chk(calls[1]["ctx"] == calls[0]["ctx"], f"ctx 不因断言被砍（{calls[0]['ctx']} → {calls[1]['ctx']}）")
chk(len(r.get("retries") or []) == 1, f"retries 记录 1 条（{r.get('retries')}）")
chk(sc_models._kv_bytes(GEMMA4, 4096) > 0, "sanity")

print("[4] 全层 OOM 先砍 ctx 保全层")
r2, calls2 = run_start(dict(LLAMA8B, name="l", size_gb=4.9, port=19999),
                       [{"ok": False, "error": "CUDA error: out of memory"},
                        {"ok": True, "port": 19999, "ctx": 4096, "ngl": 99}],
                       free=8.0, ctx_max=16384)
chk(r2.get("ok") is True, "第二次成功")
chk(calls2[0]["ngl"] == 99, f"第一次全层（ngl={calls2[0]['ngl']}）")
chk(calls2[1]["ngl"] == 99, f"OOM 后仍保全层（ngl={calls2[1]['ngl']}）")
chk(calls2[1]["ctx"] < calls2[0]["ctx"], f"改成砍 ctx（{calls2[0]['ctx']} → {calls2[1]['ctx']}）")

print(f"\n全部通过（{n_ok} 项）" if n_fail == 0 else f"\n有失败：{n_fail} 项")
sys.exit(1 if n_fail else 0)
