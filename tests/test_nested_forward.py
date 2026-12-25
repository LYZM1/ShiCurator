# -*- coding: utf-8 -*-
"""2026-12-20 嵌套合并聊天记录：QQ NT 把内层聊天记录发成 XML 预览卡（serviceID=35 / viewMultiMsg）。
- 能识别 XML 预览卡并解析标题/条数/预览
- 不再静默丢成只剩第一层：compress_forward 保留标题预览并标记 incomplete / xml_forwards
- 配置默认 forward.nested_xml_action=review
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sc_config
import shicurator as S

XML_SAMPLE = (
    "<?xml version='1.0' encoding='UTF-8' standalone=\"yes\"?> "
    '<msg serviceID="35" templateID="1" action="viewMultiMsg" brief="[聊天记录]" '
    'm_fileName="1ff1c39e-4579-4e17-bcb6-689d4f8c5ebd" m_resid="" tSum="76" flag="3">'
    '<item layout="1"> '
    '<title color="#000000" size="34">目闰三水的聊天记录</title>'
    '<title color="#777777" size="26">目闰三水: 听我娓娓道来</title>'
    '<title color="#777777" size="26">目闰三水: [图片]</title>'
    '<title color="#777777" size="26">目闰三水: 刷到这个偷别人外卖喂猫的</title>'
    '<title color="#777777" size="26">目闰三水: 点开主页一看</title> '
    '<hr></hr> <summary color="#808080">查看76条转发消息</summary></item> '
    '<source name="目闰三水的聊天记录"></source></msg>'
)


def main():
    cfg = sc_config.normalize(sc_config.defaults())
    assert cfg["forward"]["nested_xml_action"] == "review"
    old = S._cfg
    S._cfg = cfg
    try:
        seg = {"type": "xml", "data": {"data": XML_SAMPLE, "resid": "35"}}
        info = S._xml_forward_info(seg)
        assert info and info["title"] == "目闰三水的聊天记录", info
        assert info["count"] == "76" and "目闰三水: 听我娓娓道来" in info["preview"], info
        assert S.all_forward_segs([seg]) == [seg] and S.first_forward([seg]) is seg

        # 普通 XML（非聊天记录）不能被误认
        other = {"type": "xml", "data": {"data": '<msg serviceID="1" brief="[分享]"><title>新闻</title></msg>'}}
        assert S._xml_forward_info(other) is None

        # 作为嵌套段：外层节点里的 XML 被展开成标题/预览文本，并标记 incomplete
        stats = {"messages": 0, "images": 0, "depth": 0, "forwards": 0}
        outer_payload = {"messages": [
            {"sender": {"nickname": "东风", "user_id": 123},
             "message": [{"type": "image", "data": {"summary": "[图片]", "url": "http://x/1.jpg"}}]},
            {"sender": {"nickname": "东风", "user_id": 123},
             "message": [{"type": "xml", "data": {"data": XML_SAMPLE, "resid": "35"}}]},
        ]}

        class FakeOB:
            def call(self, act, data, timeout=30):
                assert act == "get_forward_msg", act
                if str((data or {}).get("id")) != "outer123":
                    # 模拟真实协议端（SnowLuma）：拿 m_fileName / m_resid 去取内层一律报错
                    raise RuntimeError("get_forward_msg 失败: download forward message payload is empty")
                return outer_payload

        old_ob = S.OB
        S.OB = FakeOB()
        try:
            outer_seg = {"type": "forward", "data": {"id": "outer123"}}
            txt, imgs, vids, nodes = S.compress_forward(outer_seg, stats=stats)
            assert "目闰三水的聊天记录" in txt and "76" in txt, txt
            assert "听我娓娓道来" in txt, txt
            assert stats.get("xml_forwards") == 1 and stats.get("incomplete") is True, stats
            assert stats.get("xml_titles") == ["目闰三水的聊天记录（76 条）"], stats
            assert not stats.get("probed_expanded"), stats
            assert len(imgs) == 1
        finally:
            S.OB = old_ob
    finally:
        S._cfg = old
    print("  ok 嵌套XML聊天记录识别/保留预览/incomplete 标记/review 默认策略")
    print("全部通过")


if __name__ == "__main__":
    main()
