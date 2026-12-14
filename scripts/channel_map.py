# -*- coding: utf-8 -*-
"""
频道名称映射与分类模块
--------------------------------
把 iptv-org 等公开播放列表里的英文 tvg-id / 频道名，映射成中文频道名，
并归入「中央台 (cctv)」或「各省频道 (province)」两大类。

设计要点：
  * 精确映射优先：央视 / 卫视 / 中央数字频道使用人工校对过的中文名。
  * 规则回退：省级地面频道按「省份前缀 + 类型词」自动翻译。
  * 白名单思路：只保留中国中央 / 省级频道，过滤境外及宗教频道。
"""

import re

# ---------------------------------------------------------------------------
# 1) 中央台频道（含 CCTV / CETV 中国教育台 / CHC 中央数字电影）
# ---------------------------------------------------------------------------
CCTV_NAMES = {
    "CCTV1": "CCTV-1 综合",
    "CCTV2": "CCTV-2 财经",
    "CCTV3": "CCTV-3 综艺",
    "CCTV4K": "CCTV-4K 超高清",
    "CCTV5Plus": "CCTV-5+ 体育赛事",
    "CCTV6": "CCTV-6 电影",
    "CCTV7": "CCTV-7 国防军事",
    "CCTV8": "CCTV-8 电视剧",
    "CCTV8K": "CCTV-8K 超高清",
    "CCTV4Asia": "CCTV-4 亚洲",
    "CCTV9": "CCTV-9 纪录",
    "CCTV10": "CCTV-10 科教",
    "CCTV11": "CCTV-11 戏曲",
    "CCTV12": "CCTV-12 社会与法",
    "CCTV13": "CCTV-13 新闻",
    "CCTV14": "CCTV-14 少儿",
    "CCTV15": "CCTV-15 音乐",
    "CCTV16": "CCTV-16 奥林匹克",
    "CCTV17": "CCTV-17 农业农村",
    "CCTVPlus1": "CCTV-1 综合",
    "CCTVPlus2": "CCTV-2 财经",
    "CCTVBilliards": "CCTV-台球",
    "CCTVCultureofQuality": "CCTV-文化品质",
    "CCTVGolfTennis": "CCTV-高尔夫·网球",
    "CCTVHealth": "CCTV-健康",
    "CCTVNostalgiaTheater": "CCTV-怀旧剧场",
    "CCTVStormFootball": "CCTV-风云足球",
    "CCTVStormMusic": "CCTV-风云音乐",
    "CCTVStormTheater": "CCTV-风云剧场",
    "CCTVTheFirstTheater": "CCTV-第一剧场",
    "CCTVWeaponTechnology": "CCTV-兵器科技",
    "CCTVWomensFashion": "CCTV-女性时尚",
    "CCTVWorldGeography": "CCTV-世界地理",
    "CETV1": "中国教育电视台-1",
    "CETV2": "中国教育电视台-2",
    "CETV3": "中国教育电视台-3",
    "CHCAction": "CHC-动作电影",
    "CHCHomeTheater": "CHC-家庭影院",
}

# ---------------------------------------------------------------------------
# 2) 省级卫视（精确映射）
# ---------------------------------------------------------------------------
SATELLITE_NAMES = {
    "AnhuiTV": "安徽卫视",
    "BeijingSatelliteTV": "北京卫视",
    "BingtuanSatelliteTV": "兵团卫视",
    "DragonTVInternational": "东方卫视",
    "FujianStraitsTV": "福建海峡卫视",
    "GuangdongSatelliteTV": "广东卫视",
    "GuizhouTV": "贵州卫视",
    "HebeiTV": "河北卫视",
    "HeilongjiangTV": "黑龙江卫视",
    "HunanTV": "湖南卫视",
    "JiangsuSatelliteTV": "江苏卫视",
    "JiangxiTV": "江西卫视",
    "LiaoningTV": "辽宁卫视",
    "NeiMonggolTV": "内蒙古卫视",
    "NingxiaSatelliteChannel": "宁夏卫视",
    "QinghaiTV": "青海卫视",
    "ShandongSatelliteTV": "山东卫视",
    "ShenzhenSatelliteTV": "深圳卫视",
    "SichuanSatelliteTV": "四川卫视",
    "TianjinTV": "天津卫视",
    "YanbianSatelliteTV": "延边卫视",
    "YunnanSatelliteTV": "云南卫视",
    "ZhejiangSatelliteTV": "浙江卫视",
    "XizangTVChinese": "西藏卫视",
    "XinjiangTV1": "新疆卫视",
    "ShandongTV": "山东电视台",
}

# 省级频道中驼峰自动翻译不理想的，统一在这里人工校正
PROVINCE_EXACT_NAMES = {
    "NeiMonggolTV2MongolianCultureChannel": "内蒙古·蒙古语文化频道",
    "XiamenStarTVChina": "厦门卫视",
    "SichuanTVWomenandChildrenChannel": "四川·妇女儿童频道",
    "YichangSanxiaTravelLifeChannel": "宜昌·三峡旅游生活频道",
    "YichangSanxiaGeneralChannel": "宜昌·三峡综合频道",
    "ShandongTVQiluChannel": "山东·齐鲁频道",
    "YanbianCineseComprehensiveChannel": "延边·汉语综合频道",
    "XizangTVTibetan": "西藏·藏语频道",
    "ChifengComprehensiveNewsChanel": "赤峰·新闻综合频道",
}

# ---------------------------------------------------------------------------
# 3) 省份 / 地区前缀（用于省级地面频道自动翻译，键按长度降序匹配）
# ---------------------------------------------------------------------------
PROVINCE_PREFIX = {
    "Heilongjiang": "黑龙江", "NeiMonggol": "内蒙古", "Guangdong": "广东",
    "Guangxi": "广西", "Jiangsu": "江苏", "Jiangxi": "江西", "Zhejiang": "浙江",
    "Shandong": "山东", "Shenzhen": "深圳", "Sichuan": "四川", "Xinjiang": "新疆",
    "Xizang": "西藏", "Yunnan": "云南", "Anhui": "安徽", "Beijing": "北京",
    "Bingtuan": "兵团", "Chongqing": "重庆", "Fujian": "福建", "Gansu": "甘肃",
    "Guizhou": "贵州", "Hainan": "海南", "Hebei": "河北", "Henan": "河南",
    "Hubei": "湖北", "Hunan": "湖南", "Jilin": "吉林", "Liaoning": "辽宁",
    "Ningxia": "宁夏", "Qinghai": "青海", "Shanghai": "上海", "Shanxi": "山西",
    "Tianjin": "天津", "Yanbian": "延边", "QTV": "青岛", "Chuzhou": "滁州",
    "Lanzhou": "兰州", "Harbin": "哈尔滨", "Nanchang": "南昌", "Xuzhou": "徐州",
    "Siping": "四平", "Tonghua": "通化", "Xian": "西安", "Yichang": "宜昌",
    "Jingmen": "荆门", "Dongguan": "东莞", "Guangzhou": "广州", "Xiamen": "厦门",
    "Chaozhou": "潮州", "Anshun": "安顺", "Baicheng": "白城", "Chifeng": "赤峰",
    "Hebi": "鹤壁", "Chuxiong": "楚雄", "Liangshan": "凉山", "Jiuquan": "酒泉",
    "Pingxiang": "萍乡", "Shuozhou": "朔州",
}

# ---------------------------------------------------------------------------
# 4) 频道类型词（驼峰拆词后逐词翻译）
# ---------------------------------------------------------------------------
TYPE_WORDS = {
    "SatelliteTV": "卫视", "TV": "电视台", "Satellite": "卫星",
    "Childrens": "少儿", "Children": "少儿", "Cartoon": "卡通",
    "Movie": "电影", "Movies": "电影", "News": "新闻", "General": "综合",
    "Generalist": "综合", "Comprehensive": "综合", "Public": "公共",
    "Economy": "经济", "Economic": "经济", "Life": "生活", "Lifestyle": "生活",
    "Educational": "教育", "Education": "教育", "Science": "科技",
    "Technology": "科技", "Agriculture": "农业", "Agricultural": "农业",
    "Variety": "综艺", "Sports": "体育", "City": "城市", "Politics": "政法",
    "Law": "政法", "Women": "女性", "Womens": "女性", "International": "国际",
    "Channel": "频道", "Travel": "旅游", "Tourism": "旅游", "Health": "健康",
    "Culture": "文化", "Music": "音乐", "Rural": "农村", "Entertainment": "娱乐",
    "Minsheng": "民生", "Leisure": "休闲", "Business": "财经", "Documentary": "纪录",
    "Humanities": "人文", "Straits": "海峡", "Information": "信息",
    "GeneralNews": "新闻综合", "NewsComprehensive": "新闻综合",
    "ComprehensiveNews": "新闻综合", "EconomicLife": "经济生活",
    "PublicAgriculture": "公共农业", "PublicNews": "公共新闻",
    "SportsLeisure": "体育休闲", "EducationTechnology": "教育科技",
    "BusinessInformation": "商务信息", "SilkRoad": "丝绸之路",
    "Film": "电影", "Discovery": "发现", "MiddleSchool": "中学",
    "TravelLife": "旅游生活", "ComprehensiveChannel": "综合频道",
}

# ---------------------------------------------------------------------------
# 5) 明确排除的境外 / 宗教 / 不相关频道（tvg-id 主部分，保留点号后缀）
# ---------------------------------------------------------------------------
EXCLUDE = {
    "ABNChina.us", "AngelTV.in", "AndoTV", "BreadTV", "VoATVChina",
    "TVBRICSChinese", "HomePlus.ir", "DunhuangTV", "KangbaTV", "HezhengTV",
    "HighChannelTV", "GoldenEagleCartoon", "YouManCartoonChannel",
    "FengshangShoppingChannel", "CNDFilmDiscoveryChannel", "DocumentaryHumanitiesChannel",
}

_CJK = re.compile(r"[\u4e00-\u9fff]")


def _split_camel(base: str):
    """驼峰拆词：NeiMonggolTV2 -> ['Nei','Monggol','TV','2']"""
    parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+", base)
    return [p for p in parts if p]


def _translate_type(base: str) -> str:
    """把频道名剩余英文部分翻译成中文类型串。"""
    parts = _split_camel(base)
    words = []
    for p in parts:
        if p in TYPE_WORDS:
            words.append(TYPE_WORDS[p])
        elif p.isdigit():
            words.append(f"{p}套")
        elif re.fullmatch(r"[A-Za-z]+", p):
            # 未收录的英文词保留原文，交给人工后续补充映射
            words.append(p)
    return "".join(words)


def classify(tvg_id: str, display_name: str = ""):
    """
    返回一个三元组 (category, cn_name, province)：
      category: 'cctv' | 'province' | None
      cn_name : 中文频道名
      province: 省份中文名（中央台为空串）
    category 为 None 表示该频道应被过滤掉。
    """
    if not tvg_id:
        return None, "", ""

    raw = tvg_id.split("@")[0].strip()   # 例: CCTV1.cn / QTV1.cn
    base = raw.split(".")[0].strip()     # 例: CCTV1 / QTV1

    # 明确排除
    if raw in EXCLUDE or base in EXCLUDE:
        return None, "", ""

    # 中央台
    if base in CCTV_NAMES:
        return "cctv", CCTV_NAMES[base], ""
    if base.startswith("CCTV") or base.startswith("CETV") or base.startswith("CHC"):
        return "cctv", CCTV_NAMES.get(base, re.sub(r"[A-Z]+", lambda m: m.group(0), base)), ""

    # 省级频道（精确：卫视 + 人工校正）
    if base in SATELLITE_NAMES:
        name = SATELLITE_NAMES[base]
        province = name.replace("卫视", "").replace("电视台", "")
        return "province", name, province
    if base in PROVINCE_EXACT_NAMES:
        name = PROVINCE_EXACT_NAMES[base]
        province = name.split("·")[0].replace("卫视", "")
        return "province", name, province

    # 省级地面频道：最长省份前缀匹配
    for prefix in sorted(PROVINCE_PREFIX, key=len, reverse=True):
        if base.startswith(prefix):
            province = PROVINCE_PREFIX[prefix]
            rest = base[len(prefix):]
            cn_type = _translate_type(rest)
            if not cn_type:
                cn_type = "综合频道"
            return "province", f"{province}·{cn_type}", province

    return None, "", ""


def channel_key(tvg_id: str) -> str:
    """生成稳定的频道标识（用于客户端记忆上次频道）。"""
    return tvg_id.split("@")[0].split(".")[0].strip()


# ---------------------------------------------------------------------------
# 6) 无 tvg-id 源（如 best-fan/iptv-sources）的名称识别
# ---------------------------------------------------------------------------
_NAME_TO_SATELLITE_KEY = {v: k for k, v in SATELLITE_NAMES.items()}


def _clean_display_name(name: str) -> str:
    """去掉 [S]/[F]、[1080]、(1080p) 等标注，只保留频道名。"""
    n = (name or "").strip()
    n = re.sub(r"\[(?:S|F)\]", "", n)
    n = re.sub(r"\[\d{3,4}\]", "", n)
    n = re.sub(r"\((?:\d{3,4}[pi]?)\)", "", n)
    n = re.sub(r"\s+", "", n)
    return n


def classify_by_name(name: str, group: str = ""):
    """
    当 M3U 条目没有 tvg-id 时，根据显示名与 group-title 识别。
    返回 (category, cn_name, province, key)，无法识别时 category=None。
    """
    clean = _clean_display_name(name)
    if not clean:
        return None, "", "", ""

    # 央视：CCTV1 / CCTV-1 / CCTV-2财经 / CCTV4K / CCTV5+
    m = re.search(r"CCTV[-\s]*(\d+)\s*(K|\+)?", clean, re.I)
    if m:
        num, suffix = m.group(1), (m.group(2) or "").upper()
        key = f"CCTV{num}" + ("Plus" if suffix == "+" else suffix)
        cn = CCTV_NAMES.get(key, f"CCTV-{num}{suffix}")
        return "cctv", cn, "", key

    # 中国教育台
    m = re.search(r"CETV[-\s]*(\d+)", clean, re.I)
    if m:
        key = f"CETV{m.group(1)}"
        return "cctv", CCTV_NAMES.get(key, f"中国教育电视台-{m.group(1)}"), "", key
    if "中国教育" in clean:
        return "cctv", clean, "", "CETV"

    # 已知卫视 / 已人工校正的省级频道
    if clean in _NAME_TO_SATELLITE_KEY:
        key = _NAME_TO_SATELLITE_KEY[clean]
        cn = SATELLITE_NAMES[key]
        province = cn.replace("卫视", "").replace("电视台", "")
        return "province", cn, province, key
    for key, cn in PROVINCE_EXACT_NAMES.items():
        if clean == cn:
            province = cn.split("·")[0].replace("卫视", "")
            return "province", cn, province, key

    # 名称包含“卫视”
    if "卫视" in clean:
        province = clean.replace("卫视", "")
        return "province", clean, province, "CN_" + clean

    # 根据分组兜底判断省级频道
    if "卫视" in (group or "") or "地方" in (group or ""):
        return "province", clean, "", "CN_" + clean

    return None, "", "", ""
