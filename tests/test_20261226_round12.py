# -*- coding: utf-8 -*-
"""2026-12-26 第十四轮：
  1. 敏感词拦截/隔离记录（原文未保存）显示「命中词已打码」的原文片段：
     - _mask_hits_text 保留首字、其余打码（微信→微*，违禁品→违**，单字→*）；
     - _record_blocked 在原文不落库时把打码片段存进 candidate.extra.mask_text，
       审核消息里也带「原文（命中词已打码）：…」一行；
     - quarantine_list 在该位置返回打码片段并标 masked_text=True；原文已存时仍用原文；
  2. 回归确认上一轮（0bf6e7a）没有动敏感词「本地VLM复核」：
     - sc_local.RULE_REVIEW_PROMPT / rule_review 仍含语境复核口径；
     - _rule_vlm_review：判误判可能 → downgrade 降级隔离；确认/无法判断 → 维持规则。
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sc_config
import sc_local
import shicurator as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def chk(ok, msg):
    print(("  [ OK ] " if ok else "  [FAIL] ") + msg)
    if not ok:
        FAILS.append(msg)


def main():
    print("=== 1. 命中词打码 ===")
    m = S._mask_hits_text("出二手，加我微信买违禁品，价格便宜", ["微信", "违禁品"])
    chk("微*" in m and "违**" in m, "命中的多字词保留首字、其余打码（微信→微*、违禁品→违**）")
    chk("出二手，加我" in m and "价格便宜" in m, "未命中的上下文原样保留，便于判断语境")
    chk(S._mask_hits_text("加VX聊", ["vx"]) == "加V*聊", "英文命中词不区分大小写（VX→V*）")
    chk(S._mask_hits_text("有毒", ["毒"]) == "有*", "单字命中词打成 *")
    chk(S._mask_hits_text("普通聊天", ["微信"]) == "普通聊天", "没有命中词时不改原文")
    long_txt = "前面铺垫" * 120 + "最后加我微信" + "后面补充" * 60
    snip = S._mask_snippet(long_txt, ["微信"], limit=120)
    chk("微*" in snip and len(snip) <= 130 and "…" in snip,
        "长文围绕第一处命中截窗口（保留命中词打码片段）")

    tmp = tempfile.mkdtemp(prefix="sc_r12_")
    old = S._cfg
    old_nr = S.notify_review
    try:
        cfg = sc_config.normalize(sc_config.defaults())
        cfg.update({"db_path": os.path.join(tmp, "t.db"), "image_dir": os.path.join(tmp, "img"),
                    "log_file": os.path.join(tmp, "t.log"), "image_send_delay_ms": 0})
        cfg["review_group"] = 888
        cfg["sensitive"]["rule_vlm_review"] = True
        cfg["privacy"]["keep_raw_source_text"] = False
        os.makedirs(cfg["image_dir"], exist_ok=True)
        S._cfg = cfg
        S.init_db()

        print("=== 2. 拦截记录：原文不落库，但留命中词打码片段 ===")
        cap = {}
        S.notify_review = lambda text, images=None, **kw: (cap.update({"text": text, "kw": kw}) or True)
        raw = "出二手，加我微信买违禁品，价格便宜"
        cid = S._record_blocked(123, "测试群", 10001, "群友A", raw, ["违禁品"],
                                codes=["contraband"], code_words=["违禁品", "微信"],
                                status="blocked")
        with S.db() as conn:
            rr = conn.execute("SELECT content_text FROM raw_messages WHERE id="
                              "(SELECT raw_message_id FROM candidate_pool WHERE id=?)", (cid,)).fetchone()
            prow = conn.execute("SELECT extra FROM candidate_pool WHERE id=?", (cid,)).fetchone()
        ex = json.loads(prow["extra"] or "{}")
        chk(str(rr["content_text"]).startswith("（原文未保存"), "原文仍未落库（raw_messages 仍是占位）")
        chk("微*" in str(ex.get("mask_text") or "") and "违**" in str(ex.get("mask_text") or ""),
            "candidate.extra.mask_text 存了命中词打码片段（微*、违**）")
        chk("微信" not in str(ex.get("mask_text") or "") and "违禁品" not in str(ex.get("mask_text") or ""),
            "mask_text 里不出现未打码的命中词")
        chk("原文（命中词已打码）：" in str(cap.get("text") or "")
            and "微*" in str(cap.get("text") or ""),
            "审核消息带「原文（命中词已打码）：…」一行（管理员不回源群也能判断）")

        st = S.panel_action("quarantine_list", {})
        item = next((x for x in (st.get("items") or []) if x.get("id") == cid), {})
        chk(item.get("masked_text") is True and "微*" in str(item.get("text") or ""),
            "隔离区接口：占位原文被替换为打码片段，并标 masked_text=True")
        chk("原文未保存" not in str(item.get("text") or ""),
            "隔离区卡片不再只显示「（原文未保存 · 命中敏感词）」")
        js = open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8").read()
        chk("it.masked_text" in js and "原文·命中词已打码" in js and "原文按处置要求未保存，仅留打码片段" in js,
            "前端渲染：标「原文·命中词已打码」并说明原文仅存打码片段")

        print("=== 3. 原文允许保存时仍显示原文 ===")
        cfg["privacy"]["keep_raw_source_text"] = True
        cid2 = S._record_blocked(123, "测试群", 10001, "群友B", "加我微信买违禁品", ["违禁品"],
                                 codes=["contraband"], code_words=["违禁品", "微信"],
                                 status="blocked")
        st2 = S.panel_action("quarantine_list", {})
        it2 = next((x for x in (st2.get("items") or []) if x.get("id") == cid2), {})
        chk(it2.get("masked_text") is False and "买违禁品" in str(it2.get("text") or ""),
            "原文允许保存时仍显示原文，不标 masked_text")

        print("=== 4. 敏感词「本地VLM复核」路径未被改坏 ===")
        pr = sc_local.RULE_REVIEW_PROMPT
        chk("误判可能" in pr and "确认" in pr and "无法判断" in pr
            and "玩梗" in pr and "新闻科普" in pr,
            "RULE_REVIEW_PROMPT 语境复核口径完整（确认/误判可能/无法判断）")
        old_rr = sc_local.rule_review
        try:
            for v, want in (("误判可能", True), ("确认", False), ("无法判断", False)):
                sc_local.rule_review = lambda blob, _c, codes=None, _v=v: {
                    "ok": True, "verdict": _v, "context": "玩梗" if _v == "误判可能" else "真实违规",
                    "why": "测试", "via": "local"}
                r = S._rule_vlm_review("加我微信", [{"code": "广告词"}], "测试群", "正文规则")
                chk(r.get("applied") is True and (r.get("downgrade") is True) == want,
                    f"本地VLM复核判「{v}」→ {'降级隔离待人工' if want else '维持规则处置'}")
        finally:
            sc_local.rule_review = old_rr
        chk("sensitive.rule_vlm_review" in open(os.path.join(ROOT, "sc_config.py"), encoding="utf-8").read(),
            "sensitive.rule_vlm_review 总开关仍在配置里")

        print("=== 5. 安全段缺失时不再当「四项无命中=误判可能」放行 ===")
        chk(sc_local._safety_from_data({}, ["性暗示", "人体特写"]).get("ok") is False,
            "空安全段 → ok=False（不会默认判误判可能）")
        _t = tempfile.NamedTemporaryFile(delete=False, suffix=".png")
        _t.write(b"x")
        _t.close()
        _old_sm, _old_img, _old_vl = sc_local._safety_model, sc_local._img_b64, sc_local._vl_post
        try:
            sc_local._safety_model = lambda cfg=None: ("m-vl", {}, "")
            sc_local._img_b64 = lambda p, s: "b64"
            sc_local._vl_post = lambda *a, **k: json.dumps(
                {"judge": {"category": "见闻", "score": 5, "why": "普通",
                           "worth": False, "conf": 0.5}}, ensure_ascii=False)
            jr = sc_local.joint_review(_t.name, text="x", cfg={
                "local_model": {"enabled": True, "decide": "auto",
                                "safety_scope": ["性暗示", "人体特写"]}},
                rules={}, cats=["见闻"], prompt_mode="lite")
            chk(jr.get("ok") is True and jr["safety"].get("ok") is False
                and not jr["safety"].get("verdict"),
                "联合双段只回分类、缺安全段 → safety.ok=False（调用方退回落单安全复核）")
        finally:
            sc_local._safety_model, sc_local._img_b64, sc_local._vl_post = _old_sm, _old_img, _old_vl
            try:
                os.remove(_t.name)
            except OSError:
                pass
        _src = open(os.path.join(ROOT, "shicurator.py"), encoding="utf-8").read()
        chk('if _jm.get("ok") and _s_jm.get("ok"):' in _src and "退回单张安全复核" in _src,
            "7.5 预筛：联合双段缺安全段时退回单张 safety_review（不误放行）")
    finally:
        S._cfg = old
        S.notify_review = old_nr

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}:")
        for f in FAILS:
            print("  -", f)
        sys.exit(1)
    print("ALL OK")


if __name__ == "__main__":
    main()
