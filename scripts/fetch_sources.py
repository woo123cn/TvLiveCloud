#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
直播源聚合与每日校验脚本
================================================================
职责：
  1. 从多个公开播放列表中抓取直播源（支持任意 M3U 源扩展）；
  2. 按频道归类为「中央台 / 各省频道」，只保留中国大陆中央/省级频道；
  3. 用 ffprobe 真实探测每条流的分辨率，仅保留 720P 及以上清晰度的源；
  4. 【v2 新增】探测音频编码，剔除 MP2/AC3/DTS 等国产电视不支持的音频，
     解决「有画面没声音」；某频道全部源音频不兼容则剔除该频道；
  5. 【v2 新增】通用流/错台黑名单，剔除被错标的共享流（如 jishi/cpN），
     解决「线路内容与频道不符」；
  6. 验证失效时，下次运行会从源池重新抓取补充（无状态、幂等、可重复运行）；
  7. 输出结构化 channels.json，供 Android TV 客户端启动时下载。

运行：
  python3 fetch_sources.py                 # 使用内置源
  python3 fetch_sources.py --extra a.m3u   # 追加自定义源
  python3 fetch_sources.py --min-height 1080   # 提高清晰度门槛
  python3 fetch_sources.py --keep-bad-audio   # 【v2】保留不兼容音频源（调试用，默认剔除）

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

from channel_map import classify, classify_by_name, channel_key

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

PROBE_TIMEOUT = 8           # 单条流探测超时（秒）
MAX_WORKERS = 12            # 并发探测线程数，避免云端构建机过载
MAX_CANDIDATES_PER_CHANNEL = 3  # 探测前每个频道最多保留的候选源
PROBE_BUDGET_SEC = 180      # 全部探测总时间上限（秒），超时立即收尾
MAX_URLS_PER_CHANNEL = 3    # 每个频道最多保留的备用源数量
RES_RE = re.compile(r"(\d{3,4})[x,](\d{3,4})")

# ---------------------------------------------------------------------------
# 【v2 新增】音频兼容性白名单 / 黑名单
# ---------------------------------------------------------------------------
# 国产 Android TV（小米电视等）内置播放器普遍支持的音频编码：保留
AUDIO_OK_CODECS = {"aac", "mp3", "mp4a"}
# 明确不支持的音频编码：有画面但无声音的元凶，剔除
#   mp2  -> 湖北卫视等源（实测小米电视 2021 无声音）
#   ac3 / eac3 / dts / truehd -> 需硬件解码，多数国产 TV 不支持
AUDIO_BAD_CODECS = {
    "mp2", "mp1", "ac3", "eac3", "dts", "dtshd", "truehd",
    "flac", "wma", "wmav2", "pcm_s16le", "pcm_s16be", "pcm_s24le",
}
# 探测不到音频时标记 unknown：保守处理，不剔除，仅排序降级（避免误杀探测失败的源）

# ---------------------------------------------------------------------------
# 【v2 新增】通用流 / 错台黑名单
# 命中任意正则的 URL 直接剔除。这类 URL 无明确频道标识，常被上游源池错标。
# 典型：event.pull.hebtv.com/jishi/cp1.m3u8 被错标成 CCTV-13，实际播游戏解说。
# 可按需追加自己的规则。
# ---------------------------------------------------------------------------
SUSPICIOUS_URL_PATTERNS = [
    re.compile(r"/jishi/cp\d+", re.I),          # 河北台 jishi 系列通用共享流（CCTV-13 错标源）
    re.compile(r"event\.pull\.hebtv\.com/jishi", re.I),
    # re.compile(r"your-bad-domain\.com", re.I),  # 示例：追加自定义黑名单
]

# 【v2 新增】频道黑名单：整个频道不输出。
# 用途：某些频道所有源都是 MP2/AC3 等电视不支持的音频（有画面无声音），
# 且音频探测不稳定时，按频道名称硬性剔除，稳定可靠。
# 名称与 channels.json 中的 name 字段一致（如「湖北卫视」）。
CHANNEL_BLACKLIST = {
    "湖北卫视",   # 源均为 MP2 音频，小米电视 2021 无声音
    # "辽宁卫视",  # 示例：按需追加
}

# best-fan 源池中 response-time=120ms 是「未测速」的占位默认值，
# 真正测速成功的源是 28ms/30ms/45ms 等小数值。占位源排序降级。
RESPONSE_MS_PLACEHOLDER = 120


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def is_suspicious(url):
    """【v2】通用流/错台黑名单命中判断。"""
    for p in SUSPICIOUS_URL_PATTERNS:
        if p.search(url or ""):
            return True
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
# ffprobe 真实分辨率 + 音频编码校验
# ---------------------------------------------------------------------------
def _ffprobe_streams(url, timeout=PROBE_TIMEOUT, probesize="3000000", analyzeduration="6000000"):
    """调用 ffprobe 拿流信息，返回 streams 列表；失败返回空列表。"""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,codec_name,width,height",
        "-of", "json",
        "-rw_timeout", "8000000",
        "-probesize", probesize,
        "-analyzeduration", analyzeduration,
        url,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return json.loads(r.stdout).get("streams", [])
    except Exception:
        return []


def _codec_status(codec):
    c = (codec or "").strip().lower()
    if c in AUDIO_OK_CODECS:
        return "ok"
    if c in AUDIO_BAD_CODECS:
        return "bad"
    return "unknown"


def _audio_codec_from_segment(url):
    """兜底：下载第一个 HLS 分片，从 TS 头探测音频编码。直播流直探失败时用。"""
    try:
        data = urllib.request.urlopen(
            urllib.request.Request(url, headers=HEADERS), timeout=6
        ).read().decode("utf-8", "ignore")
        segs = [l.strip() for l in data.splitlines() if l.strip() and not l.startswith("#")]
        if not segs:
            return ""
        base = url.rsplit("/", 1)[0] + "/"
        seg = segs[0] if segs[0].startswith("http") else base + segs[0]
        raw = urllib.request.urlopen(
            urllib.request.Request(seg, headers=HEADERS), timeout=6
        ).read()
        tmp = os.path.join("/tmp", f"_aud_{abs(hash(url)) % 100000}.ts")
        with open(tmp, "wb") as f:
            f.write(raw)
        streams = _ffprobe_streams(tmp, timeout=10, probesize="5000000", analyzeduration="5000000")
        codec = ""
        for s in streams:
            if s.get("codec_type") == "audio":
                codec = s.get("codec_name") or ""
                break
        try:
            os.remove(tmp)
        except OSError:
            pass
        return codec
    except Exception:
        return ""


def probe_stream(url):
    """返回 (height, width, audio_codec, audio_status)。
    audio_status: 'ok' 兼容 / 'bad' 不兼容 / 'unknown' 探测失败或未知。
    音频直探为 unknown 时重试一次，仍失败则下载分片兜底——提升 MP2 识别率。
    """
    streams = _ffprobe_streams(url)
    h = w = 0
    codec = ""
    for s in streams:
        ct = s.get("codec_type")
        if ct == "video" and not h:
            h = int(s.get("height") or 0)
            w = int(s.get("width") or 0)
        elif ct == "audio" and not codec:
            codec = (s.get("codec_name") or "").strip().lower()

    status = _codec_status(codec)
    # 音频未知：重试一次（直播流常需多读几个分片才有音轨信息）
    if status == "unknown":
        streams2 = _ffprobe_streams(url)
        for s in streams2:
            if s.get("codec_type") == "audio" and s.get("codec_name"):
                codec = s.get("codec_name").strip().lower()
                break
        status = _codec_status(codec)
    # 仍未知：下载分片兜底
    if status == "unknown":
        codec2 = _audio_codec_from_segment(url)
        if codec2:
            codec = codec2
            status = _codec_status(codec)
    return h, w, codec, status


# ---------------------------------------------------------------------------
# 聚合 + 分类 + 排序
# ---------------------------------------------------------------------------
def collect(sources, min_height):
    by_key = {}
    seen_urls = set()
    fetched = 0
    skipped_suspicious = 0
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
            # 【v2】通用流/错台黑名单：直接剔除
            if is_suspicious(url):
                skipped_suspicious += 1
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
                "hd": "HD" in item["name"] or "1080" in item["name"] or "2160" in item["name"],
            })

    # 探测前先裁剪候选源：优先响应快的线路，避免云端构建耗时过长
    for ch in by_key.values():
        ch["sources"] = sorted(
            ch["sources"],
            key=lambda s: s.get("response_ms", 99999),
        )[:MAX_CANDIDATES_PER_CHANNEL]

    log(f"共抓取 {fetched}/{len(sources)} 个源，得到 {len(by_key)} 个候选频道"
        f"（黑名单剔除 {skipped_suspicious} 条通用流）")
    return by_key


def verify(by_key, min_height):
    """并发探测候选源的分辨率与音频编码；带总时间上限，超时后未探测源按名义分辨率处理。"""
    jobs = []
    for ch in by_key.values():
        for s in ch["sources"]:
            jobs.append((ch, s))
    log(f"开始 ffprobe 校验 {len(jobs)} 条流（并发 {MAX_WORKERS}，总上限 {PROBE_BUDGET_SEC} 秒）...")

    def work(pair):
        ch, s = pair
        h, w, codec, status = probe_stream(s["url"])
        return ch, s, h, w, codec, status

    ok = 0
    done = 0
    audio_bad = 0
    deadline = time.monotonic() + PROBE_BUDGET_SEC
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
    futures = {ex.submit(work, pair): pair for pair in jobs}
    try:
        for fut in concurrent.futures.as_completed(futures, timeout=PROBE_BUDGET_SEC):
            ch, s, h, w, codec, status = fut.result()
            s["real_height"] = h
            s["real_width"] = w
            s["verified"] = h >= min_height
            s["audio_codec"] = codec
            s["audio_status"] = status
            if s["verified"]:
                ok += 1
            if status == "bad":
                audio_bad += 1
            done += 1
            if done % 25 == 0:
                remain = max(0, int(deadline - time.monotonic()))
                log(f"探测进度 {done}/{len(jobs)}，画面达标 {ok}，音频不兼容 {audio_bad}，"
                    f"剩余预算 {remain} 秒")
    except concurrent.futures.TimeoutError:
        log(f"探测达到总时间上限（{PROBE_BUDGET_SEC} 秒），停止等待剩余流")
    finally:
        for fut in futures:
            fut.cancel()
        ex.shutdown(wait=False, cancel_futures=True)

    log(f"校验完成：实际探测 {done}/{len(jobs)} 条，画面达标 {ok} 条，音频不兼容 {audio_bad} 条")
    return ok, audio_bad


def finalize(by_key, min_height, keep_bad_audio=False):
    """为每个频道挑选可用源并组装最终 JSON 结构。"""
    channels = {"cctv": [], "province": []}
    total_urls = 0
    verified_channels = 0
    removed_channels = []       # 【v2】因音频全不兼容而剔除的频道
    removed_audio_sources = 0   # 【v2】因音频不兼容而剔除的源数量

    for ch in by_key.values():
        # 【v2】频道黑名单：整个频道不输出（如全部源 MP2、电视无声音的频道）
        if ch.get("name") in CHANNEL_BLACKLIST:
            removed_channels.append(ch["name"])
            log(f"剔除频道（频道黑名单）: {ch['name']}")
            continue

        srcs = ch["sources"]

        # 【v2】音频过滤
        audio_ok = [s for s in srcs if s.get("audio_status") == "ok"]
        audio_bad = [s for s in srcs if s.get("audio_status") == "bad"]
        audio_unknown = [s for s in srcs if s.get("audio_status") == "unknown"]

        if not keep_bad_audio:
            # 用户选择 B：若一个频道所有源音频都明确不兼容 -> 剔除整个频道
            if srcs and not audio_ok and not audio_unknown:
                removed_channels.append(ch["name"])
                log(f"剔除频道（全部源音频不兼容，如 MP2）: {ch['name']}")
                continue
            # 剔除明确不兼容音频的源，保留兼容源 + 未知源（保守）
            usable = audio_ok + audio_unknown
            removed_audio_sources += len(audio_bad)
        else:
            usable = list(srcs)

        good = [s for s in usable if s.get("verified")]
        fallback = [s for s in usable if not s.get("verified") and s["nominal"] >= min_height]
        chosen = (good + fallback)[:MAX_URLS_PER_CHANNEL]
        if not chosen:
            continue
        chosen.sort(key=lambda s: (
            0 if s.get("verified") else 1,                                  # 画面达标优先
            0 if s.get("audio_status") == "ok" else 1,                      # 音频兼容优先
            0 if s.get("response_ms", 99999) < RESPONSE_MS_PLACEHOLDER else 1,  # 真实测速优先
            s.get("response_ms", 99999),                                    # 响应快优先
            0 if s["nominal"] >= min_height else 1,
            -s["nominal"],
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

    channels["cctv"].sort(key=sort_key)
    channels["province"].sort(key=lambda c: (c["province"], c["name"]))

    doc = {
        "version": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": "TvLiveCloud-v2",
        "min_resolution": min_height,
        "categories": [
            {"id": "cctv", "name": "中央台", "channels": channels["cctv"]},
            {"id": "province", "name": "各省频道", "channels": channels["province"]},
        ],
        "stats": {
            "source_lists": len(DEFAULT_SOURCES),
            "cctv_channels": len(channels["cctv"]),
            "province_channels": len(channels["province"]),
            "verified_channels": verified_channels,
            "total_urls": total_urls,
            "removed_channels_bad_audio": removed_channels,
            "removed_audio_sources": removed_audio_sources,
        },
    }
    return doc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-height", type=int, default=720, help="最低清晰度（默认 720）")
    ap.add_argument("--extra", action="append", default=[], help="追加 M3U 源，可多次指定")
    ap.add_argument("--out", default=OUT_PATH, help="输出文件路径")
    ap.add_argument("--keep-bad-audio", action="store_true",
                    help="保留不兼容音频源（调试用；默认剔除 MP2/AC3 等）")
    args = ap.parse_args()

    sources = DEFAULT_SOURCES + args.extra
    by_key = collect(sources, args.min_height)
    if not by_key:
        log("警告：未获取到任何频道，保留已有 channels.json（若有）")
        return 0
    verify(by_key, args.min_height)
    doc = finalize(by_key, args.min_height, keep_bad_audio=args.keep_bad_audio)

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
        f"其中 {s['verified_channels']} 个通过真实校验，共 {s['total_urls']} 条备用源")
    if s["removed_channels_bad_audio"]:
        log(f"音频不兼容已剔除频道（{len(s['removed_channels_bad_audio'])}）: "
            + "、".join(s["removed_channels_bad_audio"][:20]))
    log(f"音频不兼容已剔除源 {s['removed_audio_sources']} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
