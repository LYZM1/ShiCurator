# -*- coding: utf-8 -*-
"""2026-12-26 复盘：get_msg 回包被误当合并记录节点列表。

真实日志（旧实例 02:27:52）：
  [fwd-probe] get_msg 成功取回内层 1 个节点
  [worker-2] 处理失败: 'NoneType' object is not iterable
根因：get_msg 返回的是一条「消息对象」（带 message_id/sender，message 是消息段列表），
_nodes_of 把其中的 message 段当成了合并记录节点，compress_forward 再取 node["message"]
得到 None，for 迭代就炸了，整条消息处理失败。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sc_config
import sc_fwdprobe as FP
import shicurator as S

XML_SAMPLE = (
    "<?xml version='1.0' encoding='UTF-8' standalone=\"yes\"?> "
    '<msg serviceID="35" templateID="1" action="viewMultiMsg" brief="[聊天记录]" '
    'm_fileName="1ff1c39e-4579-4e17-bcb6-689d4f8c5ebd" m_resid="RESID123" tSum="8" flag="3">'
    '<item layout="1"><title color="#000000" size="34">群聊的聊天记录</title>'
    '<title color="#777777" size="26">群友1: 听我娓娓道来</title>'
    '<hr></hr><summary color="#808080">查看8条转发消息</summary></item>'
    '<source name="群聊的聊天记录"></source></msg>'
)


class FakeOB:
    def __init__(self, get_msg_data):
        self.get_msg_data = get_msg_data
        self.calls = []

    def call(self, action, params=None, timeout=None):
        self.calls.append(action)
        if action == "getMultiMsg":
            raise RuntimeError("getMultiMsg 失败: unknown action")
        if action == "get_forward_msg":
            raise RuntimeError("get_forward_msg 失败: payload is empty")
        if action == "get_msg":
            return self.get_msg_data
        raise RuntimeError("unknown action: " + action)


def main():
    cfg = sc_config.normalize(sc_config.defaults())
    old = S._cfg
    S._cfg = cfg
    try:
        # 1) get_msg 消息对象（message 是段列表）不能被当成节点列表
        msg_obj = {"message_id": 7, "message_type": "group", "sender": {"user_id": 1},
                   "message": [{"type": "text", "data": {"text": "hello"}}]}
        assert FP._nodes_of(msg_obj) == [], FP._nodes_of(msg_obj)
        # 2) 段列表里的 forward 引用也不当节点，交给 _forward_ids_in
        fwd_ref = {"message": [{"type": "forward", "data": {"id": "FID1"}}]}
        assert FP._nodes_of(fwd_ref) == []
        assert FP._forward_ids_in(fwd_ref) == ["FID1"]
        # 3) XML 预览卡消息对象：不返回节点，但能拿出 m_resid / m_fileName 再试
        xml_obj = {"message_id": 8, "message_type": "group", "sender": {"user_id": 1},
                   "message": [{"type": "xml", "data": {"data": XML_SAMPLE}}]}
        assert FP._nodes_of(xml_obj) == []
        ids = FP._forward_ids_in(xml_obj)
        assert "RESID123" in ids and "1ff1c39e-4579-4e17-bcb6-689d4f8c5ebd" in ids, ids
        # 4) 正常合并记录节点（get_forward_msg 的 messages）照常认得
        ok = {"messages": [{"sender": {"user_id": 2},
                            "message": [{"type": "text", "data": {"text": "a"}}]}]}
        nd = FP._nodes_of(ok)
        assert len(nd) == 1 and nd[0]["sender"]["user_id"] == 2, nd
        # 5) 端到端：协议端 get_msg 只回消息对象 → 探测失败降级为 XML 预览，不再抛异常
        seg = {"type": "xml", "data": {"data": XML_SAMPLE,
                                       "m_fileName": "1ff1c39e-4579-4e17-bcb6-689d4f8c5ebd",
                                       "m_resid": "RESID123"}}
        info = S._xml_forward_info(seg)
        assert info and info["title"] == "群聊的聊天记录", info
        np = S._cfg["forward"]["nested_probe"]
        S._cfg["forward"]["nested_probe"] = True
        FP.reset_state()
        ob = FakeOB(msg_obj)
        S.OB = ob
        stats = {}
        body, imgs, vids, nodes = S.compress_forward(seg, stats=stats, ctx={"group": 100, "message_id": 9})
        assert "未展开" in body and "群聊的聊天记录" in body, body
        assert stats.get("xml_forwards") == 1 and stats.get("probed_expanded") is None, stats
        assert stats.get("incomplete") is True
        assert imgs == [] and vids == [] and nodes == []
        # 6) compress_forward 遇到没有 message 的节点不崩
        body2, imgs2, vids2, nodes2 = S.compress_forward(
            {"type": "forward", "data": {"id": "X"}}, stats={})
        S._cfg["forward"]["nested_probe"] = np
        print("test_fwdprobe_getmsg_nodes ALL OK")
    finally:
        S._cfg = old


if __name__ == "__main__":
    main()
