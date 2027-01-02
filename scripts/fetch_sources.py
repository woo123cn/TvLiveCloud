#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
直播源聚合与每日校验脚本（v3：音轨校验 + 官方源优先）
================================================================
职责：
  1. 从多个公开播放列表中抓取直播源（支持任意 M3U 源扩展）；
  2. 按频道归类为「中央台 / 各省频道」，只保留中国大陆中央/省级频道；
  3. 用 ffprobe 真实探测每条流的【分辨率 + 音轨】，只保留 720P 及以上、
     且带电视可解码音轨（AAC/MP3/Opus 等）的源；
     —— 无音轨、MP2/AC3/DTS 等电视常见无声编码一律剔除，根治「有画面没声音」；
  4. 官方 CDN 源（央视 shangyan、各省台自建 CDN）优先排序，聚合杂源降为备用，
     并加入错台源黑名单，减少「频道显示与画面不一致」；
  5. 验证失效时，下次运行会从源池重新抓取补充（无状态、幂等、可重复运行）；
  6. 输出结构化 channels.json，供 Android TV 客户端启动时下载。

运行：
  python3 fetch_sources.py                       # 使用内置源
  python3 fetch_sources.py --extra a.m3u         # 追加自定义源
  python3 fetch_sources.py --min-height 1080     # 提高清晰度门槛

依赖：Python 3.8+ 标准库 + ffprobe（ffmpeg 套件）。无需 pip 依赖。
"""

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlparse

from channel_map import classify, classify_by_name, channel_key
from blacklist import is_blacklisted  # 手动黑名单（垃圾源/广告源统一拦截，见 blacklist.py）

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT_PATH = os.path.join(ROOT, "data", "channels.json")

# ---------------------------------------------------------------------------
# 直播源源池。可自由增删；每行是一个 M3U 播放列表地址。
# 说明：本脚本只聚合「公开可访问」的频道索引，不存储任何视频内容本身。
# ---------------------------------------------------------------------------
DEFAULT_SOURCES = [
    # 国内每日自检源：每条带 response-time，多个备用线路（优先使用）
    "https://raw.githubusercontent.com/best-fan/iptv-sources/main/cn_cctv_status.m3u8",
    "https://raw.githubusercontent.com/best-fan/iptv-sources/main/cn_province_status.m3u8",
    # 精选央视/卫视源池（官方 CDN 占比高，作为补充）
    "https://huggingface.co/datasets/junwen-yang/iptv-cctv/resolve/main/cctv.m3u",
    # 国际社区源：作为补充，部分源在国内访问不稳定，由 ffprobe 校验后决定去留
    "https://iptv-org.github.io/iptv/countries/cn.m3u",
    "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/cn.m3u",
    # 可在下方追加你自己的 M3U 订阅地址（例如运营商 / 自建源）：
    # "https://example.com/my_channels.m3u",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
}

PROBE_TIMEOUT = 9           # 单条流探测超时（秒，音轨探测略慢）
MAX_WORKERS = 12            # 并发探测线程数，避免云端构建机过载
MAX_CANDIDATES_PER_CHANNEL = 3  # 探测前每个频道最多保留的候选源
PROBE_BUDGET_SEC = 240      # 全部探测总时间上限（秒），超时立即收尾
MAX_URLS_PER_CHANNEL = 3    # 每个频道最多保留的备用源数量
RES_RE = re.compile(r"(\d{3,4})[x,](\d{3,4})")

# ---------------------------------------------------------------------------
# 音轨白名单 / 黑名单
# 电视（尤其小米/国产 Android TV）通常只硬解 AAC/MP3/Opus。
# ---------------------------------------------------------------------------
AUDIO_OK_CODECS = {"aac", "mp3", "opus", "vorbis", "flac", "alac"}
AUDIO_BAD_CODECS = {
    "mp2", "mp1", "ac3", "eac3", "dts", "dtshd", "dts-hd", "truehd",
    "aac_latm", "g711a", "g711u", "pcm_s16le", "pcm_s24le",
}

# ---------------------------------------------------------------------------
# 官方 CDN 域名：命中即视为「官方源」，排序时优先，可信度更高、不易错台。
# ---------------------------------------------------------------------------
OFFICIAL_HOSTS = (
    "cmsrict.com",        # 央视 shangyan-livod-cdn（G_CCTV-XX-HQ）
    "cctv.com", "cntv.cn", "yangshipin.cn", "volcfcdn.com", "bdydns.com",  # 央视/佰视睿 CDN
    "cztv.com",           # 浙江卫视
    "mgtv.com",           # 湖南芒果 TV
    "iqilu.com",          # 山东齐鲁
    "sctv.com",           # 四川
    "hebtv.com",          # 河北
    "bestv.cn",           # 百视通/东方卫视
    "nmtv.cn",            # 内蒙古
    "wsrtv.com.cn",       # 山西
    "gztv.com",           # 广州
    "hndt.com",           # 河南大象
    "kcdnvip.com", "jdshipin.com", "zohi.tv", "lanzhousobey.cn",
)

# ---------------------------------------------------------------------------
# ★ 可信源白名单（2026-12-20 新增，防广告/欺诈）★
# 背景：多个聚合站 IP 定时在频道里插播第三方广告视频，与频道内容无关，
#       静态抓帧抓不到、换 IP 黑名单也挡不住。根治办法：只收可信源。
# 规则：一条源必须满足下列之一才进入（STRICT_TRUSTED=True 时强制）：
#   (a) 主机名命中官方 CDN 域名后缀 TRUSTED_HOSTS；
#   (b) 命中运营商 IPTV 特征：tsfile/live 且带 key=txiptv 签名，或 /PLTV/ 路径；
#   (c) 人工核实过的专属源（CHANNEL_SOURCE_OVERRIDES / 官方补位源）。
# ---------------------------------------------------------------------------
STRICT_TRUSTED = True
TRUSTED_HOSTS = (
    # 央视官方 CDN
    "cmsrict.com", "cctv.com", "cntv.cn", "yangshipin.cn", "volcfcdn.com", "bdydns.com",
    # 各省台自建 CDN / 官方域名
    "cztv.com", "mgtv.com", "iqilu.com", "sctv.com", "hebtv.com", "bestv.cn", "nmtv.cn",
    "wsrtv.com.cn", "gztv.com", "hndt.com", "sun0769.com", "lzr.com.cn", "ycrmt.cn",
    "hnntv.cn", "yntv.net", "vtibet.cn", "vzan.com", "cdn-redge.media",
    "iyb983.cn", "iybtv.cn", "kcdnvip.com", "jdshipin.com", "zohi.tv", "lanzhousobey.cn",
    "xiaomidadi.cn",
)


def is_trusted(url):
    """判断是否可信源（官方CDN 或 运营商IPTV签名源）。"""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if any(host == h or host.endswith("." + h) for h in TRUSTED_HOSTS):
        return True
    low = url.lower()
    # 运营商 IPTV：tsfile/live 带 txiptv 签名，或移动 PLTV 路径
    if "tsfile/live" in low and "key=txiptv" in low:
        return True
    if "/pltv/" in low:
        return True
    return False


# 已知「有画面无音轨」的源主机（实测为纯视频流，电视上无声）。
# 这些源即使探测读不到流也绝不能进兜底，直接拉黑。
NO_AUDIO_HOSTS = {
    "107.150.60.122", "74.91.26.218", "go.bkpcp.top",
}

# 已知错台/异常源特征：命中即整条剔除。
# jishi/cpN：河北 IPTV 的 jishi 聚合源，实测经常挂到 CCTV-13 等频道下但播的是别的台。
SUSPICIOUS_URL_PATTERNS = [
    re.compile(r"/jishi/cp\d+", re.I),
]

# ---------------------------------------------------------------------------
# 频道专属源（人工核实过的稳定源，按频道名匹配）。
# 用途：某些频道全网公开源稀缺或音轨特殊，常规抓取+过滤会误杀，这里强制指定。
#  - 湖北卫视：全网公开源均为 MP2 单音轨，常规音轨过滤会剔除；客户端 v2.0 起
#    已内置 FFmpeg 软解（可解 MP2），故此处放行并指定实测稳定的源。
#  - 辽宁卫视：cmsrict 官方 AAC 源为主，追加一条实测 AAC 备用源，双保险。
# 说明：source 是否真正可用由电视端播放器兜底；这里仅保证「放进去、排最前」。
# ---------------------------------------------------------------------------
CHANNEL_SOURCE_OVERRIDES = {
    "湖北卫视": {
        "urls": [
            "http://112.123.243.37:50085/tsfile/live/1001_1.m3u8?key=txiptv&playlive=0&authid=0",
            "http://59.39.89.130:60901/tsfile/live/0125_12.m3u8?key=txiptv&playlive=1&authid=0",
            "http://45.192.97.170:8880/play/1602.m3u8",
        ],
        "resolution": "1080p",
        "verified": True,       # 客户端 v2.0 可软解 MP2，标记为可用
        "skip_audio_filter": True,
    },
    "辽宁卫视": {
        "urls": [
            "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_LIAONING-HQ/G_LIAONING-HQ.m3u8",
            "http://116.77.33.98:44330/tsfile/live/0121_1.m3u8?key=txiptv&playlive=0&authid=0",
        ],
        "resolution": "1080p",
        "verified": True,
    },
    # 2026-12-20：白名单清掉聚合站源后，用央视官方 CDN 给这些频道补位（实测 AAC 1080p）
    "CCTV-13": {"urls": ["http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-13-HQ/G_CCTV-13-HQ.m3u8"], "resolution": "1080p", "verified": True},
    "东方卫视": {"urls": ["http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_DONGFANG-HQ/G_DONGFANG-HQ.m3u8"], "resolution": "1080p", "verified": True},
    "北京卫视": {"urls": ["http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_BEIJING-HQ/G_BEIJING-HQ.m3u8"], "resolution": "1080p", "verified": True},
    "江苏卫视": {"urls": ["http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_JIANGSU-HQ/G_JIANGSU-HQ.m3u8"], "resolution": "1080p", "verified": True},
    "广东卫视": {"urls": ["http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_GUANGDONG-HQ/G_GUANGDONG-HQ.m3u8"], "resolution": "1080p", "verified": True},
    # 2026-12-20：原 cmsrict G_SHANXI-HQ 实为陕西卫视（错台），改真山西卫视（带 txiptv 签名，抓帧核实台标）。
    # replace=True：只用下面核实的真源，不接收上游误标注的 G_SHANXI-HQ 备用源
    #   （G_SHANXI-HQ 是陕西卫视的正牌源，不能全局拉黑，否则误杀陕西卫视；只在山西卫视这里排除）。
    "山西卫视": {"urls": ["http://119.39.9.8:9901/tsfile/live/0118_1.m3u8?key=txiptv&playlive=1&authid=0"], "resolution": "1080p", "verified": True, "replace": True},
    "甘肃卫视": {"urls": ["http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_GANSU-HQ/G_GANSU-HQ.m3u8"], "resolution": "1080p", "verified": True},
}

# ---------------------------------------------------------------------------
# 央视官方保底种子（广电总台 CDN cmsrict.com，实测 1080P / H.264 / AAC）
# 背景：上游公开源池每日波动，个别央视台的官方源可能某天从抓取结果里消失，
#       导致电视端「中央台频道不见了」。这里内置全部 17 个央视台官方源，
#       在 collect 之后强制并入候选池：归入「中央台」、参与真实画质/音轨校验，
#       且官方源置顶，彻底不受上游源池波动影响。
# 格式：(channel_key, 规范频道名, 官方源 URL)
# ---------------------------------------------------------------------------
CCTV_GUARANTEED_SEEDS = [
    ("CCTV1", "CCTV-1 综合", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-1-HQ/G_CCTV-1-HQ.m3u8"),
    ("CCTV2", "CCTV-2 财经", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-2-HQ/G_CCTV-2-HQ.m3u8"),
    ("CCTV3", "CCTV-3 综艺", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-3-HQ/G_CCTV-3-HQ.m3u8"),
    ("CCTV4", "CCTV-4", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-4-HQ/G_CCTV-4-HQ.m3u8"),
    ("CCTV5", "CCTV-5", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-5-HQ/G_CCTV-5-HQ.m3u8"),
    ("CCTV5Plus", "CCTV-5+ 体育赛事", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-5PLUS/G_CCTV-5PLUS.m3u8"),
    ("CCTV6", "CCTV-6 电影", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-6-HQ/G_CCTV-6-HQ.m3u8"),
    ("CCTV7", "CCTV-7 国防军事", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-7-HQ/G_CCTV-7-HQ.m3u8"),
    ("CCTV8", "CCTV-8 电视剧", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-8-HQ/G_CCTV-8-HQ.m3u8"),
    ("CCTV9", "CCTV-9 纪录", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-9-HQ/G_CCTV-9-HQ.m3u8"),
    ("CCTV10", "CCTV-10 科教", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-10-HQ/G_CCTV-10-HQ.m3u8"),
    ("CCTV11", "CCTV-11 戏曲", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-11-HQ/G_CCTV-11-HQ.m3u8"),
    ("CCTV12", "CCTV-12 社会与法", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-12-HQ/G_CCTV-12-HQ.m3u8"),
    ("CCTV13", "CCTV-13 新闻", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-13-HQ/G_CCTV-13-HQ.m3u8"),
    ("CCTV14", "CCTV-14 少儿", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-14-HQ/G_CCTV-14-HQ.m3u8"),
    ("CCTV15", "CCTV-15 音乐", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-15-HQ/G_CCTV-15-HQ.m3u8"),
    ("CCTV17", "CCTV-17 农业农村", "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-17-HQ/G_CCTV-17-HQ.m3u8"),
]


def inject_guaranteed_cctv(by_key):
    """把央视官方保底源并入候选池，确保中央台不因上游源池波动而缺失。"""
    added = 0
    for key, name, url in CCTV_GUARANTEED_SEEDS:
        if is_blacklisted(url):
            continue
        ch = by_key.get(key)
        if ch is None:
            ch = {
                "id": key, "name": name, "province": "",
                "logo": "", "category": "cctv", "sources": [],
            }
            by_key[key] = ch
            added += 1
        else:
            # 归正分类：确保是中央台、规范名称
            ch["category"] = "cctv"
            ch["province"] = ""
            ch["name"] = name
        if not any(s["url"] == url for s in ch["sources"]):
            ch["sources"].insert(0, {
                "url": url, "nominal": 1080, "response_ms": 0,
                "official": True, "hd": True,
            })
    log(f"央视官方保底种子：新增 {added} 个频道，共保底 {len(CCTV_GUARANTEED_SEEDS)} 个中央台")
    return added


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def is_official(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in OFFICIAL_HOSTS)


# 手动黑名单本次运行累计拦截条数（仅用于日志/统计，不影响过滤逻辑）
BLACKLIST_HITS = []
# 可信源白名单本次运行累计过滤条数（聚合站/杂源）
TRUSTED_FILTERED = []


def is_suspicious(url):
    # 手动黑名单优先拦截（垃圾源/广告源/错台源，统一在 blacklist.py 维护）
    reason = is_blacklisted(url)
    if reason:
        BLACKLIST_HITS.append((url, reason))
        return True
    if any(p.search(url) for p in SUSPICIOUS_URL_PATTERNS):
        return True
    try:
        host = (urlparse(url).hostname or "").lower()
        if host in NO_AUDIO_HOSTS:
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# 抓取 & 解析
# ---------------------------------------------------------------------------
def fetch_m3u(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=40) as resp:
        data = resp.read().decode("utf-8", errors="ignore")
    if "#EXTM3U" not in data:
        raise ValueError("不是合法的 M3U 内容")
    return data


def parse_m3u(text):
    """返回 [{name, tvg_id, tvg_name, logo, group, response_ms, url}, ...]"""
    items = []
    cur = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            tvg_id = (re.search(r'tvg-id="([^"]*)"', line) or [None, ""])[1]
            tvg_name = (re.search(r'tvg-name="([^"]*)"', line) or [None, ""])[1]
            logo = (re.search(r'tvg-logo="([^"]*)"', line) or [None, ""])[1]
            group = (re.search(r'group-title="([^"]*)"', line) or [None, ""])[1]
            rt = re.search(r'response-time="(\d+)ms"', line)
            response_ms = int(rt.group(1)) if rt else 99999
            name = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            cur = {"name": name, "tvg_id": tvg_id, "tvg_name": tvg_name,
                   "logo": logo, "group": group, "response_ms": response_ms}
        elif cur and line and not line.startswith("#"):
            item = dict(cur)
            item["url"] = line
            items.append(item)
            cur = None
    return items


def nominal_height(name):
    """读取名义分辨率：支持 (1080p)、[1080]、[1080][S] 等格式。"""
    m = re.search(r"\((\d{3,4})[pi]\)", name or "")
    if not m:
        m = re.search(r"\[(\d{3,4})\]", name or "")
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------------------
# ffprobe 真实校验：分辨率 + 音轨
# ---------------------------------------------------------------------------
def _probe_once(url):
    """单次 ffprobe 探测，返回 (height, width, audio_ok, audio_codec, has_stream)。"""
    cmd = [
        "ffprobe", "-v", "error", "-show_streams", "-of", "json",
        "-rw_timeout", "8000000", "-probesize", "2000000",
        url,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT)
        info = json.loads(r.stdout)
        streams = info.get("streams", [])
        v = next((s for s in streams if s.get("codec_type") == "video"), None)
        h = w = 0
        if v:
            h = int(v.get("height") or 0)
            w = int(v.get("width") or 0)
        audios = [s for s in streams if s.get("codec_type") == "audio"]
        codec = (audios[0].get("codec_name") or "").lower() if audios else ""
        audio_ok = bool(codec) and codec in AUDIO_OK_CODECS
        return h, w, audio_ok, codec, bool(v)
    except Exception:
        return 0, 0, False, "", False


def probe_stream(url):
    """
    返回 (height, width, audio_ok, audio_codec, has_stream)。
      - height/width：真实视频分辨率，探测失败为 0；
      - audio_ok：是否存在电视可解码的音轨（无音轨或不兼容编码均为 False）；
      - audio_codec：探测到的音频编码名（用于日志/统计）；
      - has_stream：是否成功读到至少一条视频流（用于区分「探测失败」与「真无音轨」）。

    官方 CDN 源若出现「有视频流、没读到音轨」，多为 CDN 瞬时抖动或半截响应，
    隔 1 秒复探一次，避免把正常央视/卫视源误判为无音轨源而整台剔除。
    """
    res = _probe_once(url)
    if is_official(url) and res[4] and not res[2]:
        time.sleep(1)
        retry = _probe_once(url)
        # 复探拿到音轨，或复探完全无流（说明首次是半截响应），采用复探结果
        if retry[2] or not retry[4]:
            return retry
    return res


# ---------------------------------------------------------------------------
# 聚合 + 分类 + 排序
# ---------------------------------------------------------------------------
def collect(sources, min_height):
    by_key = {}
    seen_urls = set()
    fetched = 0
    for src in sources:
        try:
            text = fetch_m3u(src)
            fetched += 1
            log(f"抓取成功: {src}")
        except Exception as e:
            log(f"抓取失败: {src} -> {e}")
            continue

        for item in parse_m3u(text):
            url = item["url"]
            if not url.startswith(("http://", "https://")):
                continue
            if url in seen_urls:
                continue
            # 错台源/广告源特征，直接剔除
            if is_suspicious(url):
                continue
            # 可信源白名单：只保留官方CDN/运营商源，挡掉定时插播广告的聚合站杂源
            if STRICT_TRUSTED and not is_trusted(url):
                TRUSTED_FILTERED.append(url)
                continue
            nom = nominal_height(item["name"]) or nominal_height(item.get("tvg_name", ""))
            # 名义分辨率低于门槛的直接淘汰（576p/540p/480p 等）
            if 0 < nom < min_height:
                continue

            if item["tvg_id"]:
                category, cn_name, province = classify(item["tvg_id"], item["name"])
                key = channel_key(item["tvg_id"])
            else:
                category, cn_name, province, key = classify_by_name(item["name"], item["group"])
            if not category or not key:
                continue
            seen_urls.add(url)
            ch = by_key.setdefault(key, {
                "id": key, "name": cn_name, "province": province,
                "logo": item["logo"], "category": category, "sources": [],
            })
            ch["sources"].append({
                "url": url,
                "nominal": nom,
                "response_ms": item.get("response_ms", 99999),
                "official": is_official(url),
                "hd": "HD" in item["name"] or "1080" in item["name"] or "2160" in item["name"],
            })

    # 探测前先裁剪候选源：官方优先、响应快的优先，避免云端构建耗时过长
    for ch in by_key.values():
        ch["sources"] = sorted(
            ch["sources"],
            key=lambda s: (0 if s["official"] else 1, s.get("response_ms", 99999)),
        )[:MAX_CANDIDATES_PER_CHANNEL]

    log(f"共抓取 {fetched}/{len(sources)} 个源，得到 {len(by_key)} 个候选频道")
    return by_key


def verify(by_key, min_height):
    """并发探测候选源；带总时间上限，超时后未探测源按名义分辨率处理。"""
    jobs = []
    for ch in by_key.values():
        for s in ch["sources"]:
            jobs.append((ch, s))
    log(f"开始 ffprobe 校验 {len(jobs)} 条流（并发 {MAX_WORKERS}，总上限 {PROBE_BUDGET_SEC} 秒）...")

    def work(pair):
        ch, s = pair
        h, w, audio_ok, codec, has_stream = probe_stream(s["url"])
        return ch, s, h, w, audio_ok, codec, has_stream

    ok = 0
    done = 0
    deadline = time.monotonic() + PROBE_BUDGET_SEC
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
    futures = {ex.submit(work, pair): pair for pair in jobs}
    try:
        for fut in concurrent.futures.as_completed(futures, timeout=PROBE_BUDGET_SEC):
            ch, s, h, w, audio_ok, codec, has_stream = fut.result()
            s["real_height"] = h
            s["real_width"] = w
            s["audio_ok"] = audio_ok
            s["audio_codec"] = codec
            s["has_stream"] = has_stream
            # 关键：真实校验通过 = 分辨率达标 且 音轨可解码
            s["verified"] = (h >= min_height) and audio_ok
            if s["verified"]:
                ok += 1
            done += 1
            if done % 25 == 0:
                remain = max(0, int(deadline - time.monotonic()))
                log(f"探测进度 {done}/{len(jobs)}，已通过 {ok}，剩余预算 {remain} 秒")
    except concurrent.futures.TimeoutError:
        log(f"探测达到总时间上限（{PROBE_BUDGET_SEC} 秒），停止等待剩余流")
    finally:
        for fut in futures:
            fut.cancel()
        ex.shutdown(wait=False, cancel_futures=True)

    log(f"校验完成：实际探测 {done}/{len(jobs)} 条，其中 {ok} 条达 {min_height}P 且音轨可解码")
    return ok


def ensure_guaranteed_cctv(channels):
    """
    央视官方保底种子兜底：确保 17 个中央台永不因单次探测抖动而缺失。

    背景：finalize() 的音轨/分辨率过滤可能把瞬时探测失败的官方源一并剔除
    （2027-01-01 那次构建即因此丢了 CCTV-1/7/10/14）。这里在结果组装完毕后
    按 CCTV_GUARANTEED_SEEDS 复核：若某央视台缺失或不含保底官方源，则补建/
    置顶该官方源（仍过黑名单，避免人工拉黑失效）。
    """
    restored = []
    for key, name, url in CCTV_GUARANTEED_SEEDS:
        if is_blacklisted(url):
            continue
        target = None
        for c in channels["cctv"]:
            if c["id"] == key or c["name"] == name:
                target = c
                break
        if target is None:
            target = {
                "id": key, "name": name, "province": "", "logo": "",
                "resolution": "1080p", "verified": True, "urls": [],
            }
            channels["cctv"].append(target)
            restored.append(name)
        if url not in target["urls"]:
            target["urls"].insert(0, url)
            target["urls"] = target["urls"][:MAX_URLS_PER_CHANNEL]
        target["verified"] = True
    if restored:
        log("央视保底兜底恢复: " + ", ".join(restored))
    return restored


def finalize(by_key, min_height):
    """为每个频道挑选可用源并组装最终 JSON 结构。"""
    channels = {"cctv": [], "province": []}
    total_urls = 0
    verified_channels = 0
    removed_audio_sources = 0

    for ch in by_key.values():
        srcs = ch["sources"]
        # 音轨不达标的源（明确探测到视频流但无可用音轨 / 编码不兼容）一律剔除，
        # 不进入 good 也不进入 fallback —— 从根上避免「有画面没声音」。
        audio_bad = [s for s in srcs if s.get("has_stream") and not s.get("audio_ok")]
        removed_audio_sources += len(audio_bad)
        usable = [s for s in srcs if not (s.get("has_stream") and not s.get("audio_ok"))]

        good = [s for s in usable if s.get("verified")]
        # fallback 仅限：未探测到（超时/读不到流）但名义分辨率达标的【官方源】。
        # 非官方的探测失败源一律不进兜底——它们多为运营商 PLTV / 杂源，
        # 实测大量是无音轨的纯视频流，放进兜底会造成「有画面没声音」。
        # 官方 CDN 源可信、通常为 AAC、不易错台，即使偶发探测失败也可作为备用。
        fallback = [s for s in usable
                    if not s.get("verified") and not s.get("has_stream")
                    and s["nominal"] >= min_height and s.get("official")]
        chosen = (good + fallback)[:MAX_URLS_PER_CHANNEL]
        if not chosen:
            continue
        # 排序：verified 优先 > 官方源优先 > 真实分辨率高 > 响应快
        chosen.sort(key=lambda s: (
            0 if s.get("verified") else 1,
            0 if s.get("official") else 1,
            -(s.get("real_height") or s["nominal"]),
            s.get("response_ms", 99999),
        ))
        best = good[0] if good else chosen[0]
        resolution = f"{best.get('real_height') or best['nominal']}p"
        channel_obj = {
            "id": ch["id"],
            "name": ch["name"],
            "province": ch["province"],
            "logo": ch["logo"],
            "resolution": resolution,
            "verified": bool(good),
            "urls": [s["url"] for s in chosen],
        }
        channels[ch["category"]].append(channel_obj)
        total_urls += len(chosen)
        if good:
            verified_channels += 1

    def sort_key(c):
        nums = re.findall(r"\d+", c["id"])
        n = int(nums[0]) if nums else 999
        return (0, n, c["name"]) if c["province"] == "" and c["id"].startswith(("CCTV", "CETV", "CHC")) \
            else (1, c["province"], c["name"])

    # ------------------------------------------------------------------
    # 应用频道专属源覆盖：按频道名匹配，强制注入人工核实过的稳定源。
    # 若该频道已被常规过滤剔除（如湖北卫视因 MP2 被剔除），则重新补建。
    # ------------------------------------------------------------------
    applied_overrides = []
    for name, ov in CHANNEL_SOURCE_OVERRIDES.items():
        target = None
        for cat_name in ("cctv", "province"):
            for c in channels[cat_name]:
                if c["name"] == name or name in c["name"]:
                    target = c
                    break
            if target:
                break
        if target is None:
            # 频道被剔除，补建（归入各省频道）
            target = {
                "id": "OVERRIDE_" + name,
                "name": name,
                "province": name.replace("卫视", ""),
                "logo": "",
                "resolution": ov.get("resolution", "1080p"),
                "verified": True,
                "urls": [],
            }
            channels["province"].append(target)
        # 覆盖源置顶，其余源去重后接在后面；专属源也要过一遍手动黑名单，
        # 防止人工填的源里混进已被拉黑的垃圾地址。
        merged = [u for u in ov["urls"] if not is_blacklisted(u)]
        if not ov.get("replace"):
            for u in target.get("urls", []):
                if u not in merged:
                    merged.append(u)
        target["urls"] = merged[:MAX_URLS_PER_CHANNEL]
        target["resolution"] = ov.get("resolution", target.get("resolution", "1080p"))
        if ov.get("verified"):
            target["verified"] = True
        applied_overrides.append(f"{name}({len(target['urls'])}条)")

    # 最后一道保险：17 个央视官方保底种子强制到位，杜绝单次探测误杀导致掉台
    ensure_guaranteed_cctv(channels)

    channels["cctv"].sort(key=sort_key)
    channels["province"].sort(key=lambda c: (c["province"], c["name"]))

    if applied_overrides:
        log("已应用专属源频道: " + ", ".join(applied_overrides))

    doc = {
        "version": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": "TvLiveCloud-v6",
        "min_resolution": min_height,
        "categories": [
            {"id": "cctv", "name": "中央台", "channels": channels["cctv"]},
            {"id": "province", "name": "各省频道", "channels": channels["province"]},
        ],
        "stats": {
            "source_lists": len(DEFAULT_SOURCES),
            "cctv_channels": len(channels["cctv"]),
            "province_channels": len(channels["province"]),
            "verified_channels": sum(1 for cat in channels.values() for c in cat if c.get("verified")),
            "total_urls": sum(len(c["urls"]) for cat in channels.values() for c in cat),
            "removed_audio_sources": removed_audio_sources,
            "blacklist_blocked": len(BLACKLIST_HITS),
            "untrusted_filtered": len(TRUSTED_FILTERED),
            "trusted_policy": "only official CDN & signed ISP sources; ad-injecting aggregators blocked",
            "audio_policy": "drop no-audio tracks; MP2 allowed for channels with client FFmpeg soft-decode (see CHANNEL_SOURCE_OVERRIDES)",
            "priority": "official CDN first; suspicious sources blacklisted; per-channel overrides applied",
        },
    }
    return doc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-height", type=int, default=720, help="最低清晰度（默认 720）")
    ap.add_argument("--extra", action="append", default=[], help="追加 M3U 源，可多次指定")
    ap.add_argument("--out", default=OUT_PATH, help="输出文件路径")
    args = ap.parse_args()

    sources = DEFAULT_SOURCES + args.extra
    by_key = collect(sources, args.min_height)
    if not by_key:
        log("警告：未获取到任何频道，保留已有 channels.json（若有）")
        return 0
    inject_guaranteed_cctv(by_key)
    verify(by_key, args.min_height)
    doc = finalize(by_key, args.min_height)

    # 保护：若通过真实校验的频道过少，判定为源异常，不覆盖已有数据
    verified_count = doc["stats"]["verified_channels"]
    if verified_count < 10:
        log(f"警告：仅 {verified_count} 个频道通过校验，疑似源异常，保留已有数据")
        return 0

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    s = doc["stats"]
    log(f"已写出 {args.out}")
    log(f"中央台 {s['cctv_channels']} / 各省 {s['province_channels']} 个频道，"
        f"其中 {s['verified_channels']} 个通过校验，共 {s['total_urls']} 条备用源；"
        f"剔除无音轨/不兼容源 {s['removed_audio_sources']} 条；"
        f"黑名单拦截 {s['blacklist_blocked']} 条；"
        f"非可信源过滤 {s['untrusted_filtered']} 条")
    if BLACKLIST_HITS:
        for u, reason in BLACKLIST_HITS:
            log(f"  [黑名单拦截] {reason} -> {u[:80]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
