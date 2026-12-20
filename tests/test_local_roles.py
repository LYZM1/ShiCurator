# -*- coding: utf-8 -*-
"""2026-12-20：llama-server 后端不报「已载入」列表时视觉角色仍可用 + 首次自动探测。

真实环境：用户用自建脚本起 llama-server（OpenAI 兼容 /v1，1234 端口），
没有 LM Studio 的 /api/v0/models 也没有 Ollama 的 /api/ps，loaded_models() 返回 []。
旧逻辑 _vl_ready 把空列表当「没载入」，导致安全预筛 / 图文兜底全被跳过。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sc_local as L


def main():
    vm = "Qwen2.5-VL-3B-Instruct-Q4_K_M.gguf"
    cfg = {"local_model": {"vl_manual": True}}

    # 1) llama-server：loaded=[]，/v1/models 里有该模型 → 可用
    st = {"ok": True, "loaded": [], "models": [vm]}
    ok, why = L._vl_ready(vm, st, cfg)
    assert ok and why == "", (ok, why)

    # 2) LM Studio/Ollama：loaded 非空且不含该模型 → 跳过（仍不自动拉起）
    st2 = {"ok": True, "loaded": ["other-model.gguf"], "models": [vm, "other-model.gguf"]}
    ok, why = L._vl_ready(vm, st2, cfg)
    assert not ok and "未载入显存" in why, (ok, why)

    # 3) llama-server 只提供别的模型 → 跳过
    st3 = {"ok": True, "loaded": [], "models": ["other-model.gguf"]}
    ok, why = L._vl_ready(vm, st3, cfg)
    assert not ok and "服务端只提供" in why, (ok, why)

    # 4) 关掉「只用手动载入」→ 直接放行
    ok, why = L._vl_ready(vm, st2, {"local_model": {"vl_manual": False}})
    assert ok, (ok, why)

    # 5) 服务端连模型列表都没给（老 llama.cpp）→ 按可用处理
    ok, why = L._vl_ready(vm, {"ok": True, "loaded": [], "models": []}, cfg)
    assert ok, (ok, why)

    # 6) 新进程首次调用 status_cached(auto=True)：空状态要主动探一次
    saved = dict(L._STATUS)
    old_detect = L.detect
    calls = []
    try:
        L._STATUS.clear()
        L.detect = lambda c=None, force=False, **kw: (calls.append(force) or
                                                     {"ok": True, "models": [vm], "roles": {}})
        got = L.status_cached(auto=True, cfg=cfg)
        assert got.get("ok") and calls == [True], (got, calls)
    finally:
        L.detect = old_detect
        L._STATUS.clear(); L._STATUS.update(saved)

    print("  ok llama-server 空 loaded 时视觉角色可用 + 首次自动探测")
    print("全部通过")


if __name__ == "__main__":
    main()
