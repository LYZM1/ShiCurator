# -*- coding: utf-8 -*-
"""2026-12-26 第十轮：
  1. 「审核群只发原内容（不发审核通知消息）」并入「审核群通知默认模式」下拉（第四项 content），不再做复选框；
  2. 嵌套记录转审卡片依据精简：原消息ID；嵌套内容 N 条；第一层概括：…；当前协议端不支持查看嵌套详细内容
     （去掉替代做法长串说明，避免疑似群刷屏）。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sc_config
import shicurator as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS = []


def chk(ok, msg):
    print(("  [ OK ] " if ok else "  [FAIL] ") + msg)
    if not ok:
        FAILS.append(msg)


def _read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


XML_SAMPLE = (
    "<?xml version='1.0' encoding='UTF-8' standalone=\"yes\"?> "
    '<msg serviceID="35" templateID="1" action="viewMultiMsg" brief="[聊天记录]" '
    'm_fileName="1ff1c39e-4579-4e17-bcb6-689d4f8c5ebd" m_resid="" tSum="8" flag="3">'
    '<item layout="1"> '
    '<title color="#000000" size="34">群聊的聊天记录</title>'
    '<title color="#777777" size="26">群友: [图片]</title>'
    '<hr></hr> <summary color="#808080">查看8条转发消息</summary></item> '
    '<source name="群聊的聊天记录"></source></msg>'
)


def main():
    print("=== 1. 配置：只发原内容并入默认模式下拉 ===")
    _fields = {f["path"]: f for _, f in sc_config.all_fields()}
    dm = _fields.get("review.default_mode") or {}
    chk(dm.get("options") == ["full", "ping", "silent", "content"],
        "review.default_mode 选项为 full/ping/silent/content（新增第四项 content）")
    chk("只发原内容" in (dm.get("labels") or {}).get("content", "")
        and "不发审核通知消息" in (dm.get("labels") or {}).get("content", ""),
        "第四项文案：📄 只发原内容（不发审核通知消息）")
    chk("只发原内容" in str(dm.get("hint") or "") and "引用" in str(dm.get("hint") or ""),
        "默认模式 hint 说明只发原内容的引用两步流程")
    gc = _fields.get("review.group_content_only") or {}
    chk(gc.get("hidden") is True and "兼容旧配置" in str(gc.get("hint") or ""),
        "旧字段 group_content_only 保留为 hidden 兼容项")
    appjs = _read("web/app.js")
    chk("reviewContentOnlyCtl" not in appjs and "_syncContentOnlyChk" not in appjs,
        "前端已删除复选框控件（不再单列）")
    chk('["content", "📄 只发原内容（不发审核通知消息）"]' in appjs,
        "前端默认模式下拉含第四项 content")
    chk("const defBlock" not in appjs and "reviewContentOnlyCtl" not in appjs,
        "前端不再有独立默认模式块包装（下拉本身就是配置项）")

    print("=== 2. 后端模式解析 ===")
    old = S._cfg
    try:
        cfg = sc_config.normalize(sc_config.defaults())
        S._cfg = cfg
        chk(S._review_content_only_on() is False, "默认 full → 照常发审核通知消息")
        cfg["review"]["default_mode"] = "content"
        chk(S._review_content_only_on() is True, "default_mode=content → 审核群只发原内容")
        chk(S._review_mode("敏感", "色情") == "full"
            and S._review_mode("视频") == "full",
            "default_mode=content 走完整审核链路（_review_mode 归 full）")
        cfg["review"]["modes"] = {"policy": "silent"}
        chk(S._review_mode("目标群策略") == "silent",
            "类型单独设 silent 仍优先于默认 content")
        cfg["review"]["default_mode"] = "full"
        cfg["review"]["group_content_only"] = True
        chk(S._review_content_only_on() is True,
            "旧配置 group_content_only: true 继续兼容生效")
        cfg["review"]["group_content_only"] = False
        cfg["review"]["default_mode"] = "full"
        chk(S._review_mode("敏感", "色情") == "full" and not S._review_content_only_on(),
            "旧行为：full 且兼容字段关 → 发完整审核通知消息")
    finally:
        S._cfg = old

    print("=== 3. 第一层概括 _layer1_digest ===")
    nodes = [
        {"type": "node", "data": {"name": "群友1", "uin": "1",
                                  "content": [{"type": "text", "data": {"text": "今晚吃啥"}}]}},
        {"type": "node", "data": {"name": "群友2", "uin": "2",
                                  "content": [{"type": "text", "data": {"text": "火锅走起"}},
                                              {"type": "image", "data": {}}]}},
        {"type": "node", "data": {"name": "群友1", "uin": "1",
                                  "content": [{"type": "image", "data": {}}]}},
    ]
    dg = S._layer1_digest(nodes)
    chk(dg.startswith("共 3 条（2 人 · 2 张图）") and "今晚吃啥" in dg and "火锅走起" in dg,
        "从第一层节点概括：条数/人数/图数 + 代表性发言")
    fb = S._layer1_digest([], "〔聊天记录·未展开〕群聊的聊天记录（共 8 条）〔协议端只给了 XML 预览卡〕\n"
                              "  群友：预览行\n群友A：第一句\n群友B：[图片]×2")
    chk(fb.startswith("共 2 条（2 人 · 2 张图）") and "第一句" in fb and "×2" not in fb,
        "无节点时退回 forward_text 第一层行（跳过缩进预览/占位行，[图片]×2 计入图数）")
    chk(S._layer1_digest([], "") == "", "完全没有第一层内容时返回空串")

    print("=== 4. 嵌套记录转审卡片依据（精简 + 第一层概括） ===")
    old_ob = S.OB

    class FakeOB:
        def call(self, act, data, timeout=30):
            if act == "get_forward_msg" and str((data or {}).get("id")) == "outer123":
                return {"messages": [
                    {"sender": {"nickname": "PHOEBE_SAMA", "user_id": 111},
                     "message": [{"type": "text", "data": {"text": "这波操作看不懂"}}]},
                    {"sender": {"nickname": "路人", "user_id": 222},
                     "message": [{"type": "text", "data": {"text": "笑死我了"}},
                                 {"type": "image", "data": {"summary": "[图片]", "url": "http://x/1.jpg"}}]},
                    {"sender": {"nickname": "PHOEBE_SAMA", "user_id": 111},
                     "message": [{"type": "xml", "data": {"data": XML_SAMPLE, "resid": "35"}}]},
                ]}
            raise RuntimeError("download forward message payload is empty")

    S.OB = FakeOB()
    try:
        stats = {"messages": 0, "images": 0, "depth": 0, "forwards": 0}
        txt, imgs, vids, fwd_nodes = S.compress_forward(
            {"type": "forward", "data": {"id": "outer123"}}, stats=stats)
        chk(stats.get("xml_forwards") == 1
            and (stats.get("xml_items") or [{}])[0].get("count") == 8,
            "compress_forward 记录嵌套条数 xml_items（8 条）")
        ev = S._nested_evidence("-372283853", stats, txt, fwd_nodes, stats.get("xml_forwards") or 0)
        chk(ev.startswith("原消息ID：-372283853；嵌套内容：8 条；第一层概括："),
            "依据开头：原消息ID；嵌套内容 8 条；第一层概括")
        chk("这波操作看不懂" in ev and "笑死我了" in ev,
            "第一层概括带入代表性发言（辅助判断要不要去源群转发）")
        chk(ev.endswith("当前协议端不支持查看嵌套详细内容"),
            "结尾一句：当前协议端不支持查看嵌套详细内容")
        chk("替代做法" not in ev and "nested_xml_action=preview" not in ev
            and "逐条转发" not in ev and "XML 预览卡" not in ev and "转发 id" not in ev,
            "已删除替代做法/配置项等长串说明（不刷屏）")
        card = S._review_text(
            category="嵌套记录", score=None, group_name="旺仔码头", group=526592136,
            nickname="PHOEBE_SAMA", title="🧩 合并记录里有无法展开的嵌套聊天记录",
            sent_at="2026-12-26 02:27:04", layer="规则引擎（合并记录解析）",
            rule="嵌套聊天记录无法展开 → 转人工", evidence=ev,
            disp="已跳过自动搬运（未发任何群）· 请前往源群手动转发完整卡片")
        basis_line = next((ln for ln in card.splitlines() if ln.startswith("依据：")), "")
        chk("第一层概括" in basis_line and "嵌套内容：8 条" in basis_line
            and len(basis_line) <= 150,
            f"卡片依据行完整且精简（{len(basis_line)} 字符，<=150）")
        chk("替代做法" not in card and "逐条转发" not in card,
            "整张卡片不再出现替代做法长文")
    finally:
        S.OB = old_ob

    src = _read("shicurator.py")
    chk("替代做法" not in src, "源码里已无「替代做法」文案")

    print()
    if FAILS:
        print("FAILS:", len(FAILS))
        for x in FAILS:
            print(" -", x)
        sys.exit(1)
    print("test_20261226_round10 ALL OK")


if __name__ == "__main__":
    main()
