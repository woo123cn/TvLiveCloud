#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
直播源聚合与每日校验脚本
================================================================
职责：
  1. 从多个公开播放列表中抓取直播源（支持任意 M3U 源扩展）；
  2. 按频道归类为「中央台 / 各省频道」，只保留中国大陆中央/省级频道；
  3. 用 ffprobe 真实探测每条流的分辨率，仅保留 720P 及以上清晰度的源；
  4. 验证失效时，下次运行会从源池重新抓取补充（无状态、幂等、可重复运行）；
  5. 输出结构化 channels.json，供 Android TV 客户端启动时下载。

运行：
  python3 fetch_sources.py                 # 使用内置源
  python3 fetch_sources.py --extra a.m3u   # 追加自定义源
  python3 fetch_sources.py --min-height 1080   # 提高清晰度门槛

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


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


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
# ffprobe 真实分辨率校验
# ---------------------------------------------------------------------------
def probe_resolution(url):
    """返回 (height, width)；探测失败返回 (0, 0)。"""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0",
        "-rw_timeout", "8000000", "-probesize", "1500000",
        url,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT)
        m = re.search(r"(\d{3,4}),(\d{3,4})", r.stdout)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            return h, w
    except Exception:
        pass
    return 0, 0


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
        h, w = probe_resolution(s["url"])
        return ch, s, h, w

    ok = 0
    done = 0
    deadline = time.monotonic() + PROBE_BUDGET_SEC
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
    futures = {ex.submit(work, pair): pair for pair in jobs}
    try:
        for fut in concurrent.futures.as_completed(futures, timeout=PROBE_BUDGET_SEC):
            ch, s, h, w = fut.result()
            s["real_height"] = h
            s["real_width"] = w
            s["verified"] = h >= min_height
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

    # 未实际探测的源不做真实校验标记；finalize 会按名义分辨率决定是否作为备用
    log(f"校验完成：实际探测 {done}/{len(jobs)} 条，其中 {ok} 条达到 {min_height}P 及以上")
    return ok


def finalize(by_key, min_height):
    """为每个频道挑选可用源并组装最终 JSON 结构。"""
    channels = {"cctv": [], "province": []}
    total_urls = 0
    verified_channels = 0

    for ch in by_key.values():
        srcs = ch["sources"]
        good = [s for s in srcs if s.get("verified")]
        fallback = [s for s in srcs if not s.get("verified") and s["nominal"] >= min_height]
        chosen = (good + fallback)[:MAX_URLS_PER_CHANNEL]
        if not chosen:
            continue
        chosen.sort(key=lambda s: (
            0 if s.get("verified") else 1,
            s.get("response_ms", 99999),   # 同等条件下优先响应快的线路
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
        "generator": "TvLiveCloud",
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
        f"其中 {s['verified_channels']} 个通过真实校验，共 {s['total_urls']} 条备用源")
    return 0


if __name__ == "__main__":
    sys.exit(main())
