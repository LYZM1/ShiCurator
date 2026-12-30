#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sc_whitelist —— 链接白名单（内置链接 + 用户自定义链接）的唯一目录与生效判定。

数据来源：
  · 内置链接：BUILTIN_GROUPS（系统预设的常见网站主域，只读、不可删除；
    可以在面板「链接白名单 → 查看详情」里停用 / 隐藏 / 写备注）；
  · 用户自定义链接：config.yaml 的 link_policy.whitelist（列表，每项一个 dict：
    {url, name, desc, enabled, note, source}）。
    source=builtin 的条目只是「内置项的状态覆盖」（停用 / 隐藏 / 备注），
    不会把内置项的 url/name/desc 再存一份；完全等于默认值的覆盖项会被丢掉。

生效规则（whitelist_hosts）：
  · 只认「启用」的条目：内置默认启用、可被 enabled=False 停用；自定义默认启用、可被停用；
  · hidden 只是不在默认列表里显示（点「显示已隐藏」可恢复），仍按 enabled 生效；
  · 停用（enabled=False）的条目不参与任何逻辑：链接审查豁免、短链展开复判、
    查真假辅证来源标注等都不生效。
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

# 内置链接目录：按网站大类分组，每组带一句「大致内容/说明」，hosts 为 {主域: 网站名称}
BUILTIN_GROUPS = [
    {
        "cat": "视频 / 弹幕 / 直播",
        "desc": "视频、弹幕、直播平台及配套图片/视频 CDN；搬运/分享视频、切片、录播链接",
        "hosts": {
            "bilibili.com": "哔哩哔哩",
            "b23.tv": "B站短链",
            "bilivideo.com": "B站视频CDN",
            "hdslb.com": "B站图片CDN",
            "biliimg.com": "B站图片CDN",
            "xiaoheihe.cn": "小黑盒",
            "xiaoheihe.com": "小黑盒",
            "heybox.com": "小黑盒（国际）",
            "xiaoheiheapp.com": "小黑盒App",
            "biliintl.com": "哔哩哔哩国际版",
            "acfun.cn": "AcFun",
            "douyin.com": "抖音",
            "iesdouyin.com": "抖音分享页",
            "ixigua.com": "西瓜视频",
            "douyinpic.com": "抖音图片CDN",
            "douyinvod.com": "抖音视频CDN",
            "kuaishou.com": "快手",
            "gifshow.com": "快手",
            "kwaixiaodian.com": "快手小店",
            "youku.com": "优酷",
            "tudou.com": "土豆视频",
            "iqiyi.com": "爱奇艺",
            "qiyi.com": "爱奇艺",
            "mgtv.com": "芒果TV",
            "le.com": "乐视视频",
            "pptv.com": "PP视频",
            "1905.com": "电影网",
            "wasu.cn": "华数",
            "huya.com": "虎牙直播",
            "douyu.com": "斗鱼直播",
            "yy.com": "YY直播",
            "youtube.com": "YouTube",
            "youtu.be": "YouTube短链",
            "twitch.tv": "Twitch",
            "tiktok.com": "TikTok",
            "vimeo.com": "Vimeo",
        },
    },
    {
        "cat": "社交 / 社区 / 问答 / 资讯",
        "desc": "社交平台、论坛、问答、资讯与图片 CDN；分享帖子、动态、评论截图",
        "hosts": {
            "weibo.com": "微博",
            "weibo.cn": "微博（移动版）",
            "sina.com.cn": "新浪",
            "sina.cn": "新浪",
            "sinaimg.cn": "新浪图片CDN",
            "weibocdn.com": "微博CDN",
            "zhihu.com": "知乎",
            "zhimg.com": "知乎图片CDN",
            "xiaohongshu.com": "小红书",
            "xhslink.com": "小红书短链",
            "douban.com": "豆瓣",
            "doubanio.com": "豆瓣图片CDN",
            "reddit.com": "Reddit",
            "x.com": "X（原Twitter）",
            "twitter.com": "Twitter",
            "facebook.com": "Facebook",
            "instagram.com": "Instagram",
            "threads.net": "Threads",
            "pinterest.com": "Pinterest",
            "bsky.app": "Bluesky",
            "mastodon.social": "Mastodon",
            "tumblr.com": "Tumblr",
            "vk.com": "VK",
            "quora.com": "Quora",
            "nga.cn": "NGA玩家社区",
            "nga.178.com": "NGA玩家社区",
            "v2ex.com": "V2EX",
            "chiphell.com": "Chiphell",
            "hostloc.com": "全球主机交流",
            "52pojie.cn": "吾爱破解",
            "tianya.cn": "天涯社区",
            "hupu.com": "虎扑",
            "ifeng.com": "凤凰网",
            "thepaper.cn": "澎湃新闻",
            "guancha.cn": "观察者网",
            "jiemian.com": "界面新闻",
            "caixin.com": "财新网",
            "yicai.com": "第一财经",
            "huxiu.com": "虎嗅",
            "36kr.com": "36氪",
            "sspai.com": "少数派",
            "ifanr.com": "爱范儿",
            "ithome.com": "IT之家",
            "cnbeta.com": "cnBeta",
            "oschina.net": "开源中国",
            "infoq.cn": "InfoQ",
            "segmentfault.com": "SegmentFault",
            "csdn.net": "CSDN",
            "juejin.cn": "稀土掘金",
            "jianshu.com": "简书",
            "cnblogs.com": "博客园",
            "58.com": "58同城",
            "ganji.com": "赶集网",
            "ke.com": "贝壳找房",
            "lianjia.com": "链家",
            "anjuke.com": "安居客",
            "fang.com": "房天下",
        },
    },
    {
        "cat": "腾讯 / 微信生态",
        "desc": "腾讯/微信生态的链接、图片与小程序相关域名",
        "hosts": {
            "qq.com": "腾讯网/QQ",
            "qpic.cn": "QQ图片CDN",
            "gtimg.com": "腾讯图片CDN",
            "gtimg.cn": "腾讯图片CDN",
            "weixin.com": "微信",
            "wechat.com": "微信（国际版）",
            "servicewechat.com": "微信小程序",
            "weixinbridge.com": "微信桥接",
            "tencent.com": "腾讯官网",
            "tencent-cloud.com": "腾讯云",
            "myqcloud.com": "腾讯云COS",
            "qcloud.com": "腾讯云",
        },
    },
    {
        "cat": "阿里 / 蚂蚁 / 字节 / 百度 / 网易 / 搜狐 / 新浪",
        "desc": "大厂生态与配套图片/文件 CDN（购物、支付、网盘、内容站等）",
        "hosts": {
            "taobao.com": "淘宝",
            "tmall.com": "天猫",
            "tmall.hk": "天猫国际",
            "alipay.com": "支付宝",
            "alibaba.com": "阿里巴巴（国际）",
            "1688.com": "1688",
            "aliyun.com": "阿里云",
            "aliyuncs.com": "阿里云CDN",
            "dingtalk.com": "钉钉",
            "uc.cn": "UC浏览器",
            "quark.cn": "夸克",
            "alipayobjects.com": "支付宝静态资源",
            "aliyundrive.com": "阿里云盘",
            "alipan.com": "阿里云盘",
            "fliggy.com": "飞猪",
            "alitrip.com": "飞猪",
            "toutiao.com": "今日头条",
            "snssdk.com": "字节跳动SDK/图片",
            "byteimg.com": "字节图片CDN",
            "feishu.cn": "飞书",
            "larkoffice.com": "飞书",
            "bytedance.com": "字节跳动",
            "baidu.com": "百度",
            "bdstatic.com": "百度静态资源",
            "bdimg.com": "百度图片",
            "baidupcs.com": "百度网盘",
            "baidupan.com": "百度网盘",
            "163.com": "网易",
            "126.net": "网易图片CDN",
            "126.com": "网易邮箱",
            "163yun.com": "网易云",
            "netease.com": "网易",
            "yeah.net": "网易邮箱",
            "188.com": "网易邮箱",
            "sohu.com": "搜狐",
            "sohu.com.cn": "搜狐",
            "sogou.com": "搜狗",
            "sina.com": "新浪",
        },
    },
    {
        "cat": "电商 / 生活 / 出行 / 票务",
        "desc": "电商、生活服务、出行、票务平台与图片 CDN",
        "hosts": {
            "jd.com": "京东",
            "jd.hk": "京东（香港）",
            "360buyimg.com": "京东图片CDN",
            "pinduoduo.com": "拼多多",
            "yangkeduo.com": "拼多多",
            "suning.com": "苏宁易购",
            "vip.com": "唯品会",
            "mogujie.com": "蘑菇街",
            "dewu.com": "得物",
            "meituan.com": "美团",
            "meituan.net": "美团",
            "dianping.com": "大众点评",
            "ele.me": "饿了么",
            "eleme.cn": "饿了么",
            "ctrip.com": "携程",
            "qunar.com": "去哪儿",
            "ly.com": "同程旅行",
            "12306.cn": "中国铁路12306",
            "damai.cn": "大麦网",
            "maoyan.com": "猫眼",
            "taopiaopiao.com": "淘票票",
            "smzdm.com": "什么值得买",
            "xiachufang.com": "下厨房",
            "autohome.com.cn": "汽车之家",
            "dongchedi.com": "懂车帝",
            "pcauto.com.cn": "太平洋汽车",
            "yiche.com": "易车",
            "bitauto.com": "易车",
            "didiglobal.com": "滴滴出行",
            "hellobike.com": "哈啰出行",
            "amap.com": "高德地图",
            "gaode.com": "高德地图",
        },
    },
    {
        "cat": "支付 / 金融 / 财经",
        "desc": "支付、银行、证券、财经资讯平台",
        "hosts": {
            "tenpay.com": "财付通",
            "unionpay.com": "中国银联",
            "95516.com": "中国银联",
            "cmbchina.com": "招商银行",
            "icbc.com.cn": "工商银行",
            "ccb.com": "建设银行",
            "boc.cn": "中国银行",
            "abchina.com": "农业银行",
            "bankcomm.com": "交通银行",
            "psbc.com": "邮储银行",
            "citicbank.com": "中信银行",
            "eastmoney.com": "东方财富",
            "10jqka.com.cn": "同花顺",
            "xueqiu.com": "雪球",
            "hexun.com": "和讯网",
            "cninfo.com.cn": "巨潮资讯",
            "sse.com.cn": "上交所",
            "szse.cn": "深交所",
            "csindex.com.cn": "中证指数",
            "jrj.com.cn": "金融界",
            "wallstreetcn.com": "华尔街见闻",
            "cls.cn": "财联社",
            "stcn.com": "证券时报",
            "21jingji.com": "21世纪经济报道",
        },
    },
    {
        "cat": "新闻 / 政务 / 官方",
        "desc": "新闻媒体、政务与官方机构网站（含 .gov.cn / .edu.cn）",
        "hosts": {
            "gov.cn": "政府网站/中国政府网",
            "edu.cn": "高校/教育网",
            "people.com.cn": "人民网",
            "xinhuanet.com": "新华网",
            "news.cn": "新华网",
            "cctv.com": "央视网",
            "cctv.cn": "央视网",
            "cntv.cn": "央视网",
            "chinanews.com.cn": "中国新闻网",
            "chinanews.com": "中国新闻网",
            "china.com.cn": "中国网",
            "china.org.cn": "中国网",
            "gmw.cn": "光明网",
            "cnr.cn": "央广网",
            "youth.cn": "中国青年网",
            "cyol.com": "中青在线",
            "ce.cn": "中国经济网",
            "china.com": "中华网",
            "chinadaily.com.cn": "中国日报",
            "globaltimes.cn": "环球时报",
            "huanqiu.com": "环球网",
            "xuexi.cn": "学习强国",
            "12377.cn": "违法和不良信息举报中心",
            "cac.gov.cn": "国家网信办",
            "weather.com.cn": "中国天气网",
            "cma.gov.cn": "中国气象局",
        },
    },
    {
        "cat": "技术 / 开发者 / 开源 / AI",
        "desc": "代码托管、开发者社区、开源项目、AI 厂商官网与文档",
        "hosts": {
            "github.com": "GitHub",
            "githubusercontent.com": "GitHub Raw",
            "github.io": "GitHub Pages",
            "gitlab.com": "GitLab",
            "gitee.com": "Gitee",
            "stackoverflow.com": "Stack Overflow",
            "stackexchange.com": "Stack Exchange",
            "serverfault.com": "Server Fault",
            "python.org": "Python",
            "pypi.org": "PyPI",
            "pythonhosted.org": "PythonHosted",
            "npmjs.com": "npm",
            "nodejs.org": "Node.js",
            "golang.org": "Go",
            "go.dev": "Go",
            "rust-lang.org": "Rust",
            "crates.io": "crates.io",
            "mozilla.org": "Mozilla",
            "w3.org": "W3C",
            "w3school.com.cn": "W3School",
            "runoob.com": "菜鸟教程",
            "microsoft.com": "微软",
            "learn.microsoft.com": "微软文档",
            "azure.com": "Azure",
            "apple.com": "苹果",
            "icloud.com": "iCloud",
            "cloudflare.com": "Cloudflare",
            "docker.com": "Docker",
            "hub.docker.com": "Docker Hub",
            "k8s.io": "Kubernetes",
            "kubernetes.io": "Kubernetes",
            "apache.org": "Apache",
            "nginx.org": "Nginx",
            "mysql.com": "MySQL",
            "postgresql.org": "PostgreSQL",
            "redis.io": "Redis",
            "sqlite.org": "SQLite",
            "jetbrains.com": "JetBrains",
            "visualstudio.com": "Visual Studio",
            "vscode.dev": "VS Code Web",
            "cursor.com": "Cursor",
            "huggingface.co": "Hugging Face",
            "modelscope.cn": "魔搭ModelScope",
            "arxiv.org": "arXiv",
            "doi.org": "DOI",
            "openai.com": "OpenAI",
            "anthropic.com": "Anthropic",
            "deepseek.com": "DeepSeek",
            "bigmodel.cn": "智谱BigModel",
            "zhipuai.cn": "智谱AI",
            "moonshot.cn": "月之暗面Kimi",
        },
    },
    {
        "cat": "搜索 / 百科（仅常见主站，不放通用二级站）",
        "desc": "常见搜索引擎主站与百科站点",
        "hosts": {
            "google.com": "Google",
            "googleapis.com": "Google API",
            "gstatic.com": "Google静态资源",
            "wikipedia.org": "维基百科",
            "wikimedia.org": "维基媒体",
            "baike.baidu.com": "百度百科",
            "tieba.baidu.com": "百度贴吧",
        },
    },
    {
        "cat": "游戏 / 动漫 / 影视 / 资料库",
        "desc": "游戏平台、动漫/漫画、影视资料站与图库",
        "hosts": {
            "steampowered.com": "Steam",
            "steamcommunity.com": "Steam社区",
            "steamstatic.com": "Steam静态资源",
            "steamdb.info": "SteamDB",
            "epicgames.com": "Epic Games",
            "wegame.com": "腾讯WeGame",
            "mihoyo.com": "米哈游",
            "miyoushe.com": "米游社",
            "hoyoverse.com": "米哈游（国际）",
            "4399.com": "4399游戏",
            "7k7k.com": "7k7k",
            "taptap.cn": "TapTap",
            "taptap.com": "TapTap",
            "17173.com": "17173",
            "gamersky.com": "游民星空",
            "3dmgame.com": "3DM",
            "ali213.net": "游侠网",
            "gcores.com": "机核",
            "indienova.com": "indienova",
            "tgbus.com": "电玩巴士",
            "duowan.com": "多玩",
            "battle.net": "暴雪战网",
            "blizzard.com": "暴雪",
            "nintendo.com": "任天堂",
            "playstation.com": "PlayStation",
            "xbox.com": "Xbox",
            "ea.com": "EA",
            "ubisoft.com": "育碧",
            "rockstargames.com": "Rockstar Games",
            "nexusmods.com": "Nexus Mods",
            "curseforge.com": "CurseForge",
            "modrinth.com": "Modrinth",
            "fandom.com": "Fandom",
            "wikia.org": "Wikia",
            "bgm.tv": "Bangumi",
            "bangumi.tv": "Bangumi",
            "dmzj.com": "动漫之家",
            "manhuagui.com": "漫画柜",
            "copymanga.com": "拷贝漫画",
            "mangadex.org": "MangaDex",
            "webtoons.com": "Webtoons",
            "u17.com": "有妖气",
            "wenku8.net": "轻小说文库",
            "linovelib.com": "轻小说百科",
            "pixiv.net": "Pixiv",
            "imdb.com": "IMDb",
            "themoviedb.org": "TMDB",
            "tmdb.org": "TMDB",
        },
    },
    {
        "cat": "音乐 / 音频",
        "desc": "音乐与音频平台",
        "hosts": {
            "kugou.com": "酷狗音乐",
            "kuwo.cn": "酷我音乐",
            "migu.cn": "咪咕音乐",
            "xiami.com": "虾米音乐",
            "lizhi.fm": "荔枝FM",
            "ximalaya.com": "喜马拉雅",
            "qingting.fm": "蜻蜓FM",
        },
    },
    {
        "cat": "网盘 / 文档 / 办公 / 会议 / 设计",
        "desc": "网盘、在线文档、办公协作、会议与设计工具",
        "hosts": {
            "pan.baidu.com": "百度网盘",
            "pan.quark.cn": "夸克网盘",
            "123pan.com": "123云盘",
            "lanzoui.com": "蓝奏云",
            "lanzoux.com": "蓝奏云",
            "lanzoub.com": "蓝奏云",
            "lanzouw.com": "蓝奏云",
            "dropbox.com": "Dropbox",
            "drive.google.com": "Google Drive",
            "docs.google.com": "Google 文档",
            "notion.so": "Notion",
            "notion.site": "Notion 站点",
            "yuque.com": "语雀",
            "processon.com": "ProcessOn",
            "figma.com": "Figma",
            "canva.cn": "Canva可画",
            "canva.com": "Canva",
            "shimo.im": "石墨文档",
            "wps.cn": "WPS",
            "kdocs.cn": "金山文档",
            "docs.qq.com": "腾讯文档",
            "zoho.com": "Zoho",
            "slack.com": "Slack",
            "zoom.us": "Zoom",
            "tencentmeeting.com": "腾讯会议",
            "meeting.qq.com": "腾讯会议",
            "voovmeeting.com": "腾讯会议（国际版）",
        },
    },
    {
        "cat": "图床 / 数码 / 硬件 / 工具",
        "desc": "图床/GIF、数码与硬件厂商、手机品牌与工具站",
        "hosts": {
            "imgur.com": "Imgur",
            "giphy.com": "GIPHY",
            "tenor.com": "Tenor",
            "unsplash.com": "Unsplash",
            "pexels.com": "Pexels",
            "mi.com": "小米",
            "xiaomi.com": "小米",
            "huawei.com": "华为",
            "honor.com": "荣耀",
            "oppo.com": "OPPO",
            "vivo.com": "vivo",
            "oneplus.com": "一加",
            "samsung.com": "三星",
            "lenovo.com": "联想",
            "dell.com": "戴尔",
            "hp.com": "惠普",
            "asus.com": "华硕",
            "msi.com": "微星",
            "nvidia.com": "NVIDIA",
            "amd.com": "AMD",
            "intel.com": "Intel",
            "qualcomm.com": "高通",
            "realme.com": "真我",
            "meizu.com": "魅族",
            "coolapk.com": "酷安",
            "wandoujia.com": "豌豆荚",
            "sj.qq.com": "应用宝",
            "12345.cn": "政务服务便民热线",
        },
    },
    {
        "cat": "学习 / 教育 / 医疗 / 招聘",
        "desc": "在线教育、医疗健康与招聘平台",
        "hosts": {
            "icourse163.org": "中国大学MOOC",
            "chaoxing.com": "超星学习通",
            "zhihuishu.com": "智慧树",
            "xuetangx.com": "学堂在线",
            "coursera.org": "Coursera",
            "edx.org": "edX",
            "khanacademy.org": "可汗学院",
            "duolingo.com": "多邻国",
            "dxy.com": "丁香园",
            "dxy.cn": "丁香医生",
            "haodf.com": "好大夫在线",
            "medlive.cn": "医脉通",
            "39.net": "39健康网",
            "zhipin.com": "BOSS直聘",
            "lagou.com": "拉勾",
            "51job.com": "前程无忧",
            "liepin.com": "猎聘",
            "zhaopin.com": "智联招聘",
            "kanzhun.com": "看准网",
            "maimai.cn": "脉脉",
        },
    },
]

# host -> {"name": 网站名称, "desc": 所属大类说明, "cat": 所属大类}
BUILTIN_INDEX: dict = {}
for _g in BUILTIN_GROUPS:
    for _h, _n in _g["hosts"].items():
        BUILTIN_INDEX[_h] = {"name": _n or _h, "desc": _g["desc"], "cat": _g["cat"]}

BUILTIN_GROUPS_N = len(BUILTIN_GROUPS)
BUILTIN_NAMED = len(BUILTIN_INDEX)
BUILTIN_HOSTS = frozenset(BUILTIN_INDEX.keys())

_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def norm_host(s) -> str:
    """把用户输入（URL / 裸域名 / 带路径）规范成小写主域；不合法返回空串。"""
    t = str(s or "").strip()
    if not t:
        return ""
    t2 = t if "://" in t else ("http://" + t)
    try:
        h = (urlparse(t2).hostname or "").strip().lower().strip(".")
    except Exception:  # noqa: BLE001
        return ""
    if h.startswith("www."):
        h = h[4:]
    if not h or ("." not in h and h != "localhost"):
        return ""
    if not _HOST_RE.fullmatch(h):
        return ""
    return h


def _as_bool(v, default: bool = True) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "是", "开", "启用")
    return bool(v)


def coerce_items(value) -> list:
    """把 config / 面板 / 旧文本格式统一成规范条目列表（内置覆盖项只留偏离默认的）。"""
    if isinstance(value, str):
        raw = re.split(r"[\n,，;；、]+", value)
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = []
    out = []
    idx = {}

    def slot(h: str, source: str) -> dict:
        key = (source, h)
        if key in idx:
            return out[idx[key]]
        if source == "builtin":
            it = {"url": h, "source": "builtin", "enabled": True, "hidden": False, "note": ""}
        else:
            it = {"url": h, "source": "custom", "name": "", "desc": "", "enabled": True, "note": ""}
        idx[key] = len(out)
        out.append(it)
        return it

    for x in raw:
        if isinstance(x, str):
            h = norm_host(x)
            if not h:
                continue
            if h in BUILTIN_INDEX:
                slot(h, "builtin")      # 默认启用 → 规范时会被丢掉
            else:
                slot(h, "custom")
            continue
        if not isinstance(x, dict):
            continue
        h = norm_host(x.get("url") or x.get("host") or x.get("domain") or x.get("address") or "")
        if not h:
            continue
        note = str(x.get("note") or "").strip()[:300]
        en = _as_bool(x.get("enabled"), True)
        src = str(x.get("source") or "").strip().lower()
        if src == "builtin" or h in BUILTIN_INDEX:
            it = slot(h, "builtin")
            it["enabled"] = en
            it["hidden"] = _as_bool(x.get("hidden"), False)
            it["note"] = note
            continue
        it = slot(h, "custom")
        if x.get("name") is not None:
            it["name"] = str(x.get("name") or "").strip()[:80]
        if x.get("desc") is not None:
            it["desc"] = str(x.get("desc") or "").strip()[:300]
        it["enabled"] = en
        it["note"] = note
    # 内置覆盖项：只保留真正偏离默认的（停用 / 隐藏 / 有备注），让 config.yaml 干净
    return [it for it in out
            if it["source"] != "builtin" or (not it["enabled"]) or it["hidden"] or it["note"]]


def _entries(cfg) -> list:
    """从完整配置里取规范化后的 link_policy.whitelist。"""
    if not isinstance(cfg, dict):
        return []
    lp = cfg.get("link_policy")
    if not isinstance(lp, dict):
        return []
    return coerce_items(lp.get("whitelist") or [])


def _overrides(entries: list) -> dict:
    return {it["url"]: it for it in entries if it.get("source") == "builtin"}


def whitelist_hosts(cfg) -> set:
    """当前生效的白名单主域集合（只含启用的内置 + 启用的自定义）。"""
    entries = _entries(cfg)
    ov = _overrides(entries)
    hosts = set()
    for h in BUILTIN_HOSTS:
        o = ov.get(h)
        if o is not None and not o.get("enabled", True):
            continue
        hosts.add(h)
    for it in entries:
        if it.get("source") == "custom" and it.get("enabled", True):
            hosts.add(it["url"])
    return hosts


def host_whitelisted(host: str, cfg) -> bool:
    """单个主域是否命中当前生效的白名单（后缀边界匹配，与 _host_match 同口径）。"""
    h = str(host or "").lower().strip(".")
    if not h:
        return False
    pool = whitelist_hosts(cfg)
    start = 0
    while True:
        if h[start:] in pool:
            return True
        j = h.find(".", start)
        if j < 0:
            return False
        start = j + 1


def stats(cfg) -> dict:
    entries = _entries(cfg)
    ov = _overrides(entries)
    b_all = len(BUILTIN_INDEX)
    b_off = [h for h, o in ov.items() if not o.get("enabled", True)]
    b_hidden = [h for h, o in ov.items() if o.get("hidden")]
    b_note = [h for h, o in ov.items() if o.get("note")]
    cus = [it for it in entries if it.get("source") == "custom"]
    c_on = [it for it in cus if it.get("enabled", True)]
    return {
        "builtin_total": b_all,
        "builtin_enabled": b_all - len(b_off),
        "builtin_disabled": len(b_off),
        "builtin_hidden": len(b_hidden),
        "builtin_noted": len(b_note),
        "custom_total": len(cus),
        "custom_enabled": len(c_on),
        "custom_disabled": len(cus) - len(c_on),
        "effective": (b_all - len(b_off)) + len(c_on),
    }


def summary(cfg) -> str:
    st = stats(cfg)
    return (f"内置 {st['builtin_enabled']}/{st['builtin_total']} 启用"
            f"（停用 {st['builtin_disabled']}、隐藏 {st['builtin_hidden']}）"
            f" · 自定义 {st['custom_enabled']}/{st['custom_total']} 启用")


def catalog(cfg) -> dict:
    """面板弹窗用的完整目录：内置（含覆盖状态）+ 自定义 + 统计。"""
    entries = _entries(cfg)
    ov = _overrides(entries)
    builtin = []
    for g in BUILTIN_GROUPS:
        for h, nm in g["hosts"].items():
            o = ov.get(h) or {}
            builtin.append({
                "url": h, "name": nm or h, "desc": g["desc"], "cat": g["cat"],
                "source": "builtin",
                "enabled": bool(o.get("enabled", True)),
                "hidden": bool(o.get("hidden", False)),
                "note": str(o.get("note") or ""),
            })
    custom = [{
        "url": it["url"], "name": it.get("name") or it["url"], "desc": it.get("desc") or "",
        "cat": "用户自定义", "source": "custom",
        "enabled": bool(it.get("enabled", True)), "hidden": False,
        "note": str(it.get("note") or ""),
    } for it in entries if it.get("source") == "custom"]
    return {"builtin": builtin, "custom": custom, "stats": stats(cfg),
            "summary": summary(cfg), "builtin_groups": [
                {"cat": g["cat"], "desc": g["desc"], "n": len(g["hosts"])}
                for g in BUILTIN_GROUPS]}
