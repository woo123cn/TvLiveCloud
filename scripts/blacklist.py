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
}

# 按 URL 子串拦截（直接写死字符串即可）
BLOCKED_KEYWORDS = [
    # "some-bad-domain.com/path",
]

# 按正则拦截（更灵活，可只拦某个路径模式）
BLOCKED_URL_PATTERNS = [
    # re.compile(r"/jishi/cp\d+", re.I),
]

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
