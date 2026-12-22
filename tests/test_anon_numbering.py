# -*- coding: utf-8 -*-
"""2026-12-23 第 13 条：匿名编号核查——同人同号、异人异号、节点/正文/气泡一致、关匿名恢复昵称。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sc_config
import shicurator as S

class FakeOB:
    def __init__(self, nodes):
        self.nodes = nodes
    def call(self, act, data=None, timeout=30):
        if act == "get_forward_msg":
            return {"messages": self.nodes}
        return {"message_id": 1}
    def get_group_name(self, gid):
        return "测试群"

def cfg_for(anon=True):
    c = sc_config.defaults()
    c.setdefault("privacy", {}).update({"anonymize_sender": anon, "strip_qq_number": True})
    c.setdefault("forward", {})["anon_style"] = "nickname"
    return c

def main():
    old = S._cfg
    try:
        # 1) 合并记录：3 人，其中 1 人没有 user_id 用昵称兜底；同一个人跨节点同号
        nodes = [
            {"sender": {"user_id": 501, "nickname": "老王"},
             "message": [{"type": "text", "data": {"text": "第一句\n第二句"}}]},
            {"sender": {"user_id": 502, "nickname": "小李"},
             "message": [{"type": "text", "data": {"text": "我也来"}}]},
            {"sender": {"user_id": 0, "card": "无号哥"},
             "message": [{"type": "text", "data": {"text": "我没号"}}]},
            {"sender": {"user_id": 501, "nickname": "老王"},
             "message": [{"type": "text", "data": {"text": "又是我"}}]},
            {"sender": {"user_id": 0, "card": "无号哥"},
             "message": [{"type": "text", "data": {"text": "还是我"}}]},
        ]
        S._cfg = cfg_for(True)
        S.OB = FakeOB(nodes)
        text, imgs, vids, out_nodes = S.compress_forward({"type": "forward", "data": {"id": "x"}})
        print(text)
        assert "群友1：第一句 第二句" in text, text
        assert "群友2：我也来" in text and "群友3：我没号" in text and "群友1：又是我" in text \
            and "群友3：还是我" in text, text
        assert "老王" not in text and "小李" not in text and "无号哥" not in text, text
        names = [n["data"]["name"] for n in out_nodes]
        assert names == ["群友1", "群友2", "群友3", "群友1", "群友3"], names
        # 2) 正文 → 气泡/卡片前缀与节点名一致
        pieces = S._pieces("", text, [])
        assert [p["speaker"] for p in pieces if p["kind"] == "text"] == \
            ["群友1", "群友2", "群友3", "群友1", "群友3"], pieces
        cards = S._card_nodes("", text, [])
        assert [n["data"]["name"] for n in cards] == \
            ["群友1", "群友2", "群友3", "群友1", "群友3"]
        # 3) 关匿名：恢复原昵称
        S._cfg = cfg_for(False)
        S.OB = FakeOB(nodes)
        text2, _, _, nd2 = S.compress_forward({"type": "forward", "data": {"id": "x"}})
        assert "老王：第一句 第二句" in text2 and "小李：我也来" in text2, text2
        assert [n["data"]["name"] for n in nd2] == ["老王", "小李", "无号哥", "老王", "无号哥"]
        print("ok 匿名编号：同人同号/异人异号/节点·正文·气泡一致/关匿名恢复昵称")
    finally:
        S._cfg = old

if __name__ == "__main__":
    main()
