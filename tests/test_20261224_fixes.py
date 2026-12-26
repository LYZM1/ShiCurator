# -*- coding: utf-8 -*-
"""回归：2026-12-24 用户反馈四项（改名 / 候选联合搜索 / 审核通知模式卡片移位 / 内置提示词精简）。

覆盖：
  [1] 候选队列关键词联合搜索：发送者昵称 / 脱敏 QQ / 消息号 / 来源群号进入命中字段，
      「昵称 + 内容」空格分组 AND 真能命中（此前昵称不在字段里，整组条件永不成立）
  [2] 审核通知模式卡片：挂在「敏感内容与隐私」→「执法档位」组末尾
      （sensitive.staging_group_max_members 之后），不再出现在「图片本地预处理」
  [3] 「云端 AI 提示词」改名「AI 提示词」（本地 VLM 与云端共用口径）：
      前端卡片、保存文案、README、使用说明、配置模板不再出现「云端 AI 提示词 / 云端补充提示词 /
      云端提示词」旧叫法
  [4] 内置提示词精简：不曲解语义（关键口径逐条仍在），字数压回预算内
"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import sc_config
import shicurator as S

_fail = []


def chk(cond, msg):
    if cond:
        print("  ok " + msg)
    else:
        print("  FAIL " + msg)
        _fail.append(msg)


def read(rel):
    with open(os.path.join(ROOT, rel), "r", encoding="utf-8") as f:
        return f.read()


# ============================================================
# [1] 候选队列联合搜索
# ============================================================
print("\n[1] 候选队列关键词联合搜索：昵称 / QQ / 消息号 / 来源群 都可命中")
src = read("shicurator.py")
for col in ("r.sender_name", "r.sender_uin", "r.source_msg_id", "r.source_group"):
    chk(col in src, f"candidates_page LIKE 字段包含 {col}")

_tmp = tempfile.mkdtemp(prefix="sc1224_")
_old_cfg = S._cfg
try:
    cfg = sc_config.defaults()
    cfg.update({
        "db_path": os.path.join(_tmp, "d.db"),
        "image_dir": os.path.join(_tmp, "img"),
        "log_file": os.path.join(_tmp, "d.log"),
    })
    os.makedirs(cfg["image_dir"], exist_ok=True)
    S._cfg = cfg
    S.init_db()
    with S.db() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(raw_messages)")}
        chk({"sender_name", "sender_uin", "source_msg_id", "source_group", "content_text"} <= cols,
            "raw_messages 具备发送者/消息号/来源群字段")
        conn.execute(
            "INSERT INTO raw_messages (id, source_group, content_text, sender_uin, sender_name,"
            " source_msg_id, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (1, 100004, "今天食堂的番茄炒蛋端上来只有番茄没有蛋", 20001, "一只大肥鱼", 771234,
             "done", "2026-12-24 00:01:00"))
        conn.execute(
            "INSERT INTO raw_messages (id, source_group, content_text, sender_uin, sender_name,"
            " source_msg_id, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (2, 100005, "番茄炒蛋到底应该先炒蛋还是先炒番茄", 20002, "路人甲", 882345,
             "done", "2026-12-24 00:02:00"))
        conn.execute(
            "INSERT INTO candidate_pool (id, raw_message_id, category, score, reason, source_group,"
            " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (11, 1, "日常", 6, "食堂翻车", 100004, "pending", "2026-12-24 00:01:00"))
        conn.execute(
            "INSERT INTO candidate_pool (id, raw_message_id, category, score, reason, source_group,"
            " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (12, 2, "日常", 6, "厨房讨论", 100005, "pending", "2026-12-24 00:02:00"))

    r1 = S.candidates_page(0, 20, "大肥鱼 番茄")
    chk(r1["total"] == 1 and [x["id"] for x in r1["items"]] == [11],
        "「昵称 + 内容」联合搜索命中对应候选（修复前 total=0）")
    chk(r1["items"] and r1["items"][0].get("sender_name") == "一只大肥鱼",
        "命中的候选卡仍带发送者昵称")
    r2 = S.candidates_page(0, 20, "20001 番茄炒蛋")
    chk(r2["total"] == 1 and r2["items"][0]["id"] == 11, "「脱敏 QQ + 内容」联合命中")
    r3 = S.candidates_page(0, 20, "771234 番茄")
    chk(r3["total"] == 1 and r3["items"][0]["id"] == 11, "「消息号 + 内容」联合命中")
    r4 = S.candidates_page(0, 20, "大肥鱼")
    chk(r4["total"] == 1 and r4["items"][0]["id"] == 11, "只搜昵称也能命中")
    r5 = S.candidates_page(0, 20, "番茄")
    chk(r5["total"] == 2, "只搜内容仍命中两条（不回归）")
    r6 = S.candidates_page(0, 20, "不存在的昵称 番茄")
    chk(r6["total"] == 0, "组间 AND：昵称不匹配时不给结果")
finally:
    S._cfg = _old_cfg
    shutil.rmtree(_tmp, ignore_errors=True)


# ============================================================
# [2] 审核通知模式卡片位置
# ============================================================
print("\n[2] 审核通知模式卡片移到「敏感内容与隐私」→「执法档位」")
sch = sc_config.bootstrap_schema()
secs = {s["id"]: s for s in sch["sections"]}
safety = secs["safety"]
sf = safety["fields"]
paths = [f["path"] for f in safety["fields"]]
chk("review.default_mode" in paths, "review.default_mode 在 safety 分节")
pos = {p: i for i, p in enumerate(paths)}
chk("sensitive.enforcement" in pos and "sensitive.staging_group_max_members" in pos
    and pos["sensitive.staging_group_max_members"] < pos["review.default_mode"],
    "位于「执法档位」组（sensitive.enforcement 所在组）末尾")
rm = [f for f in sf if f["path"] == "review.default_mode"][0]
chk(rm.get("group") == "执法档位", "review.default_mode 分组 = 执法档位")
en = [f for f in sf if f["path"] == "sensitive.enforcement"][0]
chk(en.get("group") == "执法档位", "与 sensitive.enforcement 同组")
vis_paths = [f["path"] for f in secs["vision"]["fields"]]
chk("review.default_mode" not in vis_paths, "不再出现在「图片本地预处理」分节")
chk(sc_config._MOVE.get("review.default_mode") == "safety", "_MOVE 表登记了 review.default_mode → safety")
sk = [f for _, f in sc_config.all_fields() if f["path"] == "review.sensitive_kinds"]
chk(sk and sk[0].get("hidden"), "review.sensitive_kinds 隐藏（由卡片勾选，不重复平铺）")
appj = read("web/app.js")
chk('if (f.path === "review.default_mode")' in appj and "reviewModesCard()" in appj,
    "前端在 review.default_mode 字段处渲染整张卡片")
chk('indexOf("review.modes.") === 0) return;' in appj, "前端跳过 review.modes.* 平铺字段")
chk('"review-mode-card"' in appj and 'wrap.id = (opts && opts.id) || "review-mode-card"' in appj,
    "卡片内含审核通知模式（全局默认 / 可进审核群 / 敏感细分）")


# ============================================================
# [3] 「云端 AI 提示词」→「AI 提示词」（本地 VLM 与云端共用口径）
# ============================================================
print("\n[3] 改名：AI 提示词（本地 VLM 与云端共用同一套口径）")
chk("<b>AI 提示词</b>" in appj, "前端卡片标题 = AI 提示词")
chk("本地 VLM · 云端共用口径" in appj, "前端卡片 chip = 本地 VLM · 云端共用口径")
chk("AI 提示词" in src and '"补充提示词"' in src, "后端保存/恢复文案改为「补充提示词」")
for rel in ("web/app.js", "web/index.html", "shicurator.py", "sc_config.py", "README.md",
            "使用说明.md", "config.example.yaml"):
    txt = read(rel)
    bad = [w for w in ("云端 AI 提示词", "云端AI提示词", "云端补充提示词", "云端提示词") if w in txt]
    chk(not bad, f"{rel} 不含旧叫法 {bad or ''}".strip())
rd = read("README.md")
chk("### 8. 词库与 AI 提示词" in rd and "本地 VLM 与云端共用口径" in rd,
    "README 第 8 节改名并注明本地 VLM 与云端共用口径")
us = read("使用说明.md")
chk("### AI 提示词（本地 VLM 与云端共用口径）" in us, "使用说明同步改名与共用口径说明")


# ============================================================
# [4] 内置提示词精简：语义不丢、字数回预算
# ============================================================
print("\n[4] 内置提示词精简（不曲解语义，逐条保留关键口径与字数预算）")
old_cfg2 = S._cfg
S._cfg = sc_config.defaults()
try:
    budgets = [
        ("DEFAULT_PROMPT_TEMPLATE", 1480, 1594),
        ("DEFAULT_IMAGE_BLOCK", 680, 734),
        ("DEFAULT_BEAUTY_BLOCK", 780, 842),
        ("DEFAULT_SAFETY_BLOCK", 500, 484),
        ("DEFAULT_SCREENSHOT_BLOCK", 310, 310),
        ("DEFAULT_FACT_BLOCK", 570, 609),
    ]
    for name, limit, before in budgets:
        n = len(getattr(S, name))
        chk(n <= limit, f"{name} {n} 字 ≤ {limit}")
    full = S.build_system_prompt("测试群", True)
    edit = S.build_prompt_edit(False)
    chk(len(full) <= 5680, f"默认全分类+有图拼装 {len(full)} 字 ≤ 5680（2026-12-26 加美图截图壳口径/精简约 110 字）")
    chk(len(edit) <= 5710, f"编辑页全文 {len(edit)} 字 ≤ 5710")
    chk("云端提示词" not in full and "云端补充提示词" not in full, "拼装全文不带旧叫法「云端提示词」")

    # 语义不丢：逐个点名的关键口径必须原样还在（防止精简时手滑删掉一句）
    must = [
        "拍的还是画的", "【影视画面本身不是扣分项，副标签「影视截图」也不扣分】", "按内容给低分",
        "影视截图只当副标签", "宽幕/黑边", "融合梗图单独看", "真人照片摆进虚构世界",
        "合并聊天记录", "别只按第一张图", "不封顶", "不是游戏UI本身", "聊天记录",
        "二次元角色：", "随手拍和专门构图分开看", "按梗和看点打分", "≤4",
        "新鲜度只作辅助", "worth=false 且没有实质分享理由", "邪教相关", "评分锚点",
        "值不值得发来给分", "判定口径", "不许为了过审改分类",
        "画面主体就是裸露时 role 必须是 main", "标了 side 不等于放行",
        "配文是口号", "单条消息的多图/图文混排整条判", "互不相干的几张",
        "不能把实拍照变成二次元图", "二游社区",
    ]
    missing = [s for s in must if s not in full]
    chk(not missing, f"关键口径逐条仍在（缺：{missing}）" if missing else "关键口径逐条仍在")
    chk("tool" not in S.DEFAULT_FACT_BLOCK.lower() and "工具调用" not in S.DEFAULT_FACT_BLOCK,
        "查真假段不要求模型调工具（搜索由程序直调）")
    chk("二次元角色：" in S.DEFAULT_IMAGE_BLOCK and "本地标签模型" in S.DEFAULT_IMAGE_BLOCK,
        "IMAGE_BLOCK 保留二次元角色识别口径")
    rules = S.CATEGORY_RULES
    chk(all(isinstance(v, str) and v.strip() for v in rules.values()), "分类规则逐条非空")
    chk("随手拍" in rules.get("日常", "") and "专门构图" in rules.get("日常", ""),
        "日常分类规则保留随手拍/专门构图区分")
finally:
    S._cfg = old_cfg2

print("")
if _fail:
    print("有失败：" + "；".join(_fail))
    sys.exit(1)
print("全部通过")
