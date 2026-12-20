# -*- coding: utf-8 -*-
"""sc_linkguard —— 内置链接黑名单（血腥 / 邪教 / 反动类站点，只读）。

分发与使用口径：
  · 清单以 zlib + base64 编码随仓库分发，加载本模块时解码成域名集合；
    源码里不写明文域名，面板上也不展示具体域名。
  · 只读：用户不能删除内置项；自己的追加域名写在 link_policy.blacklist，
    与内置集合取并集（同一套 host 后缀边界匹配，见 sc_linkfetch.host_match）。
  · 命中直接一票否决整条内容（不投放、不进候选队列、不推审核群）；
    日志、候选理由、审核卡片都不打印命中的具体域名，只写
    「内置黑名单命中（血腥/邪教/反动类）」。
  · 黑名单否决先于白名单判断，所以用户白名单也豁免不了内置项（只读不可删）。
"""
from __future__ import annotations

import base64
import zlib

# 编码数据（zlib 压缩后的域名清单，一行一个；勿在代码/文档里展开明文）
_BLOB = (
    "eNpdUkuS6zAI3OcwWb2a+2AJCyY2uCTkxD79k4TLqZpdd/NrgX7+rbjqM+j6gEmXqm+Q5HRZOZEdb5b41JweExZL"
    "mnFEp98zuKqfKkMKxAIwz8C5jJALHL+EZcNcNgzGu/cJGc6jENtgEWYgcDsRwQhi5OAx3DSQ8Ypl0BmWKj3/D+uz"
    "BmOZ9Sloj6RxVrViuLmv/oiAYphHbacpc6GbLQivcrO9vaBjUo2FzX1ThQ/D1Lz2ji+Qk1RSqu79BWocHLKkqGuB"
    "ZQdjFc8/E0gkHmRpu7j3urZ0qvwMcMOe0/BJ9Z7RJbFo+6hx1DX9viOjtKLpWma+NpPVDP1cBUNGG2e5+NdFIZTj"
    "OuuF2+Fmzd0TZPM9FtLw+tZou4DOpBuOqBEe4jswBgFZmyNtavZw5di/Wse7QveBxTu9odnaULcFI3fpr2L74615"
    "icUgVwnVP8jntnI2y+m3DR3dTz60dvQf4+UY8w=="
)


def _decode() -> frozenset:
    try:
        text = zlib.decompress(base64.b64decode(_BLOB.encode("ascii"))).decode("utf-8")
        return frozenset(x.strip().lower().strip(".") for x in text.splitlines()
                         if x.strip() and not x.strip().startswith("#"))
    except Exception:  # noqa: BLE001
        return frozenset()


# 加载时解码；后续所有匹配直接读这个只读集合。
BUILTIN_BLACKLIST: frozenset = _decode()


def builtin_blacklist() -> frozenset:
    """内置黑名单域名集合（只读、不可删；frozenset 无法就地增删）。"""
    return BUILTIN_BLACKLIST


def is_builtin(host: str) -> bool:
    """host 是否命中内置黑名单（后缀边界匹配：子域同样命中）。"""
    h = str(host or "").lower().strip(".")
    if not h:
        return False
    for x in BUILTIN_BLACKLIST:
        if h == x or h.endswith("." + x):
            return True
    return False
