#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
★ 手动黑名单（垃圾源 / 错台源 / 广告源统一拦截）★
================================================================
用法：发现垃圾地址后，把它的 IP 或域名填进下面对应的列表，保存即可。
     脚本每次运行都会自动加载本文件，命中的源在抓取阶段就被剔除，
     不会进入 channels.json；已应用专属源（override）也会再过滤一道。

三种拦截方式（按需要任选，一般填 BLOCKED_HOSTS 即可）：
  1) BLOCKED_HOSTS        —— 按主机名 / IP 拦截，自动忽略端口和大小写，
                             填域名会连同其子域一起拦截。
                             例："38.75.136.137"、"bad.example.com"
  2) BLOCKED_KEYWORDS     —— 按 URL 子串拦截（写死字符串，最简单）。
                             例："evil.com/adpush"
  3) BLOCKED_URL_PATTERNS —— 按正则拦截（更细粒度，可只拦某条路径）。
                             例：re.compile(r"/jishi/cp\\d+", re.I)

不确定用哪种时，直接把 IP 或域名丢进 BLOCKED_HOSTS 即可。
"""

import re
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# ★★★ 手动拦截区：以后新增垃圾地址，只改这里 ★★★
# ---------------------------------------------------------------------------

# 按主机 / IP 拦截（忽略端口、大小写；填域名会连同子域一起拦）
BLOCKED_HOSTS = {
    "38.75.136.137",   # 2026-12-18：混入多个频道的广告垃圾源，播放时插入第三方广告视频
    # ↓ 2026-12-20：批量聚合站 IP，一个 IP 挂几十个频道、定时插播第三方广告（与频道内容无关）
    "45.192.97.170",   # /play/265XXX.m3u8 批量编号，一个 IP 挂 21 个频道，广告高危
    "8.138.7.223",     # /so/tool/live/ 聚合站
    "173.208.212.130", # /720p|1080p/ 批量聚合站
    "198.204.228.26",  # /live/cctvXX.m3u8 聚合站
    "192.151.150.154", # /live/ 聚合站
    "63.141.230.178",  # /gslb/zbdq5.m3u8?id= 同一个 URL 靠参数换频道，典型聚合站
    "122.136.195.178", # /hls/NN/index.m3u8 批量编号
    "222.89.19.39",    # /hls/NN/index.m3u8 批量编号
    "222.223.41.27",   # /hls/NN/index.m3u8 批量编号
    "119.39.9.8",      # /tsfile/live/ 无 txiptv 签名，来源可疑
    "218.84.35.38",    # /m3u8/live/ 聚合站
    "112.27.5.218",    # /tsfile/live/faacts/ 无签名，可疑
    "live.264788.xyz", # 2026-12-20：假"山西卫视"引流源，画面为盗版警告+Telegram二维码，非真实直播
}

# 按 URL 子串拦截（直接写死字符串即可）
BLOCKED_KEYWORDS = [
    "/so/tool/live/",        # 聚合站批量路径
    "/gslb/zbdq5.m3u8",      # 一个 URL 靠 id 参数换频道的聚合站
]

# 按正则拦截（更灵活，可只拦某个路径模式）
BLOCKED_URL_PATTERNS = [
    re.compile(r"/jishi/cp\d+", re.I),           # 河北 IPTV 错台源
    re.compile(r"/play/\d{5,7}\.m3u8", re.I),    # /play/数字编号.m3u8 批量聚合站
    re.compile(r"/hls/\d{1,3}/index\.m3u8", re.I),  # /hls/数字/index.m3u8 批量编号聚合站
    re.compile(r"/so/tool/live/\d+", re.I),      # /so/tool/live/时间戳编号
]

# ---------------------------------------------------------------------------
# ★ 精确白名单：即使主机命中黑名单，这些 URL 也强制放行 ★
# 用途：同一 IP 上无签名版本是垃圾源，但带官方签名的版本是核实过的真源
#       （例：119.39.9.8 无签名版本插广告，带 key=txiptv 签名的是真山西卫视）
# ---------------------------------------------------------------------------
ALLOWLIST_EXACT = {
    "http://119.39.9.8:9901/tsfile/live/0118_1.m3u8?key=txiptv&playlive=1&authid=0",  # 真山西卫视（2026-12-20 抓帧核实台标）
}

# ---------------------------------------------------------------------------
# 以下为匹配逻辑，一般无需修改。
# ---------------------------------------------------------------------------

_PATTERNS_CACHE = None


def _compiled_patterns():
    global _PATTERNS_CACHE
    if _PATTERNS_CACHE is None:
        _PATTERNS_CACHE = []
        for p in BLOCKED_URL_PATTERNS:
            _PATTERNS_CACHE.append(p if hasattr(p, "search") else re.compile(p, re.I))
    return _PATTERNS_CACHE


def is_blacklisted(url):
    """检查 URL 是否命中手动黑名单。命中返回原因字符串，否则返回 None。"""
    # 精确白名单优先：核实过的真源直接放行，不受 IP 黑名单影响
    if url in ALLOWLIST_EXACT:
        return None

    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""

    # 主机 / IP 精确匹配 + 子域匹配
    for b in BLOCKED_HOSTS:
        b = str(b).strip().lower()
        if not b:
            continue
        if host == b or host.endswith("." + b):
            return "host=" + b

    low = url.lower()
    for kw in BLOCKED_KEYWORDS:
        if kw and str(kw).lower() in low:
            return "keyword=" + str(kw)

    for p in _compiled_patterns():
        if p.search(url):
            return "pattern=" + p.pattern

    return None
